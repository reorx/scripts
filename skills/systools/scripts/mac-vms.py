#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""mac-vms: list the virtual machines running on this Mac through Virtualization.framework,
and stop them.

Every VM started with Apple's Virtualization.framework runs in its own XPC service
process, `com.apple.Virtualization.VirtualMachine`. That includes the lightweight Linux
VM behind each container of agentc's apple-container runtime (one VM per agent
session), as well as Lima/colima (vz), Tart, UTM in Apple mode and Docker Desktop's VM.
`ps` shows the service with launchd as its parent, so the program that started it is
not visible there. It is found here through launchd: an XPC service instance runs in its
client's PID domain, and `launchctl print pid/<client>` lists it with its pid.

For each VM it reports: age, CPU, memory footprint, the owner and the owner's parent
chain (which terminal or multiplexer it lives in), the host folders the VM has open (the
shares, i.e. the project), and its disk images. A disk image that has been deleted
while the VM still holds it open keeps its space until the VM stops.

`stop` sends SIGTERM to the owner first, so it can shut its VM down cleanly, then to the
VM process if it is still running after the timeout. It never sends SIGKILL. A VM whose
owner is an .app, or whose owner runs several VMs, is left alone unless `--vm-only`
(SIGTERM to that one VM process only). Processes of other users are never touched.

Usage:
  mac-vms.py [--json]
  mac-vms.py stop <vm-or-owner-pid>... [--vm-only] [--dry-run] [--timeout 30]
  mac-vms.py stop --all [--dry-run]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

VM_EXE_SUFFIX = 'com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine'
XPC_MARK = '.xpc/Contents/MacOS/'
APP_MARK = '.app/Contents/MacOS/'
SYSTEM_DIRS = ('/System/', '/usr/', '/dev/', '/Library/', '/private/var/db/', '/bin/', '/sbin/')
DISK_SUFFIXES = ('.ext4', '.img', '.raw', '.asif', '.qcow2', '.iso', '.dmg', '.vmdk', '.sparseimage')
KERNEL_PREFIXES = ('vmlinux', 'vmlinuz', 'kernel', 'Image')
LSTART_FORMAT = '%a %b %d %H:%M:%S %Y'
SERVICE_LINE = re.compile(r'^\s*(\d+)\s+(?:-|-?\d+)\s+(\S+)\s*$')
STOP_TIMEOUT = 30.0


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    uid: int
    cpu: float
    started: datetime
    tty: str
    command: str


@dataclass(frozen=True)
class OpenFile:
    type: str | None
    size: int | None
    links: int | None
    name: str


@dataclass
class VM:
    proc: Proc
    owner: Proc | None
    chain: list[Proc]
    footprint: int | None
    service: str | None
    shares: list[str] = field(default_factory=list)
    disks: list[OpenFile] = field(default_factory=list)


@dataclass(frozen=True)
class Plan:
    vm_pid: int
    action: str  # 'term-owner' | 'term-vm' | 'skip'
    target: int | None
    reason: str


# ---------- pure logic ----------


def parse_ps(text: str) -> list[Proc]:
    """Lines of `ps -ww -o pid=,ppid=,uid=,%cpu=,lstart=,tty=,command=`."""
    procs = []
    for line in text.splitlines():
        parts = line.split(None, 10)
        if len(parts) < 11:
            continue
        pid, ppid, uid, cpu, *lstart, tty, command = parts
        started = datetime.strptime(' '.join(lstart), LSTART_FORMAT)
        procs.append(Proc(int(pid), int(ppid), int(uid), float(cpu), started, tty, command))
    return procs


def is_vm(p: Proc) -> bool:
    return p.command.split(' ', 1)[0].endswith(VM_EXE_SUFFIX)


def owner_candidates(vm: Proc, procs: list[Proc], uid: int) -> list[Proc]:
    """Processes that could have started this VM, closest start time first.

    The client exists before its XPC service, and runs as the same user.
    """
    cands = [
        p
        for p in procs
        if p.pid > 1 and p.pid != vm.pid and p.uid == uid and p.started <= vm.started and XPC_MARK not in p.command
    ]
    return sorted(cands, key=lambda p: (p.started, p.pid), reverse=True)


