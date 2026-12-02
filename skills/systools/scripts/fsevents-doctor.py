#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""fsevents-doctor: find out why fseventsd is burning CPU, and stop it.

fseventsd's CPU rarely comes from files being written: it comes from a client asking it
for work. The case this was built for (2026-11-30 and 12-01, macOS 26): once free space
drops below the volume's low-disk threshold (VQ_NEARLOWDISK, ~11.8 GB on a 500 GB disk),
CacheDelete keeps asking services to enumerate removed files, and each one does it by
replaying FSEvents history from a saved event ID, its "purge marker". When a replay finds
no removed file, the service saves the same ID back, so the marker never moves:
photolibraryd's sat ~700M events behind and every request cost fseventsd ~108 s of
decompressing and scanning history, back to back, for hours.

Checks:
  1. fseventsd CPU and its permission-check rate (`Resolve user group list` per second:
     fseventsd checking a non-root client may see each event)
  2. CacheDelete history replays in the unified log (`consuming stream ... from ID`),
     grouped per process and start ID; a stream replayed again and again from far
     behind the current event ID is reported as stuck
  3. The low-disk events deleted caught in the same window (`caught VQ_...`), and free space
  4. With root: `sample fseventsd`. Its threads are named
     `com.apple.fseventsd.client.<pid>`, so the busy one names the client directly.

`--fix`, for stuck clients that are macOS system services owned by you (paths under
/System, /usr/libexec, /usr/sbin): sets their purge markers (found with
`defaults find purge_markers`, matched on the stuck start ID) to the current event ID,
sends SIGTERM, and writes the markers again once the process has exited, because the
pass in flight saves the old ID when it ends. launchd starts the service again on demand.
Restarting alone does not help: the new process reads the same old marker. Anything
else is only reported. The marker rarely advances by itself afterwards (only when a
replay finds a removed file), so it falls behind again by 100-175M events a day,
depending on how much the machine writes: passes are tens of seconds again in 2-3 days.
"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

CPU_WARN_PCT = 30.0
MIN_PASSES = 3
MIN_LAG = 50_000_000  # events behind the current ID; tonight's stuck clients were ~600M behind
ACTIVE_MINUTES = 15
LOW_DISK_GIB = 20.0
DATA_VOLUME = '/System/Volumes/Data'
AUTO_KILL_PREFIXES = ('/System/', '/usr/libexec/', '/usr/sbin/')
IDLE_LEAVES = (
    '__psynch_cvwait',
    'mach_msg2_trap',
    '__workq_kernreturn',
    '__sigsuspend_nocancel',
    'kevent',
    'read  (in libsystem_kernel',
)
HISTORY_FRAMES = ('gzread', 'inflate')
EXIT_TIMEOUT = 300.0  # SIGTERM lets the service finish its pass first; a pass took up to ~140 s

LOG_LINE = re.compile(r'^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\s+\S+\s+(?P<proc>.+?)\[(?P<pid>\d+):[0-9a-f]+\]\s')
FROM_ID = re.compile(r'consuming stream .*from ID: (\d+)')
TAKEN = re.compile(r'consumeStream Time taken: ([\d.]+)')
VQ_EVENT = re.compile(r'caught (VQ_\w+)')
SAMPLE_LINE = re.compile(r'^(?P<indent>[\s+!:|]*)(?P<count>\d+) (?P<frame>.*)$')
CLIENT_THREAD = re.compile(r'com\.apple\.fseventsd\.client\.(\d+)')
FIND_DOMAIN = re.compile(r"^Found \d+ keys? in domain '([^']+)'", re.M)
MARKER_KEY = re.compile(r'"(?P<key>[^"]+\.purge_markers)"\s*=\s*\{(?P<body>[^{}]*)\}')
MARKER_ENTRY = re.compile(r'"(?P<vol>[0-9A-Fa-f-]+)"\s*=\s*\(\s*"(?P<fse>[0-9A-Fa-f-]+)",\s*(?P<evt>\d+)\s*\)')


