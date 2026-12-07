#!/usr/bin/env -S uv run --script
#
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6"]
# ///
"""
pia - run a named agent with pi

A named agent is a directory under $PIA_HOME (default
~/Code/devblocks/named-agents) holding an agent.yaml. pi starts in that
directory, so its sessions, memory and tools stay there.

  pia                        pick an agent with fzf, then run it
  pia <agent> [message...]   run it; the message replaces first_message
  pia -c <agent> [message]   continue its last session (no first_message)
  pia -r <agent>             pick one of its sessions to resume
  pia -l                     list agents
  pia --new [message...]     start pi in $PIA_HOME to create a new agent

Options may sit anywhere; `--` ends them, so a message can start with "-".

agent.yaml:
  name           display name (default: directory name)
  description    shown by -l and in the picker
  model          pi --model pattern, e.g. anthropic/claude-opus-5-5
  thinking       off|minimal|low|medium|high|xhigh|max
  prompt         the agent's role, appended to the system prompt (required)
  first_message  sent when the run starts without a message
  pi_args        extra pi arguments (list)

The run uses --no-context-files, so the AGENTS.md files above the agent
directory ($PIA_HOME's management guide, the devblocks repo's) stay out. The
appended system prompt carries, in order: pi's global AGENTS.md, $PIA_HOME/
RUNTIME.md (rules shared by every agent), the agent's own AGENTS.md, its
prompt, and its MEMORY.md, each when present.

PIA_DRY_RUN=1 prints {"cwd", "argv"} as JSON instead of running pi.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

DEFAULT_HOME = "~/Code/devblocks/named-agents"
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# pi's own context-file lookup order within one directory
CONTEXT_FILE_NAMES = ("AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD")
FLAGS = {
    "-c": "continue",
    "--continue": "continue",
    "-r": "resume",
    "--resume": "resume",
    "-l": "list",
    "--list": "list",
    "--new": "new",
    "-h": "help",
    "--help": "help",
}


class PiaError(Exception):
    pass


def parse_args(args):
    opts = {name: False for name in FLAGS.values()}
    words = []
    rest_are_words = False
    for a in args:
        if rest_are_words:
            words.append(a)
        elif a == "--":
            rest_are_words = True
        elif a in FLAGS:
            opts[FLAGS[a]] = True
        elif a.startswith("-") and len(a) > 1:
            raise PiaError(f"unknown option {a} (use -- before a message starting with '-')")
        else:
            words.append(a)
    if opts["continue"] and opts["resume"]:
        raise PiaError("-c and -r cannot be used together")
    return opts, words


def home_dir():
    home = Path(os.environ.get("PIA_HOME") or DEFAULT_HOME).expanduser()
    if not home.is_dir():
        raise PiaError(f"named agents directory not found: {home}")
    return home


def pi_agent_dir():
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent").expanduser()


def find_context_file(directory):
    for name in CONTEXT_FILE_NAMES:
        p = directory / name
        if p.is_file():
            return p
    return None


def list_agents(home):
    """Agent dirs sorted by name; dirs starting with '_' or '.' are skipped."""
    return sorted(
        d for d in home.iterdir() if d.is_dir() and d.name[0] not in "._" and (d / "agent.yaml").is_file()
    )


def load_agent(agent_dir):
    path = agent_dir / "agent.yaml"
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise PiaError(f"{path}: expected a mapping")
    if not str(data.get("prompt") or "").strip():
        raise PiaError(f"{path}: prompt is required")
    thinking = data.get("thinking")
    if thinking is not None and thinking not in THINKING_LEVELS:
        raise PiaError(f"{path}: thinking must be one of {', '.join(THINKING_LEVELS)}, got {thinking!r}")
    pi_args = data.get("pi_args") or []
    if not isinstance(pi_args, list):
        raise PiaError(f"{path}: pi_args must be a list")
    data["pi_args"] = [str(a) for a in pi_args]
    data["name"] = str(data.get("name") or agent_dir.name)
    return data


def resolve_agent(home, name):
    d = home / name
    if (d / "agent.yaml").is_file():
        return d
    names = ", ".join(a.name for a in list_agents(home)) or "(none, create one with pia --new)"
    raise PiaError(f"no agent named {name!r} in {home}; available: {names}")


def tagged(tag, path, text):
    return f'<{tag} path="{path}">\n{text.strip()}\n</{tag}>'


def build_system_prompt(home, agent_dir, agent):
    name = agent["name"]
    parts = [
        f"You are the named agent `{name}`, started by `pia`. "
        f"Your working directory is {agent_dir}; it holds your agent.yaml, memory, tools and notes."
    ]
    global_ctx = find_context_file(pi_agent_dir())
    if global_ctx:
        parts.append(tagged("user_instructions", global_ctx, global_ctx.read_text()))
    runtime = home / "RUNTIME.md"
    if runtime.is_file():
        parts.append(tagged("named_agent_runtime", runtime, runtime.read_text()))
    own_ctx = find_context_file(agent_dir)
    if own_ctx:
        parts.append(tagged("agent_instructions", own_ctx, own_ctx.read_text()))
    parts.append(f'<agent_role name="{name}">\n{agent["prompt"].strip()}\n</agent_role>')
    memory = agent_dir / "MEMORY.md"
    if memory.is_file():
        parts.append(tagged("agent_memory", memory, memory.read_text()))
    return "\n\n".join(parts)


def agent_argv(home, agent_dir, opts, words):
    agent = load_agent(agent_dir)
    argv = ["pi", "--no-context-files"]
    if agent.get("model"):
        argv += ["--model", str(agent["model"])]
    if agent.get("thinking"):
        argv += ["--thinking", agent["thinking"]]
    if opts["continue"]:
        argv.append("--continue")
    if opts["resume"]:
        argv.append("--resume")
    argv += agent["pi_args"]
    argv += ["--append-system-prompt", build_system_prompt(home, agent_dir, agent)]
    if words:
        argv.append(" ".join(words))
    elif not (opts["continue"] or opts["resume"]):
        first = str(agent.get("first_message") or "").strip()
        if first:
            argv.append(first)
    return argv


def describe(agent_dir):
    data = yaml.safe_load((agent_dir / "agent.yaml").read_text()) or {}
    return str(data.get("description") or "").strip().replace("\n", " "), str(data.get("model") or "")


def print_list(home):
    agents = list_agents(home)
    width = max((len(a.name) for a in agents), default=0)
    for a in agents:
        desc, model = describe(a)
        print(f"{a.name:<{width}}  {model or '-':<28}  {desc}")


def pick_agent(home):
    agents = list_agents(home)
    if not agents:
        raise PiaError(f"no agents in {home}; create one with pia --new")
    lines = [f"{a.name}\t{describe(a)[0]}\t{a}" for a in agents]
    r = subprocess.run(
        [
            "fzf",
            "--delimiter=\t",
            "--with-nth=1,2",
            "--prompt=agent> ",
            "--preview=cat {3}/agent.yaml",
            "--preview-window=right,60%,wrap",
        ],
        input="\n".join(lines) + "\n",
        stdout=subprocess.PIPE,
        text=True,
    )
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return home / r.stdout.split("\t", 1)[0].strip()


def launch(cwd, argv):
    if os.environ.get("PIA_DRY_RUN"):
        print(json.dumps({"cwd": str(cwd), "argv": argv}, ensure_ascii=False))
        return
    os.chdir(cwd)
    os.execvp(argv[0], argv)


def main(args):
    opts, words = parse_args(args)
    if opts["help"]:
        print(__doc__.strip())
        return 0
    home = home_dir()
    if opts["list"]:
        print_list(home)
        return 0
    if opts["new"]:
        launch(home, ["pi", " ".join(words)] if words else ["pi"])
        return 0
    if words:
        agent_dir = resolve_agent(home, words[0])
        words = words[1:]
    else:
        agent_dir = pick_agent(home)
        if agent_dir is None:
            return 130
    launch(agent_dir, agent_argv(home, agent_dir, opts, words))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (PiaError, yaml.YAMLError) as e:
        print(f"pia: {e}", file=sys.stderr)
        sys.exit(2)
