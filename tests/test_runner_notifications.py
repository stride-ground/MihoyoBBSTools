import json
from types import SimpleNamespace

from cryptography.fernet import Fernet

from mhy_web.db import connect, init_db
from mhy_web.legacy_entry import RESULT_PREFIX
from mhy_web.repository import create_account, insert_run_record
from mhy_web.runner import RunnerManager
from mhy_web.schemas import AccountCreateIn
from mhy_web.security import SecretBox
from mhy_web.settings import Settings


def make_settings(db_path, key):
    return Settings(
        env="test",
        secret_key=key,
        secret_key_ring=(key,),
        admin_username="admin",
        admin_password="correct-horse",
        session_secret="test-session-secret",
        database_path=db_path,
        web_host="127.0.0.1",
        web_port=8000,
        smtp_password=None,
    )


def test_scheduled_run_does_not_route_notification_inside_runner(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    db_path = tmp_path / "runner-notify.db"
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(display_name="调度账号"))
    run_id = insert_run_record(conn, account_id, "schedule")
    conn.commit()
    conn.close()

    payload = {"status_code": 1, "message": "network timeout", "error_type": "failure"}
    monkeypatch.setattr(
        "mhy_web.runner.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=RESULT_PREFIX + json.dumps(payload, ensure_ascii=False),
            stderr="",
            returncode=0,
        ),
    )
    route_calls = []
    monkeypatch.setattr("mhy_web.runner.route_event_notification", lambda *args, **kwargs: route_calls.append((args, kwargs)) or {})
    monkeypatch.setattr("mhy_web.runner.send_admin_daily_digest", lambda *args, **kwargs: "skipped")

    runner = RunnerManager(db_path, make_settings(db_path, key), box)
    try:
        runner._execute(run_id, account_id)
    finally:
        runner.shutdown()

    assert route_calls == []


def test_manual_run_routes_notification_into_quiet_hours_queue(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    db_path = tmp_path / "manual-notify.db"
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(display_name="手动账号"))
    run_id = insert_run_record(conn, account_id, "manual")
    conn.commit()
    conn.close()

    payload = {"status_code": 1, "message": "network timeout", "error_type": "failure"}
    monkeypatch.setattr(
        "mhy_web.runner.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=RESULT_PREFIX + json.dumps(payload, ensure_ascii=False),
            stderr="",
            returncode=0,
        ),
    )
    route_calls = []
    monkeypatch.setattr("mhy_web.runner.route_event_notification", lambda *args, **kwargs: route_calls.append((args, kwargs)) or {})
    digest_calls = []
    monkeypatch.setattr("mhy_web.runner.send_admin_daily_digest", lambda *args, **kwargs: digest_calls.append((args, kwargs)) or "skipped")

    runner = RunnerManager(db_path, make_settings(db_path, key), box)
    try:
        runner._execute(run_id, account_id)
    finally:
        runner.shutdown()

    assert len(route_calls) == 1
    assert route_calls[0][1]["not_before"]
    assert digest_calls and digest_calls[0][1]["not_before"] == route_calls[0][1]["not_before"]