@dataclass
class ReplayStream:
    proc: str
    pid: int
    from_id: int
    passes: int = 0
    seconds: float = 0.0
    timed_passes: int = 0
    first_seen: datetime | None = None
    last_seen: datetime | None = None


@dataclass
class SampleThread:
    label: str
    client_pid: int | None
    busy: int
    replaying_history: bool


@dataclass(frozen=True)
class Marker:
    """A CacheDelete purge marker: where a service's next removed-files replay starts."""

    domain: str
    key: str
    vol_uuid: str
    fse_uuid: str
    evt_id: int


@dataclass
class LowDiskEvent:
    time: datetime
    kind: str


# ── parsing (pure) ────────────────────────────────────────────────────────────


def parse_replay_log(text: str) -> list[ReplayStream]:
    """Group CacheDelete `consuming stream` lines by (process, pid, start ID).

    A `Time taken` line belongs to the stream its process opened last.
    """
    streams: dict[tuple[str, int, int], ReplayStream] = {}
    open_stream: dict[int, tuple[str, int, int]] = {}
    for line in text.splitlines():
        m = LOG_LINE.match(line)
        if not m:
            continue
        proc, pid = m['proc'], int(m['pid'])
        ts = datetime.strptime(m['ts'], '%Y-%m-%d %H:%M:%S.%f')
        if f := FROM_ID.search(line):
            key = (proc, pid, int(f[1]))
            s = streams.setdefault(key, ReplayStream(proc, pid, int(f[1])))
            s.passes += 1
            s.first_seen = ts if s.first_seen is None else min(s.first_seen, ts)
            s.last_seen = ts if s.last_seen is None else max(s.last_seen, ts)
            open_stream[pid] = key
        elif (t := TAKEN.search(line)) and pid in open_stream:
            s = streams[open_stream[pid]]
            s.seconds += float(t[1])
            s.timed_passes += 1
    return list(streams.values())


def find_stuck(
    streams: list[ReplayStream],
    current_id: int,
    now: datetime,
    *,
    min_passes: int = MIN_PASSES,
    min_lag: int = MIN_LAG,
    active_minutes: int = ACTIVE_MINUTES,
) -> list[ReplayStream]:
    """Streams replayed again and again from far behind, and still going."""
    cutoff = now - timedelta(minutes=active_minutes)
    stuck = [
        s
        for s in streams
        if s.passes >= min_passes and current_id - s.from_id >= min_lag and s.last_seen and s.last_seen >= cutoff
    ]
    return sorted(stuck, key=lambda s: s.from_id)


def split_alive(stuck: list[ReplayStream], path_of) -> tuple[list[ReplayStream], list[ReplayStream]]:
    """(live, ended): a loop is live only while its pid still runs the same executable (pids get reused)."""
    live: list[ReplayStream] = []
    ended: list[ReplayStream] = []
    for s in stuck:
        (live if os.path.basename(path_of(s.pid)) == s.proc else ended).append(s)
    return live, ended


def interesting(
    streams: list[ReplayStream], current_id: int, *, min_passes: int = MIN_PASSES, min_lag: int = MIN_LAG
) -> list[ReplayStream]:
    """Streams worth a row: far behind, or replayed from the same ID again and again."""
    return [s for s in streams if current_id - s.from_id >= min_lag or s.passes >= min_passes]


