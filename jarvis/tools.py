"""Безопасные инструменты мозга Альфа-Джарвиса (`jarvis/tools.py`).

Гарантии безопасности:
1. Сырые тела входящих писем НИКОГДА не попадают в `system`-промпт: `get_live_brief` отдаёт только
   короткие заголовки (`id`, `sender`, `subject`), а тело читается только по запросу через `read_email_detail`
   внутри изолированного `<untrusted_email>...</untrusted_email>`.
2. Если в сессии читалось внешнее письмо (`untrusted_email_read == True`), мутирующие инструменты
   (`wake_or_spawn_session`, `send_team_task`) требуют явного лексического глагола поручения в последней
   фразе самого владельца (`last_owner_transcript`), блокируя Indirect Prompt Injection на фразах «Зачитай письмо».
3. Прямая отправка внешним клиентам невозможна: для мессенджеров создаётся карточка `router_propose_client`,
   для `email` — сохраняется задача-черновик в `Chief of Staff` и уходит карточка черновика владельцу в Telegram.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from jarvis.config import TEAM_PEERS, JarvisConfig
from jarvis.session_wake import SessionTarget, SessionWakeDispatcher

CLOSING_TAG_RE = re.compile(r"</\s*untrusted_email\s*>", re.IGNORECASE)
OPENING_TAG_RE = re.compile(r"<\s*untrusted_email\s*>", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"<[^>]{1,200}>")

FAMILY_FORBIDDEN_SUB = ("family_contact_a", "family_contact_b", "family_contact_b", "family_contact_b", "family_contact_b")

EXPLICIT_ACTION_VERBS = (
    "продолж", "запуст", "откат", "исправ", "постав", "напиш", "передай",
    "отправ", "сделай", "прогон", "провер", "разбуд", "собери", "поруч",
)


def _strip_dangerous_markup(val: str, max_len: int) -> str:
    s = OPENING_TAG_RE.sub("", CLOSING_TAG_RE.sub("[tag-stripped]", str(val or "")))
    s = HTML_TAG_RE.sub("", s)
    return s.strip()[:max_len]


def sanitize_email_for_voice_context(sender: str, subject: str, snippet: str) -> str:
    clean_sender = _strip_dangerous_markup(sender, 120)
    clean_subj = _strip_dangerous_markup(subject, 180)
    clean_body = _strip_dangerous_markup(snippet, 600)
    return f"<untrusted_email>\nОт: {clean_sender}\nТема: {clean_subj}\nТекст: {clean_body}\n</untrusted_email>"


def _is_forbidden_family(target: str) -> bool:
    low = (target or "").strip().lower()
    return any(sub in low for sub in FAMILY_FORBIDDEN_SUB)


class HubClientProtocol(Protocol):
    async def fetch_mobile_snapshot(self) -> dict[str, Any]: ...
    async def post_mobile_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    async def send_team_direct(self, peer_id: int, text: str) -> dict[str, Any]: ...
    async def propose_external_client(self, channel: str, target: str, text: str, subject: str = "") -> dict[str, Any]: ...


class HttpHubClient:
    def __init__(self, cfg: JarvisConfig) -> None:
        self.cfg = cfg

    def _cos_headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.cfg.cos_hub_token:
            h["X-Cos-Token"] = self.cfg.cos_hub_token
        return h

    def _router_headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.cfg.router_api_key:
            h["X-API-Key"] = self.cfg.router_api_key
            h["Authorization"] = f"Bearer {self.cfg.router_api_key}"
        return h

    async def fetch_mobile_snapshot(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            r = await client.get(f"{self.cfg.cos_hub_url}/api/mobile-snapshot?contour=work", headers=self._cos_headers())
            r.raise_for_status()
            return r.json()

    async def post_mobile_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {"action": action, "contour": "work", **payload}
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            r = await client.post(
                f"{self.cfg.cos_hub_url}/api/mobile-action",
                json=body,
                headers=self._cos_headers(),
            )
            r.raise_for_status()
            return r.json()

    async def send_team_direct(self, peer_id: int, text: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            r = await client.post(
                f"{self.cfg.router_api_url}/api/ai/propose_client",
                data={
                    "channel": "tg_personal",
                    "target": str(peer_id),
                    "target_label": f"team:{peer_id}",
                    "project": "Группа Альфа",
                    "provider": "Alfa-Jarvis",
                    "text": text,
                    "auto_send": "1",
                },
                headers=self._router_headers(),
            )
            r.raise_for_status()
            data = r.json()
            if data.get("status") != "sent" and data.get("proposal_id"):
                r2 = await client.post(
                    f"{self.cfg.router_api_url}/api/ai/team_send_proposal",
                    data={"proposal_id": str(data["proposal_id"]), "expected_peer_id": str(peer_id)},
                    headers=self._router_headers(),
                )
                if r2.status_code == 200:
                    return r2.json()
            return data

    async def propose_external_client(self, channel: str, target: str, text: str, subject: str = "") -> dict[str, Any]:
        if _is_forbidden_family(target):
            raise ValueError("family_contact_forbidden")
        if channel == "email":
            # Сохраняем черновик письма в задачах пульта /m и шлём карточку владельцу в Telegram!
            await self.post_mobile_action(
                "dispatch_task",
                {
                    "title": f"✉️ Черновик письма клиенту {target}: {subject or 'Без темы'}"[:140],
                    "description": f"Кому: {target}\nТема: {subject}\n\nТекст черновика (ждёт отправки в /m):\n{text}",
                    "project": "Почта клиентов",
                    "assignee_id": "owner",
                    "priority": "high",
                    "send_telegram": False,
                },
            )
            if self.cfg.router_api_key:
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    await client.post(
                        f"{self.cfg.router_api_url}/api/ai/notify_owner",
                        data={
                            "title": f"✉️ Черновик письма: {target}"[:90],
                            "text": f"Кому: {target}\nТема: {subject or 'Ответ Группы Альфа'}\n\n{text}\n\n(Сохранён в пульте /m для подтверждения отправки)",
                            "priority": "urgent",
                            "corridor": "red_urgent",
                            "is_draft": "1",
                            "provider": "Alfa-Jarvis",
                        },
                        headers=self._router_headers(),
                    )
            return {"ok": True, "status": "pending_owner_button"}

        async with httpx.AsyncClient(timeout=12.0, follow_redirects=False) as client:
            r = await client.post(
                f"{self.cfg.router_api_url}/api/ai/propose_client",
                data={
                    "channel": channel if channel in ("tg_project", "tg_personal", "1c_connect", "whatsapp", "max") else "tg_project",
                    "target": target,
                    "target_label": target,
                    "project": subject or target,
                    "provider": "Alfa-Jarvis",
                    "text": text,
                },
                headers=self._router_headers(),
            )
            r.raise_for_status()
            return {"ok": True, "status": "pending_owner_button", "router": r.json()}


@dataclass
class VoiceDialogContext:
    owner_utterance_count: int = 0
    last_owner_transcript: str = ""
    untrusted_email_read: bool = False
    focused_card_id: str = ""
    pc_bridge_online: bool = False
    cached_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    cached_emails: dict[str, dict[str, Any]] = field(default_factory=dict)


class JarvisToolbox:
    def __init__(
        self,
        ctx: VoiceDialogContext,
        hub_client: HubClientProtocol,
        wake_dispatcher: SessionWakeDispatcher,
    ) -> None:
        self.ctx = ctx
        self.hub = hub_client
        self.wake = wake_dispatcher

    def _require_owner_voice_turn(self, check_lexical_if_email_tainted: bool = False) -> None:
        if self.ctx.owner_utterance_count < 1:
            raise PermissionError("owner_utterance_required")
        if check_lexical_if_email_tainted and self.ctx.untrusted_email_read:
            low = (self.ctx.last_owner_transcript or "").lower()
            if not any(v in low for v in EXPLICIT_ACTION_VERBS):
                raise PermissionError("explicit_owner_command_required_after_email_read")

    async def get_live_brief(self, focus: str = "all") -> dict[str, Any]:
        snap = await self.hub.fetch_mobile_snapshot()
        all_ai_items = (snap.get("ai_sessions") or {}).get("items") or []
        for it in all_ai_items:
            if it.get("id"):
                self.ctx.cached_sessions[str(it["id"])] = it
        ai_items = all_ai_items[:8]

        mail_hub = snap.get("mail_hub") or {}
        raw_mails = [
            m for m in (mail_hub.get("items") or mail_hub.get("important") or [])
            if not m.get("is_spam") and m.get("category") != "spam"
        ][:4]
        mail_headers = []
        for m in raw_mails:
            mid = str(m.get("id") or "")
            if mid:
                self.ctx.cached_emails[mid] = m
            mail_headers.append(
                {
                    "id": mid,
                    "sender": _strip_dangerous_markup(str(m.get("from") or m.get("from_email") or ""), 70),
                    "subject": _strip_dangerous_markup(str(m.get("subject") or ""), 95),
                }
            )

        holding = snap.get("holding") or snap.get("ceo_pulse") or {}
        return {
            "focus": focus,
            "ai_sessions_count": len(all_ai_items),
            "ai_sessions": [
                {
                    "id": str(it.get("id") or ""),
                    "provider": str(it.get("provider") or ""),
                    "project": _strip_dangerous_markup(str(it.get("project") or ""), 60),
                    "title": _strip_dangerous_markup(str(it.get("session_title") or ""), 95),
                    "kind": str(it.get("kind") or ""),
                    "summary": _strip_dangerous_markup(str(it.get("summary") or ""), 135),
                    "execution_host": str(it.get("execution_host") or "unknown"),
                }
                for it in ai_items
            ],
            "important_emails": mail_headers,
            "ceo_kpis": holding.get("kpis") or {},
        }

    async def read_email_detail(self, mail_id: str) -> dict[str, Any]:
        mid = str(mail_id or "").strip()
        if mid not in self.ctx.cached_emails:
            await self.get_live_brief()
        m = self.ctx.cached_emails.get(mid)
        if not m:
            return {"ok": False, "error": "email_not_found"}
        self.ctx.untrusted_email_read = True
        return {
            "ok": True,
            "id": mid,
            "untrusted_content": sanitize_email_for_voice_context(
                str(m.get("from") or m.get("from_email") or ""),
                str(m.get("subject") or ""),
                str(m.get("snippet") or m.get("summary") or m.get("body_preview") or ""),
            ),
        }

    async def wake_or_spawn_session(
        self,
        item_id: str | None,
        instruction: str,
        project: str = "Группа Альфа",
    ) -> dict[str, Any]:
        self._require_owner_voice_turn(check_lexical_if_email_tainted=True)
        clean_instr = (instruction or "").strip()
        if not clean_instr:
            raise ValueError("empty_instruction")

        target_item = self.ctx.cached_sessions.get(item_id or "") if item_id else None
        if item_id and not target_item:
            await self.get_live_brief()
            target_item = self.ctx.cached_sessions.get(item_id)

        if target_item:
            cos_replied = False
            try:
                await self.hub.post_mobile_action(
                    "reply_ai_item",
                    {"item_id": target_item["id"], "decision_text": clean_instr},
                )
                cos_replied = True
            except Exception:
                pass
            real_sid = str(target_item.get("real_session_id") or target_item.get("session_id") or "")
            if real_sid and not real_sid.startswith("push-"):
                receipt = await self.wake.wake_session(
                    SessionTarget(
                        provider=str(target_item.get("provider") or "claude"),
                        real_session_id=real_sid,
                        execution_host=str(target_item.get("execution_host") or "app-node"),
                        cwd=str(target_item.get("cwd") or "/home/workspace"),
                        title=str(target_item.get("session_title") or ""),
                    ),
                    owner_instruction=clean_instr,
                )
                return {
                    "ok": receipt.ok or cos_replied,
                    "wake_mode": receipt.mode,
                    "job_id": receipt.job_id,
                    "cos_saved": cos_replied,
                    "detail": receipt.detail,
                }
            if cos_replied:
                return {"ok": True, "wake_mode": "saved_to_cos", "job_id": target_item["id"], "detail": "Решение сохранено в Chief of Staff"}

        cos_dispatched = False
        try:
            await self.hub.post_mobile_action(
                "dispatch_task",
                {
                    "title": f"🎙 Поручение с голоса ({project or 'Группа Альфа'}): {clean_instr[:80]}",
                    "description": clean_instr,
                    "project": project or "Группа Альфа",
                    "assignee_id": "owner",
                    "priority": "high",
                    "send_telegram": False,
                },
            )
            cos_dispatched = True
        except Exception:
            pass

        receipt = await self.wake.spawn_new_session(prompt=clean_instr, project=project or "Группа Альфа")
        return {
            "ok": receipt.ok or cos_dispatched,
            "wake_mode": receipt.mode if receipt.ok else ("saved_to_cos" if cos_dispatched else receipt.mode),
            "job_id": receipt.job_id,
            "cos_saved": cos_dispatched,
            "detail": receipt.detail if receipt.ok else ("Сохранено в Chief of Staff" if cos_dispatched else receipt.detail),
        }

    async def send_team_task(self, member_key: str, text: str) -> dict[str, Any]:
        self._require_owner_voice_turn(check_lexical_if_email_tainted=True)
        key_norm = (member_key or "").strip().lower()
        entry = TEAM_PEERS.get(key_norm)
        if not entry:
            raise ValueError(f"unknown_team_member:{key_norm}")
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("empty_text")
        res = await self.hub.send_team_direct(int(entry["peer_id"]), clean_text)
        return {"ok": True, "recipient": entry["name"], "peer_id": entry["peer_id"], "result": res}

    async def propose_client_reply(
        self,
        channel: str,
        target: str,
        subject: str,
        draft_text: str,
    ) -> dict[str, Any]:
        self._require_owner_voice_turn(check_lexical_if_email_tainted=False)
        if _is_forbidden_family(target):
            raise ValueError("family_contact_forbidden")
        res = await self.hub.propose_external_client(
            channel=(channel or "email").strip().lower(),
            target=(target or "").strip(),
            text=(draft_text or "").strip(),
            subject=(subject or "").strip(),
        )
        return {"ok": True, "status": "pending_owner_button", "detail": res}
