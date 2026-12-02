#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Behavior tests: uv run test_mac_vms.py.

The ps, launchctl and lsof text below is in the format captured on this machine
(macOS 26, 2026-12-02) from the VM agentc started for `agentc -c agy`: the
Virtualization.framework XPC service 19669, owned by agentc 19668, which runs in a zsh
under the herdr server. The end-to-end tests run the real script read-only.
"""

import importlib.machinery
import importlib.util
import json
import random
import signal
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).with_name('mac-vms.py')
LOADER = importlib.machinery.SourceFileLoader('mac_vms', str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
mv = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mv
LOADER.exec_module(mv)

VM_EXE = (
    '/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/'
    'com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine'
)
UID = 501
NOW = datetime(2026, 12, 2, 9, 34, 0)


def ps_line(p) -> str:
    """Render a Proc the way `ps -ww -o pid=,ppid=,uid=,%cpu=,lstart=,tty=,command=` does."""
    lstart = p.started.strftime('%a %b %e %H:%M:%S %Y')
    return f'{p.pid:>5} {p.ppid:>5} {p.uid:>5} {p.cpu:>5.1f} {lstart}     {p.tty:<8} {p.command}'


PS_TEXT = '\n'.join(
    [
        '    1     0     0   0.6 Tue Nov 17 16:19:08 2026     ??       /sbin/launchd',
        ' 4469     1   501   3.1 Tue Nov 17 17:17:37 2026     ??       /Users/reorx/.local/bin/herdr server',
        f'19669     1   501   0.2 Fri Nov 27 22:04:12 2026     ??       {VM_EXE}',
        '19409  4469   501   0.0 Fri Nov 27 22:04:04 2026     ttys027  -zsh',
        '19668 19409   501   0.0 Fri Nov 27 22:04:12 2026     ttys027  agentc -c agy',
        '52511     1   501   0.0 Wed Dec  2 09:31:56 2026     ??       /usr/libexec/xpcproxy',
        '  276     1     0   5.5 Tue Nov 17 16:19:21 2026     ??       /usr/libexec/syspolicyd',
        (
            '30001     1   501   0.0 Fri Nov 27 22:04:13 2026     ??       /System/Library/Frameworks/'
            'Virtualization.framework/Versions/A/XPCServices/com.apple.Virtualization.PluginLoader.xpc/'
            'Contents/MacOS/com.apple.Virtualization.PluginLoader'
        ),
    ]
)

# `launchctl print pid/19668`, trimmed to the blocks around `services`.
LAUNCHCTL_AGENTC = """pid/19668 = {
\ttype = pid
\thandle = 19668
\tactive count = 4
\toriginator = /Users/reorx/.agentc/bin
\tcreator = agentc[19668]
\tenvironment = {
\t\tLANG => en_US.UTF-8
\t}

\tservices = {
\t\t       0      - \tcom.apple.Virtualization.VirtualMachine
\t\t   19669      - \tcom.apple.Virtualization.VirtualMachine.D4F4C462-C704-4DBE-B75D-050BF14FCA49
\t\t       0      - \tcom.apple.diskimagescontroller
\t}

\tservice stubs = {
\t\tcom.apple.StreamingUnzipService
\t}
}
"""

LAUNCHCTL_EMPTY = """pid/19409 = {
\ttype = pid
\tservices = {
\t}
}
"""


def lsof_record(t: str, size: int | None, links: int | None, name: str) -> str:
    lines = [f't{t}']
    if size is not None:
        lines.append(f's{size}')
    if links is not None:
        lines.append(f'k{links}')
    lines.append(f'n{name}')
    return '\n'.join(lines)


LSOF_TEXT = '\n'.join(
    [
        'p19669',
        'fcwd',
        lsof_record('DIR', 640, 22, '/'),
        'ftxt',
        lsof_record('REG', 248576, 1, VM_EXE),
        'f3',
        lsof_record(
            'REG',
            30564864,
            0,
            '/Users/reorx/Library/Application Support/sb.lao.agentc/kernels/vmlinux-6.18.56-208-debug',
        ),
        'f5',
        lsof_record(
            'REG',
            536870912,
            0,
            '/Users/reorx/Library/Application Support/sb.lao.agentc/imagestore/initfs-cache/37d3.ext4',
        ),
        'f6',
        lsof_record(
            'REG',
            8589934592,
            0,
            '/Users/reorx/Library/Application Support/sb.lao.agentc/imagestore/containers/1550/rootfs.ext4',
        ),
        'f9',
        lsof_record('DIR', 576, 18, '/Users/reorx/Code/zack-fair'),
        'f10',
        lsof_record('DIR', 576, 18, '/Users/reorx/Code/zack-fair'),
        'f11',
        lsof_record('DIR', 96, 3, '/Users/reorx/.agentc/profiles/default/home'),
        'f12',
        lsof_record('DIR', 96, 3, '/private/tmp/agentc-6ff643f6'),
        'f13',
        lsof_record('REG', 0, 0, '/Users/reorx/.agentc/profiles/default/home/.gemini/x.db-wal'),
        'f14',
        't0',
        'nunix ->0xf9726f1db4016871',
        'f15',
        lsof_record('DIR', 1280, 40, '/System/Library/Frameworks'),
        # virtiofs keeps a descriptor on every folder the guest has walked into
        'f16',
        lsof_record('DIR', 320, 9, '/Users/reorx/Code/zack-fair/.git/objects/0e'),
        'f17',
        lsof_record('DIR', 320, 9, '/Users/reorx/.agentc/profiles/default/home/.gemini/antigravity-cli'),
        'f18',
        lsof_record('DIR', 320, 9, '/Users/reorx/Code/zack-fair-2'),
    ]
)


def procs():
    return mv.parse_ps(PS_TEXT)


def by_pid(pid):
    return next(p for p in procs() if p.pid == pid)


def make_vm(pid=19669, owner_pid=19668, uid=UID, owner_cmd='agentc -c agy'):
    vm_proc = mv.Proc(pid, 1, uid, 0.2, datetime(2026, 11, 27, 22, 4, 12), '??', VM_EXE)
    owner = None
    if owner_pid is not None:
        owner = mv.Proc(owner_pid, 19409, uid, 0.0, datetime(2026, 11, 27, 22, 4, 12), 'ttys027', owner_cmd)
    return mv.VM(
        proc=vm_proc,
        owner=owner,
        chain=[owner] if owner else [],
        footprint=632 * 2**20,
        service='com.apple.Virtualization.VirtualMachine.D4F4',
        shares=[],
        disks=[],
    )


class ParsePs(unittest.TestCase):
    def test_reads_the_captured_lines(self):
        agentc = by_pid(19668)
        self.assertEqual(agentc.ppid, 19409)
        self.assertEqual(agentc.uid, 501)
        self.assertEqual(agentc.tty, 'ttys027')
        self.assertEqual(agentc.command, 'agentc -c agy')
        self.assertEqual(agentc.started, datetime(2026, 11, 27, 22, 4, 12))

    def test_space_padded_day_and_spaces_in_command(self):
        self.assertEqual(by_pid(52511).started, datetime(2026, 12, 2, 9, 31, 56))
        self.assertEqual(by_pid(4469).command, '/Users/reorx/.local/bin/herdr server')

    def test_blank_lines_are_ignored(self):
        self.assertEqual(len(mv.parse_ps('\n' + PS_TEXT + '\n\n')), len(procs()))

    def test_round_trip_property(self):
        rng = random.Random(20261202)
        words = ['agentc', '-c', 'agy', '/usr/bin/x', 'with space', '--flag=1', 'a(b)', '中文']
        for _ in range(300):
            p = mv.Proc(
                pid=rng.randint(1, 99999),
                ppid=rng.randint(0, 99999),
                uid=rng.choice([0, 501, 88]),
                cpu=round(rng.uniform(0, 400), 1),
                started=datetime(
                    2026,
                    rng.randint(1, 12),
                    rng.randint(1, 28),
                    rng.randint(0, 23),
                    rng.randint(0, 59),
                    rng.randint(0, 59),
                ),
                tty=rng.choice(['??', 'ttys027', 'ttys1']),
                command=' '.join(rng.choice(words) for _ in range(rng.randint(1, 5))),
            )
            self.assertEqual(mv.parse_ps(ps_line(p)), [p])


class FindVms(unittest.TestCase):
    def test_only_the_virtual_machine_service_counts(self):
        self.assertEqual([p.pid for p in procs() if mv.is_vm(p)], [19669])


class XpcInstances(unittest.TestCase):
    def test_running_instances_in_the_services_block(self):
        self.assertEqual(
            mv.xpc_instances(LAUNCHCTL_AGENTC),
            {19669: 'com.apple.Virtualization.VirtualMachine.D4F4C462-C704-4DBE-B75D-050BF14FCA49'},
        )

    def test_no_services(self):
        self.assertEqual(mv.xpc_instances(LAUNCHCTL_EMPTY), {})
        self.assertEqual(mv.xpc_instances('Could not find domain for pid: 99999\n'), {})


class FindOwner(unittest.TestCase):
    def test_candidates_started_no_later_than_the_vm_closest_first(self):
        vm = by_pid(19669)
        cands = [p.pid for p in mv.owner_candidates(vm, procs(), UID)]
        # same uid, not launchd, not the VM, not other XPC services, not started after the VM
        self.assertEqual(cands, [19668, 19409, 4469])

    def test_owner_is_the_process_whose_domain_lists_the_vm(self):
        asked = []

        def print_domain(pid):
            asked.append(pid)
            return LAUNCHCTL_AGENTC if pid == 19668 else LAUNCHCTL_EMPTY

        owner, service = mv.find_owner(by_pid(19669), procs(), UID, print_domain)
        self.assertEqual(owner.pid, 19668)
        self.assertTrue(service.startswith('com.apple.Virtualization.VirtualMachine.'))
        self.assertEqual(asked, [19668])  # closest-first, stops at the first match

    def test_no_owner(self):
        owner, service = mv.find_owner(by_pid(19669), procs(), UID, lambda pid: LAUNCHCTL_EMPTY)
        self.assertIsNone(owner)
        self.assertIsNone(service)


class Ancestry(unittest.TestCase):
    def test_chain_up_to_launchd(self):
        self.assertEqual([p.pid for p in mv.ancestry(19668, procs())], [19668, 19409, 4469])

    def test_property_terminates_and_links_parents(self):
        rng = random.Random(20261202)
        t0 = datetime(2026, 12, 1)
        for _ in range(200):
            n = rng.randint(1, 30)
            pids = rng.sample(range(2, 1000), n)
            ps = [mv.Proc(pid, rng.choice(pids + [0, 1, 5000]), UID, 0.0, t0, '??', 'x') for pid in pids]
            start = rng.choice(pids)
            chain = mv.ancestry(start, ps)
            self.assertEqual(chain[0].pid, start)
            self.assertEqual(len({p.pid for p in chain}), len(chain))  # no repeats, so cycles end
            for child, parent in zip(chain, chain[1:]):
                self.assertEqual(child.ppid, parent.pid)
            self.assertNotIn(1, [p.pid for p in chain])


class Lsof(unittest.TestCase):
    def test_shares_are_top_host_folders_outside_the_system(self):
        files = mv.parse_lsof(LSOF_TEXT)
        self.assertEqual(
            mv.shares_of(files),
            [
                '/Users/reorx/.agentc/profiles/default/home',
                '/Users/reorx/Code/zack-fair',
                '/Users/reorx/Code/zack-fair-2',  # a sibling with a common prefix is not nested
                '/private/tmp/agentc-6ff643f6',
            ],
        )

    def test_top_folders_property(self):
        rng = random.Random(20261202)
        parts = ['a', 'b', 'ab', 'a b', 'c']
        for _ in range(300):
            dirs = [
                '/' + '/'.join(rng.choice(parts) for _ in range(rng.randint(1, 4))) for _ in range(rng.randint(0, 12))
            ]
            top = mv.top_folders(dirs)
            self.assertEqual(top, sorted(set(top)))
            for d in dirs:  # every folder is a result or under one
                self.assertTrue(any(d == t or d.startswith(t + '/') for t in top), (d, top))
            for t in top:  # no result is under another, and every result was given
                self.assertIn(t, dirs)
                self.assertFalse(any(t.startswith(o + '/') for o in top if o != t))

    def test_disks_are_images_and_kernels_with_deleted_flag(self):
        disks = mv.disks_of(mv.parse_lsof(LSOF_TEXT))
        self.assertEqual(
            [(Path(d.name).name, d.size, d.links) for d in disks],
            [('vmlinux-6.18.56-208-debug', 30564864, 0), ('37d3.ext4', 536870912, 0), ('rootfs.ext4', 8589934592, 0)],
        )

    def test_round_trip_property(self):
        rng = random.Random(20261202)
        for _ in range(200):
            files = [
                mv.OpenFile(
                    type=rng.choice(['REG', 'DIR', 'CHR']),
                    size=rng.choice([None, 0, rng.randint(1, 2**34)]),
                    links=rng.choice([None, 0, 1, 18]),
                    name='/' + '/'.join(rng.choice(['a b', 'x', 'Code', 'r.ext4']) for _ in range(rng.randint(1, 4))),
                )
                for _ in range(rng.randint(0, 8))
            ]
            text = '\n'.join(
                ['p1'] + [f'f{i}\n' + lsof_record(f.type, f.size, f.links, f.name) for i, f in enumerate(files)]
            )
            self.assertEqual(mv.parse_lsof(text), files)


class PlanStop(unittest.TestCase):
    def test_cli_owner_is_asked_to_stop_first(self):
        vm = make_vm()
        plan = mv.plan_stop(vm, [vm], UID, vm_only=False)
        self.assertEqual((plan.action, plan.target), ('term-owner', 19668))

    def test_no_owner_means_the_vm_itself(self):
        vm = make_vm(owner_pid=None)
        plan = mv.plan_stop(vm, [vm], UID, vm_only=False)
        self.assertEqual((plan.action, plan.target), ('term-vm', 19669))

    def test_app_owner_is_left_alone_unless_vm_only(self):
        vm = make_vm(owner_cmd='/Applications/UTM.app/Contents/MacOS/UTM')
        plan = mv.plan_stop(vm, [vm], UID, vm_only=False)
        self.assertEqual(plan.action, 'skip')
        self.assertIn('--vm-only', plan.reason)
        self.assertEqual(mv.plan_stop(vm, [vm], UID, vm_only=True).action, 'term-vm')

    def test_owner_of_several_vms_is_left_alone(self):
        a, b = make_vm(19669), make_vm(19700)
        plan = mv.plan_stop(a, [a, b], UID, vm_only=False)
        self.assertEqual(plan.action, 'skip')
        self.assertIn('2 VMs', plan.reason)

    def test_other_users_vm_is_never_touched(self):
        vm = make_vm(uid=0)
        self.assertEqual(mv.plan_stop(vm, [vm], UID, vm_only=True).action, 'skip')


class Execute(unittest.TestCase):
    def fake(self, alive_pids, on_kill=None):
        calls = []
        alive = set(alive_pids)

        def kill(pid, sig):
            calls.append(('kill', pid, sig))
            if on_kill:
                on_kill(pid, alive)

        def sleep(s):
            calls.append(('sleep', s))

        return calls, alive, kill, (lambda pid: pid in alive), sleep

    def test_owner_exit_takes_the_vm_down(self):
        def on_kill(pid, alive):
            alive.discard(pid)
            alive.discard(19669)

        calls, alive, kill, is_alive, sleep = self.fake({19668, 19669}, on_kill)
        res = mv.execute(mv.Plan(19669, 'term-owner', 19668, ''), kill=kill, alive=is_alive, sleep=sleep)
        self.assertTrue(res['stopped'])
        self.assertEqual([c for c in calls if c[0] == 'kill'], [('kill', 19668, signal.SIGTERM)])

    def test_lingering_vm_gets_its_own_sigterm_after_the_timeout(self):
        def on_kill(pid, alive):
            if pid == 19669:
                alive.discard(19669)
            alive.discard(pid)

        calls, alive, kill, is_alive, sleep = self.fake({19668, 19669}, on_kill)
        res = mv.execute(
            mv.Plan(19669, 'term-owner', 19668, ''), kill=kill, alive=is_alive, sleep=sleep, timeout=1.0, poll=0.25
        )
        self.assertTrue(res['stopped'])
        kills = [c for c in calls if c[0] == 'kill']
        self.assertEqual(kills, [('kill', 19668, signal.SIGTERM), ('kill', 19669, signal.SIGTERM)])
        self.assertEqual(sum(c[1] for c in calls[: calls.index(kills[1])] if c[0] == 'sleep'), 1.0)

    def test_vm_that_never_exits_is_reported_not_killed(self):
        calls, alive, kill, is_alive, sleep = self.fake({19669})
        res = mv.execute(
            mv.Plan(19669, 'term-vm', 19669, ''), kill=kill, alive=is_alive, sleep=sleep, timeout=0.5, poll=0.25
        )
        self.assertFalse(res['stopped'])
        self.assertEqual([c for c in calls if c[0] == 'kill'], [('kill', 19669, signal.SIGTERM)])
        self.assertNotIn(signal.SIGKILL, [c[2] for c in calls if c[0] == 'kill'])

    def test_owner_already_gone_goes_straight_to_the_vm(self):
        def on_kill(pid, alive):
            alive.discard(pid)

        calls, alive, kill, is_alive, sleep = self.fake({19669}, on_kill)
        res = mv.execute(
            mv.Plan(19669, 'term-owner', 19668, ''), kill=kill, alive=is_alive, sleep=sleep, timeout=0.5, poll=0.25
        )
        self.assertTrue(res['stopped'])
        self.assertEqual([c for c in calls if c[0] == 'kill'], [('kill', 19669, signal.SIGTERM)])

    def test_skip_sends_nothing(self):
        calls, alive, kill, is_alive, sleep = self.fake({19669})
        res = mv.execute(mv.Plan(19669, 'skip', None, 'why'), kill=kill, alive=is_alive, sleep=sleep)
        self.assertFalse(res['stopped'])
        self.assertEqual(calls, [])


class Select(unittest.TestCase):
    def test_by_vm_pid_owner_pid_or_all(self):
        a, b = make_vm(19669, 19668), make_vm(19700, None)
        self.assertEqual(mv.select([a, b], [19668], all_=False), ([a], []))
        self.assertEqual(mv.select([a, b], [19700, 42], all_=False), ([b], [42]))
        self.assertEqual(mv.select([a, b], [], all_=True), ([a, b], []))


class Render(unittest.TestCase):
    def test_row_names_owner_chain_and_deleted_disks(self):
        vm = make_vm()
        vm.disks = [mv.OpenFile('REG', 8 * 2**30, 0, '/x/rootfs.ext4')]
        vm.shares = ['/Users/reorx/Code/zack-fair']
        row = mv.vm_row(vm, [vm], UID, NOW)
        self.assertEqual(row['pid'], 19669)
        self.assertEqual(row['age'], '4d11h')
        self.assertEqual(row['owner']['pid'], 19668)
        self.assertEqual(row['deleted_disk_bytes'], 8 * 2**30)
        self.assertEqual(row['stop'], 'term-owner 19668')

    def test_human_units(self):
        self.assertEqual(mv.human_bytes(632 * 2**20), '632 MiB')
        self.assertEqual(mv.human_bytes(8 * 2**30), '8.0 GiB')
        self.assertEqual(mv.human_age(timedelta(minutes=5)), '5m')
        self.assertEqual(mv.human_age(timedelta(hours=3, minutes=2)), '3h02m')


class EndToEnd(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=120)

    def test_json_list_is_read_only_and_well_formed(self):
        r = self.run_script('--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertIsInstance(rows, list)
        for row in rows:
            self.assertTrue({'pid', 'age', 'footprint', 'owner', 'shares', 'disks', 'stop'} <= row.keys())

    def test_stop_of_a_pid_that_is_not_a_vm_fails_without_signals(self):
        r = self.run_script('stop', '999999', '--dry-run')
        self.assertEqual(r.returncode, 2)
        self.assertIn('999999', r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main()