def xpc_instances(text: str) -> dict[int, str]:
    """Running service instances in the `services = {` block of `launchctl print pid/<pid>`."""
    found = {}
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not inside:
            inside = stripped == 'services = {'
            continue
        if stripped == '}':
            break
        m = SERVICE_LINE.match(line)
        if m and int(m.group(1)) > 0:
            found[int(m.group(1))] = m.group(2)
    return found


def find_owner(vm: Proc, procs: list[Proc], uid: int, print_domain) -> tuple[Proc | None, str | None]:
    for cand in owner_candidates(vm, procs, uid):
        service = xpc_instances(print_domain(cand.pid)).get(vm.pid)
        if service:
            return cand, service
    return None, None


def ancestry(pid: int, procs: list[Proc]) -> list[Proc]:
    """The process and its parents, up to (not including) launchd."""
    table = {p.pid: p for p in procs}
    chain: list[Proc] = []
    seen: set[int] = set()
    while pid > 1 and pid in table and pid not in seen:
        seen.add(pid)
        chain.append(table[pid])
        pid = table[pid].ppid
    return chain


def parse_lsof(text: str) -> list[OpenFile]:
    """Output of `lsof -a -p <pid> +L -F tskn`."""
    files = []
    ftype = size = links = None
    for line in text.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag in 'pf':
            ftype = size = links = None
        elif tag == 't':
            ftype = value
        elif tag == 's':
            size = int(value)
        elif tag == 'k':
            links = int(value)
        elif tag == 'n':
            files.append(OpenFile(ftype, size, links, value))
    return files


def top_folders(dirs: list[str]) -> list[str]:
    """Drop every folder that sits inside another one in the list."""
    top: list[str] = []
    for d in sorted(set(dirs)):
        if not any(d.startswith(t + '/') for t in top):
            top.append(d)
    return top


def shares_of(files: list[OpenFile]) -> list[str]:
    """Host folders the VM has open, collapsed to the topmost ones (the share roots).

    virtiofs keeps a descriptor on every folder the guest has walked into.
    """
    return top_folders(
        [f.name for f in files if f.type == 'DIR' and f.name != '/' and not (f.name + '/').startswith(SYSTEM_DIRS)]
    )


def disks_of(files: list[OpenFile]) -> list[OpenFile]:
    disks: dict[str, OpenFile] = {}
    for f in files:
        base = Path(f.name).name
        if f.type == 'REG' and (base.endswith(DISK_SUFFIXES) or base.startswith(KERNEL_PREFIXES)):
            disks.setdefault(f.name, f)
    return list(disks.values())


def plan_stop(vm: VM, vms: list[VM], uid: int, vm_only: bool) -> Plan:
    pid = vm.proc.pid
    if vm.proc.uid != uid:
        return Plan(pid, 'skip', None, f'runs as uid {vm.proc.uid}, not you')
    if vm_only or vm.owner is None:
        reason = 'asked for the VM process only' if vm_only else 'no owner process found'
        return Plan(pid, 'term-vm', pid, reason)
    owner = vm.owner
    if APP_MARK in owner.command:
        return Plan(pid, 'skip', None, f'owned by an app ({app_name(owner.command)}); stop it there, or use --vm-only')
    siblings = [v for v in vms if v.owner and v.owner.pid == owner.pid]
    if len(siblings) > 1:
        return Plan(
            pid, 'skip', None, f'owner {owner.pid} runs {len(siblings)} VMs; stopping it stops all, use --vm-only'
        )
    return Plan(pid, 'term-owner', owner.pid, f'SIGTERM owner {owner.pid}, then the VM if still up')


def wait_gone(pid: int, alive, sleep, timeout: float, poll: float) -> tuple[bool, float]:
    waited = 0.0
    while waited < timeout:
        if not alive(pid):
            return True, waited
        sleep(poll)
        waited += poll
    return not alive(pid), waited


