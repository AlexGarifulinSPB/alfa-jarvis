#!/usr/bin/env python3
"""Исходящий WebSocket-воркер на `app-node` (`jarvis/worker_node_worker.py`).

Держит постоянный исходящий канал `wss://jarvis.example.com/ws/pc-bridge?host=app-node`
и запускает задачи `wake` / `spawn` чистым списком аргументов `argv` без shell:
- `claude --resume <id> [--fork-session] --permission-mode acceptEdits -p <text>`
- `agy --conversation <id> --mode auto -p <text>`
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import subprocess
import time
from typing import Any

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")


def _is_local_claude_locked(sid: str) -> bool:
    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    if any("claude" in ln and sid in ln for ln in ps.splitlines()):
        return True
    files = glob.glob(os.path.expanduser(f"~/.claude/projects/**/*{sid}*.jsonl"), recursive=True)
    return any((time.time() - os.path.getmtime(f)) < 20.0 for f in files if os.path.exists(f))


def execute_worker_node_job(job: dict[str, Any]) -> None:
    jdir = os.path.expanduser("~/.cache/jarvis-jobs")
    os.makedirs(jdir, mode=0o700, exist_ok=True)
    job_id = re.sub(r"[^A-Za-z0-9._-]", "", str(job.get("job_id") or "job"))[:64]
    instr = str(job.get("instruction") or "").strip()
    if not instr:
        return
    cwd = str(job.get("cwd") or "/home/workspace")
    if not os.path.isdir(cwd):
        cwd = "/home/workspace"

    action = str(job.get("action") or "wake")
    prov = str(job.get("provider") or "claude").lower()

    if action == "spawn":
        argv = ["/usr/bin/claude", "--permission-mode", "acceptEdits", "-p", instr]
    else:
        sid = str(job.get("real_session_id") or "").strip()
        if not SAFE_ID_RE.match(sid):
            return
        if prov == "antigravity":
            argv = ["/home/workspace/.local/bin/agy", "--conversation", sid, "--mode", "auto", "-p", instr]
        else:
            argv = ["/usr/bin/claude", "--resume", sid]
            if _is_local_claude_locked(sid):
                argv.append("--fork-session")
            argv.extend(["--permission-mode", "acceptEdits", "-p", instr])

    logf = open(os.path.join(jdir, f"{job_id}.log"), "ab", buffering=0)
    subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True)


async def run_worker_node_worker_forever(ws_url: str, token: str) -> None:
    import websockets

    while True:
        try:
            async with websockets.connect(
                ws_url,
                additional_headers={"X-PC-Bridge-Token": token},
                ping_interval=20,
            ) as ws:
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "wake_local_session" and isinstance(msg.get("job"), dict):
                        execute_worker_node_job(msg["job"])
        except Exception:
            await asyncio.sleep(5.0)


if __name__ == "__main__":
    url = os.environ.get("JARVIS_worker_node_WS_URL", "wss://jarvis.example.com/ws/pc-bridge?host=app-node")
    tok = os.environ.get("JARVIS_PC_BRIDGE_TOKEN", "").strip()
    if not tok:
        raise SystemExit("JARVIS_PC_BRIDGE_TOKEN required")
    asyncio.run(run_worker_node_worker_forever(url, tok))
