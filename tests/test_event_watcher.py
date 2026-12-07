"""TDD-тесты сборщика дельты событий, авто-пояса владельца и анти-спам коалесцера (`jarvis/event_watcher.py`)."""
from __future__ import annotations

from datetime import datetime, timezone

from jarvis.event_watcher import EventClassifier, EventStore, JarvisEvent, PresenceState, extract_events_from_snapshot


def test_routine_waiting_session_held_at_night_in_sakhalin_tz(tmp_path):
    store = EventStore(str(tmp_path / "state.sqlite3"))
    clf = EventClassifier(store=store)
    # 16:30 UTC == 03:30 Asia/Sakhalin (глубокая ночь!)
    now_utc = datetime(2026, 12, 6, 16, 30, tzinfo=timezone.utc)
    state = PresenceState(pc_idle_sec=9999, pc_mic_busy=False, owner_tz="Asia/Sakhalin", driving_mode=False)
    ev = JarvisEvent(id="ai-1", kind="ai_waiting", severity="normal", title="Вопрос Клода", summary="Откатываем?")
    assert clf.decide_delivery(ev, state, now_utc) == "hold_quiet_hours"


def test_driving_mode_overrides_quiet_hours_for_active_work(tmp_path):
    store = EventStore(str(tmp_path / "state.sqlite3"))
    clf = EventClassifier(store=store)
    now_utc = datetime(2026, 12, 6, 16, 30, tzinfo=timezone.utc)
    state = PresenceState(pc_idle_sec=9999, pc_mic_busy=False, owner_tz="Asia/Sakhalin", driving_mode=True)
    ev = JarvisEvent(id="ai-1", kind="ai_waiting", severity="normal", title="Вопрос Клода", summary="Откатываем?")
    assert clf.decide_delivery(ev, state, now_utc) == "push_mobile_now"


def test_p0_disaster_pushes_immediately_even_at_night(tmp_path):
    store = EventStore(str(tmp_path / "state.sqlite3"))
    clf = EventClassifier(store=store)
    now_utc = datetime(2026, 12, 6, 16, 30, tzinfo=timezone.utc)
    state = PresenceState(pc_idle_sec=9999, pc_mic_busy=False, owner_tz="Asia/Sakhalin", driving_mode=False)
    ev = JarvisEvent(id="zbx-1", kind="infra_p0", severity="p0", title="Упал узел БД", summary="High/Disaster")
    assert clf.decide_delivery(ev, state, now_utc) == "push_mobile_now"


def test_at_desk_speaks_on_pc_unless_mic_busy(tmp_path):
    store = EventStore(str(tmp_path / "state.sqlite3"))
    clf = EventClassifier(store=store)
    now_utc = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)  # 12:00 MSK
    ev = JarvisEvent(id="ai-2", kind="ai_error", severity="high", title="Ошибка сборки", summary="Пайплайн упал")

    free_desk = PresenceState(pc_idle_sec=15, pc_mic_busy=False, owner_tz="Europe/Moscow", driving_mode=False)
    assert clf.decide_delivery(ev, free_desk, now_utc) == "speak_pc"

    busy_call = PresenceState(pc_idle_sec=15, pc_mic_busy=True, owner_tz="Europe/Moscow", driving_mode=False)
    assert clf.decide_delivery(ev, busy_call, now_utc) == "silent_pc_badge"


def test_seen_event_suppressed_and_routine_done_batched(tmp_path):
    store = EventStore(str(tmp_path / "state.sqlite3"))
    clf = EventClassifier(store=store)
    now_utc = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    away = PresenceState(pc_idle_sec=600, pc_mic_busy=False, owner_tz="Europe/Moscow", driving_mode=False)
    ev_done = JarvisEvent(id="ai-done-9", kind="ai_done", severity="low", title="Готово", summary="Собрано")
    assert clf.decide_delivery(ev_done, away, now_utc) == "batch_10m"

    store.mark_delivered("ai-done-9", fingerprint=ev_done.fingerprint())
    assert clf.decide_delivery(ev_done, away, now_utc) == "suppress_seen"


def test_extract_events_from_snapshot_parses_sessions_mail_and_alerts():
    snap = {
        "ai_sessions": {
            "items": [
                {"id": "ai-1", "kind": "waiting_for_answer", "provider_label": "Claude Code", "project": "Марка", "session_title": "PR 260", "summary": "Подтверди деплой"}
            ]
        },
        "mail_hub": {
            "important": [
                {"id": "m-1", "from": "dir@example.com", "subject": "Срочно счёт", "snippet": "Пришлите счёт"}
            ]
        },
    }
    evs = extract_events_from_snapshot(snap)
    assert len(evs) == 2
    assert evs[0].kind == "ai_waiting"
    assert evs[1].kind == "important_mail"