def execute(plan: Plan, *, kill, alive, sleep, timeout: float = STOP_TIMEOUT, poll: float = 0.2) -> dict:
    result = {'vm': plan.vm_pid, 'action': plan.action, 'reason': plan.reason, 'signals': [], 'stopped': False}
    if plan.action == 'skip':
        return result
    waited = 0.0
    if plan.action == 'term-owner' and alive(plan.target):
        kill(plan.target, signal.SIGTERM)
        result['signals'].append(f'SIGTERM {plan.target} (owner)')
        gone, waited = wait_gone(plan.vm_pid, alive, sleep, timeout, poll)
        if gone:
            result.update(stopped=True, waited_s=waited)
            return result
    if alive(plan.vm_pid):
        kill(plan.vm_pid, signal.SIGTERM)
        result['signals'].append(f'SIGTERM {plan.vm_pid} (VM)')
    gone, more = wait_gone(plan.vm_pid, alive, sleep, timeout, poll)
    result.update(stopped=gone, waited_s=waited + more)
    return result


def select(vms: list[VM], pids: list[int], all_: bool) -> tuple[list[VM], list[int]]:
    if all_:
        return list(vms), []
    chosen: list[VM] = []
    unknown: list[int] = []
    for pid in pids:
        hits = [v for v in vms if v.proc.pid == pid or (v.owner and v.owner.pid == pid)]
        if not hits:
            unknown.append(pid)
        chosen.extend(v for v in hits if v not in chosen)
    return chosen, unknown


def app_name(command: str) -> str:
    head = command.split(APP_MARK, 1)[0]
    return Path(head).name.removesuffix('.app')


def human_bytes(n: int | None) -> str:
    if n is None:
        return '?'
    if n >= 2**30:
        return f'{n / 2**30:.1f} GiB'
    return f'{n / 2**20:.0f} MiB'


def human_age(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if days:
        return f'{days}d{hours}h'
    if hours:
        return f'{hours}h{mins:02d}m'
    return f'{mins}m'


def short(command: str, width: int = 60) -> str:
    return command if len(command) <= width else command[: width - 1] + '…'


def proc_dict(p: Proc) -> dict:
    return {'pid': p.pid, 'tty': p.tty, 'started': p.started.isoformat(), 'command': p.command}


def vm_row(vm: VM, vms: list[VM], uid: int, now: datetime) -> dict:
    plan = plan_stop(vm, vms, uid, vm_only=False)
    stop = f'{plan.action} {plan.target}' if plan.target else f'{plan.action}: {plan.reason}'
    deleted = sum(d.size or 0 for d in vm.disks if d.links == 0)
    return {
        'pid': vm.proc.pid,
        'started': vm.proc.started.isoformat(),
        'age': human_age(now - vm.proc.started),
        'cpu': vm.proc.cpu,
        'footprint': vm.footprint,
        'service': vm.service,
        'owner': proc_dict(vm.owner) if vm.owner else None,
        'owner_chain': [proc_dict(p) for p in vm.chain[1:]],
        'shares': vm.shares,
        'disks': [{'path': d.name, 'size': d.size, 'deleted': d.links == 0} for d in vm.disks],
        'deleted_disk_bytes': deleted,
        'stop': stop,
    }


# ---------- collection (side effects) ----------


def run(cmd: list[str], timeout: int = 30) -> str:
    env = {**os.environ, 'LC_ALL': 'C'}
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env).stdout


def snapshot() -> list[Proc]:
    return parse_ps(run(['ps', '-axww', '-o', 'pid=,ppid=,uid=,%cpu=,lstart=,tty=,command=']))


def print_domain(pid: int) -> str:
    return run(['launchctl', 'print', f'pid/{pid}'], timeout=10)


def open_files(pid: int) -> list[OpenFile]:
    return parse_lsof(run(['lsof', '-a', '-p', str(pid), '+L', '-F', 'tskn']))


def footprint(pid: int) -> int | None:
    """phys_footprint from proc_pid_rusage(RUSAGE_INFO_V0): what Activity Monitor calls Memory."""
    libproc = ctypes.CDLL('/usr/lib/libproc.dylib')
    buf = (ctypes.c_uint64 * 12)()  # rusage_info_v0: 16-byte uuid, then uint64 fields
    if libproc.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(0), ctypes.byref(buf)) != 0:
        return None
    return buf[2 + 7]  # uuid = 2 words; ri_phys_footprint is the 8th uint64 after it


def pid_alive(pid: int) -> bool:
    return subprocess.run(['kill', '-0', str(pid)], capture_output=True).returncode == 0


