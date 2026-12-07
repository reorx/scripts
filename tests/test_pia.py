#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""Behavior tests for pia.py: run with `uv run tests/test_pia.py`.

pia is run with PIA_DRY_RUN=1, so it prints {"cwd", "argv"} as JSON instead of
exec'ing pi. PIA_HOME points at a temp named-agents dir and PI_CODING_AGENT_DIR
at a temp pi agent dir; a fake fzf in PATH stands in for the picker.
"""

import json
import os
import random
import string
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PIA = REPO / "pia.py"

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
        fzf = bin_dir / "fzf"
        fzf.write_text(FAKE_FZF)
        fzf.chmod(0o755)
        self.env = {
            **os.environ,
            "PIA_HOME": str(self.home),
            "PI_CODING_AGENT_DIR": str(self.pi_dir),
            "PIA_DRY_RUN": "1",
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        }
        self.env.pop("FAKE_FZF_PICK", None)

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


if __name__ == "__main__":
    unittest.main(verbosity=1)
