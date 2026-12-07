#!/usr/bin/env -S uv run --script
#
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6"]
# ///
"""
pia - run named agents with pi, interactively or on a schedule

A named agent is a directory under $PIA_HOME (default
~/Code/devblocks/named-agents) holding an agent.yaml. pi starts in that
directory, so its sessions, memory and tools stay there.

  pia                        pick an agent with fzf, then run it
  pia <agent> [message...]   run it; the message replaces first_message
  pia -c <agent> [message]   continue its last session (no first_message)
  pia -r <agent>             pick one of its sessions to resume
  pia -l                     list agents
  pia --new [message...]     start pi in $PIA_HOME to create a new agent
  pia --edit [agent]         edit its agent.yaml in $EDITOR, then validate it

  pia trigger <agent>        run its scheduled job now, in the foreground
  pia runs [agent] [-n N]    list scheduled/triggered runs, newest first
  pia runs show [run]        one run's details and output (default: latest)
  pia runs open [run]        continue that run's session interactively
  pia daemon start|stop|restart|status
                             manage the launchd daemon that runs schedules
  pia daemon run             the daemon loop itself (launchd runs this)

Options may sit anywhere; `--` ends them, so a message can start with "-".
`daemon`, `runs` and `trigger` are reserved and cannot be agent names.

agent.yaml:
  name           display name (default: directory name)
  description    shown by -l and in the picker
  model          pi --model pattern, e.g. anthropic/claude-opus-5-5
  thinking       off|minimal|low|medium|high|xhigh|max
  prompt         the agent's role, appended to the system prompt (required)
  first_message  sent when the run starts without a message
  pi_args        extra pi arguments (list)
  schedule       a cron string, or a mapping:
    cron         5-field cron in local time, or @hourly/@daily/@weekly/...
    message      what a scheduled run sends (default: first_message)
    timeout      seconds or 90s/30m/2h (default 60m)
    notify       always|failure|never: macOS notification (default always)
    enabled      false pauses the schedule (default true)

Runs use --no-context-files, so the AGENTS.md files above the agent directory
($PIA_HOME's management guide, the devblocks repo's) stay out. The appended
system prompt carries, in order: pi's global AGENTS.md, $PIA_HOME/RUNTIME.md
(rules shared by every agent), the agent's own AGENTS.md, its prompt, and its
MEMORY.md, each when present. Scheduled runs are `pi -p` with a fixed session
id and a <scheduled_run> note telling the agent nobody is watching.

The daemon checks schedules every minute and rereads agent.yaml each time. A
time missed while asleep or stopped runs once when it can; a new or changed
cron starts counting from then. Records go to $PIA_DATA_DIR (default
~/.local/share/pia): runs/<id>/{run.json,output.txt,stderr.txt}, state.json,
daemon.log.

PIA_DRY_RUN=1 prints {"cwd", "argv"} as JSON instead of starting pi
interactively.
"""

import argparse
import json
import logging
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import yaml

DEFAULT_HOME = "~/Code/devblocks/named-agents"
DEFAULT_DATA = "~/.local/share/pia"
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
NOTIFY_POLICIES = ("always", "failure", "never")
DEFAULT_TIMEOUT = 3600
RESERVED_NAMES = {"daemon", "runs", "trigger"}
PLIST_LABEL = "local.pia.daemon"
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
    "--edit": "edit",
    "-h": "help",
    "--help": "help",
}

log = logging.getLogger("pia")


class PiaError(Exception):
    pass


# ---------------------------------------------------------------- paths


def home_dir():
    home = Path(os.environ.get("PIA_HOME") or DEFAULT_HOME).expanduser()
    if not home.is_dir():
        raise PiaError(f"named agents directory not found: {home}")
    return home


def data_dir():
    return Path(os.environ.get("PIA_DATA_DIR") or DEFAULT_DATA).expanduser()


def pi_agent_dir():
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent").expanduser()


def plist_path():
    return Path(os.environ.get("PIA_PLIST_DIR") or "~/Library/LaunchAgents").expanduser() / f"{PLIST_LABEL}.plist"


