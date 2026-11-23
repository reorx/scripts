#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""Behavior tests; fake pmset only, never change the host's power settings."""

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import unittest
from datetime import datetime
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('schedule', Path(__file__).with_name('mac-sleep-schedule.py'))
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)

NOW = datetime(2026, 11, 23, 19, 0)
CUSTOM = '''Battery Power:
 sleep 1
 displaysleep 10
 ttyskeepawake 1
 hibernatemode 3
AC Power:
 sleep 0
 displaysleep 20
 ttyskeepawake 1
 future_setting 7
'''
LIVE = '''System-wide power settings:
 SleepDisabled 0
Currently in use:
 sleep 1
 displaysleep 10
 ttyskeepawake 1
'''
ASSERTIONS = '''Assertion status system-wide:
 PreventUserIdleSystemSleep 1
 PreventUserIdleDisplaySleep 0
Listed by owning process:
 pid 574(powerd): [0x123] 00:02:00 PreventUserIdleSystemSleep named: "Powerd - Prevent sleep while display is on"
No kernel assertions.
'''
SCHED = '''Scheduled power events:
 [0] wake at 11/23/2026 19:05:00 by 'early'
 [1] wake at 11/23/2026 20:00:00 by 'calendar'
'''


class StatusBehavior(unittest.TestCase):
    def report(self, overrides=None, *, color=False, fail=None):
        outputs = {('-g',): LIVE, ('-g', 'custom'): CUSTOM,
                   ('-g', 'batt'): "Now drawing from 'Battery Power'\n44%; discharging",
                   ('-g', 'assertions'): ASSERTIONS, ('-g', 'sched'): SCHED}
        outputs.update(overrides or {})

        def fake(args, **kwargs):
            code = 7 if tuple(args) == fail else 0
            return subprocess.CompletedProcess(args, code, outputs[tuple(args)], 'query failed' if code else '')

        out, err = io.StringIO(), io.StringIO()
        with patch.object(app, 'run_pmset', side_effect=fake), patch.object(app, 'local_now', return_value=NOW), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(out, 'isatty', return_value=color), patch.dict(os.environ, {}, clear=True):
            code = app.main([])
        return code, out.getvalue(), err.getvalue()

    def test_all_sources_global_flags_and_unknown_keys_are_visible(self):
        code, out, _ = self.report()
        self.assertEqual(code, 0)
        for value in ('Battery Power', 'AC Power', '44%', 'SleepDisabled', 'ttyskeepawake', 'hibernatemode', 'future_setting', '未识别'):
            self.assertIn(value, out)
        self.assertIn('mac-tweaks.py set sleep-schedule', out)
        self.assertIn('当前电源', out)
        self.assertIn('不自动休眠', out)
        self.assertNotIn('\x1b[', out)

    def test_tty_explanations_are_dimmed(self):
        self.assertIn('\x1b[2m', self.report(color=True)[1])

    def test_query_failure_is_not_reported_as_no_events_or_success(self):
        for args in (('-g',), ('-g', 'custom'), ('-g', 'batt'), ('-g', 'assertions'), ('-g', 'sched')):
            with self.subTest(args=args):
                code, out, err = self.report(fail=args)
                self.assertNotEqual(code, 0)
                self.assertIn('query failed', err)
                self.assertIn('无法预估', out)

    def test_normal_afk_estimate_and_wake_after_sleep_not_before(self):
        out = self.report()[1]
        self.assertIn('10–11 分钟', out)
        self.assertIn('49–50 分钟', out)
        self.assertIn('后台唤醒', out)

    def test_indefinite_handoff_prevents_a_definite_sleep_time(self):
        raw = ASSERTIONS.replace('No kernel assertions.', ' pid 1055(sharingd): [0x456] 00:00:27 PreventUserIdleSystemSleep named: "Handoff"\nNo kernel assertions.')
        out = self.report({('-g', 'assertions'): raw})[1]
        self.assertIn('sharingd', out)
        self.assertIn('Handoff', out)
        self.assertIn('无法确定', out)
        self.assertIn('无法计算睡眠持续时间', out)

    def test_finite_assertion_uses_remaining_timeout_not_elapsed_time(self):
        raw = ASSERTIONS.replace('No kernel assertions.', ' pid 9(caffeinate): [0x456] 19:24:27 PreventUserIdleSystemSleep named: "job"\n Timeout will fire in 1200 secs Action=TimeoutActionRelease\nNo kernel assertions.')
        out = self.report({('-g', 'assertions'): raw})[1]
        self.assertIn('20–21 分钟', out)
        self.assertIn('续期', out)

    def test_unknown_timeout_action_does_not_promise_release(self):
        raw = ASSERTIONS.replace('No kernel assertions.', ' pid 602(apsd): [0x456] 00:00:00 InteractivePushServiceTask named: "push"\n Timeout will fire in 0 secs Action=<unknown action>\nNo kernel assertions.')
        self.assertIn('无法确定', self.report({('-g', 'assertions'): raw})[1])

    def test_short_timeout_is_shown_in_seconds_not_zero_minutes(self):
        self.assertEqual(app.duration(4), '4 秒')

    def test_ac_disabled_sleep_and_global_disable(self):
        out = self.report({('-g',): LIVE.replace('sleep 1', 'sleep 0'), ('-g', 'batt'): "Now drawing from 'AC Power'"})[1]
        self.assertIn('不会因空闲自动休眠', out)
        out = self.report({('-g',): LIVE.replace('SleepDisabled 0', 'SleepDisabled 1')})[1]
        self.assertIn('全局禁用', out)

    def test_kernel_assertion_and_unattributed_active_summary_are_uncertain(self):
        for raw in (ASSERTIONS.replace('No kernel assertions.', 'Kernel Assertions: 0x4=USB'),
                    'Assertion status system-wide:\n PreventSystemSleep 1\nNo kernel assertions.'):
            self.assertIn('无法确定', self.report({('-g', 'assertions'): raw})[1])

    def test_empty_successful_query_is_unknown_not_healthy(self):
        for key in (('-g',), ('-g', 'custom'), ('-g', 'batt'), ('-g', 'assertions')):
            code, out, _ = self.report({key: ''})
            self.assertIn('无法预估', out)
            self.assertNotEqual(code, 0)

    def test_no_color_and_dumb_terminal_disable_dim_even_on_tty(self):
        for env in ({'NO_COLOR': ''}, {'TERM': 'dumb'}):
            with patch.dict(os.environ, env), patch.object(app.sys.stdout, 'isatty', return_value=True):
                self.assertEqual(app.dim('explanation'), 'explanation')

    def test_missing_global_sleep_flag_is_unknown(self):
        self.assertIn('无法预估', self.report({('-g',): LIVE.replace(' SleepDisabled 0\n', '')})[1])

    def test_shutdown_before_wake_does_not_claim_uninterrupted_sleep(self):
        out = self.report({('-g', 'sched'): SCHED + " [2] shutdown at 11/23/2026 19:30:00 by 'test'\n"})[1]
        self.assertIn('关机', out)
        self.assertNotIn('约睡 49–50 分钟', out)

    def test_unknown_schedule_is_retained_and_marked_uncertain(self):
        out = self.report({('-g', 'sched'): 'Repeating power events:\n wake at strange-time every someday'})[1]
        self.assertIn('strange-time', out)
        self.assertIn('未能解析', out)