def parse_sample_threads(text: str) -> list[SampleThread]:
    """Busy (non-waiting) leaf samples per thread of a `sample` call graph, busiest first."""
    graph = text.split('Call graph:', 1)[1].split('Total number in stack', 1)[0]
    nodes = [
        (len(m['indent']), int(m['count']), m['frame'].strip())
        for raw in graph.splitlines()
        if (m := SAMPLE_LINE.match(raw))
    ]
    if not nodes:
        return []
    header_depth = min(depth for depth, _, _ in nodes)
    threads: list[SampleThread] = []
    current: SampleThread | None = None
    for i, (depth, count, frame) in enumerate(nodes):
        if depth == header_depth:
            label = frame.split(': ', 1)[1].strip() if ': ' in frame else frame
            pid = CLIENT_THREAD.search(label)
            current = SampleThread(label, int(pid[1]) if pid else None, 0, False)
            threads.append(current)
            continue
        if current is None:
            continue
        if any(k in frame for k in HISTORY_FRAMES):
            current.replaying_history = True
        is_leaf = i + 1 >= len(nodes) or nodes[i + 1][0] <= depth
        if is_leaf and not any(k in frame for k in IDLE_LEAVES):
            current.busy += count
    return sorted((t for t in threads if t.busy), key=lambda t: -t.busy)


def can_auto_kill(path: str, owner: str, me: str) -> bool:
    """Only system services of the current user: launchd brings them back on demand."""
    return bool(path) and owner == me and path.startswith(AUTO_KILL_PREFIXES)


def parse_low_disk_events(text: str) -> list[LowDiskEvent]:
    """deleted's `caught VQ_NEARLOWDISK / VQ_LOWDISK / VQ_DESIREDDISK` lines, in log order."""
    events = []
    for line in text.splitlines():
        if (m := LOG_LINE.match(line)) and (v := VQ_EVENT.search(line)):
            events.append(LowDiskEvent(datetime.strptime(m['ts'], '%Y-%m-%d %H:%M:%S.%f'), v[1]))
    return events


def parse_marker_find(text: str) -> list[Marker]:
    """Every purge marker in `defaults find purge_markers` output (old-style plist per domain)."""
    markers = []
    heads = list(FIND_DOMAIN.finditer(text))
    for i, head in enumerate(heads):
        section = text[head.end() : heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        for k in MARKER_KEY.finditer(section):
            for e in MARKER_ENTRY.finditer(k['body']):
                markers.append(Marker(head[1], k['key'], e['vol'], e['fse'], int(e['evt'])))
    return markers


def markers_for(markers: list[Marker], from_ids: set[int]) -> list[Marker]:
    """The markers a stuck replay started from: the stream's start ID is the saved marker."""
    return [m for m in markers if m.evt_id in from_ids]


def marker_xml(vol_uuid: str, fse_uuid: str, evt_id: int) -> str:
    """A marker value for `defaults write` (XML keeps the ID an integer; old-style would make it a string)."""
    return f'<dict><key>{vol_uuid}</key><array><string>{fse_uuid}</string><integer>{evt_id}</integer></array></dict>'


def advance_and_restart(
    pid: int,
    markers: list[Marker],
    evt_id: int,
    *,
    write,
    terminate,
    alive,
    sleep,
    timeout: float = EXIT_TIMEOUT,
    poll: float = 0.1,
) -> dict:
    """Move a stuck client's markers to evt_id and restart it.

    The pass in flight saves the old ID when it ends, so the markers are written before
    SIGTERM (in case it ends between the two) and again once the process is gone.
    """
    for m in markers:
        write(m, evt_id)
    terminate(pid)
    waited = 0.0
    while alive(pid):
        if waited >= timeout:
            break
        sleep(poll)
        waited += poll
    exited = waited < timeout
    if exited:
        for m in markers:
            write(m, evt_id)
    return {
        'pid': pid,
        'action': 'SIGTERM',
        'exited': exited,
        'waited_s': round(waited, 1),
        'markers': [f'{m.domain} {m.key}: {m.evt_id:,} -> {evt_id:,}' for m in markers],
    }


# ── collection ────────────────────────────────────────────────────────────────


def run(cmd: list[str], timeout: int = 300) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout


def fseventsd_pid() -> int | None:
    out = run(['pgrep', '-x', 'fseventsd']).split()
    return int(out[0]) if out else None


def proc_info(pid: int) -> tuple[str, str]:
    """(owner, executable path); empty strings when the process is gone."""
    out = run(['ps', '-o', 'user=,comm=', '-p', str(pid)]).strip()
    if not out:
        return '', ''
    owner, _, path = out.partition(' ')
    return owner, path.strip()


def cpu_of(pid: int | None) -> float:
    if pid is None:
        return 0.0
    out = run(['ps', '-o', '%cpu=', '-p', str(pid)]).strip()
    return float(out) if out else 0.0


def permission_check_rate(seconds: int) -> float:
    out = run(
        [
            '/usr/bin/log',
            'show',
            '--last',
            f'{seconds}s',
            '--style',
            'compact',
            '--predicate',
            'process == "fseventsd" AND eventMessage CONTAINS "Resolve user group list"',
        ]
    )
    return out.count('Resolve user group list') / seconds


def current_event_id() -> int:
    cs = ctypes.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
    cs.FSEventsGetCurrentEventId.restype = ctypes.c_uint64
    return int(cs.FSEventsGetCurrentEventId())


def replay_log(minutes: int) -> str:
    return run(
        [
            '/usr/bin/log',
            'show',
            '--last',
            f'{minutes}m',
            '--style',
            'compact',
            '--predicate',
            'subsystem == "com.apple.cache_delete" AND (eventMessage CONTAINS "consuming stream" '
            'OR eventMessage CONTAINS "consumeStream Time taken" OR eventMessage CONTAINS "caught VQ_")',
        ],
        timeout=600,
    )


def sample_fseventsd(pid: int | None, seconds: int) -> dict:
    if os.geteuid() != 0:
        return {'skipped': 'needs root'}
    if pid is None:
        return {'skipped': 'fseventsd not running'}
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'fseventsd.sample.txt')
        subprocess.run(['sample', str(pid), str(seconds), '-file', path], capture_output=True, timeout=seconds + 60)
        text = open(path).read()
    threads = []
    for t in parse_sample_threads(text)[:8]:
        row = asdict(t)
        row['client'] = proc_info(t.client_pid)[1] if t.client_pid else ''
        threads.append(row)
    return {'seconds': seconds, 'threads': threads}