# ---------------------------------------------------------------- cron

CRON_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
MONTH_NAMES = {n: i + 1 for i, n in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
DOW_NAMES = {n: i for i, n in enumerate("sun mon tue wed thu fri sat".split())}
# (low, high, names) for minute, hour, day of month, month, day of week (0 and 7 = Sunday)
CRON_FIELDS = ((0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, MONTH_NAMES), (0, 7, DOW_NAMES))
SEARCH_DAYS = 366 * 9  # long enough to reach the next Feb 29


def parse_cron_value(tok, names, expr):
    if tok.lower() in names:
        return names[tok.lower()]
    if not tok.isdigit():
        raise PiaError(f"cron {expr!r}: bad value {tok!r}")
    return int(tok)


def parse_cron_field(text, lo, hi, names, expr):
    values = set()
    for part in text.split(","):
        rng, slash, step_text = part.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) == 0:
                raise PiaError(f"cron {expr!r}: bad step in {part!r}")
            step = int(step_text)
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a_text, _, b_text = rng.partition("-")
            a, b = parse_cron_value(a_text, names, expr), parse_cron_value(b_text, names, expr)
        else:
            a = parse_cron_value(rng, names, expr)
            b = hi if slash else a
        if not lo <= a <= b <= hi:
            raise PiaError(f"cron {expr!r}: {part!r} is outside {lo}-{hi}")
        values.update(range(a, b + 1, step))
    return values


class Cron:
    """Vixie-style cron: when both day fields are restricted, a day matching either one fires."""

    def __init__(self, expr):
        self.expr = expr
        text = expr.strip()
        if text.startswith("@"):
            if text.lower() not in CRON_MACROS:
                raise PiaError(f"cron {expr!r}: unknown macro")
            text = CRON_MACROS[text.lower()]
        fields = text.split()
        if len(fields) != 5:
            raise PiaError(f"cron {expr!r}: expected 5 fields (minute hour day month weekday)")
        sets = [parse_cron_field(f, lo, hi, names, expr) for f, (lo, hi, names) in zip(fields, CRON_FIELDS)]
        self.minutes, self.hours = sorted(sets[0]), sorted(sets[1])
        self.doms, self.months = sets[2], sets[3]
        self.dows = {d % 7 for d in sets[4]}
        self.any_day_star = fields[2].startswith("*") or fields[4].startswith("*")

    def day_matches(self, d):
        if d.month not in self.months:
            return False
        dom = d.day in self.doms
        dow = (d.weekday() + 1) % 7 in self.dows
        return (dom and dow) if self.any_day_star else (dom or dow)

    def matches(self, t):
        return t.minute in self.minutes and t.hour in self.hours and self.day_matches(t.date())

    def next_fire(self, after):
        """The first matching minute strictly after `after`, or None."""
        start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for i in range(SEARCH_DAYS):
            d = start.date() + timedelta(days=i)
            if not self.day_matches(d):
                continue
            for h in self.hours:
                if i == 0 and h < start.hour:
                    continue
                for m in self.minutes:
                    if i == 0 and h == start.hour and m < start.minute:
                        continue
                    return datetime.combine(d, dtime(h, m))
        return None


def due(schedules, state, now):
    """Agents whose cron fired in (last check, now]; returns (names, new state).

    schedules maps agent name -> cron string. An agent seen for the first time,
    or whose cron changed, starts counting from now. Missed times collapse into
    one run.
    """
    now = now.replace(second=0, microsecond=0)
    names, new_state = [], {}
    for name, cron in sorted(schedules.items()):
        prev = state.get(name)
        if prev and prev.get("cron") == cron:
            fire = Cron(cron).next_fire(datetime.fromisoformat(prev["checked"]))
            if fire is not None and fire <= now:
                names.append(name)
        new_state[name] = {"cron": cron, "checked": now.isoformat()}
    return names, new_state


# ---------------------------------------------------------------- agent.yaml


