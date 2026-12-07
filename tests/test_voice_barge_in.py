"""TDD-тесты дуплексного голосового движка, перебивания (`barge-in`) и WebSocket авторизации (`Task 6`)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from jarvis.config import JarvisConfig
from jarvis.server import create_app
from jarvis.voice_adapter import DuplexSessionController, compute_pcm16_rms


def test_http_and_ws_reject_unauthenticated_clients(tmp_path):
    cfg = JarvisConfig(
        web_secret="x" * 32,
        pc_bridge_token="p" * 32,
        state_db_path=str(tmp_path / "jarvis.sqlite3"),
    )
    app = create_app(cfg, enable_background_watcher=False)
    client = TestClient(app)

    # Локальный /health работает для systemd мониторинга:
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True

    # Публичный API без ключа закрыт (401 fail-closed):
    r_unauth = client.get("/api/brief", headers={"X-Forwarded-For": "1.2.3.4"})
    assert r_unauth.status_code == 401
    assert r_unauth.json()["error"] == "auth_required"

    # WebSocket /ws/voice без валидной cookie отклоняется:
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/voice"):
            pass


def test_html_shell_serves_without_burning_magic_token_and_exchanges_via_post(tmp_path):
    cfg = JarvisConfig(
        web_secret="owner-secret-key-at-least-24-chars",
        pc_bridge_token="pc-bridge-token-at-least-24-chars",
        state_db_path=str(tmp_path / "jarvis.sqlite3"),
    )
    app = create_app(cfg, enable_background_watcher=False)
    client = TestClient(app)
    tok = app.state.auth.issue_magic_token(card_id="ai-claude-123", ttl_sec=90)

    # Telegram iOS preview bot делает GET /?magic=...
    r_preview = client.get(f"/?magic={tok}&card=ai-claude-123", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
    assert r_preview.status_code == 200
    assert "Alfa · Jarvis" in r_preview.text or "Альфа · Джарвис" in r_preview.text

    # Владелец открывает страницу в iOS Safari -> JS делает POST /api/auth/exchange:
    r_ex = client.post(
        "/api/auth/exchange",
        json={"magic": tok},
        headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"},
    )
    assert r_ex.status_code == 200
    assert r_ex.json()["ok"] is True
    assert "alfa_jarvis_session" in r_ex.cookies


@pytest.mark.asyncio
async def test_speech_onset_cancels_active_tts_stream():
    cancelled = False

    async def fake_tts_stream(_text: str):
        nonlocal cancelled
        try:
            for _ in range(50):
                await asyncio.sleep(0.02)
                yield b"\x00\x01" * 160
        except asyncio.CancelledError:
            cancelled = True
            raise

    sent_events: list[dict] = []

    async def on_json(ev: dict):
        sent_events.append(ev)

    async def on_audio(_chunk: bytes):
        return None

    ctrl = DuplexSessionController(tts_stream_fn=fake_tts_stream, send_json=on_json, send_audio=on_audio)
    play_task = asyncio.create_task(ctrl.speak("Саша, сессия Клода завершила сборку, но ждёт решения."))
    await asyncio.sleep(0.05)
    await ctrl.on_vad_speech_start()
    await asyncio.gather(play_task, return_exceptions=True)

    assert cancelled is True
    assert any(e.get("type") == "barge_in_stop" for e in sent_events)


def test_pcm16_rms_energy_detector():
    silence = b"\x00\x00" * 320
    loud = b"\x00\x40" * 320
    assert compute_pcm16_rms(silence) == 0.0
    assert compute_pcm16_rms(loud) > 0.2
