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
import plistlib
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


VOL = 'DDBBDD29-4D05-41E8-AF54-4CD81F49081B'
FSE = 'DB1FDE82-A1D3-4D61-B72F-4B8EABA4DC33'


def find_section(domain: str, markers: dict[str, list[tuple[str, str, int]]]) -> str:
    """One domain of `defaults find purge_markers` output, in the format macOS 26 prints."""
    lines = [f"Found {len(markers)} keys in domain '{domain}': {{"]
    for key, entries in markers.items():
        lines.append(f'    "{key}" =     {{')
        for vol, fse, evt in entries:
            lines += [f'        "{vol}" =         (', f'            "{fse}",', f'            {evt}', '        );']
        lines.append('    };')
    lines.append('}')
    return '\n'.join(lines)


# 2026-12-01 15:31: the two stuck services, plus CacheDelete's own marker, which keeps up
DEFAULTS_FIND = '\n'.join(
    [
        find_section(
            'com.apple.wallpaper.extension.aerials',
            {'com.apple.wallpaper.aerials.delete.purge_markers': [(VOL, FSE, 1_636_902_543)]},
        ),
        find_section(
            'com.apple.photolibraryd',
            {
                'com.apple.photolibraryd.purgeNotification.3.purge_markers': [(VOL, FSE, 985_255_970)],
                'com.apple.photolibraryd.purgeNotification.purge_markers': [(VOL, FSE, 985_256_823)],
            },
        ),
        find_section('com.apple.CacheDelete', {'com.apple.cache_delete.purge_markers': [(VOL, FSE, 1_694_702_421)]}),
    ]
)


class ParseMarkerFind(unittest.TestCase):
    def test_reads_every_marker_with_its_domain(self):
        got = {(m.domain, m.key, m.evt_id) for m in fd.parse_marker_find(DEFAULTS_FIND)}
        self.assertEqual(
            got,
            {
                (
                    'com.apple.wallpaper.extension.aerials',
                    'com.apple.wallpaper.aerials.delete.purge_markers',
                    1_636_902_543,
                ),
                ('com.apple.photolibraryd', 'com.apple.photolibraryd.purgeNotification.3.purge_markers', 985_255_970),
                ('com.apple.photolibraryd', 'com.apple.photolibraryd.purgeNotification.purge_markers', 985_256_823),
                ('com.apple.CacheDelete', 'com.apple.cache_delete.purge_markers', 1_694_702_421),
            },
        )

    def test_keeps_the_volume_and_stream_uuids(self):
        (m,) = [m for m in fd.parse_marker_find(DEFAULTS_FIND) if m.evt_id == 985_255_970]
        self.assertEqual((m.vol_uuid, m.fse_uuid), (VOL, FSE))

    def test_round_trips_any_domains_keys_and_volumes(self):
        """Property: whatever defaults prints for N domains, keys and volumes, every marker comes back."""
        rng = random.Random(20261201)
        hexdigits = '0123456789ABCDEF'

        def uuid():
            return '-'.join(''.join(rng.choice(hexdigits) for _ in range(n)) for n in (8, 4, 4, 4, 12))

        for _ in range(200):
            expected = set()
            sections = []
            for d in range(rng.randint(1, 4)):
                domain = f'com.example.svc{d}.{rng.randint(0, 999)}'
                markers = {}
                for k in range(rng.randint(1, 3)):
                    key = f'{domain}.purgeNotification.{k}.purge_markers'
                    entries = [(uuid(), uuid(), rng.randint(0, 2**63)) for _ in range(rng.randint(1, 2))]
                    markers[key] = entries
                    expected |= {(domain, key, v, f, e) for v, f, e in entries}
                sections.append(find_section(domain, markers))
            got = {
                (m.domain, m.key, m.vol_uuid, m.fse_uuid, m.evt_id) for m in fd.parse_marker_find('\n'.join(sections))
            }
            self.assertEqual(got, expected)


class MarkersFor(unittest.TestCase):
    def test_picks_the_markers_a_stuck_stream_started_from(self):
        markers = fd.parse_marker_find(DEFAULTS_FIND)
        got = {m.key for m in fd.markers_for(markers, {985_255_970, 985_256_823})}
        self.assertEqual(
            got,
            {
                'com.apple.photolibraryd.purgeNotification.3.purge_markers',
                'com.apple.photolibraryd.purgeNotification.purge_markers',
            },
        )

    def test_a_marker_that_keeps_up_is_never_picked(self):
        markers = fd.parse_marker_find(DEFAULTS_FIND)
        self.assertEqual(fd.markers_for(markers, {1_635_013_416}), [])


class MarkerXml(unittest.TestCase):
    def test_is_a_plist_dict_of_volume_to_stream_uuid_and_integer_id(self):
        doc = (
            '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0">'
            + fd.marker_xml(VOL, FSE, 1_699_796_878)
            + '</plist>'
        )
        value = plistlib.loads(doc.encode())
        self.assertEqual(value, {VOL: [FSE, 1_699_796_878]})
        self.assertIsInstance(value[VOL][1], int)


