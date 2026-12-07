---
created: 2026-12-07
tags:
  - pi
  - named-agents
  - launchd
---

# pia：定时运行 named agent 的守护进程，加 --edit

## PRD

### 背景

`pia` 已能交互式启动 `~/Code/devblocks/named-agents/` 下的 agent。有些 agent 的价值在于定期自己跑（dev-cleaner 每周巡检磁盘），需要一个常驻进程按 agent.yaml 里的时间表启动它们，并把每次运行留下记录供事后查看。

### 功能

1. **agent.yaml 的 `schedule`**：是否定期跑、什么时候跑都写在这里，守护进程每分钟重读，改了不用重启。

   ```yaml
   schedule:
     cron: "0 9 * * 1"   # 必填，5 段 cron，本地时间；也可写 @daily/@hourly/@weekly/@monthly
     message: ...        # 定时运行发送的消息，缺省用 first_message，两者都没有则报错
     timeout: 30m        # 超时杀掉，缺省 60m；整数秒或 90s/30m/2h
     notify: always      # always|failure|never，结束时发 macOS 通知，缺省 always
     enabled: true       # 暂停定时而不删配置
   ```

   简写：`schedule: "0 9 * * *"`。

2. **守护进程**（参考 clashkeeper：launchd LaunchAgent，RunAtLoad + KeepAlive）
   - `pia daemon start|stop|restart|status`，`pia daemon run` 是 launchd 调用的前台循环。
   - 错过的时间点（睡眠、关机、守护进程没在跑）在下次醒来时补跑一次，多个错过的合并成一次。
   - 首次看到某个 agent 的 schedule，或 cron 改了，从当下开始算，不补跑过去的点。
   - 同一个 agent 上一次还没跑完时跳过本次。
   - 守护进程退出（stop、重启）时结束正在跑的 pi，记录标为 interrupted；启动时把残留的 running 记录（pid 已不在）同样标为 interrupted。

3. **定时运行的方式**：在 agent 目录下跑 `pi -p`，参数和交互式一致（同样的系统提示词组装、model、thinking、pi_args），另加：
   - `--session-id <uuid>`：会话照常存到 pi 的会话目录，事后可以接着聊。
   - 系统提示词末尾加一段 `<scheduled_run>`：无人值守，不提问；角色要求确认的操作不执行，写进报告；最终回复第一行是一句话标题（用于通知和列表）。

4. **运行记录**：`~/.local/share/pia/`（`PIA_DATA_DIR` 可改）
   - `runs/<YYYYmmdd-HHMMSS>-<agent>/run.json`（agent、trigger=schedule|manual、message、session_id、pid、started_at、ended_at、status=running|ok|failed|timeout|interrupted、exit_code、headline），`output.txt`（pi 的 stdout），`stderr.txt`。
   - `state.json`：每个 agent 的 cron 和上次检查到的时间点。
   - `daemon.log`：launchd 的 stdout/stderr。

5. **CLI**
   - `pia runs [agent] [-n N]`：最近的运行，新的在前（默认 20 条）。
   - `pia runs show [run]`：元数据和输出；不给 run 取最新一次，run 可写唯一前缀。
   - `pia runs open [run]`：在该 agent 目录用 `--session <session_id>` 交互式接着这次运行聊。
   - `pia trigger <agent>`：立即按 schedule 的配置在前台跑一次，记录为 manual。
   - `pia --edit [agent]`：`$EDITOR` 打开 agent.yaml，保存后校验，出错时提示（文件保留）。
   - `pia -l` 多一列 schedule。
   - `daemon`、`runs`、`trigger` 是保留字，不能作为 agent 名。

### 不做

- 记录不自动清理（每次几 KB，以后需要再加）。
- 不处理夏令时（cron 按本地 naive 时间匹配）。

## Tech Design

- 仍是单文件 `pia.py`（PEP 723，依赖只有 pyyaml）。cron 自己实现：解析为每段的取值集合；dom 和 dow 都不是 `*` 开头时按 Vixie 规则取并集。`next_fire(after)` 先按天、再按小时和分钟找，最多向前找 5 年（覆盖 2 月 29 日）。
- 调度核心是纯函数 `due(schedules, state, now) -> (agents, new_state)`，测试直接传入时间，不依赖真实时钟；守护循环只负责睡到下一分钟、调用它、为每个到期 agent 起线程跑。
- 一次运行 = `execute_run()`：建记录目录、写 running、`Popen(start_new_session=True)`、`wait(timeout)`、超时 `killpg`、写结果、发通知。守护进程和 `trigger` 共用。
- launchd：plist `~/Library/LaunchAgents/local.pia.daemon.plist`（`PIA_PLIST_DIR` 可改），`ProgramArguments = [uv, run, --quiet, --script, pia.py, daemon, run]`，`EnvironmentVariables.PATH` 取 `daemon start` 时的 PATH（去重、去掉不存在的目录），这样 agent 在 launchd 里也能找到 pi、dev-space 等命令；设置了 `PIA_HOME`/`PIA_DATA_DIR` 时一并写入。用 `launchctl bootstrap/bootout gui/<uid>`，状态用 `launchctl print`。
- 测试：cron 用例子 + 与暴力逐分钟匹配的差分测试（固定种子）；`due` 用假时间；`execute_run`/`trigger`/`runs` 用 PATH 里的假 `pi` 和假 `osascript`；`daemon start/stop/status` 用假 `launchctl`，不碰真实 launchd。