def parse_duration(raw, where):
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", str(raw))
    if not m or int(m[1]) == 0:
        raise PiaError(f"{where}: timeout must be seconds or like 90s/30m/2h, got {raw!r}")
    return int(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[m[2]]


def parse_schedule(path, raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"cron": raw}
    if not isinstance(raw, dict):
        raise PiaError(f"{path}: schedule must be a cron string or a mapping")
    if not raw.get("cron"):
        raise PiaError(f"{path}: schedule.cron is required")
    cron = str(raw["cron"]).strip()
    Cron(cron)
    notify = raw.get("notify", "always")
    if notify not in NOTIFY_POLICIES:
        raise PiaError(f"{path}: schedule.notify must be one of {', '.join(NOTIFY_POLICIES)}, got {notify!r}")
    message = str(raw.get("message") or "").strip() or None
    return {
        "cron": cron,
        "message": message,
        "timeout": parse_duration(raw.get("timeout", DEFAULT_TIMEOUT), path),
        "notify": notify,
        "enabled": bool(raw.get("enabled", True)),
    }


def load_agent(agent_dir):
    path = agent_dir / "agent.yaml"
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise PiaError(f"{path}: expected a mapping")
    if not str(data.get("prompt") or "").strip():
        raise PiaError(f"{path}: prompt is required")
    thinking = data.get("thinking")
    if thinking is False:  # YAML 1.1 reads a bare `off` as false
        thinking = data["thinking"] = "off"
    if thinking is not None and thinking not in THINKING_LEVELS:
        raise PiaError(f"{path}: thinking must be one of {', '.join(THINKING_LEVELS)}, got {thinking!r}")
    pi_args = data.get("pi_args") or []
    if not isinstance(pi_args, list):
        raise PiaError(f"{path}: pi_args must be a list")
    data["pi_args"] = [str(a) for a in pi_args]
    data["name"] = str(data.get("name") or agent_dir.name)
    data["first_message"] = str(data.get("first_message") or "").strip() or None
    data["schedule"] = parse_schedule(path, data.get("schedule"))
    return data


def list_agents(home):
    """Agent dirs sorted by name; '_'/'.'-prefixed and reserved names are skipped."""
    return sorted(
        d
        for d in home.iterdir()
        if d.is_dir() and d.name[0] not in "._" and d.name not in RESERVED_NAMES and (d / "agent.yaml").is_file()
    )


def resolve_agent(home, name):
    d = home / name
    if name not in RESERVED_NAMES and (d / "agent.yaml").is_file():
        return d
    names = ", ".join(a.name for a in list_agents(home)) or "(none, create one with pia --new)"
    raise PiaError(f"no agent named {name!r} in {home}; available: {names}")


def describe(agent_dir):
    """(description, model, schedule) from agent.yaml without validating it."""
    data = yaml.safe_load((agent_dir / "agent.yaml").read_text()) or {}
    sched = data.get("schedule")
    if isinstance(sched, dict):
        cron = str(sched.get("cron") or "?")
        sched = cron if sched.get("enabled", True) else f"{cron} (off)"
    desc = str(data.get("description") or "").strip().replace("\n", " ")
    return desc, str(data.get("model") or ""), str(sched or "")


# ---------------------------------------------------------------- pi command


def find_context_file(directory):
    for name in CONTEXT_FILE_NAMES:
        p = directory / name
        if p.is_file():
            return p
    return None


def tagged(tag, path, text):
    return f'<{tag} path="{path}">\n{text.strip()}\n</{tag}>'


def build_system_prompt(home, agent_dir, agent, extra=None):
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
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


def agent_argv(home, agent_dir, agent, mode_args, message, extra_system=None):
    argv = ["pi", "--no-context-files"]
    if agent.get("model"):
        argv += ["--model", str(agent["model"])]
    if agent.get("thinking"):
        argv += ["--thinking", agent["thinking"]]
    argv += mode_args
    argv += agent["pi_args"]
    argv += ["--append-system-prompt", build_system_prompt(home, agent_dir, agent, extra_system)]
    if message:
        argv.append(message)
    return argv


def scheduled_note(run_id, trigger):
    return (
        f'<scheduled_run id="{run_id}" trigger="{trigger}">\n'
        "This is an unattended run: nobody is watching and nobody can answer questions until it ends.\n"
        "- Don't ask questions; decide within your role, and when you can't, say so in the report.\n"
        "- Don't do anything your role says needs the user's confirmation; list it in the report as a proposal.\n"
        "- Keep MEMORY.md and journal/ up to date as in any run.\n"
        "- Your final reply is the run's report. Its first line is a one-line headline of the outcome "
        "(shown in a notification and in `pia runs`), then the details.\n"
        "</scheduled_run>"
    )


def launch(cwd, argv):
    if os.environ.get("PIA_DRY_RUN"):
        print(json.dumps({"cwd": str(cwd), "argv": argv}, ensure_ascii=False))
        return
    os.chdir(cwd)
    os.execvp(argv[0], argv)


# ---------------------------------------------------------------- headless runs


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def write_record(rdir, rec):
    tmp = rdir / "run.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2))
    tmp.replace(rdir / "run.json")


def load_records(data):
    recs = (json.loads(p.read_text()) for p in (data / "runs").glob("*/run.json"))
    return sorted(recs, key=lambda r: r["id"], reverse=True)


def new_run_dir(data, agent_name):
    base = f"{datetime.now():%Y%m%d-%H%M%S}-{agent_name}"
    (data / "runs").mkdir(parents=True, exist_ok=True)
    for n in range(1, 100):
        run_id = base if n == 1 else f"{base}-{n}"
        rdir = data / "runs" / run_id
        try:
            rdir.mkdir()
        except FileExistsError:
            continue
        return run_id, rdir
    raise PiaError(f"cannot allocate a run directory for {base}")


def kill_group(proc):
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=grace)
            break
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


