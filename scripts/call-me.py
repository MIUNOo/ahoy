#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""让 agent 打电话播报一段内容。

比直接 curl 省事的地方：会先探活、把常见失败翻译成人话、并且可以等到播报送达
再退出，方便在脚本或 CI 里用。

    python scripts/call-me.py "总结当前分支的改动"
    python scripts/call-me.py "跑一下测试并报告结果" --wait
    python scripts/call-me.py --status
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8091"
# 只播报不改动时追加的约束，避免一句「汇报一下」被理解成要动手
READ_ONLY_SUFFIX = "。只需回答，不要修改任何文件。"


def request(base: str, path: str, payload: dict | None = None, method: str = "GET"):
    url = f"{base.rstrip('/')}{path}"
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"连不上 task-server（{url}）：{exc}\n"
            "两个服务都起了吗？见 README 的「起两个服务」。"
        ) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instruction", nargs="?", help="要 agent 做什么 / 播报什么")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument(
        "--do", action="store_true", help="允许改动文件（默认只读，只播报不动手）"
    )
    parser.add_argument("--wait", action="store_true", help="等到播报送达再退出")
    parser.add_argument("--status", action="store_true", help="只看当前任务状况")
    args = parser.parse_args()

    if args.status:
        print(request(args.base, "/status")["spoken"])
        return

    if not args.instruction:
        parser.error("需要给一句指令，或者用 --status")

    instruction = args.instruction
    if not args.do:
        instruction += READ_ONLY_SUFFIX

    reply = request(
        args.base,
        "/tasks",
        {"instruction": instruction, "caller_id": "claude-code"},
    )
    task_id = reply["task_id"]
    print(f"已派出（{task_id}）：{reply['spoken']}")

    if not args.wait:
        return

    print("等待执行与回拨…（Ctrl-C 可随时退出，任务会继续跑）")
    while True:
        time.sleep(3)
        task = request(args.base, f"/tasks/{task_id}")
        status = task["status"]
        if status in ("done", "failed", "cancelled"):
            print(f"[{status}] {task.get('announcement') or ''}")
            if task.get("changed_files"):
                print("改动：" + "、".join(task["changed_files"]))
            return
        if status == "needs_confirm":
            print(f"[待确认] {task.get('pending_action') or ''}")
            print("在电话里说「可以」放行，或调 /tasks/<id>/approve")
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
