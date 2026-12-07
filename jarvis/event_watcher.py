"""Сборщик дельты событий, авто-определение часового пояса владельца и анти-спам коалесцер (`jarvis/event_watcher.py`)."""
from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

DeliveryAction = Literal[
    "speak_pc",
    "silent_pc_badge",
    "push_mobile_now",
    "batch_10m",
    "hold_quiet_hours",
    "suppress_seen",
]


@dataclass(slots=True)
class PresenceState:
    pc_idle_sec: int = 9999
    pc_mic_busy: bool = False
    owner_tz: str = "Asia/Sakhalin"
    driving_mode: bool = False
    pc_bridge_connected: bool = False


@dataclass(slots=True)
class JarvisEvent:
    id: str
    kind: Literal["ai_waiting", "ai_error", "ai_done", "important_mail", "infra_p0"]
    severity: Literal["p0", "high", "normal", "low"]
    title: str
    summary: str = ""
    project: str = ""

    def fingerprint(self) -> str:
        raw = f"{self.id}|{self.kind}|{self.title[:80]}|{self.summary[:160]}"
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]

    def spoken_headline(self) -> str:
        prefix = {
            "infra_p0": "Срочный сбой",
            "ai_error": "Ошибка в сессии ИИ",
            "ai_waiting": "Сессия ИИ ждёт твоего решения",
            "important_mail": "Важное письмо",
            "ai_done": "Задача готова",
        }.get(self.kind, "Событие")
        proj = f" по проекту {self.project}" if self.project else ""
        return f"{prefix}{proj}: {self.title}. {self.summary}".strip()


class EventStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    event_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    delivered_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS owner_prefs (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS voice_journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    meta TEXT NOT NULL DEFAULT '{}'
                )
                """
            )

    def is_seen(self, event_id: str, fingerprint: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT fingerprint FROM seen_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            return bool(row and row[0] == fingerprint)

    def mark_delivered(self, event_id: str, fingerprint: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO seen_events(event_id, fingerprint, delivered_at)
                VALUES (?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    fingerprint = excluded.fingerprint,
                    delivered_at = excluded.delivered_at
                """,
                (event_id, fingerprint, time.time()),
            )

    def get_pref(self, key: str, default: str = "") -> str:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT v FROM owner_prefs WHERE k = ?", (key,)).fetchone()
            return str(row[0]) if row else default

    def set_pref(self, key: str, val: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO owner_prefs(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, val),
            )

    def append_journal(self, role: str, content: str, meta_json: str = "{}") -> None:
        text = (content or "").strip()
        if not text:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO voice_journal(ts, role, content, meta) VALUES (?, ?, ?, ?)",
                (time.time(), role[:32], text[:4000], meta_json[:4000]),
            )
            conn.execute(
                "DELETE FROM voice_journal WHERE id NOT IN (SELECT id FROM voice_journal ORDER BY id DESC LIMIT 500)"
            )

    def list_journal(self, limit: int = 30) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, ts, role, content, meta FROM voice_journal ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [
            {"id": r[0], "ts": r[1], "role": r[2], "content": r[3], "meta": r[4]}
            for r in reversed(rows)
        ]


def _safe_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "Europe/Moscow").strip())
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Europe/Moscow")


def _is_quiet_hour(local_hour: int, quiet_start: int = 22, quiet_end: int = 9) -> bool:
    if quiet_start > quiet_end:
        return local_hour >= quiet_start or local_hour < quiet_end
    return quiet_start <= local_hour < quiet_end