def wait_run(proc, timeout, stop):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return "ok" if proc.wait(timeout=0.5) == 0 else "failed"
        except subprocess.TimeoutExpired:
            pass
        if stop is not None and stop.is_set():
            kill_group(proc)
            return "interrupted"
        if time.monotonic() >= deadline:
            kill_group(proc)
            return "timeout"


def headline_of(path):
    for line in path.read_text(errors="replace").splitlines():
        text = line.strip().lstrip("#>*- ").rstrip("* ").strip()
        if text:
            return text[:120]
    return ""


def notify(rec, policy):
    if policy == "never" or (policy == "failure" and rec["status"] == "ok"):
        return
    title = f"pia: {rec['agent']} ({rec['status']})"
    message = rec["headline"] or rec["status"]
    script = ("-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run")
    subprocess.run(["osascript", *script, message, title], capture_output=True)


def execute_run(home, data, agent_dir, trigger, stop=None):
    """Run the agent's scheduled job with `pi -p` and record it; returns the record."""
    agent = load_agent(agent_dir)
    sched = agent["schedule"] or {"message": None, "timeout": DEFAULT_TIMEOUT, "notify": "always"}
    message = sched["message"] or agent["first_message"]
    if not message:
        raise PiaError(f"{agent_dir / 'agent.yaml'}: no schedule.message or first_message to send")
    run_id, rdir = new_run_dir(data, agent_dir.name)
    session_id = str(uuid.uuid4())
    argv = agent_argv(
        home, agent_dir, agent, ["-p", "--session-id", session_id], message, scheduled_note(run_id, trigger)
    )
    rec = {
        "id": run_id,
        "agent": agent_dir.name,
        "trigger": trigger,
        "message": message,
        "session_id": session_id,
        "started_at": now_iso(),
        "ended_at": None,
        "duration": None,
        "status": "running",
        "exit_code": None,
        "headline": "",
        "pid": None,
        "owner_pid": os.getpid(),
    }
    write_record(rdir, rec)
    started = time.monotonic()
    out_path = rdir / "output.txt"
    with open(out_path, "w") as out, open(rdir / "stderr.txt", "w") as err:
        proc = subprocess.Popen(
            argv, cwd=agent_dir, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True
        )
        rec["pid"] = proc.pid
        write_record(rdir, rec)
        rec["status"] = "interrupted"  # stays so if wait_run is cut short (Ctrl-C)
        try:
            rec["status"] = wait_run(proc, sched["timeout"], stop)
        finally:
            if proc.poll() is None:
                kill_group(proc)
            rec.update(
                exit_code=proc.returncode,
                ended_at=now_iso(),
                duration=round(time.monotonic() - started),
                headline=headline_of(out_path),
            )
            write_record(rdir, rec)
    notify(rec, sched["notify"])
    return rec


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------- daemon


