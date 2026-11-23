---
created: 2026-11-23
tags:
  - macos
  - systools
  - sleep
---

# 查看 Mac 的睡眠状态

运行 `uv run skills/systools/scripts/mac-sleep-schedule.py`，会显示当前电源、电量、电池和插电等所有电源配置、当前实际配置、全局禁用睡眠状态、进程与内核的睡眠请求、重复计划和单次事件。这个命令只读取状态，不需要 sudo。

每个电源设置下有中文说明，终端中用浅色显示；重定向后是纯文本，设置 `NO_COLOR` 或使用 `TERM=dumb` 也会关闭颜色。未知设置保留原值，提示以本机 `man pmset` 为准。任一查询失败都返回非零，不会把失败解释为没有计划或没有阻碍。

## 怎样理解 AFK 预估

预估假设从此刻停止操作、从零开始空闲计时，并保持当前电源、打开屏幕盖和外设状态。它不读取实际已经累积的空闲时间，因此已空闲一段时间的机器可能更早入睡。

当自动休眠和自动熄屏都开启，且没有无期限阻碍时，脚本依据两个计时器与有限请求的剩余时间给出条件性区间。正常的 `powerd` 亮屏请求预计随熄屏解除；其他未给出释放期限的进程请求、无法归属的活跃请求或内核请求，会使入睡时间显示为未知。有限请求的超时也可能续期。这个区间不是 macOS 提供的倒计时或保证上限。

`sleep=0` 表示不因空闲自动休眠，仍可能执行定时休眠；`SleepDisabled=1` 是全局禁用。开启 `ttyskeepawake` 时，终端或 SSH 持续活动会让空闲预估不成立。系统活动、低电量保护、用户操作等也可能改变实际结果。

唤醒预估寻找入睡区间之后最近的已知 `wake` 或 `wakepoweron` / `wakeorpoweron` 事件，支持每日、工作日、周末和星期掩码。仅开机的 `poweron` 不当成从睡眠唤醒。窗口内的唤醒、无法解析的计划和中间的关机事件会单独提醒；入睡时间未知时不能计算睡眠持续时间。输出保留全部原始事件，便于复核。

计划唤醒可能只是 DarkWake 后台活动，不代表屏幕亮起；Power Nap、网络和外设也可能导致未列出的更早唤醒。没有已知计划不等于永久睡眠。时间按本地钟面计算，跨夏令时切换的间隔可能有偏差。

## 修改计划

`mac-sleep-schedule.py` 只读。用 `mac-tweaks.py list` 查看可用预设，用 `mac-tweaks.py set sleep-schedule <value>` 设置并验证计划，选择 `off` 可取消重复计划。

## 代码与验证

- 脚本：`skills/systools/scripts/mac-sleep-schedule.py`
- 行为测试：`uv run skills/systools/scripts/test_mac_sleep_schedule.py`，使用伪造系统输出，不修改真实电源或定时计划。
- 技能入口：`skills/systools/SKILL.md` 的 macOS Sleep/Wake Schedule。
- 本次只读实机验收输出：`tmp/2026-11-23-sleep-diagnostics/status.txt`。
