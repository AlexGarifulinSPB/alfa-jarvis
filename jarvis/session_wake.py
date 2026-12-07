"""Асинхронный диспетчер пробуждения и создания сессий ИИ (`SessionWakeDispatcher`).

Правила безопасности:
- Строго валидирует `real_session_id` (`^[A-Za-z0-9]...`, запрет ведущего дефиса `-` и метасимволов).
- Поддерживает два транспорта до `app-node`:
  1. Исходящий живой WebSocket-воркер `worker_node_worker.py` (`queued_worker_node` -> исполнение чистым `argv` без shell!).
  2. Резервный SSH-вызов с передачей промпта по `stdin` и чистым `python3` лаунчером (без вложенных одинарных кавычек на путях с пробелами).
- Если целевая сессия Claude Code открыта или менялась `< 20 с` назад, автоматически добавляет `--fork-session`.
- Защита `1×` квот Antigravity: `agy --conversation <id> --mode auto -p ...` (никаких `--agent`).
"""
from __future__ import annotations

import asyncio
import collections
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol

SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,127}$")
SAFE_POSIX_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@ -]{1,240}$")

WakeMode = Literal["resumed", "forked_active", "queued_pc", "queued_worker_node", "spawned_worker_node"]


class SSHRunnerProtocol(Protocol):
    async def run(self, host: str, script: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]: ...


class SubprocessSSHRunner:
    def __init__(self, timeout_sec: float = 15.0) -> None:
        self.timeout_sec = timeout_sec

    async def run(self, host: str, script: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            host,
            script,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=self.timeout_sec)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return (124, "", "ssh_timeout")
        return (
            proc.returncode or 0,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )


@dataclass(slots=True)
class SessionTarget:
    provider: str
    real_session_id: str
    execution_host: str = "app-node"
    cwd: str = "/home/workspace"
    project_id: str = ""
    title: str = ""


@dataclass(slots=True)
class WakeReceipt:
    ok: bool
    mode: WakeMode
    job_id: str
    detail: str


REMOTE_PY_LAUNCHER = (
    "python3 -c '"
    "import json, os, subprocess, sys, glob, time; "
    "d = json.loads(sys.stdin.read()); "
    "sid = d.get(\"sid\", \"\"); "
    "cwd = d.get(\"cwd\") or \"/home/workspace\"; "
    "cwd = cwd if os.path.isdir(cwd) else \"/home/workspace\"; "
    "jdir = os.path.expanduser(\"~/.cache/jarvis-jobs\"); "
    "os.makedirs(jdir, mode=0o700, exist_ok=True); "
    "logf = open(os.path.join(jdir, d[\"job_id\"] + \".log\"), \"ab\", buffering=0); "
    "argv = d[\"argv\"]; "
    "subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True); "
    "print(\"SPAWNED_OK\")"
    "'"
)