class Daemon:
    def __init__(self, home, data):
        self.home = home
        self.data = data
        self.state_path = data / "state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.is_file() else {}
        self.threads = {}
        self.stop = threading.Event()

    def recover(self):
        """Mark runs left 'running' by a pia process that no longer exists as interrupted."""
        for rec in load_records(self.data):
            if rec["status"] != "running" or pid_alive(rec.get("owner_pid")):
                continue
            if pid_alive(rec.get("pid")):
                try:
                    os.killpg(rec["pid"], signal.SIGTERM)
                except ProcessLookupError:
                    pass
            rec["status"] = "interrupted"
            rec["ended_at"] = rec.get("ended_at") or now_iso()
            write_record(self.data / "runs" / rec["id"], rec)
            log.info("marked orphaned run %s as interrupted", rec["id"])

    def schedules(self):
        out = {}
        for agent_dir in list_agents(self.home):
            try:
                sched = load_agent(agent_dir)["schedule"]
            except (PiaError, yaml.YAMLError) as e:
                log.warning("skipping %s: %s", agent_dir.name, e)
                continue
            if sched and sched["enabled"]:
                out[agent_dir.name] = sched["cron"]
        return out

    def tick(self, now):
        names, self.state = due(self.schedules(), self.state, now)
        self.data.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=2))
        for name in names:
            running = self.threads.get(name)
            if running and running.is_alive():
                log.info("%s is due but its previous run is still going; skipped", name)
                continue
            t = threading.Thread(target=self._run, args=(name,), name=f"run-{name}")
            self.threads[name] = t
            t.start()

    def _run(self, name):
        log.info("starting %s", name)
        try:
            rec = execute_run(self.home, self.data, self.home / name, "schedule", self.stop)
        except Exception:
            log.exception("run of %s failed to start", name)
            return
        log.info("%s finished: %s (%s) %s", name, rec["status"], rec["id"], rec["headline"])

    def join(self):
        for t in list(self.threads.values()):
            t.join()

    def shutdown(self):
        self.stop.set()
        self.join()

    def run_forever(self):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
        log.info("pia daemon started (pid %d), home %s", os.getpid(), self.home)
        self.recover()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.stop.set())
        while not self.stop.is_set():
            try:
                self.tick(datetime.now())
            except Exception:
                log.exception("tick failed")
            self.stop.wait(60.5 - datetime.now().second)
        log.info("stopping, waiting for running agents")
        self.join()


def clean_path(path):
    seen, out = set(), []
    for p in path.split(":"):
        if p.startswith("/") and p not in seen and Path(p).is_dir():
            seen.add(p)
            out.append(p)
    return ":".join(out)


