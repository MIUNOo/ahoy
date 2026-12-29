# SPDX-License-Identifier: AGPL-3.0-only
"""假的 ``codex app-server``（2026-11-14，test_codex_runner 用）：stdio 上的 JSONL JSON-RPC，
按剧本演，不联网。

剧本是一个 JSON 文件（路径在环境变量 ``FAKE_CODEX_SCENARIO``）::

    {"account": {...} | null,            # account/read 的回答（默认 ChatGPT 账号）
     "resume_error": false,              # thread/resume 回错误（模拟续不上）
     "errors": {method: [msg, ...]},     # 这个方法前几次请求依次回这些错误（跨进程数，要有 LOG）
     "hang": [method, ...],              # 这些方法永远不回
     "turns": [[step, ...], ...]}        # 每次 turn/start 演一段

step：

- ``{"notify": method, "params": {...}}``：发一条通知；
- ``{"request": method, "params": {...}, "then": {"accept": [...], "*": [...]}}``：发一条
  server→client 请求，等客户端的回答，按 ``result.decision``（没有就用 ``"*"``）接着演；
- ``{"write": path, "content": "..."}`` / ``{"delete": path}``：模拟补丁落盘；
- ``{"wait_interrupt": true}``：停住，等 ``turn/interrupt`` 来了再收尾成 interrupted；
- ``{"exit": 3}``：进程直接退出（模拟崩溃）。

每段末尾自动补一条 ``turn/completed``（``{"complete": "failed", "error": {...}}`` 可以改）。
字符串里的 ``$THREAD`` / ``$TURN`` 会换成真的 id。收到的每条客户端消息都追加写进
``FAKE_CODEX_LOG``（JSONL），测试拿它断言参数和审批答复。
"""

import json
import os
import sys

SCENARIO = json.load(open(os.environ["FAKE_CODEX_SCENARIO"], encoding="utf-8"))
LOG = os.environ.get("FAKE_CODEX_LOG")
THREAD = "thread-1"
state = {"turn": 0, "next_id": 1000, "interrupted": False}


def log(message):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, ensure_ascii=False) + "\n")


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def subst(value, turn_id):
    if isinstance(value, str):
        return value.replace("$THREAD", THREAD).replace("$TURN", turn_id)
    if isinstance(value, list):
        return [subst(v, turn_id) for v in value]
    if isinstance(value, dict):
        return {k: subst(v, turn_id) for k, v in value.items()}
    return value


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    log(message)
    return message


def scripted_error(method):
    """剧本里这个方法第 N 次请求（重启过的进程也接着数）该回的错误，没有就 None。"""
    errors = (SCENARIO.get("errors") or {}).get(method) or []
    if not errors:
        return None
    with open(LOG, encoding="utf-8") as fh:
        count = sum(1 for line in fh if json.loads(line).get("method") == method)
    return errors[count - 1] if count <= len(errors) else None


def answer_plain(message):
    """不是剧本里等的那条：按普通请求答。返回 True 表示是 turn/interrupt。"""
    method = message.get("method")
    if method == "turn/interrupt":
        send({"id": message["id"], "result": {}})
        state["interrupted"] = True
        return True
    if "id" in message and method:
        send({"id": message["id"], "result": {}})
    return False


def wait_response(request_id):
    while True:
        message = read()
        if message.get("id") == request_id and "method" not in message:
            return message
        answer_plain(message)


def play(steps, turn_id):
    for step in steps:
        if state["interrupted"]:
            return "interrupted"
        step = subst(step, turn_id)
        if "notify" in step:
            params = dict(step.get("params") or {})
            params.setdefault("threadId", THREAD)
            params.setdefault("turnId", turn_id)
            send({"method": step["notify"], "params": params})
        elif "request" in step:
            state["next_id"] += 1
            rid = state["next_id"]
            params = dict(step.get("params") or {})
            params.setdefault("threadId", THREAD)
            params.setdefault("turnId", turn_id)
            send({"id": rid, "method": step["request"], "params": params})
            response = wait_response(rid)
            send({"method": "serverRequest/resolved", "params": {"threadId": THREAD, "requestId": rid}})
            decision = (response.get("result") or {}).get("decision")
            branches = step.get("then") or {}
            key = decision if isinstance(decision, str) and decision in branches else "*"
            result = play(branches.get(key) or [], turn_id)
            if result:
                return result
        elif "write" in step:
            with open(step["write"], "w", encoding="utf-8") as fh:
                fh.write(step["content"])
        elif "delete" in step:
            os.remove(step["delete"])
        elif step.get("wait_interrupt"):
            while not state["interrupted"]:
                answer_plain(read())
            return "interrupted"
        elif "exit" in step:
            sys.exit(step["exit"])
        elif "complete" in step:
            return step
    return None


def main():
    while True:
        message = read()
        method = message.get("method")
        rid = message.get("id")
        if method in (SCENARIO.get("hang") or []):
            continue
        error = scripted_error(method)
        if error is not None:
            send({"id": rid, "error": {"code": -32603, "message": error}})
        elif method == "initialize":
            send({"id": rid, "result": {"userAgent": "fake/0", "codexHome": "/tmp/x",
                                        "platformFamily": "unix", "platformOs": "macos"}})
        elif method == "initialized":
            continue
        elif method == "account/read":
            account = SCENARIO.get("account", {"type": "chatgpt", "email": None, "planType": "plus"})
            send({"id": rid, "result": {"account": account, "requiresOpenaiAuth": True}})
        elif method == "model/list":
            send({"id": rid, "result": {"data": SCENARIO.get("models", []), "nextCursor": None}})
        elif method in ("thread/start", "thread/resume"):
            if method == "thread/resume" and SCENARIO.get("resume_error"):
                send({"id": rid, "error": {"code": -32600, "message": "no rollout found"}})
                continue
            thread_id = THREAD if method == "thread/start" else message["params"]["threadId"]
            send({"id": rid, "result": {"thread": {"id": thread_id, "preview": ""}, "model": "m"}})
        elif method == "turn/start":
            state["turn"] += 1
            state["interrupted"] = False
            turn_id = f"turn-{state['turn']}"
            send({"id": rid, "result": {"turn": {"id": turn_id, "items": [], "status": "inProgress"}}})
            send({"method": "turn/started", "params": {"threadId": THREAD, "turn": {"id": turn_id}}})
            turns = SCENARIO.get("turns") or []
            steps = turns[state["turn"] - 1] if state["turn"] <= len(turns) else []
            ending = play(steps, turn_id)
            turn = {"id": turn_id, "items": [], "status": "completed", "error": None}
            if ending == "interrupted":
                turn["status"] = "interrupted"
            elif isinstance(ending, dict):
                turn["status"] = ending["complete"]
                turn["error"] = ending.get("error")
            send({"method": "turn/completed", "params": {"threadId": THREAD, "turn": turn}})
        else:
            answer_plain(message)


if __name__ == "__main__":
    main()