def collect(uid: int) -> list[VM]:
    procs = snapshot()
    vms = []
    for p in (p for p in procs if is_vm(p)):
        owner, service = find_owner(p, procs, uid, print_domain)
        files = open_files(p.pid)
        vms.append(
            VM(
                proc=p,
                owner=owner,
                chain=ancestry(owner.pid, procs) if owner else [],
                footprint=footprint(p.pid),
                service=service,
                shares=shares_of(files),
                disks=disks_of(files),
            )
        )
    return vms


# ---------- output ----------


def tilde(path: str) -> str:
    home = str(Path.home())
    return '~' + path[len(home) :] if path.startswith(home + '/') else path


def print_table(rows: list[dict]) -> None:
    if not rows:
        print('No Virtualization.framework VMs running.')
        return
    total = sum(r['footprint'] or 0 for r in rows)
    held = sum(r['deleted_disk_bytes'] for r in rows)
    print(
        f'{len(rows)} VM(s), memory {human_bytes(total)}, deleted disk images still held {human_bytes(held)}'
        ' (apparent size; sparse images use less)'
    )
    for r in rows:
        print()
        print(
            f'VM {r["pid"]}  up {r["age"]} (since {r["started"][:16]})  cpu {r["cpu"]:.1f}%  mem {human_bytes(r["footprint"])}'
        )
        owner = r['owner']
        if owner:
            chain = ' ← '.join(f'{short(p["command"], 40)} ({p["pid"]})' for p in r['owner_chain'])
            tty = f' [{owner["tty"]}]' if owner['tty'] != '??' else ''
            print(f'  owner   {short(owner["command"])} ({owner["pid"]}){tty}' + (f'  ← {chain}' if chain else ''))
        else:
            print('  owner   not found')
        if r['shares']:
            print(f'  shares  {", ".join(tilde(s) for s in r["shares"])}')
        for d in r['disks']:
            flag = '  DELETED, space held until the VM stops' if d['deleted'] else ''
            print(f'  disk    {human_bytes(d["size"]):>9}  {tilde(d["path"])}{flag}')
        print(f'  stop    mac-vms.py stop {r["pid"]}   ({r["stop"]})')


def stop_main(args, uid: int) -> int:
    vms = collect(uid)
    chosen, unknown = select(vms, args.pids, args.all)
    for pid in unknown:
        print(f'{pid}: not a running VM or the owner of one (run mac-vms.py to list them)', file=sys.stderr)
    if unknown or not chosen:
        if not chosen and not unknown:
            print('No VM selected: give VM or owner pids, or --all.', file=sys.stderr)
        return 2
    ok = True
    for vm in chosen:
        plan = plan_stop(vm, vms, uid, vm_only=args.vm_only)
        what = f'{plan.action} {plan.target}' if plan.target else plan.action
        print(f'VM {vm.proc.pid}: {what} — {plan.reason}')
        if args.dry_run:
            ok = ok and plan.action != 'skip'
            continue
        res = execute(plan, kill=os.kill, alive=pid_alive, sleep=time.sleep, timeout=args.timeout)
        for s in res['signals']:
            print(f'  sent {s}')
        if plan.action != 'skip':
            state = 'stopped' if res['stopped'] else f'STILL RUNNING after {res["waited_s"]:.0f}s (no SIGKILL sent)'
            print(f'  {state}')
        ok = ok and res['stopped']
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--json', action='store_true', help='print the list as JSON')
    sub = parser.add_subparsers(dest='cmd')
    stop = sub.add_parser('stop', help='stop VMs by VM pid or owner pid')
    stop.add_argument('pids', nargs='*', type=int)
    stop.add_argument('--all', action='store_true', help='every VM of yours')
    stop.add_argument('--vm-only', action='store_true', help='SIGTERM the VM process only, not its owner')
    stop.add_argument('--dry-run', action='store_true', help='show what would be sent, send nothing')
    stop.add_argument('--timeout', type=float, default=STOP_TIMEOUT, help='seconds to wait per step (default 30)')
    args = parser.parse_args()
    uid = os.getuid()
    if args.cmd == 'stop':
        return stop_main(args, uid)
    vms = collect(uid)
    rows = [vm_row(v, vms, uid, datetime.now()) for v in vms]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        print_table(rows)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (subprocess.SubprocessError, OSError) as exc:
        print(f'mac-vms: {exc}', file=sys.stderr)
        sys.exit(2)