def daemon_plist(data):
    uv = shutil.which("uv")
    if not uv:
        raise PiaError("uv not found in PATH")
    env = {"PATH": clean_path(os.environ.get("PATH", "")), "HOME": str(Path.home())}
    for key in ("PIA_HOME", "PIA_DATA_DIR", "PI_CODING_AGENT_DIR"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return {
        "Label": PLIST_LABEL,
        "ProgramArguments": [uv, "run", "--quiet", "--script", str(Path(__file__).resolve()), "daemon", "run"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "EnvironmentVariables": env,
        "StandardOutPath": str(data / "daemon.log"),
        "StandardErrorPath": str(data / "daemon.log"),
    }


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def daemon_state():
    """'stopped', 'loaded' or 'running (pid N)'."""
    r = launchctl("print", f"gui/{os.getuid()}/{PLIST_LABEL}")
    if r.returncode != 0:
        return "stopped"
    m = re.search(r"\bpid = (\d+)", r.stdout)
    return f"running (pid {m[1]})" if m else "loaded, not running"


def daemon_start():
    data = data_dir()
    data.mkdir(parents=True, exist_ok=True)
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(daemon_plist(data)))
    launchctl("bootout", f"gui/{os.getuid()}/{PLIST_LABEL}")
    r = launchctl("bootstrap", f"gui/{os.getuid()}", str(path))
    if r.returncode != 0:
        raise PiaError(f"launchctl bootstrap failed: {r.stderr.strip() or r.returncode}")
    print(f"daemon started ({path}), log: {data / 'daemon.log'}")


def daemon_stop():
    launchctl("bootout", f"gui/{os.getuid()}/{PLIST_LABEL}")
    path = plist_path()
    if path.exists():
        path.unlink()
    print("daemon stopped")


def daemon_status():
    home, data = home_dir(), data_dir()
    print(f"daemon: {daemon_state()}")
    print(f"plist:  {plist_path()}")
    print(f"data:   {data}")
    last = {}
    for rec in load_records(data) if (data / "runs").is_dir() else []:
        last.setdefault(rec["agent"], rec)
    rows = []
    now = datetime.now()
    for agent_dir in list_agents(home):
        try:
            sched = load_agent(agent_dir)["schedule"]
        except (PiaError, yaml.YAMLError) as e:
            rows.append((agent_dir.name, "-", f"error: {e}", ""))
            continue
        if not sched:
            continue
        nxt = Cron(sched["cron"]).next_fire(now) if sched["enabled"] else None
        nxt_text = f"{nxt:%Y-%m-%d %H:%M}" if nxt else "disabled" if not sched["enabled"] else "never"
        rec = last.get(agent_dir.name)
        last_text = f"{rec['started_at'].replace('T', ' ')[:16]} {rec['status']}" if rec else "-"
        rows.append((agent_dir.name, sched["cron"], nxt_text, last_text))
    if not rows:
        print("\nno scheduled agents")
        return
    print()
    print_table(("agent", "cron", "next", "last run"), rows)


def print_table(header, rows):
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(len(header))]
    for r in [header, *rows]:
        print("  ".join(str(v).ljust(w) for v, w in zip(r, widths)).rstrip())


def cmd_daemon(args):
    p = argparse.ArgumentParser(prog="pia daemon")
    p.add_argument("action", choices=("start", "stop", "restart", "status", "run"))
    action = p.parse_args(args).action
    if action in ("start", "restart"):
        daemon_start()
    elif action == "stop":
        daemon_stop()
    elif action == "status":
        daemon_status()
    else:
        Daemon(home_dir(), data_dir()).run_forever()
    return 0


# ---------------------------------------------------------------- runs / trigger


def fmt_duration(secs):
    if secs is None:
        return "-"
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m"


def find_run(data, ref):
    recs = load_records(data) if (data / "runs").is_dir() else []
    if not recs:
        raise PiaError(f"no runs recorded in {data}")
    if ref is None:
        return recs[0]
    exact = [r for r in recs if r["id"] == ref]
    matches = exact or [r for r in recs if r["id"].startswith(ref)]
    if not matches:
        raise PiaError(f"no run matching {ref!r}")
    if len(matches) > 1:
        raise PiaError(f"{ref!r} matches {len(matches)} runs; give more of the id")
    return matches[0]


