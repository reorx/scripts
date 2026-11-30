#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Behavior tests: uv run test_fsevents_doctor.py.

The log lines and the `sample` call graph below are in the format captured on this
machine (macOS 26, 2026-11-30) while photolibraryd and WallpaperAerialsExtension kept
fseventsd busy by replaying event history from the same old event ID over and over.
The end-to-end test runs the real script without root.
"""

import importlib.machinery
import importlib.util
import json
import random
import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path

SCRIPT = Path(__file__).with_name('fsevents-doctor.py')
LOADER = importlib.machinery.SourceFileLoader('fsevents_doctor', str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
fd = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fd
LOADER.exec_module(fd)

CURRENT_ID = 1_635_300_000
NOW = datetime(2026, 12, 1, 0, 27, 0)


def consuming(ts: str, proc: str, pid: int, from_id: int, tid: str = '854c748') -> str:
    return (
        f'2026-12-01 {ts} Df  {proc}[{pid}:{tid}] [com.apple.cache_delete:client] '
        '_CacheDeleteEnumerateRemovedFiles: CDConsumer <private> consuming stream '
        f'(queue: 0xa7d4d4100) from ID: {from_id} for dirs: <private>'
    )


def taken(ts: str, proc: str, pid: int, secs: float, tid: str = '8516040') -> str:
    return (
        f'2026-12-01 {ts} Df  {proc}[{pid}:{tid}] [com.apple.cache_delete:client] consumeStream Time taken: {secs:.6f}'
    )


TONIGHT_LOG = '\n'.join(
    [
        'Timestamp               Ty Process[PID:TID]',
        # photolibraryd: two libraries, each stuck on its own ancient ID
        consuming('00:10:00.100', 'photolibraryd', 2604, 985_256_823),
        taken('00:11:48.000', 'photolibraryd', 2604, 107.9),
        consuming('00:11:48.100', 'photolibraryd', 2604, 985_255_970),
        taken('00:13:36.000', 'photolibraryd', 2604, 108.8),
        consuming('00:13:36.100', 'photolibraryd', 2604, 985_256_823),
        taken('00:15:24.000', 'photolibraryd', 2604, 107.7),
        consuming('00:15:24.100', 'photolibraryd', 2604, 985_255_970),
        taken('00:16:56.700', 'photolibraryd', 2604, 108.1),
        consuming('00:13:20.000', 'photolibraryd', 2604, 985_256_823),
        # the Aerial wallpaper extension: one ancient ID, three passes
        consuming('00:21:38.616', 'WallpaperAerialsExtension', 509, 1_032_928_925),
        taken('00:23:21.454', 'WallpaperAerialsExtension', 509, 102.8),
        consuming('00:23:21.457', 'WallpaperAerialsExtension', 509, 1_032_928_925),
        taken('00:24:55.336', 'WallpaperAerialsExtension', 509, 93.9),
        consuming('00:24:55.339', 'WallpaperAerialsExtension', 509, 1_032_928_925),
        taken('00:26:22.832', 'WallpaperAerialsExtension', 509, 87.5),
        # imagent repeats an ID too, but it is close to now, so each replay is cheap
        consuming('00:20:00.000', 'imagent', 490, 1_635_013_416),
        consuming('00:22:00.000', 'imagent', 490, 1_635_013_416),
        consuming('00:24:00.000', 'imagent', 490, 1_635_013_416),
        consuming('00:26:00.000', 'imagent', 490, 1_635_013_416),
        # deleted itself moves forward every time
        consuming('00:12:26.000', 'deleted', 22585, 1_635_230_255),
        consuming('00:18:03.000', 'deleted', 22585, 1_635_278_337),
        # an unrelated line from the same subsystem
        '2026-12-01 00:18:03.100 Df  deleted[22585:1] [com.apple.cache_delete:client] fsEventStreamCallback, eventID: 1635278337 historyDone',
    ]
)


def streams_by_key(streams):
    return {(s.proc, s.pid, s.from_id): s for s in streams}


class ParseReplayLog(unittest.TestCase):
    def test_groups_passes_by_process_pid_and_start_id(self):
        streams = streams_by_key(fd.parse_replay_log(TONIGHT_LOG))
        self.assertEqual(streams[('photolibraryd', 2604, 985_256_823)].passes, 3)
        self.assertEqual(streams[('photolibraryd', 2604, 985_255_970)].passes, 2)
        self.assertEqual(streams[('WallpaperAerialsExtension', 509, 1_032_928_925)].passes, 3)
        self.assertEqual(streams[('imagent', 490, 1_635_013_416)].passes, 4)
        self.assertEqual(streams[('deleted', 22585, 1_635_230_255)].passes, 1)

    def test_time_taken_goes_to_the_stream_the_process_opened_last(self):
        streams = streams_by_key(fd.parse_replay_log(TONIGHT_LOG))
        aerials = streams[('WallpaperAerialsExtension', 509, 1_032_928_925)]
        self.assertAlmostEqual(aerials.seconds, 102.8 + 93.9 + 87.5, places=3)
        self.assertEqual(aerials.timed_passes, 3)
        self.assertEqual(streams[('imagent', 490, 1_635_013_416)].timed_passes, 0)

    def test_keeps_first_and_last_seen(self):
        aerials = streams_by_key(fd.parse_replay_log(TONIGHT_LOG))[('WallpaperAerialsExtension', 509, 1_032_928_925)]
        self.assertEqual(aerials.first_seen, datetime(2026, 12, 1, 0, 21, 38, 616000))
        self.assertEqual(aerials.last_seen, datetime(2026, 12, 1, 0, 24, 55, 339000))

    def test_process_names_with_spaces(self):
        log = consuming('00:01:00.000', 'Some Helper (Renderer)', 77, 5)
        (stream,) = fd.parse_replay_log(log)
        self.assertEqual((stream.proc, stream.pid, stream.from_id), ('Some Helper (Renderer)', 77, 5))

    def test_pass_counts_survive_any_interleaving(self):
        """Property: however the processes' lines interleave, each stream counts its own passes."""
        rng = random.Random(20261130)
        for _ in range(200):
            expected = {}
            lines = []
            for _ in range(rng.randint(1, 40)):
                pid = rng.choice([11, 22, 33])
                from_id = rng.choice([100, 200])
                proc = f'proc{pid}'
                expected[(proc, pid, from_id)] = expected.get((proc, pid, from_id), 0) + 1
                lines.append(consuming('00:00:00.000', proc, pid, from_id))
                if rng.random() < 0.5:
                    lines.append(taken('00:00:01.000', proc, pid, rng.uniform(0, 200)))
            got = {k: s.passes for k, s in streams_by_key(fd.parse_replay_log('\n'.join(lines))).items()}
            self.assertEqual(got, expected)