class EventClassifier:
    def __init__(
        self,
        store: EventStore | None = None,
        quiet_start_hour: int = 22,
        quiet_end_hour: int = 9,
        desk_active_threshold_sec: int = 120,
    ) -> None:
        self.store = store
        self.quiet_start_hour = quiet_start_hour
        self.quiet_end_hour = quiet_end_hour
        self.desk_active_threshold_sec = desk_active_threshold_sec

    def decide_delivery(
        self,
        event: JarvisEvent,
        state: PresenceState,
        now_utc: datetime,
    ) -> DeliveryAction:
        fp = event.fingerprint()
        if self.store and self.store.is_seen(event.id, fp):
            return "suppress_seen"

        # 1. Владелец прямо сейчас за рабочим ПК (и не включил «В дороге»)
        if not state.driving_mode and state.pc_idle_sec < self.desk_active_threshold_sec:
            if state.pc_mic_busy:
                return "silent_pc_badge"
            return "speak_pc"

        # 2. Авария P0 пробивается в любое время суток
        if event.severity == "p0" or event.kind == "infra_p0":
            return "push_mobile_now"

        # 3. Если включён режим «В дороге» — рабочие события идут сразу на телефон даже поздно вечером
        if state.driving_mode:
            return "push_mobile_now"

        # 4. Проверка тихих часов по текущему часовому поясу смартфона владельца (Москва <-> LocalTZ)
        local_dt = now_utc.astimezone(_safe_zone(state.owner_tz))
        if _is_quiet_hour(local_dt.hour, self.quiet_start_hour, self.quiet_end_hour):
            return "hold_quiet_hours"

        # 5. Рядовые завершения коалесцируются окном 10 минут, ошибки/вопросы/важная почта — сразу
        if event.kind == "ai_done" and event.severity == "low":
            return "batch_10m"

        return "push_mobile_now"


def extract_events_from_snapshot(snap: dict[str, Any]) -> list[JarvisEvent]:
    events: list[JarvisEvent] = []
    for it in ((snap.get("ai_sessions") or {}).get("items") or [])[:15]:
        if it.get("paused_by_owner"):
            continue
        item_id = str(it.get("id") or "")
        if not item_id:
            continue
        raw_kind = str(it.get("kind") or "")
        summary = str(it.get("summary") or "")
        low_sum = summary.lower()
        if "ошибк" in low_sum or "упал" in low_sum or "failed" in low_sum or "error" in low_sum:
            kind: Literal["ai_waiting", "ai_error", "ai_done", "important_mail", "infra_p0"] = "ai_error"
            sev: Literal["p0", "high", "normal", "low"] = "high"
        elif raw_kind == "waiting_for_answer":
            kind = "ai_waiting"
            sev = "normal"
        else:
            kind = "ai_done"
            sev = "low"
        events.append(
            JarvisEvent(
                id=item_id,
                kind=kind,
                severity=sev,
                title=f"{it.get('provider_label') or 'ИИ'}: {it.get('session_title') or ''}"[:120],
                summary=summary[:200],
                project=str(it.get("project") or ""),
            )
        )

    raw_mails = (snap.get("mail_hub") or {}).get("items") or (snap.get("mail_hub") or {}).get("important") or []
    for m in raw_mails[:6]:
        if m.get("is_spam") or m.get("category") == "spam":
            continue
        mid = str(m.get("id") or "")
        if not mid:
            continue
        events.append(
            JarvisEvent(
                id=f"mail:{mid}",
                kind="important_mail",
                severity="high",
                title=f"Письмо от {m.get('from') or m.get('from_email') or 'контрагента'}"[:120],
                summary=f"{m.get('subject') or ''} — {m.get('snippet') or m.get('summary') or ''}"[:200],
            )
        )
    return events


async def send_owner_voice_push(
    *,
    router_api_url: str,
    router_api_key: str,
    public_base_url: str,
    magic_token: str,
    event: JarvisEvent,
) -> bool:
    """Отправляет владельцу в Telegram живую карточку со ссылкой в без-VPN голосовой эфир."""
    if not router_api_key:
        return False
    voice_url = f"{public_base_url.rstrip('/')}/?magic={magic_token}&card={event.id}"
    msg = (
        f"🎙 **Альфа · Джарвис**\n"
        f"{event.spoken_headline()}\n\n"
        f"👉 [Выйти в голосовой эфир без VPN]({voice_url})"
    )
    corridor = "red" if event.severity in ("p0", "high") else "orange"
    headers = {"X-API-Key": router_api_key, "Authorization": f"Bearer {router_api_key}"}
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
        r = await client.post(
            f"{router_api_url.rstrip('/')}/api/ai/notify_owner",
            data={
                "title": event.title[:90],
                "text": msg,
                "priority": "urgent" if corridor == "red" else "normal",
                "corridor": "red_urgent" if corridor == "red" else "orange_batch",
                "provider": "Alfa-Jarvis",
            },
            headers=headers,
        )
        return r.status_code == 200