def show_run(data, rec):
    rdir = data / "runs" / rec["id"]
    fields = [
        ("id", rec["id"]),
        ("agent", rec["agent"]),
        ("trigger", rec["trigger"]),
        ("status", f"{rec['status']} (exit {rec['exit_code']})"),
        ("started", rec["started_at"]),
        ("ended", rec["ended_at"] or "-"),
        ("duration", fmt_duration(rec["duration"])),
        ("session", rec["session_id"]),
        ("message", rec["message"]),
        ("files", rdir),
    ]
    for k, v in fields:
        print(f"{k + ':':<10}{v}")
    print("\n--- output ---")
    print((rdir / "output.txt").read_text(errors="replace").rstrip())
    stderr = (rdir / "stderr.txt").read_text(errors="replace").strip() if (rdir / "stderr.txt").exists() else ""
    if stderr and rec["status"] != "ok":
        print("\n--- stderr (last 20 lines) ---")
        print("\n".join(stderr.splitlines()[-20:]))
    print(f"\ncontinue this run: pia runs open {rec['id']}")


def cmd_runs(args):
    data = data_dir()
    if args and args[0] in ("show", "open"):
        p = argparse.ArgumentParser(prog=f"pia runs {args[0]}")
        p.add_argument("run", nargs="?", help="run id or a unique prefix (default: latest)")
        rec = find_run(data, p.parse_args(args[1:]).run)
        if args[0] == "show":
            show_run(data, rec)
            return 0
        home = home_dir()
        agent_dir = resolve_agent(home, rec["agent"])
        agent = load_agent(agent_dir)
        launch(agent_dir, agent_argv(home, agent_dir, agent, ["--session", rec["session_id"]], None))
        return 0
    p = argparse.ArgumentParser(prog="pia runs")
    p.add_argument("agent", nargs="?")
    p.add_argument("-n", type=int, default=20, help="how many (default 20)")
    opts = p.parse_args(args)
    recs = load_records(data) if (data / "runs").is_dir() else []
    if opts.agent:
        recs = [r for r in recs if r["agent"] == opts.agent]
    for r in recs[: opts.n]:
        print(f"{r['id']}  {r['status']:<11}  {fmt_duration(r['duration']):>6}  {r['headline']}")
    return 0


def cmd_trigger(args):
    p = argparse.ArgumentParser(prog="pia trigger")
    p.add_argument("agent")
    name = p.parse_args(args).agent
    home = home_dir()
    agent_dir = resolve_agent(home, name)
    print(f"pia: running {name} headless (Ctrl-C stops it)...", file=sys.stderr)
    rec = execute_run(home, data_dir(), agent_dir, "manual")
    print((data_dir() / "runs" / rec["id"] / "output.txt").read_text(errors="replace").rstrip())
    print(f"pia: {rec['id']}: {rec['status']} in {fmt_duration(rec['duration'])}", file=sys.stderr)
    return 0 if rec["status"] == "ok" else 1


# ---------------------------------------------------------------- interactive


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


def print_list(home):
    rows = [(a.name, *describe(a)) for a in list_agents(home)]
    width = max((len(r[0]) for r in rows), default=0)
    for name, desc, model, sched in rows:
        print(f"{name:<{width}}  {model or '-':<28}  {sched or '-':<14}  {desc}")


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


def edit_agent(agent_dir):
    path = agent_dir / "agent.yaml"
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    subprocess.run([*shlex.split(editor), str(path)])
    try:
        load_agent(agent_dir)
    except (PiaError, yaml.YAMLError) as e:
        raise PiaError(f"{e}\n(the edited file is kept; run pia --edit {agent_dir.name} to fix it)") from e
    print(f"{path}: ok")


def main(args):
    if args and args[0] == "daemon":
        return cmd_daemon(args[1:])
    if args and args[0] == "runs":
        return cmd_runs(args[1:])
    if args and args[0] == "trigger":
        return cmd_trigger(args[1:])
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
    if opts["edit"]:
        edit_agent(agent_dir)
        return 0
    agent = load_agent(agent_dir)
    if opts["continue"]:
        mode = ["--continue"]
    elif opts["resume"]:
        mode = ["--resume"]
    else:
        mode = []
    message = " ".join(words) if words else (None if mode else agent["first_message"])
    launch(agent_dir, agent_argv(home, agent_dir, agent, mode, message))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (PiaError, yaml.YAMLError) as e:
        print(f"pia: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
