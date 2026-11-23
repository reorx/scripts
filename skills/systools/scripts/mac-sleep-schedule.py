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

Status is read-only, including per-display sleep state via CoreGraphics.
Explanations use terminal dim styling (NO_COLOR disables it).
AFK estimates use configured timers, not a macOS sleep countdown; unbounded
assertions make the sleep time unknown. Scheduled wakes can be background-only.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta


CHANGE_HINT = 'To change the daily schedule: mac-tweaks.py list, then mac-tweaks.py set sleep-schedule <value>'
VALID_DAYS = set('MTWRFSU')

POWER_HELP = {
    'SleepDisabled': '全局禁用睡眠：1=禁用，0=允许',
    'sleep': '系统空闲休眠计时（分钟）；0=不自动休眠，仍受屏幕和进程影响',
    'displaysleep': '空闲后关闭屏幕（分钟）；0=不自动熄屏',
    'disksleep': '磁盘空闲停转计时（分钟）；0=禁用，SSD 通常不适用',
    'ttyskeepawake': '1=活跃的终端/SSH 会话可阻止空闲休眠',
    'standby': '1=支持的硬件可在睡眠一段时间后进入更省电的待机',
    'hibernatemode': '睡眠模式：0=内存保留，3=内存保留并备份到磁盘，25=写盘后断内存供电',
    'hibernatefile': '休眠内存镜像的保存位置',
    'powernap': '1=允许支持的硬件在睡眠期间执行后台任务',
    'womp': '1=允许网络魔术包唤醒（网络访问唤醒）',
    'tcpkeepalive': '1=睡眠中保持部分网络连接，可能产生后台活动',
    'networkoversleep': '睡眠时网络共享服务的呈现策略；平台相关，不建议手动更改',
    'lowpowermode': '1=低电量模式开启，0=关闭',
    'lessbright': '1=使用电池时降低屏幕亮度',
    'Sleep On Power Button': '1=允许电源按钮触发睡眠',
    'autorestart': '1=意外断电后恢复供电时自动重启',
    'lidwake': '1=打开屏幕盖时唤醒',
    'acwake': '1=电源来源改变时唤醒',
    'proximitywake': '1=允许附近同 iCloud 设备触发唤醒（硬件相关）',
    'standbydelayhigh': '电量高于阈值时，进入待机前的等待秒数',
    'standbydelaylow': '电量低于阈值时，进入待机前的等待秒数',
    'highstandbythreshold': '区分高/低电量待机延迟的电量百分比',
    'autopoweroff': '1=允许睡眠后进入更低功耗模式（硬件相关）',
    'autopoweroffdelay': '进入更低功耗模式前的等待秒数',
    'destroyfvkeyonstandby': '1=待机时销毁 FileVault 密钥，唤醒后需密码',
}
ASSERTION_HELP = {
    'PreventSystemSleep': '阻止系统睡眠',
    'PreventUserIdleSystemSleep': '阻止空闲系统休眠',
    'PreventUserIdleDisplaySleep': '阻止空闲熄屏，可能连带阻止系统休眠',
    'InternalPreventDisplaySleep': '系统内部暂缓熄屏',
    'InternalPreventSleep': '系统内部暂缓睡眠（例如后台唤醒后的短暂活动）',
    'UserIsActive': '用户活动计时；AFK 后通常自然到期',
    'BackgroundTask': '后台任务，可能延后睡眠或延长后台唤醒',
    'ApplePushServiceTask': '推送任务，可能延长后台唤醒',
    'InteractivePushServiceTask': '交互式推送任务，可能延后睡眠或延长后台唤醒',
    'SoftwareUpdateTask': '系统更新任务，可能延后睡眠',
    'ExternalMedia': '外接媒体相关请求，需结合设备状态判断',
    'NetworkClientActive': '网络客户端活动，可能延后睡眠',
}
WAKE_TYPES = {'wake', 'wakeorpoweron', 'wakepoweron'}


