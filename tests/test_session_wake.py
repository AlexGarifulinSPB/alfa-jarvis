"""TDD-тесты диспетчера пробуждения ИИ-сессий (`SessionWakeDispatcher`)."""
from __future__ import annotations

import pytest

from jarvis.session_wake import SessionTarget, SessionWakeDispatcher


class FakeSSHRunner:
    def __init__(self, session_recently_modified: bool = False) -> None:
        self.session_recently_modified = session_recently_modified
        self.calls: list[tuple[str, str, bytes | None]] = []

    async def run(self, host: str, script: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
        self.calls.append((host, script, stdin_bytes))
        if "PROBE_ACTIVE" in script:
            return (0, "LOCKED\n" if self.session_recently_modified else "IDLE\n", "")
        return (0, "SPAWNED_OK\n", "")

    @property
    def last_cmd(self) -> str:
        return self.calls[-1][1] if self.calls else ""


@pytest.mark.asyncio
async def test_claude_worker_node_forks_when_session_actively_locked():
    ssh = FakeSSHRunner(session_recently_modified=True)
    dispatcher = SessionWakeDispatcher(ssh_runner=ssh)
    receipt = await dispatcher.wake_session(
        SessionTarget(
            provider="claude",
            real_session_id="9f8e7d6c-1111-2222-3333-444455556666",
            execution_host="app-node",
            cwd="/home/workspace/crpt-connector",
        ),
        owner_instruction="Откати миграцию и прогони pytest",
    )
    assert receipt.ok is True
    assert receipt.mode == "forked_active"
    assert "--resume" in ssh.last_cmd
    assert "--fork-session" in ssh.last_cmd


@pytest.mark.asyncio
async def test_claude_worker_node_resumes_directly_when_idle():
    ssh = FakeSSHRunner(session_recently_modified=False)
    dispatcher = SessionWakeDispatcher(ssh_runner=ssh)
    receipt = await dispatcher.wake_session(
        SessionTarget(
            provider="claude",
            real_session_id="9f8e7d6c-1111-2222-3333-444455556666",
            execution_host="app-node",
            cwd="/home/workspace/crpt-connector",
        ),
        owner_instruction="Продолжай выкатку",
    )
    assert receipt.ok is True
    assert receipt.mode == "resumed"
    assert "--resume" in ssh.last_cmd
    assert "--fork-session" not in ssh.last_cmd


@pytest.mark.asyncio
async def test_owner_pc_target_enqueues_to_pc_bridge():
    ssh = FakeSSHRunner()
    dispatcher = SessionWakeDispatcher(ssh_runner=ssh)
    receipt = await dispatcher.wake_session(
        SessionTarget(
            provider="antigravity",
            real_session_id="79d6169c-b960-45dd-8093-1da9544a6040",
            execution_host="owner_pc",
            cwd="/workspace/project",
            project_id="proj-alfa",
        ),
        owner_instruction="Продолжай по плану",
    )
    assert receipt.ok is True
    assert receipt.mode == "queued_pc"
    queued = dispatcher.pop_pc_queue()
    assert len(queued) == 1
    assert queued[0]["real_session_id"] == "79d6169c-b960-45dd-8093-1da9544a6040"
    assert queued[0]["instruction"] == "Продолжай по плану"


@pytest.mark.asyncio
async def test_rejects_malformed_session_id_injection():
    ssh = FakeSSHRunner()
    dispatcher = SessionWakeDispatcher(ssh_runner=ssh)
    with pytest.raises(ValueError, match="invalid_session_id"):
        await dispatcher.wake_session(
            SessionTarget(
                provider="claude",
                real_session_id="bad; rm -rf /",
                execution_host="app-node",
                cwd="/home/workspace",
            ),
            owner_instruction="Тест",
        )