class FindStuck(unittest.TestCase):
    def setUp(self):
        self.streams = fd.parse_replay_log(TONIGHT_LOG)

    def stuck_keys(self, **kw):
        return {(s.proc, s.from_id) for s in fd.find_stuck(self.streams, CURRENT_ID, NOW, **kw)}

    def test_flags_repeated_replays_from_far_behind(self):
        self.assertEqual(
            self.stuck_keys(),
            {('photolibraryd', 985_256_823), ('WallpaperAerialsExtension', 1_032_928_925)},
        )

    def test_two_passes_are_not_yet_a_loop(self):
        self.assertNotIn(('photolibraryd', 985_255_970), self.stuck_keys())

    def test_cheap_repeats_near_now_are_ignored(self):
        self.assertNotIn(('imagent', 1_635_013_416), self.stuck_keys())

    def test_a_loop_that_stopped_is_not_reported(self):
        # photolibraryd's last pass started 00:15:24; 30 minutes later it is history
        later = datetime(2026, 12, 1, 0, 45, 30)
        keys = {(s.proc, s.from_id) for s in fd.find_stuck(self.streams, CURRENT_ID, later)}
        self.assertNotIn(('photolibraryd', 985_256_823), keys)

    def test_thresholds_are_adjustable(self):
        self.assertIn(('photolibraryd', 985_255_970), self.stuck_keys(min_passes=2))
        self.assertIn(('imagent', 1_635_013_416), self.stuck_keys(min_lag=100_000))

    def test_lag_is_reported(self):
        (aerials,) = [s for s in fd.find_stuck(self.streams, CURRENT_ID, NOW) if s.proc == 'WallpaperAerialsExtension']
        self.assertEqual(CURRENT_ID - aerials.from_id, 602_371_075)


class SplitAlive(unittest.TestCase):
    def setUp(self):
        self.stuck = fd.find_stuck(fd.parse_replay_log(TONIGHT_LOG), CURRENT_ID, NOW)

    def test_a_loop_whose_process_exited_has_ended(self):
        paths = {
            509: '/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex/Contents/MacOS/WallpaperAerialsExtension'
        }
        live, ended = fd.split_alive(self.stuck, lambda pid: paths.get(pid, ''))
        self.assertEqual([s.proc for s in live], ['WallpaperAerialsExtension'])
        self.assertEqual([s.proc for s in ended], ['photolibraryd'])

    def test_a_reused_pid_does_not_count_as_the_same_process(self):
        paths = {2604: '/usr/bin/vim', 509: '/usr/bin/less'}
        live, ended = fd.split_alive(self.stuck, lambda pid: paths.get(pid, ''))
        self.assertEqual(live, [])
        self.assertEqual(len(ended), 2)


class InterestingRows(unittest.TestCase):
    def test_hides_streams_that_move_forward_and_stay_close(self):
        rows = fd.interesting(fd.parse_replay_log(TONIGHT_LOG), CURRENT_ID)
        procs = {(s.proc, s.from_id) for s in rows}
        self.assertIn(('photolibraryd', 985_255_970), procs)  # far behind, even with 2 passes
        self.assertIn(('imagent', 1_635_013_416), procs)  # close, but repeated
        self.assertNotIn(('deleted', 1_635_230_255), procs)