class AdvanceAndRestart(unittest.TestCase):
    """The owner writes its old marker back when the pass it is in finishes, so ordering matters."""

    def run_fix(self, exits_after_polls):
        markers = [m for m in fd.parse_marker_find(DEFAULTS_FIND) if m.domain == 'com.apple.photolibraryd']
        store = {m.key: m.evt_id for m in markers}
        state = {'terminated': False, 'polls': 0}
        calls = []

        def write(m, evt_id):
            calls.append(('write', m.key))
            store[m.key] = evt_id

        def terminate(pid):
            calls.append(('terminate', pid))
            state['terminated'] = True

        def alive(pid):
            if not state['terminated']:
                return True
            state['polls'] += 1
            if state['polls'] > exits_after_polls:
                for m in markers:  # the pass in flight ends and saves its in-memory start ID
                    store[m.key] = m.evt_id
                return False
            return True

        result = fd.advance_and_restart(
            4703,
            markers,
            1_699_796_878,
            write=write,
            terminate=terminate,
            alive=alive,
            sleep=lambda s: None,
            timeout=60,
        )
        return result, store, calls

    def test_markers_hold_the_new_id_after_the_old_process_exits(self):
        result, store, _ = self.run_fix(exits_after_polls=5)
        self.assertTrue(result['exited'])
        self.assertEqual(set(store.values()), {1_699_796_878})

    def test_writes_before_terminating_and_again_after_exit(self):
        _, _, calls = self.run_fix(exits_after_polls=0)
        self.assertEqual([c[0] for c in calls], ['write', 'write', 'terminate', 'write', 'write'])

    def test_reports_a_process_that_does_not_exit(self):
        result, store, _ = self.run_fix(exits_after_polls=10**9)
        self.assertFalse(result['exited'])

    def test_a_client_without_a_marker_is_still_restarted(self):
        calls = []
        result = fd.advance_and_restart(
            509,
            [],
            1,
            write=lambda m, e: calls.append('write'),
            terminate=lambda pid: calls.append('terminate'),
            alive=lambda pid: False,
            sleep=lambda s: None,
        )
        self.assertEqual(calls, ['terminate'])
        self.assertEqual(result['markers'], [])


LOW_DISK_LOG = '\n'.join(
    [
        '2026-12-01 12:47:31.806 Df deleted[5986:890288f] [com.apple.cache_delete:daemon] caught VQ_NEARLOWDISK on "/System/Volumes/Data"',
        '2026-12-01 12:47:31.810 Df deleted[5986:890288f] [com.apple.cache_delete:daemon]  processLowDiskVolume: CD_NEAR_LOW_DISK_EVENT',
        '2026-12-01 12:58:39.001 Df deleted[5986:890288f] [com.apple.cache_delete:daemon] caught VQ_LOWDISK on "/System/Volumes/Data"',
        '2026-12-01 13:16:45.500 Df deleted[5986:890288f] [com.apple.cache_delete:daemon] caught VQ_DESIREDDISK on "/System/Volumes/Data"',
        consuming('12:47:40.273', 'photolibraryd', 4703, 985_255_970),
    ]
)


class ParseLowDisk(unittest.TestCase):
    def test_reads_the_volume_threshold_events_deleted_caught(self):
        got = [(e.kind, e.time.strftime('%H:%M:%S')) for e in fd.parse_low_disk_events(LOW_DISK_LOG)]
        self.assertEqual(
            got, [('VQ_NEARLOWDISK', '12:47:31'), ('VQ_LOWDISK', '12:58:39'), ('VQ_DESIREDDISK', '13:16:45')]
        )

    def test_the_replay_parser_ignores_them(self):
        (s,) = fd.parse_replay_log(LOW_DISK_LOG)
        self.assertEqual((s.proc, s.passes), ('photolibraryd', 1))


def verdict_data(**over):
    data = {
        'stuck': [],
        'ended': [],
        'fseventsd_cpu': 0.0,
        'disk_free_gib': 50.0,
        'low_disk_events': [],
    }
    data.update(over)
    return data


STUCK_ROW = {
    'proc': 'photolibraryd',
    'pid': 4703,
    'from_id': 985_255_970,
    'behind': 709_059_733,
    'passes': 38,
    'avg_seconds': 107.9,
}


class Verdict(unittest.TestCase):
    def test_the_fix_hint_says_restarting_alone_is_not_enough(self):
        text = '\n'.join(fd.verdict(verdict_data(stuck=[STUCK_ROW])))
        self.assertIn('--fix', text)
        self.assertIn('purge marker', text)
        self.assertNotIn('does not resume the loop', text)

    def test_low_disk_events_are_named_as_the_trigger(self):
        events = [{'kind': 'VQ_NEARLOWDISK', 'time': '2026-12-01 12:47:31'}]
        text = '\n'.join(fd.verdict(verdict_data(stuck=[STUCK_ROW], low_disk_events=events, disk_free_gib=8.4)))
        self.assertIn('VQ_NEARLOWDISK', text)
        self.assertNotIn('not proven', text)

    def test_healthy(self):
        self.assertEqual(fd.verdict(verdict_data()), ['fseventsd looks healthy.'])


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
            'low_disk_events',
            'sample',
        ):
            self.assertIn(key, data)
        self.assertGreater(data['current_event_id'], 0)
        self.assertEqual(data['sample']['skipped'], 'needs root')


if __name__ == '__main__':
    unittest.main(verbosity=2)