# ── fix ───────────────────────────────────────────────────────────────────────


def find_markers() -> list[Marker]:
    """Purge markers of every preferences domain, through cfprefsd (no container file access)."""
    return parse_marker_find(run(['defaults', 'find', 'purge_markers'], timeout=120))


def marker_plist(domain: str) -> str | None:
    """The file a marker lives in: the service's container prefs if sandboxed, else ~/Library/Preferences."""
    home = os.path.expanduser('~')
    candidates = glob.glob(f'{home}/Library/Containers/*/Data/Library/Preferences/{glob.escape(domain)}.plist')
    candidates.append(f'{home}/Library/Preferences/{domain}.plist')
    return next((c for c in candidates if os.path.exists(c)), None)


def write_marker(m: Marker, evt_id: int) -> None:
    """`defaults write` by path goes through cfprefsd, so a running owner sees the new value."""
    path = marker_plist(m.domain)
    subprocess.run(
        ['defaults', 'write', path.removesuffix('.plist'), m.key, marker_xml(m.vol_uuid, m.fse_uuid, evt_id)],
        check=True,
        capture_output=True,
    )


def pid_alive(pid: int) -> bool:
    return subprocess.run(['kill', '-0', str(pid)], capture_output=True).returncode == 0


def fix_stuck(stuck: list[ReplayStream], fse_pid: int | None) -> list[dict]:
    me = os.environ.get('SUDO_USER') or getpass.getuser()
    markers = [m for m in find_markers() if marker_plist(m.domain)]
    evt_id = current_event_id()
    actions = []
    for pid in dict.fromkeys(s.pid for s in stuck):
        owner, path = proc_info(pid)
        if not path:
            actions.append({'pid': pid, 'action': 'gone'})
        elif can_auto_kill(path, owner, me):
            own = markers_for(markers, {s.from_id for s in stuck if s.pid == pid})
            result = advance_and_restart(
                pid,
                own,
                evt_id,
                write=write_marker,
                terminate=lambda p: os.kill(p, signal.SIGTERM),
                alive=pid_alive,
                sleep=time.sleep,
            )
            if not own:
                result['note'] = 'no purge marker matches its start ID: restarted only, the loop may come back'
            actions.append({'path': path, **result})
        else:
            actions.append(
                {'pid': pid, 'path': path, 'owner': owner, 'action': 'skipped: not a system service of yours'}
            )
    if any(a['action'] == 'SIGTERM' for a in actions):
        time.sleep(20)
        for a in actions:
            a['fseventsd_cpu_after_20s'] = cpu_of(fse_pid)
    return actions


