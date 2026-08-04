---
name: speech2agent
description: Use when the user wants to connect their phone to this project ("接上电话", "开启电话", "phone on"), wants to be called with a spoken update ("打电话告诉我", "念给我听"), or asks about phone-dispatched tasks. Turns the current working directory into the project the phone agent works on.
---

# 电话调度开关

这个 skill 把用户的手机接到**当前项目**上。接上之后，用户拨内部分机 1001
说一句话，就会有一个独立的 Claude Code 进程在这个目录里干活，干完主动回拨
用语音播报结果。

系统装在 `F:\git_project\Speech2agent`（可用环境变量 `SPEECH2AGENT_HOME` 覆盖）。

## 接上电话

用户说「接上电话」「开启电话」「phone on」或类似意思时，**在他当前所在的目录**执行：

```powershell
powershell -ExecutionPolicy Bypass -File F:\git_project\Speech2agent\scripts\phone.ps1 on
```

**必须在用户的项目目录下运行**，不要 `cd` 到 Speech2agent 去。脚本会把
**调用时的当前目录**设成 agent 的工作目录 —— 这正是「接到这个项目上」的含义。

脚本是幂等的：已经在跑的服务不会被重启，只会把项目指向切过来。所以用户从
一个项目切到另一个项目时，直接再跑一次就行。

跑完把关键信息转述给用户：项目路径、手机是否已注册、以及「拨 1001 派活」。

### 常见结果

- `project: REFUSED` —— 当前目录不在 `.env` 的 `ALLOWED_DIRS` 之内。这是安全
  边界，不是 bug。告诉用户要么换到白名单内的目录，要么自己去 `.env` 里加。
  **不要自作主张改 `.env` 放宽边界。**
- `phone: NOT registered` —— 手机上的 SIP 软电话没连上。让用户打开 Zoiper
  （iOS 上退到后台就会掉线）。
- `task-server: FAILED to start` —— 通常是 `ALLOWED_DIRS` 没配或 venv 没建，
  错误详情在 `%TEMP%\speech2agent-task-server.log.err`。

## 断开

```powershell
powershell -ExecutionPolicy Bypass -File F:\git_project\Speech2agent\scripts\phone.ps1 off
```

Asterisk 是 systemd 服务，不会被停掉 —— 手机仍然能注册，只是拨 1001 没人接。

## 查看状态

```powershell
powershell -ExecutionPolicy Bypass -File F:\git_project\Speech2agent\scripts\phone.ps1 status
```

## 让它打电话给用户

用户说「干完打电话告诉我」「念给我听」时，不必等他打进来，直接派个任务，
它跑完会主动回拨：

```powershell
python F:\git_project\Speech2agent\scripts\call-me.py "总结当前分支的改动"
python F:\git_project\Speech2agent\scripts\call-me.py "跑一下测试并报告" --do
python F:\git_project\Speech2agent\scripts\call-me.py --status
```

默认**只读**（脚本会追加「只需回答，不要修改任何文件」），要动手得显式加 `--do`。

回拨不是立刻发生的：网关每 3 秒轮询一次，且线路上有通话时不拨。手机上的软
电话退到后台时打不进去，试 3 次就放弃，改在用户下次主动打进来时补报。

## 要让用户知道的两件事

- **派出去的任务由另一个 Claude Code 进程执行**，不是当前会话。它看不到当前
  对话的上下文，指令得能独立成立。
- **危险操作会被拦下**：删除、`git push`、对外网络请求等不会硬闯，而是停下来
  回拨请求授权，用户在电话里说「可以」才继续。