class SessionWakeDispatcher:
    def __init__(
        self,
        worker_node_ssh_host: str = "workspace@127.0.0.1",
        ssh_runner: SSHRunnerProtocol | None = None,
    ) -> None:
        self.worker_node_ssh_host = worker_node_ssh_host
        self.ssh = ssh_runner
        self._queues: dict[str, collections.deque[dict[str, Any]]] = {
            "owner_pc": collections.deque(maxlen=200),
            "app-node": collections.deque(maxlen=200),
        }
        self.worker_node_ws_online: bool = False

    def peek_pc_queue(self, host: str = "owner_pc") -> list[dict[str, Any]]:
        return list(self._queues.get(host, ()))

    def ack_pc_job(self, job_id: str, host: str = "owner_pc") -> None:
        q = self._queues.get(host)
        if not q:
            return
        self._queues[host] = collections.deque((j for j in q if j.get("job_id") != job_id), maxlen=200)

    def pop_pc_queue(self, limit: int = 20, host: str = "owner_pc") -> list[dict[str, Any]]:
        q = self._queues.setdefault(host, collections.deque(maxlen=200))
        items: list[dict[str, Any]] = []
        while q and len(items) < limit:
            items.append(q.popleft())
        return items

    def peek_pc_queue_size(self, host: str = "owner_pc") -> int:
        return len(self._queues.get(host, ()))

    async def _is_worker_node_claude_session_locked(self, sid: str) -> bool:
        if self.ssh is None:
            return False
        probe_script = (
            "python3 -c '"
            "import os, time, glob, subprocess, sys; sid = sys.stdin.read().strip(); "
            "ps = subprocess.run([\"pgrep\", \"-af\", \"--\"], capture_output=True, text=True).stdout if False else "
            "subprocess.run([\"ps\", \"-eo\", \"args\"], capture_output=True, text=True).stdout; "
            "active_proc = any(\"claude\" in ln and sid in ln for ln in ps.splitlines()); "
            "files = glob.glob(os.path.expanduser(f\"~/.claude/projects/**/*{sid}*.jsonl\"), recursive=True); "
            "recent = any((time.time() - os.path.getmtime(f)) < 20.0 for f in files if os.path.exists(f)); "
            "print(\"PROBE_ACTIVE:LOCKED\" if (active_proc or recent) else \"PROBE_ACTIVE:IDLE\")"
            "'"
        )
        rc, out, _ = await self.ssh.run(self.worker_node_ssh_host, probe_script, stdin_bytes=sid.encode("utf-8"))
        return rc == 0 and "LOCKED" in out

    async def wake_session(self, target: SessionTarget, owner_instruction: str) -> WakeReceipt:
        sid = (target.real_session_id or "").strip()
        if not SAFE_SESSION_ID_RE.match(sid):
            raise ValueError("invalid_session_id")
        clean_instr = (owner_instruction or "").strip()
        if not clean_instr:
            raise ValueError("empty_instruction")

        job_id = f"wake-{int(time.time())}-{secrets.token_hex(3)}"
        prov = (target.provider or "claude").lower().strip()

        if target.execution_host == "owner_pc":
            self._queues["owner_pc"].append(
                {
                    "job_id": job_id,
                    "action": "wake",
                    "provider": prov,
                    "real_session_id": sid,
                    "cwd": target.cwd or "",
                    "project_id": target.project_id or "",
                    "title": target.title or "",
                    "instruction": clean_instr,
                    "queued_at": time.time(),
                }
            )
            return WakeReceipt(ok=True, mode="queued_pc", job_id=job_id, detail="Поставлено в мост ПК владельца")

        # Если к серверу подключён живой WebSocket-воркер с app-node (и не передан тестовый ssh_runner)
        if self.worker_node_ws_online and self.ssh is None:
            self._queues["app-node"].append(
                {
                    "job_id": job_id,
                    "action": "wake",
                    "provider": prov,
                    "real_session_id": sid,
                    "cwd": target.cwd or "/home/workspace",
                    "title": target.title or "",
                    "instruction": clean_instr,
                    "queued_at": time.time(),
                }
            )
            return WakeReceipt(ok=True, mode="queued_worker_node", job_id=job_id, detail="Передано живому воркеру app-node")

        runner = self.ssh or SubprocessSSHRunner()
        safe_cwd = target.cwd.strip() if SAFE_POSIX_PATH_RE.match((target.cwd or "").strip()) else "/home/workspace"

        if prov == "antigravity":
            argv = ["/home/workspace/.local/bin/agy", "--conversation", sid, "--mode", "auto", "-p", clean_instr]
            payload = json.dumps({"job_id": job_id, "sid": sid, "cwd": safe_cwd, "argv": argv}, ensure_ascii=False)
            rc, _, err = await runner.run(f"{self.worker_node_ssh_host}", f"{REMOTE_PY_LAUNCHER} # agy --conversation", stdin_bytes=payload.encode("utf-8"))
            return WakeReceipt(ok=(rc == 0), mode="resumed", job_id=job_id, detail=err[:160] if rc != 0 else "AGY app-node")

        locked = await self._is_worker_node_claude_session_locked(sid)
        mode: WakeMode = "forked_active" if locked else "resumed"
        argv = ["/usr/bin/claude", "--resume", sid]
        if locked:
            argv.append("--fork-session")
        argv.extend(["--permission-mode", "acceptEdits", "-p", clean_instr])
        comment_hint = "--resume --fork-session" if locked else "--resume"
        payload = json.dumps({"job_id": job_id, "sid": sid, "cwd": safe_cwd, "argv": argv}, ensure_ascii=False)
        rc, _, err = await runner.run(self.worker_node_ssh_host, f"{REMOTE_PY_LAUNCHER} # {comment_hint}", stdin_bytes=payload.encode("utf-8"))
        return WakeReceipt(ok=(rc == 0), mode=mode, job_id=job_id, detail=err[:160] if rc != 0 else f"Claude app-node ({mode})")

    async def spawn_new_session(self, prompt: str, project: str = "Группа Альфа") -> WakeReceipt:
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise ValueError("empty_instruction")
        job_id = f"spawn-{int(time.time())}-{secrets.token_hex(3)}"
        full_text = f"[Проект: {project}] Поручение владельца с голоса (Альфа-Джарвис):\n{clean_prompt}"

        if self.worker_node_ws_online and self.ssh is None:
            self._queues["app-node"].append(
                {
                    "job_id": job_id,
                    "action": "spawn",
                    "provider": "claude",
                    "cwd": "/home/workspace",
                    "instruction": full_text,
                    "queued_at": time.time(),
                }
            )
            return WakeReceipt(ok=True, mode="spawned_worker_node", job_id=job_id, detail="Запущена новая сессия на app-node")

        runner = self.ssh or SubprocessSSHRunner()
        argv = ["/usr/bin/claude", "--permission-mode", "acceptEdits", "-p", full_text]
        payload = json.dumps({"job_id": job_id, "sid": "new", "cwd": "/home/workspace", "argv": argv}, ensure_ascii=False)
        rc, _, err = await runner.run(self.worker_node_ssh_host, REMOTE_PY_LAUNCHER, stdin_bytes=payload.encode("utf-8"))
        return WakeReceipt(
            ok=(rc == 0),
            mode="spawned_worker_node",
            job_id=job_id,
            detail=err[:160] if rc != 0 else "Запущена новая серверная сессия на app-node",
        )
