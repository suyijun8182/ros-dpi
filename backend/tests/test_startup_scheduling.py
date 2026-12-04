from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi.testclient import TestClient

from app import main
from app.security import current_user


def test_compliance_and_polling_continue_while_startup_serializes_heavy_jobs(monkeypatch):
    entered, release, updated = Event(), Event(), Event()
    attempted = Event()
    order = []

    def load_cache():
        entered.set()
        if release.wait(10):
            order.append("cache")

    def run_update():
        attempted.set()
        main._safe(lambda: (order.append("update"), updated.set()), "asn-db", heavy=True)()

    monkeypatch.setattr(main, "ensure_admin", lambda: None)
    monkeypatch.setattr(main.registry, "load", lambda: None)
    monkeypatch.setattr(main.registry, "load_state", lambda: None)
    monkeypatch.setattr(main, "_apply_saved", lambda: None)
    monkeypatch.setattr(main, "_load_rule_cache", load_cache)
    monkeypatch.setattr(main, "_share_startup", lambda: order.append("share"))
    monkeypatch.setattr(main, "_refresh_local", lambda: order.append("local"))
    monkeypatch.setitem(main.app.dependency_overrides, current_user, lambda: "api:test")

    client = TestClient(main.app)
    with ThreadPoolExecutor(max_workers=3) as executor:
        ready = executor.submit(main._on_db_ready)
        try:
            assert entered.wait(2)
            ready.result(timeout=2)
            update = executor.submit(run_update)
            assert attempted.wait(2)
            poll = executor.submit(main._safe(lambda: order.append("poll"), "singbox"))
            request = executor.submit(client.get, "/api/compliance")

            response = request.result(timeout=2)
            assert response.status_code == 200
            assert {"syslog", "retention", "usage"} <= response.json().keys()
            poll.result(timeout=2)
            assert not updated.is_set()
        finally:
            release.set()
        update.result(timeout=2)

    assert order == ["poll", "cache", "share", "local", "update"]
