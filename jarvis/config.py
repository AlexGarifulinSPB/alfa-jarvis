"""Конфигурация сервиса Alfa-Jarvis (строго из переменных окружения, без хардкода секретов)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

OWNER_TELEGRAM_ID = 1000000001

# Утверждённый белый список внутренней команды (постоянное разрешение 23.10.2026)
TEAM_PEERS: dict[str, dict[str, str | int]] = {
    "demo_member": {"peer_id": 1000000002, "name": "demo_staff DemoClient", "handle": "@demo_dev1"},
    "demo_staff": {"peer_id": 1000000002, "name": "demo_staff DemoClient", "handle": "@demo_dev1"},
    "demo_member": {"peer_id": 1000000002, "name": "demo_staff DemoClient", "handle": "@demo_dev2"},
    "demo_staff": {"peer_id": 1000000002, "name": "demo_staff DemoClient", "handle": "@demo_dev2"},
    "demo_member": {"peer_id": 1000000002, "name": "Александр DemoClient", "handle": "@demo_ops"},
    "DemoClient": {"peer_id": 1000000002, "name": "Александр DemoClient", "handle": "@demo_ops"},
    "demo_member": {"peer_id": 1000000002, "name": "Евгений DemoClient", "handle": ""},
    "евгений": {"peer_id": 1000000002, "name": "Евгений DemoClient", "handle": ""},
    "demo_member": {"peer_id": 1000000002, "name": "Александра DemoClient", "handle": ""},
    "DemoClient": {"peer_id": 1000000002, "name": "Александра DemoClient", "handle": ""},
}


def _read_secret_or_env(env_key: str, file_env_key: str) -> str:
    fpath = (os.environ.get(file_env_key) or "").strip()
    if fpath:
        try:
            val = Path(fpath).read_text(encoding="utf-8-sig").strip()
            if val:
                return val
        except OSError:
            return ""
    return (os.environ.get(env_key) or "").strip()


@dataclass(slots=True)
class JarvisConfig:
    web_secret: str = ""
    pc_bridge_token: str = ""
    cos_hub_url: str = "http://127.0.0.1:8788"
    cos_hub_token: str = ""
    router_api_url: str = "http://127.0.0.1:8090"
    router_api_key: str = ""
    worker_node_ssh_host: str = "workspace@127.0.0.1"
    public_base_url: str = "https://app.example.com"
    state_db_path: str = "/var/lib/alfa-jarvis/jarvis_state.sqlite3"
    yandex_api_key: str = ""
    yandex_folder_id: str = ""
    yandex_voice: str = "alexander"
    yandex_role: str = "good"
    gemini_api_key: str = ""
    gemini_fast_model: str = "gemini-3.8-flash"
    gemini_tts_model: str = "gemini-3.8-flash-tts"
    anthropic_api_key: str = ""
    local_llm_url: str = "http://127.0.0.1:4000/v1"
    magic_token_ttl_sec: int = 90
    batch_window_sec: int = 600
    quiet_start_hour: int = 22
    quiet_end_hour: int = 9
    team_peers: dict[str, dict[str, str | int]] = field(default_factory=lambda: dict(TEAM_PEERS))

    @classmethod
    def from_env(cls) -> JarvisConfig:
        return cls(
            web_secret=_read_secret_or_env("JARVIS_WEB_SECRET", "JARVIS_WEB_SECRET_FILE"),
            pc_bridge_token=_read_secret_or_env("JARVIS_PC_BRIDGE_TOKEN", "JARVIS_PC_BRIDGE_TOKEN_FILE"),
            cos_hub_url=(os.environ.get("JARVIS_COS_HUB_URL") or "http://127.0.0.1:8788").rstrip("/"),
            cos_hub_token=_read_secret_or_env("COS_WEB_TOKEN", "COS_WEB_TOKEN_FILE"),
            router_api_url=(os.environ.get("JARVIS_ROUTER_URL") or "http://127.0.0.1:8090").rstrip("/"),
            router_api_key=_read_secret_or_env("ALFA_ROUTER_KEY", "ALFA_ROUTER_KEY_FILE"),
            worker_node_ssh_host=(os.environ.get("JARVIS_worker_node_SSH") or "workspace@127.0.0.1").strip(),
            public_base_url=(os.environ.get("JARVIS_PUBLIC_URL") or "https://app.example.com").rstrip("/"),
            state_db_path=(os.environ.get("JARVIS_STATE_DB") or "/var/lib/alfa-jarvis/jarvis_state.sqlite3").strip(),
            yandex_api_key=_read_secret_or_env("YANDEX_API_KEY", "YANDEX_API_KEY_FILE"),
            yandex_folder_id=(os.environ.get("YANDEX_FOLDER_ID") or "").strip(),
            yandex_voice=(os.environ.get("JARVIS_VOICE") or "alexander").strip(),
            yandex_role=(os.environ.get("JARVIS_VOICE_ROLE") or "good").strip(),
            gemini_api_key=_read_secret_or_env("GEMINI_API_KEY", "GEMINI_API_KEY_FILE"),
            gemini_fast_model=(os.environ.get("JARVIS_FAST_MODEL") or "gemini-3.8-flash").strip(),
            gemini_tts_model=(os.environ.get("JARVIS_TTS_MODEL") or "gemini-3.8-flash-tts").strip(),
            anthropic_api_key=_read_secret_or_env("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_FILE"),
            local_llm_url=(os.environ.get("JARVIS_LOCAL_LLM_URL") or "http://127.0.0.1:4000/v1").rstrip("/"),
        )