# ── report ────────────────────────────────────────────────────────────────────


def stream_row(s: ReplayStream, current_id: int) -> dict:
    row = asdict(s)
    row['first_seen'] = s.first_seen.isoformat(sep=' ', timespec='seconds') if s.first_seen else None
    row['last_seen'] = s.last_seen.isoformat(sep=' ', timespec='seconds') if s.last_seen else None
    row['behind'] = current_id - s.from_id
    row['avg_seconds'] = round(s.seconds / s.timed_passes, 1) if s.timed_passes else None
    return row


def verdict(data: dict) -> list[str]:
    lines = []
    for s in data['stuck']:
        lines.append(
            f'STUCK: {s["proc"]} (pid {s["pid"]}) replayed history from event {s["from_id"]:,} '
            f'({s["behind"]:,} events behind) {s["passes"]} times in the window'
            + (f', ~{s["avg_seconds"]}s of fseventsd per pass' if s['avg_seconds'] else '')
        )
    if data['stuck']:
        lines.append(
            'Fix: fsevents-doctor.py --fix (moves the purge marker it replays from to the current event ID, '
            'then restarts it; restarting alone does not help, the new process reads the same old marker)'
        )
        lines.append(
            '     A second stuck client often shows up after the first is fixed: it was queued behind it. Rerun.'
        )
    elif data['fseventsd_cpu'] >= CPU_WARN_PCT:
        lines.append(
            'fseventsd is busy but no CacheDelete replay loop is in the log. Run `sudo -E fsevents-doctor.py` '
            "in a real terminal (sudo cannot prompt under an agent's `!`): the busy thread names the client pid."
        )
    else:
        lines.append('fseventsd looks healthy.')
    for s in data['ended']:
        lines.append(
            f'Ended: {s["proc"]} (pid {s["pid"]}) was looping until {s["last_seen"][11:]} and that process is gone. '
            'If it starts again under a new pid it shows up as STUCK.'
        )
    events = data['low_disk_events']
    if events:
        counts = Counter(e['kind'] for e in events)
        summary = ', '.join(f'{kind} x{n}' for kind, n in counts.items())
        lines.append(
            f'Trigger: deleted caught low-disk events in the window ({summary}; last {events[-1]["time"][11:]}). '
            'Each one makes CacheDelete ask services to purge, and every request starts a replay. '
            f'{data["disk_free_gib"]:.1f} GiB free now; free space with mac-dev-cleanup / dev-space.'
        )
    elif data['disk_free_gib'] < LOW_DISK_GIB:
        lines.append(
            f'Disk: only {data["disk_free_gib"]:.1f} GiB free. Below the low-disk threshold (VQ_NEARLOWDISK, '
            '~11.8 GB on a 500 GB volume) CacheDelete asks services to purge, and every request starts a replay.'
        )
    return lines


