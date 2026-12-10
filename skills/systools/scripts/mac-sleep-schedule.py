#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""mac-sleep-schedule: show the macOS wake/sleep schedule and related power settings.

Read-only. The daily schedule is the `sleep-schedule` tweak, changed only
through `mac-tweaks.py set sleep-schedule <value>` so the change is recorded
and verified. This view adds what that tweak does not show: one-off
scheduled events and the pmset settings that decide how the Mac sleeps.

Usage:
    mac-sleep-schedule.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys


RELEVANT_POWER_KEYS = {
    'sleep',
    'displaysleep',
    'disksleep',
    'standby',
    'powernap',
    'womp',
    'tcpkeepalive',
    'autorestart',
    'lowpowermode',
}
CHANGE_HINT = 'To change the daily schedule: mac-tweaks.py list, then mac-tweaks.py set sleep-schedule <value>'


def run_pmset(args: list[str]) -> str:
    return subprocess.run(['/usr/bin/pmset', *args], capture_output=True, text=True, check=True).stdout


def print_status() -> None:
    print('── Scheduled events ' + '─' * 46)
    print(run_pmset(['-g', 'sched']).rstrip() or '(no scheduled events)')

    print()
    print('── Relevant power settings ' + '─' * 39)
    for line in run_pmset(['-g']).splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0] in RELEVANT_POWER_KEYS:
            print(f'  {line.strip()}')

    print()
    print(CHANGE_HINT)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args(argv)
    try:
        print_status()
    except (OSError, subprocess.CalledProcessError) as error:
        print(f'mac-sleep-schedule.py: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