class ScheduleBehavior(unittest.TestCase):
    def test_weekday_weekend_and_day_mask_rollover(self):
        for days, expected in [('weekdays', datetime(2026, 11, 24, 6)),
                               ('weekends', datetime(2026, 11, 28, 6)),
                               ('M', datetime(2026, 11, 30, 6)),
                               ('every day', datetime(2026, 11, 24, 6))]:
            events, unknown = app.parse_events(f'Repeating power events:\n wakepoweron at 6:00AM {days}', NOW)
            self.assertFalse(unknown)
            self.assertEqual(events[0][0], expected)

    def test_midnight_noon_seconds_and_two_digit_year(self):
        for value, hour in [('12:00AM', 0), ('12:00PM', 12), ('06:00:00', 6)]:
            events, unknown = app.parse_events(f'Repeating power events:\n wake at {value} every day', NOW)
            self.assertFalse(unknown)
            self.assertEqual(events[0][0].hour, hour)
        events, _ = app.parse_events(" [0] wake at 11/24/26 06:00:00 by 'test'", NOW)
        self.assertEqual(events[0][0], datetime(2026, 11, 24, 6))

    def test_past_events_and_poweron_are_not_wake_from_sleep(self):
        out = StatusBehavior().report({('-g', 'sched'): " [0] wake at 11/22/2026 20:00:00 by 'past'\n [1] poweron at 11/24/2026 06:00:00 by 'boot'"})[1]
        self.assertIn('没有已知的后续自动唤醒', out)

    def test_scheduled_sleep_still_shown_when_idle_sleep_disabled(self):
        out = StatusBehavior().report({('-g',): LIVE.replace('sleep 1', 'sleep 0'),
                                      ('-g', 'sched'): 'Repeating power events:\n sleep at 11:00PM every day\n wakepoweron at 6:00AM every day'})[1]
        self.assertIn('23:00:00', out)
        self.assertIn('7 小时', out)


class ExistingCLIBehavior(unittest.TestCase):
    def test_missing_binary_timeout_and_bad_system_output_are_readable_errors(self):
        for error in (FileNotFoundError('pmset missing'), subprocess.TimeoutExpired(['pmset', '-g'], 30), ValueError('bad date')):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(app, 'run_pmset', side_effect=error), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertNotEqual(app.main([]), 0)
            self.assertIn('无法预估', out.getvalue())
            self.assertIn('error:', err.getvalue())

    def test_schedule_changes_are_rejected_before_running_pmset(self):
        for args in (['--clear'], ['--wake', '06:00', '--sleep', '23:00'], ['--days', 'MTWRF']):
            with patch.object(app, 'run_pmset') as run, contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                app.main(args)
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