def print_report(data: dict) -> None:
    print(
        f'fseventsd  pid {data["fseventsd_pid"]}  CPU {data["fseventsd_cpu"]:.1f}%  '
        f'permission checks {data["permission_checks_per_sec"]:.0f}/s  current event id {data["current_event_id"]:,}'
    )
    print(f'data volume free {data["disk_free_gib"]:.1f} GiB')
    events = data['low_disk_events']
    if events:
        shown = ', '.join(f'{e["kind"]} {e["time"][11:]}' for e in events[-8:])
        print(f'low-disk events ({len(events)}): {"... " if len(events) > 8 else ""}{shown}')
    print(f'\nCacheDelete history replays, last {data["log_minutes"]} min:')
    if not data['replay_streams']:
        print('  none')
    stuck_keys = {(s['pid'], s['from_id']) for s in data['stuck']}
    ended_keys = {(s['pid'], s['from_id']) for s in data['ended']}
    for s in sorted(data['replay_streams'], key=lambda s: -s['behind']):
        key = (s['pid'], s['from_id'])
        flag = '  STUCK' if key in stuck_keys else '  ENDED (process gone)' if key in ended_keys else ''
        avg = f'{s["avg_seconds"]}s' if s['avg_seconds'] is not None else '-'
        print(
            f'  {s["proc"][:28]:28} {s["pid"]:>6}  from {s["from_id"]:>13,}  behind {s["behind"]:>13,}  '
            f'passes {s["passes"]:>4}  avg {avg:>7}  last {s["last_seen"][11:]}{flag}'
        )
    if data['hidden_streams']:
        print(f'  (+{data["hidden_streams"]} streams that start near now and moved on: normal)')
    sample = data['sample']
    print('\nfseventsd threads (sample):')
    if 'skipped' in sample:
        print(f'  skipped: {sample["skipped"]}')
    for t in sample.get('threads', []):
        replay = '  history replay' if t['replaying_history'] else ''
        print(f'  {t["busy"]:>6} busy  {t["label"]}  {t["client"]}{replay}')
    if data.get('fix'):
        print('\nfix:')
        for a in data['fix']:
            print(f'  {a}')
    print('\nVerdict:')
    for line in verdict(data):
        print(f'  {line}')


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--log-minutes', type=int, default=60, help='how far back to read replay logs (default 60)')
    ap.add_argument('--rate-seconds', type=int, default=30, help='window for the permission-check rate (default 30)')
    ap.add_argument('--sample-seconds', type=int, default=3, help='sample length when run as root (default 3)')
    ap.add_argument(
        '--fix',
        action='store_true',
        help='for stuck clients that are system services of yours: advance their purge markers, then restart them',
    )
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    pid = fseventsd_pid()
    current_id = current_event_id()
    log_text = replay_log(args.log_minutes)
    streams = parse_replay_log(log_text)
    stuck, ended = split_alive(find_stuck(streams, current_id, datetime.now()), lambda p: proc_info(p)[1])
    shown = interesting(streams, current_id)
    data = {
        'fseventsd_pid': pid,
        'fseventsd_cpu': cpu_of(pid),
        'permission_checks_per_sec': permission_check_rate(args.rate_seconds),
        'current_event_id': current_id,
        'disk_free_gib': shutil.disk_usage(DATA_VOLUME).free / 2**30,
        'low_disk_events': [
            {'kind': e.kind, 'time': e.time.isoformat(sep=' ', timespec='seconds')}
            for e in parse_low_disk_events(log_text)
        ],
        'log_minutes': args.log_minutes,
        'replay_streams': [stream_row(s, current_id) for s in shown],
        'hidden_streams': len(streams) - len(shown),
        'stuck': [stream_row(s, current_id) for s in stuck],
        'ended': [stream_row(s, current_id) for s in ended],
        'sample': sample_fseventsd(pid, args.sample_seconds),
    }
    if args.fix and stuck:
        data['fix'] = fix_stuck(stuck, pid)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print_report(data)
    return 1 if stuck or data['fseventsd_cpu'] >= CPU_WARN_PCT else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, subprocess.SubprocessError) as e:
        print(f'fsevents-doctor: {e}', file=sys.stderr)
        sys.exit(2)