def run_pmset(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = ['/usr/bin/pmset', *args]
    # pmset's human-readable schedule is parsed below; keep its language stable.
    return subprocess.run(cmd, capture_output=True, text=True,
                          env={**os.environ, 'LC_ALL': 'C'}, timeout=30)


def format_sched_section(stdout: str) -> str:
    text = stdout.rstrip()
    return text if text else '没有已登记的定时事件（包括重复计划和单次事件）。'


def local_now() -> datetime:
    # pmset prints local wall-clock times without a UTC offset.
    return datetime.now()


def dim(text: str) -> str:
    if sys.stdout.isatty() and 'NO_COLOR' not in os.environ and os.environ.get('TERM') != 'dumb':
        return f'\033[2m{text}\033[0m'
    return text


def section(title: str) -> None:
    print(f'\n── {title} ' + '─' * 24)


def parse_settings(text: str) -> dict[str, dict[str, str]]:
    groups: dict[str, dict[str, str]] = {}
    current = ''
    for line in text.splitlines():
        line = line.strip()
        if line.endswith(':'):
            current = line[:-1]
            groups.setdefault(current, {})
        else:
            match = re.fullmatch(r'(.+?)\s+(-?\d+\b.*|/.*)', line)
            if match:
                groups.setdefault(current, {})[match[1]] = match[2]
    return groups


def print_settings(custom: str, live: str) -> None:
    groups = parse_settings(custom)
    live_groups = parse_settings(live)
    section('电源设置')
    for name, settings in live_groups.items():
        if name != 'Currently in use':
            for key, value in settings.items():
                print(f'  {key} = {value}  ' + dim(POWER_HELP.get(key, '未识别的系统设置；保留原值')))
    # Include live values too: they can differ from the saved profile.
    groups['Currently in use'] = live_groups.get('Currently in use', {})
    names = list(groups)
    keys = list(dict.fromkeys(key for values in groups.values() for key in values))
    width = max([22, *(len(key) for key in keys)])
    print(f'  {"设置":<{width - 2}} ' + ' | '.join(f'{name:<18}' for name in names))
    for key in keys:
        values = [groups[name].get(key, '—').split(' (', 1)[0] for name in names]
        print(f'  {key:<{width}} ' + ' | '.join(f'{value:<18}' for value in values))
        print('    ' + dim(POWER_HELP.get(key, '未识别的设置；保留原值，请以本机 man pmset 为准')))
    print(dim('  1/0 通常表示开/关；具体能力取决于硬件和 macOS。Currently in use 为当前实际生效值。'))


def parse_assertions(text: str) -> tuple[list[tuple[str, str, str, int | None]], dict[str, int]]:
    """Records are (owner, kind, reason, remaining seconds); elapsed time is not a deadline."""
    records: list[tuple[str, str, str, int | None]] = []
    summary = {}
    for line in text.splitlines():
        match = re.search(r'pid (\d+\([^)]+\)):\s+\S+\s+\S+\s+(\w+) named: "(.*)"', line)
        if match:
            records.append((match[1], match[2], match[3], None))
            continue
        timeout = re.search(r'Timeout will fire in (\d+) secs Action=TimeoutAction(?:Release|TurnOff)\b', line)
        if timeout and records:
            owner, kind, reason, _ = records[-1]
            records[-1] = (owner, kind, reason, int(timeout[1]))
        state = re.fullmatch(r'\s*(\w+)\s+([01])\s*', line)
        if state:
            summary[state[1]] = int(state[2])
    return records, summary


def print_assertions(text: str) -> None:
    section('当前睡眠阻碍与活动')
    print(text.rstrip() or '未取得 assertion 状态。')
    _, summary = parse_assertions(text)
    for kind, active in summary.items():
        print('  ' + dim(f'{kind}: {"有" if active else "无"} — {ASSERTION_HELP.get(kind, "未识别的请求类型；预估将保守处理")}'))
    print(dim('  powerd 的 “while display is on” 通常随熄屏解除；其他进程的请求可能释放或续期。'))


def read_display_states() -> list[tuple[int, bool, bool]]:
    """Read (display ID, built-in, asleep) through public CoreGraphics APIs.

    Online includes sleeping and mirrored displays; the active list does not.
    No screen capture, brightness change, or display wake is involved.
    """
    cg = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
    uint = ctypes.c_uint32
    cg.CGGetOnlineDisplayList.argtypes = [uint, ctypes.POINTER(uint), ctypes.POINTER(uint)]
    cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
    for name in ('CGDisplayIsBuiltin', 'CGDisplayIsAsleep', 'CGDisplayIsOnline'):
        function = getattr(cg, name)
        function.argtypes = [uint]
        function.restype = uint
    count = uint()
    error = cg.CGGetOnlineDisplayList(0, None, ctypes.byref(count))
    if error:
        raise OSError(f'CGGetOnlineDisplayList(count): CGError {error}')
    if not count.value:
        return []
    displays = (uint * count.value)()
    error = cg.CGGetOnlineDisplayList(len(displays), displays, ctypes.byref(count))
    if error:
        raise OSError(f'CGGetOnlineDisplayList: CGError {error}')
    result = []
    for display in displays[:count.value]:
        if not cg.CGDisplayIsOnline(display):
            raise OSError('显示器在查询期间断开，请重新运行')
        result.append((display, bool(cg.CGDisplayIsBuiltin(display)), bool(cg.CGDisplayIsAsleep(display))))
    return result


def print_display_states(displays: list[tuple[int, bool, bool]] | None) -> None:
    section('当前屏幕状态')
    if displays is None:
        print('  屏幕状态未知：显示器查询失败。')
    elif not displays:
        print('  没有在线显示器；不等同于所有屏幕已熄灭。')
    else:
        for display, builtin, asleep in displays:
            print(f'  {"内置屏" if builtin else "外接/虚拟屏"} #{display}：{"已熄屏" if asleep else "亮屏（系统报告已唤醒）"}')
    print(dim('  来源：CoreGraphics 在线显示器的睡眠状态；不是物理亮度测量。黑色画面、屏保、锁屏不等于熄屏。'))


def print_display_forecast(settings: dict[str, str], assertions: str,
                           displays: list[tuple[int, bool, bool]] | None, now: datetime) -> tuple[int, int] | None:
    if displays is None:
        print('  自动熄屏：无法预估，当前屏幕状态未知。')
        return
    if not displays:
        print('  自动熄屏：没有在线显示器，不适用。')
        return (0, 0)
    if all(asleep for _, _, asleep in displays):
        print('  自动熄屏：当前所有在线显示器均已熄屏，无需等待。')
        return (0, 0)
    records, summary = parse_assertions(assertions)
    if 'displaysleep' not in settings or not summary:
        print('  自动熄屏：无法预估，缺少计时器或 assertion 状态。')
        return
    timer = int(settings['displaysleep'].split()[0]) * 60
    if timer == 0:
        print('  自动熄屏：displaysleep=0，不会因空闲自动熄屏。')
        return
    kinds = {'PreventUserIdleDisplaySleep', 'InternalPreventDisplaySleep', 'UserIsActive'}
    blockers = []
    delay = 0
    for owner, kind, reason, remaining in records:
        if kind not in kinds:
            continue
        if remaining is None:
            blockers.append(f'{owner}: {reason}（没有已知释放期限）')
        else:
            delay = max(delay, remaining)
    for kind in kinds:
        if summary.get(kind) and not any(record[1] == kind for record in records):
            blockers.append(f'{kind} 活跃，但持有者/释放期限未知')
    if blockers:
        print('  自动熄屏：无法确定；仍有熄屏阻碍或用户活动请求：')
        for blocker in blockers:
            print(f'    • {blocker}')
        return
    low = max(timer, delay)
    # Ordinary activity deadlines fit inside a fresh idle timer. If an assertion
    # lasts longer, allow another full display timer after its release.
    high = delay + timer if delay > timer else timer
    estimate = '约' if low == high else '条件性估计约'
    when = f'{now + timedelta(seconds=low):%H:%M:%S}'
    if high != low:
        when += f'–{now + timedelta(seconds=high):%H:%M:%S}'
    print(f'  自动熄屏：{estimate} {duration_range(low, high)}后'
          f'（{when}；针对仍亮着的屏幕）。')
    print(dim('  仅按空闲计时与当前请求估算；超时续期或新的用户活动会推迟，系统休眠阻碍不一定阻止熄屏。'))
    return low, high


def parse_events(text: str, after: datetime) -> tuple[list[tuple[datetime, str, str]], bool]:
    """Expand known local pmset formats for the next two weeks; preserve unknowns in raw output."""
    events: list[tuple[datetime, str, str]] = []
    unknown = False
    day_names = {'every day': 'MTWRFSU', 'weekdays': 'MTWRF', 'weekends': 'SU'}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.endswith(':'):
            continue
        once = re.match(r'\[\d+\]\s+(\w+) at (\d{2}/\d{2}/\d{2,4} \d{2}:\d{2}:\d{2})(.*)', line)
        if once:
            fmt = '%m/%d/%Y %H:%M:%S' if len(once[2].split()[0]) == 10 else '%m/%d/%y %H:%M:%S'
            when = datetime.strptime(once[2], fmt)
            if when > after:
                events.append((when, once[1], once[3].strip()))
            continue
        repeat = re.fullmatch(r'(\w+) at (\d{1,2}:\d{2}(?::\d{2})?)(AM|PM)?\s+(.+?)(?:\s+\(.*\))?', line, re.I)
        if not repeat:
            unknown = True
            continue
        days = day_names.get(repeat[4].lower(), repeat[4].upper())
        if not days or set(days) - VALID_DAYS:
            unknown = True
            continue
        fmt = '%I:%M' if repeat[3] else '%H:%M'
        if repeat[2].count(':') == 2:
            fmt += ':%S'
        clock = datetime.strptime(repeat[2] + (repeat[3] or '').upper(), fmt + ('%p' if repeat[3] else '')).time()
        for offset in range(15):
            day = after.date() + timedelta(days=offset)
            when = datetime.combine(day, clock)
            if 'MTWRFSU'[day.weekday()] in days and when > after:
                events.append((when, repeat[1].lower(), f'重复计划 {repeat[4]}'))
    return sorted(events), unknown


def duration(seconds: float) -> str:
    if seconds < 60:
        return f'{max(0, round(seconds))} 秒'
    minutes = max(0, round(seconds / 60))
    if minutes and minutes % 60 == 0:
        return f'{minutes // 60} 小时'
    return f'{minutes} 分钟'


def duration_range(low: float, high: float) -> str:
    if round(low / 60) == round(high / 60):
        return duration(high)
    return f'{round(low / 60)}–{round(high / 60)} 分钟'


def sleep_blockers(text: str) -> tuple[list[str], int]:
    records, summary = parse_assertions(text)
    indefinite = []
    delay = 0
    for owner, kind, reason, remaining in records:
        if owner.endswith('(powerd)') and kind == 'PreventUserIdleSystemSleep' and reason == 'Powerd - Prevent sleep while display is on':
            continue
        if kind == 'UserIsActive':
            continue
        if remaining is None:
            indefinite.append(f'{owner}: {reason}')
        else:
            delay = max(delay, remaining)
    for kind, active in summary.items():
        if active and kind != 'UserIsActive' and not any(record[1] == kind for record in records):
            indefinite.append(f'{kind} 活跃，但没有可解析的持有者')
    if re.search(r'^Kernel Assertions:', text, re.M):
        indefinite.append('内核/外设 assertion 活跃')
    return indefinite, delay


def print_forecast(outputs: dict[str, str], now: datetime, failed: bool,
                   displays: list[tuple[int, bool, bool]] | None = None) -> None:
    section('从现在开始 AFK 的预估')
    print(dim('  假设从现在停止操作并从零计时、不合盖，电源和外设不变；进程不新增/续期请求。'))
    print(dim('  已累积的空闲时间可能让入睡更早；这里不读取真实空闲倒计时。时间为本机当地时间。'))
    live = parse_settings(outputs.get('live', ''))
    settings = live.get('Currently in use', {})
    display_window = print_display_forecast(settings, outputs.get('assertions', ''), displays, now)
    _, summary = parse_assertions(outputs.get('assertions', ''))
    if failed or not settings or not parse_settings(outputs.get('custom', '')) or not summary or 'Now drawing from' not in outputs.get('batt', '') or 'SleepDisabled' not in live.get('System-wide power settings', {}):
        print('  无法预估：系统查询失败或关键状态缺失；不能把未知当成没有阻碍。')
        return
    events, unknown = parse_events(outputs['sched'], now)
    if unknown:
        print('  部分计划未能解析；下面只列已识别事件，无法保证它们是最近一次。')
    sleep_event = next((event for event in events if event[1] == 'sleep'), None)
    if sleep_event:
        print(f'  下次计划休眠：{sleep_event[0]:%Y-%m-%d %H:%M:%S}（{sleep_event[2]}；可能受系统活动推迟）。')
    indefinite, delay = sleep_blockers(outputs['assertions'])
    disabled = live.get('System-wide power settings', {}).get('SleepDisabled', '0') != '0'
    sleep = int(settings['sleep'].split()[0]) if 'sleep' in settings else None
    display = int(settings['displaysleep'].split()[0]) if 'displaysleep' in settings else None
    window = None
    if disabled:
        print('  系统休眠：SleepDisabled=1，全局禁用；无法预测自动入睡时间。')
    elif sleep is None or display is None:
        print('  无法预估：缺少 sleep / displaysleep 计时设置。')
    elif indefinite:
        print('  系统休眠：无法确定；以下请求未提供释放期限：')
        for reason in indefinite:
            print(f'    • {reason}')
        if sleep == 0:
            print('  当前 sleep=0：即使请求释放，也不会因空闲自动休眠。')
    elif sleep == 0:
        print('  当前 sleep=0：不会因空闲自动休眠。')
        if sleep_event:
            window = (sleep_event[0], sleep_event[0])
            print('  以下按计划休眠准时执行估算（并非保证）。')
    elif display_window is None:
        print('  系统休眠：无法确定；熄屏时间未知，亮屏可能持续阻止系统休眠。')
    else:
        # pmset exposes timers, not an authoritative countdown. Allow an extra
        # idle-sleep interval after the display/assertions release; never promise an ETA.
        low = max(sleep * 60, display_window[0], delay)
        high = max(low, display_window[1] + sleep * 60, delay + sleep * 60)
        window = (now + timedelta(seconds=low), now + timedelta(seconds=high))
        if sleep_event and sleep_event[0] < window[0]:
            window = (sleep_event[0], sleep_event[0])
        print(f'  系统休眠：条件性估计约 {duration_range((window[0] - now).total_seconds(), (window[1] - now).total_seconds())}后'
              f'（{window[0]:%H:%M:%S}–{window[1]:%H:%M:%S}）。')
        print(dim('  这是计时器启发式估计，不是系统倒计时或上限；请求续期、磁盘/网络活动可继续推迟。'))
    if settings.get('ttyskeepawake') == '1':
        print(dim('  ttyskeepawake=1：终端/SSH 若继续活跃，以上空闲休眠估计不成立。'))
    if delay:
        print(dim(f'  当前最长有限请求剩余约 {duration(delay)}；超时可能续期，不能视为必定释放。'))
    # Only wake / wake-or-power-on can wake a sleeping machine, not poweron.
    wake_after = window[1] if window else now
    wakes, later_unknown = parse_events(outputs['sched'], wake_after)
    wake = next((event for event in wakes if event[1] in WAKE_TYPES), None)
    if window and any(window[0] <= event[0] <= window[1] and event[1] in WAKE_TYPES for event in events):
        print('  入睡估计窗口内也有唤醒事件；若它在入睡后发生，可能更早醒来。')
    if wake:
        print(f'  {"入睡窗口之后" if window else "从现在起"}的下次已知唤醒：{wake[0]:%Y-%m-%d %H:%M:%S}（{wake[2]}）。')
        shutdown = next((event for event in events if event[1] == 'shutdown' and event[0] < wake[0]), None)
        if shutdown:
            print(f'  此前还有计划关机（{shutdown[0]:%Y-%m-%d %H:%M:%S}），无法按连续睡眠计算时长。')
        elif window and not unknown and not later_unknown:
            print(f'  若按上述时间入睡：约睡 {duration_range((wake[0] - window[1]).total_seconds(), (wake[0] - window[0]).total_seconds())}后，触发这次计划唤醒。')
        else:
            print('  无法计算睡眠持续时间：入睡时间或完整计划未知。')
    else:
        print('  没有已知的后续自动唤醒；不代表会一直睡眠。')
    print(dim('  计划唤醒可能只是后台唤醒（DarkWake），不保证亮屏；Power Nap、网络、外设等也可能提前唤醒。'))
    print(dim('  跨夏令时切换时，以上按本地钟面计算的间隔可能有偏差。'))


def print_status() -> int:
    outputs = {}
    failed = False
    for name, args in [('batt', ['-g', 'batt']), ('live', ['-g']), ('custom', ['-g', 'custom']),
                       ('assertions', ['-g', 'assertions']), ('sched', ['-g', 'sched'])]:
        result = run_pmset(args)
        if result.returncode:
            failed = True
            sys.stderr.write(f'查询失败：pmset {" ".join(args)} (exit {result.returncode}): {result.stderr.strip()}\n')
        else:
            outputs[name] = result.stdout
            if name != 'sched' and not result.stdout.strip():
                failed = True
                sys.stderr.write(f'查询失败：pmset {" ".join(args)} 返回空状态。\n')
    now = local_now()
    displays = None
    try:
        displays = read_display_states()
    except (OSError, AttributeError) as exc:
        failed = True
        sys.stderr.write(f'查询失败：CoreGraphics 屏幕状态：{exc}\n')
    print(f'睡眠诊断 · {now:%Y-%m-%d %H:%M:%S}')
    section('当前电源')
    print(outputs.get('batt', '').rstrip() or '查询失败或电源状态未知')
    print_display_states(displays)
    print_settings(outputs.get('custom', ''), outputs.get('live', ''))
    print_assertions(outputs.get('assertions', ''))
    section('重复计划与单次事件')
    print(format_sched_section(outputs['sched']) if 'sched' in outputs else '查询失败；定时计划未知。')
    if 'sched' in outputs and outputs['sched'].strip() and 'Repeating power events:' not in outputs['sched']:
        print(dim('  未发现重复计划；以上为单次事件。'))
    print_forecast(outputs, now, failed, displays)
    print(CHANGE_HINT)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args(argv)
    try:
        return print_status()
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        sys.stderr.write(f'error: 无法完成电源诊断：{exc}\n')
        print('无法预估：命令失败或系统输出格式异常，请核对上面的错误。')
        return 1


if __name__ == '__main__':
    sys.exit(main())
