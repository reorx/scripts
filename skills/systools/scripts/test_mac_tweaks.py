#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Behavior tests for mac-tweaks.py. All launchctl calls use a fake."""

import contextlib
import io
import json
import plistlib
import random
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).with_name('mac-tweaks.py')
main = runpy.run_path(str(SCRIPT))['main']
LABELS = ('com.apple.mediaanalysisd', 'com.apple.photoanalysisd')
NAME = 'photos-analysis'
DOMAIN = 'gui/501'


class MacTweaksTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state_dir = root / 'state'
        self.state_file = self.state_dir / 'tweaks.json'
        self.plists = root / 'LaunchAgents'
        self.plists.mkdir()
        for label in LABELS:
            self.write_plist(label, {'Label': label})
        self.enterContext(patch.dict(main.__globals__, STATE_DIR=self.state_dir, PLIST_DIR=self.plists))
        self.enterContext(patch('os.getuid', return_value=501))
        self.overrides = {}
        self.mutations = []
        self.fail_label = None
        self.ignore_label = None
        self.disabled_output = None
        self.launchctl = self.enterContext(patch('subprocess.run', side_effect=self.fake_launchctl))

    def write_plist(self, label, data):
        (self.plists / f'{label}.plist').write_bytes(plistlib.dumps(data))

    def fake_launchctl(self, argv, **kwargs):
        executable, action, target = argv
        self.assertEqual(executable, '/bin/launchctl')
        if action == 'print-disabled':
            self.assertEqual(target, DOMAIN)
            lines = [f'\t\t"{label}" => {value}' for label, value in self.overrides.items()]
            output = '\n\tdisabled services = {\n' + '\n'.join(lines) + '\n\t}\n'
            return subprocess.CompletedProcess(argv, 0, self.disabled_output or output, '')

        domain, label = target.rsplit('/', 1)
        self.assertEqual(domain, DOMAIN)
        self.assertIn(label, LABELS)
        self.assertIn(action, ('enable', 'disable'))
        # The intent must be on disk before the first external side effect.
        record = json.loads(self.state_file.read_text())[NAME]
        self.assertEqual(record['desired'], 'off' if action == 'disable' else 'on')
        self.assertIsNone(record['verified_at'])
        self.mutations.append((action, label))
        if label == self.fail_label:
            return subprocess.CompletedProcess(argv, 1, '', 'Operation not permitted')
        if label != self.ignore_label:
            self.overrides[label] = 'disabled' if action == 'disable' else 'enabled'
        return subprocess.CompletedProcess(argv, 0, '', '')

    def cli(self, *args, code=0):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(list(args)), code, err.getvalue())
        return out.getvalue(), err.getvalue()

    def status(self):
        output, _ = self.cli('status', NAME, '--json')
        return json.loads(output)[NAME]

    def test_catalog_is_available_without_launchctl_or_state_files(self):
        output, _ = self.cli('list')
        self.assertIn(NAME, output)
        self.assertIn('on, off', output)
        self.launchctl.assert_not_called()
        self.assertFalse(self.state_dir.exists())

    def test_status_observes_an_existing_override_without_claiming_it(self):
        self.overrides[LABELS[0]] = 'disabled'
        status = self.status()
        self.assertEqual(status['actual'], 'mixed')
        self.assertEqual(status['components'], {LABELS[0]: 'off', LABELS[1]: 'on'})
        self.assertIsNone(status['desired'])
        self.assertEqual(status['state'], 'unmanaged')
        self.assertFalse(self.state_dir.exists())

    def test_status_uses_the_plist_default_when_there_is_no_override(self):
        self.write_plist(LABELS[0], {'Label': LABELS[0], 'Disabled': True})
        self.assertEqual(self.status()['actual'], 'mixed')
        self.overrides[LABELS[0]] = 'enabled'
        self.assertEqual(self.status()['actual'], 'on')

    def test_set_off_and_on_are_verified_and_idempotent(self):
        self.cli('set', NAME, 'off')
        self.assertEqual(self.mutations, [('disable', label) for label in LABELS])
        status = self.status()
        self.assertEqual((status['actual'], status['desired'], status['state']), ('off', 'off', 'in-sync'))
        self.assertTrue(status['verified_at'])
        self.assertEqual(self.state_file.stat().st_mode & 0o777, 0o600)
        saved = self.state_file.read_bytes()

        self.cli('set', NAME, 'off')
        self.assertEqual(len(self.mutations), 2)
        self.assertEqual(self.state_file.read_bytes(), saved)

        self.cli('set', NAME, 'on')
        self.assertEqual(self.mutations[2:], [('enable', label) for label in LABELS])
        status = self.status()
        self.assertEqual((status['actual'], status['desired'], status['state']), ('on', 'on', 'in-sync'))

    def test_set_can_adopt_an_already_matching_state_without_rewriting_launchd(self):
        self.cli('set', NAME, 'on')
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.status()['state'], 'in-sync')

    def test_status_detects_drift_without_reapplying_the_tweak(self):
        self.cli('set', NAME, 'off')
        self.overrides.clear()  # Simulate both overrides being lost in a system update.
        status = self.status()
        self.assertEqual((status['actual'], status['desired'], status['state']), ('on', 'off', 'drift'))
        self.assertEqual(len(self.mutations), 2)

    def test_partial_failure_is_visible_and_retry_only_changes_the_remaining_agent(self):
        self.fail_label = LABELS[1]
        _, error = self.cli('set', NAME, 'off', code=1)
        self.assertIn('Operation not permitted', error)
        status = self.status()
        self.assertEqual((status['actual'], status['desired'], status['state']), ('mixed', 'off', 'pending'))
        self.assertIsNone(status['verified_at'])

        self.fail_label = None
        self.mutations.clear()
        self.cli('set', NAME, 'off')
        self.assertEqual(self.mutations, [('disable', LABELS[1])])
        self.assertEqual(self.status()['state'], 'in-sync')

    def test_success_exit_from_launchctl_must_match_readback(self):
        self.ignore_label = LABELS[1]
        self.cli('set', NAME, 'off', code=1)
        self.assertEqual(self.status()['state'], 'pending')

    def test_missing_system_agent_fails_before_recording_or_mutating(self):
        (self.plists / f'{LABELS[1]}.plist').unlink()
        _, error = self.cli('set', NAME, 'off', code=1)
        self.assertIn(LABELS[1], error)
        self.assertEqual(self.mutations, [])
        self.assertFalse(self.state_file.exists())

    def test_unrecognized_launchctl_output_fails_before_mutating(self):
        for output in ('format changed', f'disabled services = {{\n"{LABELS[0]}" => unexpected\n}}'):
            with self.subTest(output=output):
                self.disabled_output = output
                self.cli('set', NAME, 'off', code=1)
                self.assertEqual(self.mutations, [])
                self.assertFalse(self.state_file.exists())

    def test_invalid_request_never_touches_launchctl_or_state(self):
        for name, value in (('no-such-tweak', 'off'), (NAME, 'maybe')):
            with self.subTest(name=name, value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main(['set', name, value])
                self.assertEqual(error.exception.code, 2)
        self.launchctl.assert_not_called()
        self.assertFalse(self.state_dir.exists())

    def test_overrides_are_read_by_exact_label_independent_of_order_and_format(self):
        randomizer = random.Random(275)
        for _ in range(20):
            disabled = [randomizer.choice([False, True]) for _ in LABELS]
            lines = [f'"{LABELS[0]}.helper" => disabled']
            for label, off in zip(LABELS, disabled):
                values = ('disabled', 'true') if off else ('enabled', 'false')
                pad = ' ' * randomizer.randint(0, 5)
                lines.append(f'{pad}"{label}"{pad}=>{pad}{randomizer.choice(values)}')
            randomizer.shuffle(lines)
            self.disabled_output = 'disabled services = {\n' + '\n'.join(lines) + '\n}'
            self.assertEqual(
                self.status()['components'], {label: 'off' if off else 'on' for label, off in zip(LABELS, disabled)}
            )


SCHEDULE = 'sleep-schedule'
ONE_OFF = "Scheduled power events:\n [0]  wake at 12/11/2026 03:00:00 by 'com.apple.alarm.user-visible'\n"


def pmset_time(hhmm: str) -> str:
    """Render HH:MM the way `pmset -g sched` prints it: 6:00AM, 12:30AM, 11:05PM."""
    hour, minute = map(int, hhmm.split(':'))
    return f'{hour % 12 or 12}:{minute:02d}{"AM" if hour < 12 else "PM"}'


class SleepScheduleTest(unittest.TestCase):
    """`pmset` and `sudo -n pmset` are faked; the real power schedule is never touched."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state_dir = root / 'state'
        self.state_file = self.state_dir / 'tweaks.json'
        self.enterContext(patch.dict(main.__globals__, STATE_DIR=self.state_dir))
        self.repeating = []  # lines under "Repeating power events:"
        self.passwordless_sudo = True
        self.mutations = []
        self.pmset = self.enterContext(patch('subprocess.run', side_effect=self.fake_pmset))

    def fake_pmset(self, argv, **kwargs):
        if argv == ['/usr/bin/pmset', '-g', 'sched']:
            output = ONE_OFF
            if self.repeating:
                output = 'Repeating power events:\n' + ''.join(f'  {line}\n' for line in self.repeating) + output
            return subprocess.CompletedProcess(argv, 0, output, '')

        self.assertEqual(argv[:3], ['/usr/bin/sudo', '-n', 'pmset'])
        # The intent must be on disk before the first external side effect.
        record = json.loads(self.state_file.read_text())[SCHEDULE]
        self.assertIsNone(record['verified_at'])
        command = argv[3:]
        self.mutations.append(command)
        if not self.passwordless_sudo:
            return subprocess.CompletedProcess(argv, 1, '', 'sudo: a password is required')
        if command == ['repeat', 'cancel']:
            self.repeating = []
        else:
            _, wake_kind, wake_days, wake, sleep_kind, sleep_days, sleep = command
            self.assertEqual(
                (wake_kind, sleep_kind, wake_days, sleep_days), ('wakeorpoweron', 'sleep', 'MTWRFSU', 'MTWRFSU')
            )
            self.repeating = [
                f'wakepoweron at {pmset_time(wake[:5])} every day',
                f'sleep at {pmset_time(sleep[:5])} every day',
            ]
        return subprocess.CompletedProcess(argv, 0, '', '')

    def cli(self, *args, code=0):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(list(args)), code, err.getvalue())
        return out.getvalue(), err.getvalue()

    def status(self):
        output, _ = self.cli('status', SCHEDULE, '--json')
        return json.loads(output)[SCHEDULE]

    def test_list_offers_the_presets_and_off(self):
        output, _ = self.cli('list')
        self.assertIn(f'{SCHEDULE} (sleep-0130-wake-0530, sleep-0500-wake-0600, off)', output)
        self.pmset.assert_not_called()

    def test_no_repeating_events_reads_as_off_and_one_off_events_are_ignored(self):
        status = self.status()
        self.assertEqual(status['actual'], 'off')
        self.assertEqual(status['components'], {'sleep': 'none', 'wake': 'none'})
        self.assertEqual(status['state'], 'unmanaged')
        self.assertFalse(self.state_dir.exists())

    def test_status_names_a_preset_and_calls_anything_else_custom(self):
        cases = {
            ('wakepoweron at 6:00AM every day', 'sleep at 5:00AM every day'): 'sleep-0500-wake-0600',
            ('wakepoweron at 5:30AM every day', 'sleep at 1:30AM every day'): 'sleep-0130-wake-0530',
            ('wakepoweron at 6:00AM weekdays only', 'sleep at 5:00AM weekdays only'): 'custom',
            ('wakepoweron at 7:00AM every day', 'sleep at 11:00PM every day'): 'custom',
            ('wakepoweron at 6:00AM every day',): 'custom',
        }
        for lines, actual in cases.items():
            with self.subTest(lines=lines):
                self.repeating = list(lines)
                self.assertEqual(self.status()['actual'], actual)

    def test_shutdown_and_restart_count_as_the_sleep_event(self):
        for kind in ('shutdown', 'restart'):
            with self.subTest(kind=kind):
                self.repeating = ['wake at 6:00AM every day', f'{kind} at 5:00AM every day']
                status = self.status()
                self.assertEqual(status['components'], {'sleep': '05:00 (every day)', 'wake': '06:00 (every day)'})
                self.assertEqual(status['actual'], 'sleep-0500-wake-0600')

    def test_any_time_pmset_prints_reads_back_as_24_hour(self):
        randomizer = random.Random(1130)
        times = ['00:00', '00:30', '12:00', '12:59', '23:59'] + [
            f'{randomizer.randrange(24):02d}:{randomizer.randrange(60):02d}' for _ in range(50)
        ]
        for wake in times:
            sleep = randomizer.choice(times)
            self.repeating = [f'wakepoweron at {pmset_time(wake)} every day', f'sleep at {pmset_time(sleep)} every day']
            self.assertEqual(
                self.status()['components'], {'sleep': f'{sleep} (every day)', 'wake': f'{wake} (every day)'}
            )

    def test_set_preset_then_off_runs_pmset_and_verifies(self):
        self.cli('set', SCHEDULE, 'sleep-0500-wake-0600')
        self.assertEqual(
            self.mutations, [['repeat', 'wakeorpoweron', 'MTWRFSU', '06:00:00', 'sleep', 'MTWRFSU', '05:00:00']]
        )
        status = self.status()
        self.assertEqual(
            (status['actual'], status['desired'], status['state']), ('sleep-0500-wake-0600',) * 2 + ('in-sync',)
        )

        self.cli('set', SCHEDULE, 'off')
        self.assertEqual(self.mutations[1:], [['repeat', 'cancel']])
        status = self.status()
        self.assertEqual((status['actual'], status['desired'], status['state']), ('off', 'off', 'in-sync'))

        self.cli('set', SCHEDULE, 'off')
        self.assertEqual(len(self.mutations), 2)

    def test_without_passwordless_sudo_set_prints_the_command_and_a_rerun_verifies(self):
        self.repeating = ['wakepoweron at 6:00AM every day', 'sleep at 5:00AM every day']
        self.passwordless_sudo = False
        clock = iter(f'2026-12-10T0{hour}:00:00+00:00' for hour in range(10))
        self.enterContext(patch.dict(main.__globals__, timestamp=lambda: next(clock)))
        _, error = self.cli('set', SCHEDULE, 'off', code=1)
        self.assertIn('sudo pmset repeat cancel', error)
        pending = self.status()
        self.assertEqual((pending['desired'], pending['state']), ('off', 'pending'))

        self.repeating = []  # The user ran the printed command in a terminal.
        self.cli('set', SCHEDULE, 'off')
        self.assertEqual(len(self.mutations), 1)
        status = self.status()
        self.assertEqual(status['state'], 'in-sync')
        self.assertEqual(status['requested_at'], pending['requested_at'])

    def test_a_schedule_changed_elsewhere_shows_as_drift(self):
        self.cli('set', SCHEDULE, 'sleep-0500-wake-0600')
        self.repeating = ['wakepoweron at 7:00AM every day', 'sleep at 11:00PM every day']
        status = self.status()
        self.assertEqual((status['actual'], status['state']), ('custom', 'drift'))


if __name__ == '__main__':
    unittest.main()
