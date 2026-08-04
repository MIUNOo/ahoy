---
name: speech2agent
description: Use when the user wants to be called on the phone with a spoken update, or asks about the state of phone-dispatched tasks. Triggers on "打电话告诉我", "打给我", "念给我听", "电话汇报", "回拨", or questions about the Speech2agent task queue.
---

# 用电话播报结果

这个仓库跑着一套电话调度系统：拨内部分机 1001 派活，agent 干完后主动回拨播报。
本 skill 让你在 Claude Code 里也能触发同样的回拨，不必先打进来。

## 什么时候用

- 用户说「干完了打电话告诉我」「打给我」「念给我听」
- 用户在跑一个长任务，希望完成时用语音而不是文字通知
- 用户问「电话那边现在有什么任务」

## 前提

两个服务都得在跑，否则下面的命令会连不上：

```bash
curl -s http://127.0.0.1:8091/health
```

返回 `{"ok":true,...}` 才算就绪。没起来的话见仓库 README 的「起两个服务」。

## 让它打电话给用户

播报走的是任务队列：建一个任务，它跑完就会回拨。想直接播报一段话而不执行任何
操作，就把指令写成「只需回答，不要修改任何文件」：

```bash
curl -s -X POST http://127.0.0.1:8091/tasks \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"instruction":"用两三句话总结当前分支的改动，只需回答，不要修改任何文件","caller_id":"claude-code"}'
```

返回里的 `spoken` 是电话里会先听到的确认语，`task_id` 用来查进度。

**回拨不是立刻发生的**：网关每 3 秒轮询一次待播报队列，且线路上有通话时不拨。
用户手机上的软电话退到后台时打不进去，试 3 次就放弃，改在用户下次主动打进来时补报。

## 查看状态

```bash
# 当前在跑 / 排队 / 待确认的任务，返回一句可以直接念的话
curl -s http://127.0.0.1:8091/status

# 最近的任务列表
curl -s http://127.0.0.1:8091/tasks

# 某个任务的详情，含播报稿与改动的文件
curl -s http://127.0.0.1:8091/tasks/<task_id>
```

## 危险操作的放行

任务碰到删除、`git push`、对外网络请求等操作时不会硬闯，而是停在
`needs_confirm` 并回拨请求授权。用户在电话里说「可以」即放行。
也可以在这里直接放行或否决：

```bash
curl -s -X POST http://127.0.0.1:8091/tasks/<task_id>/approve
curl -s -X POST http://127.0.0.1:8091/tasks/<task_id>/deny
```

## 注意

- **派出去的任务由另一个 Claude Code 进程执行**，不是当前会话。它有自己的
  工作目录白名单和工具白名单，看不到当前对话的上下文——指令要写得能独立成立。
- 任务只能在 `.env` 的 `ALLOWED_DIRS` 之下工作，越界会被直接拒绝。
- 播报稿会被清理成适合朗读的形式（剥掉 Markdown、长路径压成文件名、控制长度），
  所以不要在指令里要求「把完整文件内容念出来」。