SAMPLE = """\
Analysis of sampling fseventsd (pid 101) every 1 millisecond
Call graph:
    4133 Thread_2442: com.apple.fseventsd.notify
    + 4133 thread_start  (in libsystem_pthread.dylib) + 8  [0x181b8ac1c]
    +   4129 _pthread_cond_wait  (in libsystem_pthread.dylib) + 980  [0x181b90128]
    +   ! 4129 __psynch_cvwait  (in libsystem_kernel.dylib) + 8  [0x181b4f50c]
    +   4 _platform_strncmp  (in libsystem_platform.dylib) + 52  [0x181b9a9e4]
    4133 Thread_139211982: com.apple.fseventsd.client.52094
    + 4133 thread_start  (in libsystem_pthread.dylib) + 8  [0x181b8ac1c]
    +   4128 __psynch_cvwait  (in libsystem_kernel.dylib) + 8  [0x181b4f50c]
    +   5 lstat  (in libsystem_kernel.dylib) + 8  [0x181b57860]
    4133 Thread_139594778: com.apple.fseventsd.client.2604
    + 4133 thread_start  (in libsystem_pthread.dylib) + 8  [0x181b8ac1c]
    +   4133 ???  (in fseventsd)  load address 0x1025d8000 + 0x2858  [0x1025da858]
    +     2494 ???  (in fseventsd)  load address 0x1025d8000 + 0xdf14  [0x1025e5f14]
    +     ! 1793 ???  (in fseventsd)  load address 0x1025d8000 + 0x4330  [0x1025dc330]
    +     ! 701 _platform_strncmp  (in libsystem_platform.dylib) + 8  [0x181b9a9b8]
    +     1129 gzread  (in libz.1.dylib) + 72  [0x191941258]
    +     ! 1129 inflate  (in libz.1.dylib) + 2020  [0x1919380f4]
    +     510 mach_msg2_trap  (in libsystem_kernel.dylib) + 8  [0x181b4bc34]
    4133 Thread_138991980
    + 4133 start_wqthread  (in libsystem_pthread.dylib) + 8  [0x181b8ac10]
    +   4133 __workq_kernreturn  (in libsystem_kernel.dylib) + 8  [0x181b4d9f0]

Total number in stack (recursive counted multiple times):
"""


class ParseSample(unittest.TestCase):
    def test_ranks_client_threads_by_busy_samples(self):
        threads = fd.parse_sample_threads(SAMPLE)
        top = threads[0]
        self.assertEqual(top.client_pid, 2604)
        self.assertEqual(top.busy, 1793 + 701 + 1129)
        self.assertTrue(top.replaying_history)

    def test_waiting_threads_count_as_idle(self):
        by_label = {t.label: t for t in fd.parse_sample_threads(SAMPLE)}
        self.assertEqual(by_label['com.apple.fseventsd.client.52094'].busy, 5)
        self.assertFalse(by_label['com.apple.fseventsd.client.52094'].replaying_history)
        self.assertNotIn('Thread_138991980', by_label)  # fully idle threads are dropped

    def test_non_client_threads_have_no_pid(self):
        by_label = {t.label: t for t in fd.parse_sample_threads(SAMPLE)}
        self.assertIsNone(by_label['com.apple.fseventsd.notify'].client_pid)


class AutoKillPolicy(unittest.TestCase):
    def test_system_services_owned_by_me_can_be_restarted(self):
        self.assertTrue(
            fd.can_auto_kill(
                '/System/Library/PrivateFrameworks/PhotoLibraryServices.framework/Versions/A/Support/photolibraryd',
                'reorx',
                'reorx',
            )
        )
        self.assertTrue(
            fd.can_auto_kill(
                '/System/Library/ExtensionKit/Extensions/WallpaperAerialsExtension.appex/Contents/MacOS/WallpaperAerialsExtension',
                'reorx',
                'reorx',
            )
        )
        self.assertTrue(fd.can_auto_kill('/usr/libexec/imagent', 'reorx', 'reorx'))

    def test_apps_and_other_users_are_left_alone(self):
        self.assertFalse(fd.can_auto_kill('/Applications/Photos.app/Contents/MacOS/Photos', 'reorx', 'reorx'))
        self.assertFalse(fd.can_auto_kill('/System/Library/CoreServices/deleted', 'root', 'reorx'))
        self.assertFalse(fd.can_auto_kill('', 'reorx', 'reorx'))


class EndToEnd(unittest.TestCase):
    def test_runs_without_root_and_emits_json(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), '--json', '--log-minutes', '2', '--rate-seconds', '5'],
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        data = json.loads(proc.stdout)
        for key in (
            'fseventsd_cpu',
            'permission_checks_per_sec',
            'current_event_id',
            'replay_streams',
            'stuck',
            'disk_free_gib',
            'sample',
        ):
            self.assertIn(key, data)
        self.assertGreater(data['current_event_id'], 0)
        self.assertEqual(data['sample']['skipped'], 'needs root')


if __name__ == '__main__':
    unittest.main(verbosity=2)
