"""FastAPI + WebSocket сервер «Альфа-Джарвис» (`jarvis/server.py`)."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from jarvis.auth import COOKIE_NAME, AuthError, AuthManager
from jarvis.config import JarvisConfig
from jarvis.event_watcher import (
    EventClassifier,
    EventStore,
    JarvisEvent,
    PresenceState,
    extract_events_from_snapshot,
    send_owner_voice_push,
)
from jarvis.session_wake import SessionWakeDispatcher
from jarvis.tools import HttpHubClient, JarvisToolbox, VoiceDialogContext
from jarvis.voice_adapter import DuplexSessionController, StreamingVoiceEngine

STATIC_DIR = Path(__file__).resolve().parent / "static"
LOCAL_TEST_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient", "testserver"})


def _is_strictly_local_health(request: Request) -> bool:
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in ("127.0.0.1", "::1", "testclient"):
        return False
    forwarded_headers = ("x-forwarded-for", "x-real-ip", "forwarded", "cf-connecting-ip")
    return not any(h in request.headers for h in forwarded_headers)


def _client_ip(headers: Any, fallback_host: str = "") -> str:
    xff = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or (headers.get("x-real-ip") or "").strip() or fallback_host or "unknown"


def _is_valid_same_origin(origin_hdr: str | None, public_base_url: str, host_hdr: str) -> bool:
    if not origin_hdr:
        return True
    try:
        o = urlsplit(origin_hdr.strip())
        if o.hostname in LOCAL_TEST_HOSTS:
            return True
        pub = urlsplit(public_base_url.strip())
        req_host = (host_hdr or "").split(":", 1)[0].strip().lower()
        return bool(o.hostname) and o.hostname.lower() in {pub.hostname, req_host} and o.scheme == "https"
    except Exception:
        return False


class _RateLimiter:
    def __init__(self, max_attempts: int = 10, window_sec: float = 60.0) -> None:
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self._hits: dict[str, collections.deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        dq = self._hits.setdefault(key, collections.deque())
        while dq and (now - dq[0]) > self.window_sec:
            dq.popleft()
        if len(dq) >= self.max_attempts:
            return False
        dq.append(now)
        return True


def create_app(cfg: JarvisConfig | None = None, *, enable_background_watcher: bool = True) -> FastAPI:
    config = cfg or JarvisConfig.from_env()
    auth = AuthManager(config.web_secret)
    login_limiter = _RateLimiter(max_attempts=10, window_sec=60.0)
    store = EventStore(config.state_db_path)
    presence = PresenceState(
        owner_tz=store.get_pref("owner_tz", "Asia/Sakhalin"),
        driving_mode=store.get_pref("driving_mode", "0") == "1",
    )
    classifier = EventClassifier(
        store=store,
        quiet_start_hour=config.quiet_start_hour,
        quiet_end_hour=config.quiet_end_hour,
    )
    wake_dispatcher = SessionWakeDispatcher(worker_node_ssh_host=config.worker_node_ssh_host)
    hub_client = HttpHubClient(config)
    voice_engine = StreamingVoiceEngine(config)
    worker_sockets: dict[str, set[WebSocket]] = {"owner_pc": set(), "app-node": set()}
    active_voice_controllers: set[DuplexSessionController] = set()
    batched_events: list[JarvisEvent] = []
    first_batched_at: float | None = None

    async def _flush_worker_queue(host_key: str) -> None:
        socks = worker_sockets.get(host_key) or set()
        if not socks:
            return
        pending = wake_dispatcher.peek_pc_queue(host=host_key)
        if not pending:
            return
        target_ws = next(iter(socks))
        for j in pending:
            try:
                await target_ws.send_text(json.dumps({"type": "wake_local_session", "job": j}, ensure_ascii=False))
                wake_dispatcher.ack_pc_job(str(j.get("job_id") or ""), host=host_key)
            except Exception:
                break

    async def _watcher_loop() -> None:
        nonlocal first_batched_at
        while True:
            try:
                snap = await hub_client.fetch_mobile_snapshot()
                events = extract_events_from_snapshot(snap)
                now_utc = datetime.now(timezone.utc)
                for ev in events:
                    if any(b.id == ev.id for b in batched_events):
                        continue
                    decision = classifier.decide_delivery(ev, presence, now_utc)
                    if decision in ("suppress_seen", "hold_quiet_hours", "silent_pc_badge"):
                        continue
                    if decision == "speak_pc" and active_voice_controllers:
                        delivered = False
                        for ctrl in list(active_voice_controllers):
                            with contextlib.suppress(Exception):
                                await ctrl.speak(f"Саша, внимание. {ev.spoken_headline()}")
                                delivered = True
                        if delivered:
                            store.mark_delivered(ev.id, ev.fingerprint())
                    elif decision == "speak_pc" and worker_sockets.get("owner_pc"):
                        # Нативное приложение AlfaJarvis.exe в режиме ожидания: будим его командой proactive_alert!
                        pushed_native = False
                        alert_msg = json.dumps(
                            {"type": "proactive_alert", "card_id": ev.id, "headline": ev.spoken_headline()},
                            ensure_ascii=False,
                        )
                        for ws_pc in list(worker_sockets["owner_pc"]):
                            with contextlib.suppress(Exception):
                                await ws_pc.send_text(alert_msg)
                                pushed_native = True
                        if pushed_native:
                            store.mark_delivered(ev.id, ev.fingerprint())
                    elif decision == "batch_10m":
                        if first_batched_at is None:
                            first_batched_at = now_utc.timestamp()
                        batched_events.append(ev)
                    elif decision in ("push_mobile_now", "speak_pc"):
                        if decision == "speak_pc" and not active_voice_controllers:
                            # Повторно проверяем тихие часы перед фоллбэком на мобильный пуш!
                            away_state = PresenceState(
                                pc_idle_sec=9999,
                                pc_mic_busy=False,
                                owner_tz=presence.owner_tz,
                                driving_mode=presence.driving_mode,
                            )
                            if classifier.decide_delivery(ev, away_state, now_utc) == "hold_quiet_hours":
                                continue
                        if auth.is_configured:
                            tok = auth.issue_magic_token(card_id=ev.id, ttl_sec=config.magic_token_ttl_sec)
                            sent = await send_owner_voice_push(
                                router_api_url=config.router_api_url,
                                router_api_key=config.router_api_key,
                                public_base_url=config.public_base_url,
                                magic_token=tok,
                                event=ev,
                            )
                            if sent:
                                store.mark_delivered(ev.id, ev.fingerprint())

                if (
                    batched_events
                    and first_batched_at is not None
                    and (now_utc.timestamp() - first_batched_at) >= config.batch_window_sec
                ):
                    summary_ev = JarvisEvent(
                        id=f"batch-{int(now_utc.timestamp())}",
                        kind="ai_done",
                        severity="normal",
                        title=f"Готово задач ИИ: {len(batched_events)}",
                        summary="; ".join(e.title for e in batched_events[:4]),
                    )
                    if auth.is_configured:
                        tok = auth.issue_magic_token(card_id=summary_ev.id, ttl_sec=config.magic_token_ttl_sec)
                        sent = await send_owner_voice_push(
                            router_api_url=config.router_api_url,
                            router_api_key=config.router_api_key,
                            public_base_url=config.public_base_url,
                            magic_token=tok,
                            event=summary_ev,
                        )
                        if sent:
                            for bev in batched_events:
                                store.mark_delivered(bev.id, bev.fingerprint())
                            batched_events.clear()
                            first_batched_at = None
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(20.0)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        bg_task = asyncio.create_task(_watcher_loop()) if enable_background_watcher else None
        try:
            yield
        finally:
            if bg_task:
                bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task

    app = FastAPI(title="Alfa-Jarvis Voice Orchestrator", lifespan=lifespan)
    app.state.config = config
    app.state.auth = auth
    app.state.store = store
    app.state.presence = presence
    app.state.wake_dispatcher = wake_dispatcher
    app.state.hub_client = hub_client

    def _should_force_secure_cookie(request: Request) -> bool:
        host_only = (request.url.hostname or "").lower()
        return host_only not in LOCAL_TEST_HOSTS

    def _check_http_auth(request: Request, check_origin: bool = False) -> JSONResponse | None:
        if not auth.is_configured:
            return JSONResponse({"ok": False, "error": "auth_misconfigured"}, status_code=503)
        if check_origin and not _is_valid_same_origin(
            request.headers.get("origin"),
            config.public_base_url,
            request.headers.get("host") or "",
        ):
            return JSONResponse({"ok": False, "error": "origin_forbidden"}, status_code=403)
        cookie_val = request.cookies.get(COOKIE_NAME)
        bearer_val = request.headers.get("authorization") or request.headers.get("x-jarvis-token")
        if not auth.verify_request_auth(cookie_val, bearer_val):
            return JSONResponse({"ok": False, "error": "auth_required"}, status_code=401)
        tz_hdr = (request.headers.get("x-owner-tz") or "").strip()
        if tz_hdr and "/" in tz_hdr and len(tz_hdr) < 48:
            presence.owner_tz = tz_hdr
            store.set_pref("owner_tz", tz_hdr)
        return None

    @app.get("/health")
    async def health(request: Request) -> Response:
        if not _is_strictly_local_health(request):
            err = _check_http_auth(request)
            if err is not None:
                return err
        return JSONResponse(
            {
                "ok": True,
                "service": "alfa-jarvis",
                "auth_configured": auth.is_configured,
                "pc_bridge_online": presence.pc_bridge_connected,
                "worker_node_worker_online": wake_dispatcher.worker_node_ws_online,
                "owner_tz": presence.owner_tz,
                "driving_mode": presence.driving_mode,
            }
        )

    @app.get("/", response_class=HTMLResponse)
    async def index_shell() -> HTMLResponse:
        html = (STATIC_DIR / "orb_app.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'self'; connect-src 'self' wss: ws:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
            },
        )

    @app.post("/api/auth/mint-magic")
    async def mint_magic(request: Request) -> Response:
        err = _check_http_auth(request, check_origin=False)
        if err is not None:
            return err
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        ttl = min(900, max(30, int(body.get("ttl_sec") or 300)))
        tok = auth.issue_magic_token(card_id=str(body.get("card_id") or ""), ttl_sec=ttl)
        return JSONResponse({"ok": True, "magic": tok, "url": f"{config.public_base_url}/?magic={tok}"})

    @app.post("/api/auth/exchange")
    async def exchange_magic(request: Request) -> Response:
        if not auth.is_configured:
            return JSONResponse({"ok": False, "error": "auth_misconfigured"}, status_code=503)
        if not _is_valid_same_origin(request.headers.get("origin"), config.public_base_url, request.headers.get("host") or ""):
            return JSONResponse({"ok": False, "error": "origin_forbidden"}, status_code=403)
        ip = _client_ip(request.headers, request.client.host if request.client else "")
        if not login_limiter.allow(f"ex:{ip}"):
            return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
        body = await request.json()
        tok = str(body.get("magic") or "").strip()
        ua = request.headers.get("user-agent") or ""
        try:
            sc = auth.exchange_magic_token(tok, user_agent=ua)
        except AuthError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=401)
        resp = JSONResponse({"ok": True, "card_id": sc.card_id})
        resp.set_cookie(
            key=sc.name,
            value=sc.value,
            max_age=sc.max_age,
            httponly=True,
            secure=_should_force_secure_cookie(request),
            samesite="strict",
            path="/",
        )
        return resp

    @app.post("/api/auth/login")
    async def login_owner(request: Request) -> Response:
        if not auth.is_configured:
            return JSONResponse({"ok": False, "error": "auth_misconfigured"}, status_code=503)
        if not _is_valid_same_origin(request.headers.get("origin"), config.public_base_url, request.headers.get("host") or ""):
            return JSONResponse({"ok": False, "error": "origin_forbidden"}, status_code=403)
        ip = _client_ip(request.headers, request.client.host if request.client else "")
        if not login_limiter.allow(f"login:{ip}"):
            return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
        body = await request.json()
        try:
            sc = auth.login_with_owner_secret(str(body.get("secret") or ""))
        except AuthError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=401)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            key=sc.name,
            value=sc.value,
            max_age=sc.max_age,
            httponly=True,
            secure=_should_force_secure_cookie(request),
            samesite="strict",
            path="/",
        )
        return resp

    @app.get("/api/brief")
    async def api_brief(request: Request) -> Response:
        err = _check_http_auth(request)
        if err is not None:
            return err
        tb = JarvisToolbox(VoiceDialogContext(owner_utterance_count=0), hub_client=hub_client, wake_dispatcher=wake_dispatcher)
        try:
            brief = await tb.get_live_brief()
        except Exception:
            brief = {"ai_sessions": [], "important_emails": [], "ceo_kpis": {}}
        return JSONResponse({"ok": True, "driving_mode": presence.driving_mode, "owner_tz": presence.owner_tz, "brief": brief})

    @app.get("/api/journal")
    async def api_journal(request: Request) -> Response:
        err = _check_http_auth(request)
        if err is not None:
            return err
        lim = int(request.query_params.get("limit") or 30)
        return JSONResponse({"ok": True, "entries": store.list_journal(lim)})

    @app.post("/api/prefs")
    async def api_prefs(request: Request) -> Response:
        err = _check_http_auth(request, check_origin=True)
        if err is not None:
            return err
        body = await request.json()
        if "driving_mode" in body:
            presence.driving_mode = bool(body["driving_mode"])
            store.set_pref("driving_mode", "1" if presence.driving_mode else "0")
        if body.get("owner_tz"):
            presence.owner_tz = str(body["owner_tz"])[:48]
            store.set_pref("owner_tz", presence.owner_tz)
        return JSONResponse({"ok": True, "driving_mode": presence.driving_mode, "owner_tz": presence.owner_tz})

    @app.websocket("/ws/voice")
    async def ws_voice(websocket: WebSocket) -> None:
        if not _is_valid_same_origin(
            websocket.headers.get("origin"),
            config.public_base_url,
            websocket.headers.get("host") or "",
        ):
            await websocket.close(code=4403)
            return
        cookie_val = websocket.cookies.get(COOKIE_NAME)
        bearer_val = websocket.headers.get("authorization")
        if not auth.verify_request_auth(cookie_val, bearer_val):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        tz_q = (websocket.query_params.get("tz") or "").strip()
        if tz_q and "/" in tz_q:
            presence.owner_tz = tz_q[:48]
            store.set_pref("owner_tz", presence.owner_tz)

        card_q = (websocket.query_params.get("card") or "").strip()
        ctx = VoiceDialogContext(owner_utterance_count=0, focused_card_id=card_q)
        toolbox = JarvisToolbox(ctx=ctx, hub_client=hub_client, wake_dispatcher=wake_dispatcher)
        history: list[dict[str, str]] = []
        tts_enabled = bool(config.yandex_api_key or config.gemini_api_key)
        current_turn_task: asyncio.Task[None] | None = None

        async def _send_json(payload: dict[str, Any]) -> None:
            if payload.get("type") == "assistant_text":
                payload["tts_enabled"] = tts_enabled
            await websocket.send_text(json.dumps(payload, ensure_ascii=False))

        async def _send_audio(chunk: bytes) -> None:
            await websocket.send_bytes(chunk)

        ctrl = DuplexSessionController(
            tts_stream_fn=voice_engine.stream_tts_pcm22k,
            send_json=_send_json,
            send_audio=_send_audio,
        )
        active_voice_controllers.add(ctrl)

        async def _cancel_inflight_turn() -> None:
            nonlocal current_turn_task
            t = current_turn_task
            if t and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            current_turn_task = None
            await ctrl.cancel_active_speech(notify_client=True)

        async def _run_turn(*, pcm_bytes: bytes | None = None, direct_text: str | None = None, is_opening: bool = False) -> None:
            if pcm_bytes is not None:
                user_text = (await voice_engine.transcribe_pcm16(pcm_bytes, sample_rate=16000)).strip()
            else:
                user_text = (direct_text or "").strip()
            if not user_text:
                return

            if not is_opening:
                ctx.owner_utterance_count += 1
                ctx.last_owner_transcript = user_text
                store.append_journal("user", user_text, json.dumps({"card_id": card_q}, ensure_ascii=False))
                await _send_json({"type": "user_transcript", "text": user_text})

            trial_history = [*history, {"role": "user", "content": user_text}]
            reply = await voice_engine.generate_orchestrator_reply(trial_history, toolbox)
            if not reply:
                return

            # Атомарная запись пары user+assistant в history исключает два user подряд при отмене хода!
            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": reply})
            if not is_opening:
                store.append_journal("assistant", reply, json.dumps({"card_id": card_q}, ensure_ascii=False))
            await ctrl.speak(reply)
            if not is_opening:
                await _send_json({"type": "brief_refresh"})
                await _flush_worker_queue("owner_pc")
                await _flush_worker_queue("app-node")

        def _schedule_turn(**kwargs: Any) -> None:
            nonlocal current_turn_task
            if current_turn_task and not current_turn_task.done():
                current_turn_task.cancel()
            current_turn_task = asyncio.create_task(_run_turn(**kwargs))

        try:
            opening_prompt = (
                f"Доложи мне сразу в двух предложениях суть события {card_q} и какой ответ ждёшь."
                if card_q
                else "Я вышел в эфир. Коротко в двух предложениях скажи главное по ждущим сессиям ИИ и важной почте."
            )
            _schedule_turn(direct_text=opening_prompt, is_opening=True)

            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    was_in_utt = ctrl._in_utterance
                    utterance_pcm = await ctrl.feed_pcm16_frame(msg["bytes"])
                    if not was_in_utt and ctrl._in_utterance and current_turn_task and not current_turn_task.done():
                        current_turn_task.cancel()
                    if utterance_pcm:
                        _schedule_turn(pcm_bytes=utterance_pcm, is_opening=False)
                elif msg.get("text"):
                    data = json.loads(msg["text"])
                    if data.get("type") == "text_turn":
                        await _cancel_inflight_turn()
                        _schedule_turn(direct_text=str(data.get("text") or ""), is_opening=False)
        except WebSocketDisconnect:
            pass
        finally:
            active_voice_controllers.discard(ctrl)
            await _cancel_inflight_turn()

    @app.websocket("/ws/pc-bridge")
    async def ws_pc_bridge(websocket: WebSocket) -> None:
        tok = (websocket.headers.get("x-pc-bridge-token") or "").strip()
        expected = (config.pc_bridge_token or "").strip()
        if len(expected) < 24 or not tok or not hmac.compare_digest(tok.encode("utf-8"), expected.encode("utf-8")):
            await websocket.close(code=4401)
            return

        host_role = (websocket.query_params.get("host") or "owner_pc").strip()
        if host_role not in ("owner_pc", "app-node"):
            host_role = "owner_pc"

        await websocket.accept()
        worker_sockets[host_role].add(websocket)
        if host_role == "owner_pc":
            presence.pc_bridge_connected = True
        else:
            wake_dispatcher.worker_node_ws_online = True

        try:
            await _flush_worker_queue(host_role)
            while True:
                raw = await websocket.receive_text()
                hb = json.loads(raw)
                if hb.get("type") == "heartbeat" and host_role == "owner_pc":
                    presence.pc_idle_sec = max(0, int(hb.get("idle_sec", 9999)))
                    presence.pc_mic_busy = bool(hb.get("mic_busy", False))
        except WebSocketDisconnect:
            pass
        finally:
            worker_sockets[host_role].discard(websocket)
            if host_role == "owner_pc":
                presence.pc_bridge_connected = bool(worker_sockets["owner_pc"])
                if not presence.pc_bridge_connected:
                    presence.pc_idle_sec = 9999
                    presence.pc_mic_busy = False
            else:
                wake_dispatcher.worker_node_ws_online = bool(worker_sockets["app-node"])

    return app


app = create_app(enable_background_watcher=True)
