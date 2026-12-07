#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6"]
# ///
"""Behavior tests for pia.py: run with `uv run tests/test_pia.py`.

pia is run with PIA_DRY_RUN=1, so it prints {"cwd", "argv"} as JSON instead of
exec'ing pi. PIA_HOME points at a temp named-agents dir, PI_CODING_AGENT_DIR at
a temp pi agent dir and PIA_DATA_DIR at a temp run-record dir. Fakes in PATH
stand in for fzf, pi (headless runs), osascript (notifications) and launchctl,
so the tests never start a model or touch launchd. Cron and the scheduler are
imported and driven with explicit times instead of the real clock.
"""

import importlib.util
import json
import os
import plistlib
import random
import string
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
PIA = REPO / "pia.py"

_spec = importlib.util.spec_from_file_location("pia", PIA)
pia_mod = importlib.util.module_from_spec(_spec)
sys.modules["pia"] = pia_mod
_spec.loader.exec_module(pia_mod)

DEV_CLEANER_YAML = """\
name: dev-cleaner
description: 清理开发机磁盘
model: anthropic/claude-opus-5-5
thinking: high
prompt: |
  You clean dev caches.
first_message: |
  Scan disk usage.
pi_args: ["--tools", "read,bash"]
"""

BARE_YAML = """\
name: bare
prompt: Just a bare agent.
"""

FAKE_FZF = """\
#!/bin/sh
# Picks the stdin line whose first tab field equals $FAKE_FZF_PICK; exit 130 if unset.
[ -n "$FAKE_FZF_PICK" ] || exit 130
awk -F'\\t' -v p="$FAKE_FZF_PICK" '$1 == p { print; found=1 } END { exit !found }'
"""

FAKE_PI = """\
#!/usr/bin/env python3
# Logs {cwd, argv} to $FAKE_PI_LOG, prints $FAKE_PI_OUTPUT, sleeps $FAKE_PI_SLEEP, exits $FAKE_PI_EXIT.
import json, os, sys, time
with open(os.environ["FAKE_PI_LOG"], "a") as f:
    f.write(json.dumps({"cwd": os.getcwd(), "argv": sys.argv}) + "\\n")
print(os.environ.get("FAKE_PI_OUTPUT", "## Freed 12 GB\\nDetails here."), flush=True)
print("some warning", file=sys.stderr)
time.sleep(float(os.environ.get("FAKE_PI_SLEEP", "0")))
sys.exit(int(os.environ.get("FAKE_PI_EXIT", "0")))
"""

FAKE_LOGGER = """\
#!/bin/sh
# Appends its argv (one call per line, args joined by |) to $FAKE_{NAME}_LOG.
printf '%s|' "$@" >> "$FAKE_{NAME}_LOG"; echo >> "$FAKE_{NAME}_LOG"
{EXTRA}
"""

# `launchctl print` succeeds (with a pid) only when $FAKE_LAUNCHCTL_LOADED is set
LAUNCHCTL_EXTRA = """\
if [ "$1" = print ]; then
  [ -n "$FAKE_LAUNCHCTL_LOADED" ] || exit 113
  printf 'state = running\\n\\tpid = 4242\\n'
fi
exit 0
"""

SCHEDULED_YAML = """\
name: watcher
description: watches things
prompt: You watch things.
first_message: Interactive hello.
schedule:
  cron: "0 9 * * *"
  message: Scheduled check.
  timeout: 30m
"""


class PiaTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "named-agents"
        self.pi_dir = root / "pi-agent"
        bin_dir = root / "bin"
        for d in (self.home, self.pi_dir, bin_dir):
            d.mkdir()
        (self.home / "AGENTS.md").write_text("# managing named agents\n")
        (self.home / "RUNTIME.md").write_text("Shared runtime rules for every agent.\n")
        self.add_agent("dev-cleaner", DEV_CLEANER_YAML)
        self.add_agent("bare", BARE_YAML)
        (self.home / "_drafts").mkdir()
        (self.home / "_drafts" / "agent.yaml").write_text("name: draft\nprompt: x\n")
        (self.home / "notes").mkdir()  # no agent.yaml: not an agent
        (self.pi_dir / "AGENTS.md").write_text("Global user rules.\n")
        self.data = root / "data"
        self.plist_dir = root / "LaunchAgents"
        self.bin_dir = bin_dir
        self.logs = {n: root / f"{n}.log" for n in ("pi", "osascript", "launchctl")}
        fakes = {
            "fzf": FAKE_FZF,
            "pi": FAKE_PI,
            "osascript": FAKE_LOGGER.replace("{NAME}", "OSASCRIPT").replace("{EXTRA}", ""),
            "launchctl": FAKE_LOGGER.replace("{NAME}", "LAUNCHCTL").replace("{EXTRA}", LAUNCHCTL_EXTRA),
        }
        for name, body in fakes.items():
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)
        self.env = {
            **os.environ,
            "PIA_HOME": str(self.home),
            "PI_CODING_AGENT_DIR": str(self.pi_dir),
            "PIA_DATA_DIR": str(self.data),
            "PIA_PLIST_DIR": str(self.plist_dir),
            "PIA_DRY_RUN": "1",
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_PI_LOG": str(self.logs["pi"]),
            "FAKE_OSASCRIPT_LOG": str(self.logs["osascript"]),
            "FAKE_LAUNCHCTL_LOG": str(self.logs["launchctl"]),
        }
        for k in ("FAKE_FZF_PICK", "FAKE_PI_OUTPUT", "FAKE_PI_SLEEP", "FAKE_PI_EXIT", "FAKE_LAUNCHCTL_LOADED", "EDITOR", "VISUAL"):
            self.env.pop(k, None)

    def log_lines(self, name):
        p = self.logs[name]
        return p.read_text().splitlines() if p.exists() else []

    def pi_calls(self):
        return [json.loads(ln) for ln in self.log_lines("pi")]

    def records(self):
        return sorted(
            (json.loads(p.read_text()) for p in (self.data / "runs").glob("*/run.json")),
            key=lambda r: r["id"],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def add_agent(self, name, yaml_text):
        d = self.home / name
        d.mkdir()
        (d / "agent.yaml").write_text(yaml_text)
        return d

    def pia(self, *args, env=None):
        return subprocess.run(
            ["uv", "run", "--quiet", str(PIA), *args],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
        )

    def launch(self, *args, env=None):
        r = self.pia(*args, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def system_prompt(self, argv):
        i = argv.index("--append-system-prompt")
        return argv[i + 1]


class RunAgent(PiaTestCase):
    def test_runs_pi_in_agent_dir_with_model_thinking_and_first_message(self):
        out = self.launch("dev-cleaner")
        argv = out["argv"]
        self.assertEqual(out["cwd"], str(self.home / "dev-cleaner"))
        self.assertEqual(argv[0], "pi")
        self.assertIn("--no-context-files", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "anthropic/claude-opus-5-5")
        self.assertEqual(argv[argv.index("--thinking") + 1], "high")
        self.assertEqual(argv[-1], "Scan disk usage.")

    def test_pi_args_from_yaml_go_before_the_message(self):
        argv = self.launch("dev-cleaner")["argv"]
        i = argv.index("--tools")
        self.assertEqual(argv[i + 1], "read,bash")
        self.assertLess(i, len(argv) - 1)

    def test_system_prompt_has_global_rules_runtime_and_role_but_not_parent_agents_md(self):
        sp = self.system_prompt(self.launch("dev-cleaner")["argv"])
        self.assertIn("Global user rules.", sp)
        self.assertIn("Shared runtime rules for every agent.", sp)
        self.assertIn("You clean dev caches.", sp)
        self.assertIn("dev-cleaner", sp)
        self.assertIn(str(self.home / "dev-cleaner"), sp)
        self.assertNotIn("managing named agents", sp)
        self.assertLess(sp.index("Global user rules."), sp.index("You clean dev caches."))

    def test_memory_and_own_agents_md_are_injected_when_present(self):
        d = self.home / "dev-cleaner"
        sp = self.system_prompt(self.launch("dev-cleaner")["argv"])
        self.assertNotIn("<agent_memory", sp)
        (d / "MEMORY.md").write_text("- cargo cache is safe to clear\n")
        (d / "AGENTS.md").write_text("Own operating rules.\n")
        sp = self.system_prompt(self.launch("dev-cleaner")["argv"])
        self.assertIn("cargo cache is safe to clear", sp)
        self.assertIn("Own operating rules.", sp)

    def test_global_agent_dir_follows_pi_candidate_order(self):
        (self.pi_dir / "AGENTS.override.md").write_text("Override rules.\n")
        sp = self.system_prompt(self.launch("bare")["argv"])
        self.assertIn("Override rules.", sp)
        self.assertNotIn("Global user rules.", sp)

    def test_message_args_replace_first_message(self):
        argv = self.launch("dev-cleaner", "hello", "world")["argv"]
        self.assertEqual(argv[-1], "hello world")
        self.assertNotIn("Scan disk usage.", argv)

    def test_double_dash_lets_message_start_with_dash(self):
        argv = self.launch("dev-cleaner", "--", "-v", "is", "a", "flag")["argv"]
        self.assertEqual(argv[-1], "-v is a flag")

    def test_agent_without_model_or_first_message_starts_plain(self):
        argv = self.launch("bare")["argv"]
        self.assertNotIn("--model", argv)
        self.assertNotIn("--thinking", argv)
        self.assertEqual(argv[-2], "--append-system-prompt")

    def test_continue_resumes_last_session_without_first_message(self):
        argv = self.launch("-c", "dev-cleaner")["argv"]
        self.assertIn("--continue", argv)
        self.assertNotIn("Scan disk usage.", argv)
        argv = self.launch("dev-cleaner", "-c", "go", "on")["argv"]
        self.assertIn("--continue", argv)
        self.assertEqual(argv[-1], "go on")

    def test_resume_opens_session_picker(self):
        argv = self.launch("dev-cleaner", "--resume")["argv"]
        self.assertIn("--resume", argv)
        self.assertNotIn("Scan disk usage.", argv)

    def test_message_words_survive_any_text(self):
        # property: for any words not starting with "-", the message is their join
        rng = random.Random(20261207)
        alphabet = string.ascii_letters + string.digits + " 中文'\"$`!?*" + "\n"
        for _ in range(5):
            words = [
                rng.choice(string.ascii_letters) + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
                for _ in range(rng.randint(1, 4))
            ]
            argv = self.launch("bare", *words)["argv"]
            self.assertEqual(argv[-1], " ".join(words))


class Errors(PiaTestCase):
    def test_unknown_agent_lists_available(self):
        r = self.pia("nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nope", r.stderr)
        self.assertIn("dev-cleaner", r.stderr)

    def test_invalid_thinking_level_is_rejected(self):
        self.add_agent("bad", "name: bad\nprompt: x\nthinking: turbo\n")
        r = self.pia("bad")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("thinking", r.stderr)

    def test_unquoted_thinking_off_is_not_a_yaml_boolean(self):
        self.add_agent("quiet", "name: quiet\nprompt: x\nthinking: off\n")
        argv = self.launch("quiet")["argv"]
        self.assertEqual(argv[argv.index("--thinking") + 1], "off")

    def test_missing_prompt_is_rejected(self):
        self.add_agent("noprompt", "name: noprompt\n")
        r = self.pia("noprompt")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("prompt", r.stderr)

    def test_unknown_option_is_rejected(self):
        r = self.pia("dev-cleaner", "--bogus")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--bogus", r.stderr)

    def test_continue_and_resume_conflict(self):
        r = self.pia("-c", "-r", "dev-cleaner")
        self.assertNotEqual(r.returncode, 0)

    def test_missing_home(self):
        r = self.pia("dev-cleaner", env={"PIA_HOME": str(self.home / "missing")})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing", r.stderr)


class ListAndPick(PiaTestCase):
    def test_list_shows_agents_with_description_and_skips_non_agents(self):
        r = self.pia("-l")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertEqual([ln.split()[0] for ln in lines], ["bare", "dev-cleaner"])
        self.assertIn("清理开发机磁盘", r.stdout)

    def test_list_shows_schedule_and_skips_reserved_names(self):
        self.add_agent("watcher", SCHEDULED_YAML)
        self.add_agent("runs", "name: runs\nprompt: x\n")
        r = self.pia("-l")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = next(ln for ln in r.stdout.splitlines() if ln.startswith("watcher"))
        self.assertIn("0 9 * * *", line)
        self.assertNotIn("runs", [ln.split()[0] for ln in r.stdout.splitlines()])

    def test_no_args_picks_with_fzf(self):
        out = self.launch(env={"FAKE_FZF_PICK": "dev-cleaner"})
        self.assertEqual(out["cwd"], str(self.home / "dev-cleaner"))
        self.assertEqual(out["argv"][-1], "Scan disk usage.")

    def test_pick_then_continue(self):
        argv = self.launch("-c", env={"FAKE_FZF_PICK": "bare"})["argv"]
        self.assertIn("--continue", argv)

    def test_cancelled_pick_exits_quietly(self):
        r = self.pia()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertNotIn("Traceback", r.stderr)


class NewAgent(PiaTestCase):
    def test_new_starts_plain_pi_in_home(self):
        out = self.launch("--new")
        self.assertEqual(out["cwd"], str(self.home))
        self.assertEqual(out["argv"], ["pi"])

    def test_new_passes_message(self):
        out = self.launch("--new", "dev-cleaner:", "清理开发文件")
        self.assertEqual(out["argv"], ["pi", "dev-cleaner: 清理开发文件"])


class Edit(PiaTestCase):
    def editor(self, line):
        p = self.bin_dir / "fake-editor"
        p.write_text(f"#!/bin/sh\necho '{line}' >> \"$1\"\n")
        p.chmod(0o755)
        return str(p)

    def test_edit_opens_agent_yaml_and_accepts_valid_change(self):
        r = self.pia("--edit", "bare", env={"EDITOR": self.editor("description: edited")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("description: edited", (self.home / "bare" / "agent.yaml").read_text())

    def test_edit_reports_invalid_result_and_keeps_file(self):
        r = self.pia("--edit", "bare", env={"EDITOR": self.editor("thinking: turbo")})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("thinking", r.stderr)
        self.assertIn("thinking: turbo", (self.home / "bare" / "agent.yaml").read_text())

    def test_edit_without_agent_picks_with_fzf(self):
        r = self.pia("--edit", env={"EDITOR": self.editor("description: picked"), "FAKE_FZF_PICK": "bare"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("description: picked", (self.home / "bare" / "agent.yaml").read_text())


def dt(s):
    return datetime.fromisoformat(s)


class CronSpec(unittest.TestCase):
    def nxt(self, expr, after):
        return pia_mod.Cron(expr).next_fire(dt(after))

    def test_examples(self):
        # 2026-12-07 is a Monday
        self.assertEqual(self.nxt("0 9 * * 1", "2026-12-07T08:00"), dt("2026-12-07T09:00"))
        self.assertEqual(self.nxt("0 9 * * 1", "2026-12-07T09:00"), dt("2026-12-14T09:00"))
        self.assertEqual(self.nxt("*/15 * * * *", "2026-12-07T08:07"), dt("2026-12-07T08:15"))
        self.assertEqual(self.nxt("@daily", "2026-12-07T08:07"), dt("2026-12-08T00:00"))
        self.assertEqual(self.nxt("@hourly", "2026-12-07T08:07"), dt("2026-12-07T09:00"))
        self.assertEqual(self.nxt("30 18 * * MON-FRI", "2026-12-11T19:00"), dt("2026-12-14T18:30"))
        self.assertEqual(self.nxt("0 0 * * 7", "2026-12-07T00:00"), dt("2026-12-13T00:00"))
        self.assertEqual(self.nxt("0 0 29 2 *", "2026-12-07T00:00"), dt("2028-02-29T00:00"))
        self.assertEqual(self.nxt("0 12 1 JAN,jul *", "2026-12-07T00:00"), dt("2027-01-01T12:00"))

    def test_dom_and_dow_both_restricted_match_either(self):
        # the 15th (a Tuesday) or any Friday
        self.assertEqual(self.nxt("0 0 15 * FRI", "2026-12-07T00:00"), dt("2026-12-11T00:00"))
        self.assertEqual(self.nxt("0 0 15 * FRI", "2026-12-12T00:00"), dt("2026-12-15T00:00"))
        # a restricted dow with dom=*/2 still ORs only when dom does not start with *
        self.assertEqual(self.nxt("0 0 */2 * FRI", "2026-12-07T00:00"), dt("2026-12-11T00:00"))

    def test_invalid_expressions(self):
        for expr in ("61 * * * *", "* * *", "a b c d e", "*/0 * * * *", "5-1 * * * *", "@sometimes", ""):
            with self.assertRaises(pia_mod.PiaError, msg=expr):
                pia_mod.Cron(expr)

    def test_next_fire_agrees_with_brute_force(self):
        # differential: next_fire vs scanning minute by minute with matches()
        rng = random.Random(20261207)

        def field(lo, hi, star_p):
            r = rng.random()
            if r < star_p:
                return "*"
            if r < star_p + 0.15:
                return f"*/{rng.randint(2, 7)}"
            if r < star_p + 0.3:
                a = rng.randint(lo, hi - 1)
                return f"{a}-{rng.randint(a, hi)}"
            return ",".join(str(v) for v in rng.sample(range(lo, hi + 1), rng.randint(1, 3)))

        for _ in range(40):
            expr = " ".join(
                [field(0, 59, 0.2), field(0, 23, 0.3), field(1, 28, 0.6), field(1, 12, 0.8), field(0, 6, 0.6)]
            )
            cron = pia_mod.Cron(expr)
            after = datetime(2026, 1, 1) + timedelta(minutes=rng.randint(0, 600_000))
            t = after.replace(second=0) + timedelta(minutes=1)
            while not cron.matches(t):
                t += timedelta(minutes=1)
            self.assertEqual(cron.next_fire(after), t, expr)


class Due(unittest.TestCase):
    def test_first_sight_sets_baseline_without_running(self):
        names, state = pia_mod.due({"a": "0 9 * * *"}, {}, dt("2026-12-07T10:00"))
        self.assertEqual(names, [])
        self.assertEqual(state["a"], {"cron": "0 9 * * *", "checked": "2026-12-07T10:00:00"})

    def test_fires_when_a_slot_passes(self):
        _, state = pia_mod.due({"a": "0 9 * * *"}, {}, dt("2026-12-07T08:58"))
        names, state = pia_mod.due({"a": "0 9 * * *"}, state, dt("2026-12-07T08:59"))
        self.assertEqual(names, [])
        names, state = pia_mod.due({"a": "0 9 * * *"}, state, dt("2026-12-07T09:00"))
        self.assertEqual(names, ["a"])
        names, state = pia_mod.due({"a": "0 9 * * *"}, state, dt("2026-12-07T09:01"))
        self.assertEqual(names, [])

    def test_missed_slots_while_asleep_run_once(self):
        _, state = pia_mod.due({"a": "0 9 * * *"}, {}, dt("2026-12-04T23:00"))
        names, state = pia_mod.due({"a": "0 9 * * *"}, state, dt("2026-12-07T10:30"))
        self.assertEqual(names, ["a"])
        names, _ = pia_mod.due({"a": "0 9 * * *"}, state, dt("2026-12-07T10:31"))
        self.assertEqual(names, [])

    def test_changed_cron_resets_baseline(self):
        _, state = pia_mod.due({"a": "0 9 * * *"}, {}, dt("2026-12-07T08:00"))
        names, state = pia_mod.due({"a": "0 8 * * *"}, state, dt("2026-12-07T10:00"))
        self.assertEqual(names, [])
        self.assertEqual(state["a"]["cron"], "0 8 * * *")

    def test_agents_without_schedule_drop_out_of_state(self):
        _, state = pia_mod.due({"a": "0 9 * * *"}, {}, dt("2026-12-07T08:00"))
        _, state = pia_mod.due({}, state, dt("2026-12-07T08:01"))
        self.assertEqual(state, {})


class ScheduleConfig(PiaTestCase):
    def test_shorthand_and_defaults(self):
        s = pia_mod.parse_schedule(Path("x/agent.yaml"), "0 9 * * *")
        self.assertEqual(s, {"cron": "0 9 * * *", "message": None, "timeout": 3600, "notify": "always", "enabled": True})
        self.assertIsNone(pia_mod.parse_schedule(Path("x/agent.yaml"), None))

    def test_timeout_units(self):
        for raw, secs in ((90, 90), ("90s", 90), ("30m", 1800), ("2h", 7200)):
            s = pia_mod.parse_schedule(Path("x"), {"cron": "@daily", "timeout": raw})
            self.assertEqual(s["timeout"], secs)

    def test_invalid_values_rejected(self):
        for raw in ({"cron": "nope"}, {"message": "x"}, {"cron": "@daily", "notify": "loud"}, {"cron": "@daily", "timeout": "soon"}):
            with self.assertRaises(pia_mod.PiaError, msg=raw):
                pia_mod.parse_schedule(Path("x"), raw)

    def test_bad_schedule_fails_interactive_run_too(self):
        self.add_agent("broken", "name: broken\nprompt: x\nschedule:\n  cron: '99 * * * *'\n")
        r = self.pia("broken")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cron", r.stderr)


class Trigger(PiaTestCase):
    def setUp(self):
        super().setUp()
        self.add_agent("watcher", SCHEDULED_YAML)

    def test_trigger_runs_pi_headless_and_records_the_run(self):
        r = self.pia("trigger", "watcher")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Freed 12 GB", r.stdout)
        [call] = self.pi_calls()
        argv = call["argv"]
        self.assertEqual(call["cwd"], os.path.realpath(self.home / "watcher"))
        self.assertIn("-p", argv)
        self.assertIn("--no-context-files", argv)
        self.assertEqual(argv[-1], "Scheduled check.")
        sp = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("You watch things.", sp)
        self.assertIn("<scheduled_run", sp)
        [rec] = self.records()
        self.assertEqual(argv[argv.index("--session-id") + 1], rec["session_id"])
        self.assertEqual(rec["agent"], "watcher")
        self.assertEqual(rec["trigger"], "manual")
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["exit_code"], 0)
        self.assertEqual(rec["headline"], "Freed 12 GB")
        self.assertEqual(rec["message"], "Scheduled check.")
        rdir = self.data / "runs" / rec["id"]
        self.assertIn("Details here.", (rdir / "output.txt").read_text())
        self.assertIn("some warning", (rdir / "stderr.txt").read_text())
        self.assertTrue(rec["id"].endswith("-watcher"))

    def test_notifies_with_headline(self):
        self.pia("trigger", "watcher")
        [call] = self.log_lines("osascript")
        self.assertIn("Freed 12 GB", call)
        self.assertIn("watcher", call)

    def test_failure_is_recorded_and_exit_code_nonzero(self):
        r = self.pia("trigger", "watcher", env={"FAKE_PI_EXIT": "3"})
        self.assertNotEqual(r.returncode, 0)
        [rec] = self.records()
        self.assertEqual((rec["status"], rec["exit_code"]), ("failed", 3))
        self.assertEqual(len(self.log_lines("osascript")), 1)

    def test_timeout_kills_pi(self):
        (self.home / "watcher" / "agent.yaml").write_text(SCHEDULED_YAML.replace("30m", "1s"))
        t0 = time.monotonic()
        r = self.pia("trigger", "watcher", env={"FAKE_PI_SLEEP": "30"})
        self.assertLess(time.monotonic() - t0, 15)
        self.assertNotEqual(r.returncode, 0)
        [rec] = self.records()
        self.assertEqual(rec["status"], "timeout")

    def test_notify_policies(self):
        (self.home / "watcher" / "agent.yaml").write_text(SCHEDULED_YAML + "  notify: failure\n")
        self.pia("trigger", "watcher")
        self.assertEqual(self.log_lines("osascript"), [])
        self.pia("trigger", "watcher", env={"FAKE_PI_EXIT": "1"})
        self.assertEqual(len(self.log_lines("osascript")), 1)
        (self.home / "watcher" / "agent.yaml").write_text(SCHEDULED_YAML + "  notify: never\n")
        self.pia("trigger", "watcher", env={"FAKE_PI_EXIT": "1"})
        self.assertEqual(len(self.log_lines("osascript")), 1)

    def test_agent_without_schedule_uses_first_message(self):
        r = self.pia("trigger", "dev-cleaner")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.pi_calls()[0]["argv"][-1], "Scan disk usage.")

    def test_agent_without_any_message_is_rejected(self):
        r = self.pia("trigger", "bare")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("message", r.stderr)
        self.assertEqual(self.pi_calls(), [])


class Runs(PiaTestCase):
    def setUp(self):
        super().setUp()
        self.add_agent("watcher", SCHEDULED_YAML)
        self.pia("trigger", "watcher", env={"FAKE_PI_OUTPUT": "first run"})
        time.sleep(1.1)  # run ids have second resolution
        self.pia("trigger", "dev-cleaner", env={"FAKE_PI_OUTPUT": "second run", "FAKE_PI_EXIT": "1"})
        self.first, self.second = self.records()

    def test_list_newest_first_and_filter(self):
        r = self.pia("runs")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertTrue(lines[0].startswith(self.second["id"]))
        self.assertIn("failed", lines[0])
        self.assertIn("first run", lines[1])
        r = self.pia("runs", "watcher")
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        r = self.pia("runs", "-n", "1")
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)

    def test_show_latest_and_by_prefix(self):
        r = self.pia("runs", "show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("second run", r.stdout)
        self.assertIn(self.second["session_id"], r.stdout)
        r = self.pia("runs", "show", self.first["id"][:-3])
        self.assertIn("first run", r.stdout)

    def test_show_unknown_or_ambiguous(self):
        self.assertNotEqual(self.pia("runs", "show", "nope").returncode, 0)
        self.assertNotEqual(self.pia("runs", "show", "2").returncode, 0)

    def test_open_continues_the_runs_session_interactively(self):
        out = self.launch("runs", "open", self.first["id"])
        argv = out["argv"]
        self.assertEqual(out["cwd"], str(self.home / "watcher"))
        self.assertEqual(argv[argv.index("--session") + 1], self.first["session_id"])
        self.assertNotIn("-p", argv)
        self.assertEqual(argv[-2], "--append-system-prompt")
        self.assertNotIn("<scheduled_run", argv[-1])


class DaemonScheduler(PiaTestCase):
    def setUp(self):
        super().setUp()
        self.add_agent("watcher", SCHEDULED_YAML)
        patcher = mock.patch.dict(os.environ, {k: v for k, v in self.env.items() if k != "PIA_DRY_RUN"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.daemon = pia_mod.Daemon(self.home, self.data)

    def test_runs_due_agents_and_records_schedule_trigger(self):
        self.daemon.tick(dt("2026-12-07T08:59"))
        self.daemon.join()
        self.assertEqual(self.records(), [])
        self.daemon.tick(dt("2026-12-07T09:00"))
        self.daemon.join()
        [rec] = self.records()
        self.assertEqual((rec["agent"], rec["trigger"], rec["status"]), ("watcher", "schedule", "ok"))
        state = json.loads((self.data / "state.json").read_text())
        self.assertEqual(state["watcher"]["checked"], "2026-12-07T09:00:00")

    def test_state_survives_daemon_restart(self):
        self.daemon.tick(dt("2026-12-07T08:00"))
        restarted = pia_mod.Daemon(self.home, self.data)
        restarted.tick(dt("2026-12-07T09:30"))
        restarted.join()
        self.assertEqual(len(self.pi_calls()), 1)

    def test_skips_agent_still_running(self):
        os.environ["FAKE_PI_SLEEP"] = "3"
        self.daemon.tick(dt("2026-12-07T08:00"))
        self.daemon.tick(dt("2026-12-07T09:00"))
        self.daemon.tick(dt("2026-12-08T09:00"))
        self.daemon.join()
        self.assertEqual(len(self.records()), 1)

    def test_disabled_and_broken_schedules_are_skipped(self):
        (self.home / "watcher" / "agent.yaml").write_text(SCHEDULED_YAML + "  enabled: false\n")
        self.add_agent("broken", "name: broken\nprompt: x\nschedule: 'bad cron'\n")
        self.daemon.tick(dt("2026-12-07T08:00"))
        self.daemon.tick(dt("2026-12-07T09:00"))
        self.daemon.join()
        self.assertEqual(self.records(), [])

    def test_stop_interrupts_running_pi(self):
        os.environ["FAKE_PI_SLEEP"] = "30"
        self.daemon.tick(dt("2026-12-07T08:00"))
        self.daemon.tick(dt("2026-12-07T09:00"))
        time.sleep(1)
        t0 = time.monotonic()
        self.daemon.shutdown()
        self.assertLess(time.monotonic() - t0, 10)
        [rec] = self.records()
        self.assertEqual(rec["status"], "interrupted")

    def test_recover_marks_orphaned_running_records(self):
        rdir = self.data / "runs" / "20261207-090000-watcher"
        rdir.mkdir(parents=True)
        dead = subprocess.Popen(["true"])
        dead.wait()
        base = {"agent": "watcher", "status": "running", "pid": dead.pid, "owner_pid": dead.pid}
        (rdir / "run.json").write_text(json.dumps({**base, "id": rdir.name}))
        live = self.data / "runs" / "20261207-090001-watcher"
        live.mkdir()
        (live / "run.json").write_text(json.dumps({**base, "id": live.name, "owner_pid": os.getpid()}))
        self.daemon.recover()
        recs = {r["id"]: r["status"] for r in self.records()}
        self.assertEqual(recs, {rdir.name: "interrupted", live.name: "running"})


class DaemonControl(PiaTestCase):
    def plist_path(self):
        return self.plist_dir / "local.pia.daemon.plist"

    def test_start_writes_plist_and_bootstraps(self):
        r = self.pia("daemon", "start")
        self.assertEqual(r.returncode, 0, r.stderr)
        plist = plistlib.loads(self.plist_path().read_bytes())
        self.assertEqual(plist["Label"], "local.pia.daemon")
        self.assertEqual(plist["ProgramArguments"][-3:], [str(PIA), "daemon", "run"])
        self.assertTrue(plist["KeepAlive"])
        self.assertTrue(plist["RunAtLoad"])
        env = plist["EnvironmentVariables"]
        self.assertIn(str(self.bin_dir), env["PATH"].split(":"))
        self.assertEqual(env["PIA_HOME"], str(self.home))
        self.assertEqual(env["PIA_DATA_DIR"], str(self.data))
        self.assertEqual(plist["StandardErrorPath"], str(self.data / "daemon.log"))
        calls = self.log_lines("launchctl")
        self.assertTrue(calls[-1].startswith("bootstrap|gui/"), calls)
        self.assertIn(str(self.plist_path()), calls[-1])

    def test_stop_boots_out_and_removes_plist(self):
        self.pia("daemon", "start")
        r = self.pia("daemon", "stop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.plist_path().exists())
        self.assertTrue(self.log_lines("launchctl")[-1].startswith("bootout|gui/"))

    def test_status_shows_state_and_next_runs(self):
        self.add_agent("watcher", SCHEDULED_YAML)
        r = self.pia("daemon", "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("stopped", r.stdout)
        self.assertIn("watcher", r.stdout)
        self.assertIn("0 9 * * *", r.stdout)
        self.assertIn("09:00", r.stdout)
        r = self.pia("daemon", "status", env={"FAKE_LAUNCHCTL_LOADED": "1"})
        self.assertIn("running (pid 4242)", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
