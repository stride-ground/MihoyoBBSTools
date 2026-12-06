import json
from types import SimpleNamespace

from cryptography.fernet import Fernet

from mhy_web.db import connect, init_db
from mhy_web.repository import create_account, decrypt_account_credentials, get_account_row
from mhy_web.runner import build_legacy_config
from mhy_web.schemas import AccountCreateIn, CredentialsIn


def test_build_legacy_config_maps_account_credentials_and_tasks(tmp_path):
    key = Fernet.generate_key().decode()
    from mhy_web.security import SecretBox

    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "runner.db")
    init_db(conn)
    payload = AccountCreateIn(
        display_name="runner",
        credentials=CredentialsIn(
            cn_cookie="cookie_token_v2=cn;",
            stoken="stoken-value",
            os_cookie="ltoken_v2=os;",
            stuid="10001",
            mid="mid-1",
            cloud_genshin_cn_token="cloud-cn",
            cloud_zzz_cn_token="cloud-zzz",
            cloud_genshin_os_token="cloud-os",
        ),
    )
    account_id = create_account(conn, box, payload)
    row = get_account_row(conn, account_id)
    credentials = decrypt_account_credentials(box, row)
    cfg = build_legacy_config(row, credentials)
    conn.close()

    assert cfg["account"]["cookie"] == "cookie_token_v2=cn;"
    assert cfg["account"]["stoken"] == "stoken-value"
    assert cfg["account"]["stuid"] == "10001"
    assert cfg["account"]["mid"] == "mid-1"
    assert cfg["games"]["os"]["cookie"] == "ltoken_v2=os;"
    assert cfg["cloud_games"]["cn"]["genshin"]["token"] == "cloud-cn"
    assert cfg["cloud_games"]["cn"]["zzz"]["token"] == "cloud-zzz"
    assert cfg["cloud_games"]["os"]["genshin"]["token"] == "cloud-os"
    assert cfg["games"]["cn"]["genshin"]["checkin"] is True
    assert cfg["games"]["cn"]["honkai_sr"]["checkin"] is False


def test_persist_account_state_does_not_blank_identity_after_stoken_error(tmp_path):
    from mhy_web.runner import persist_account_state
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "runner-persist.db")
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(
        display_name="runner",
        credentials=CredentialsIn(cn_cookie="cookie_token_v2=cn;", stoken="stoken-value", stuid="10001", mid="mid-1"),
    ))

    persist_account_state(conn, box, account_id, {
        "account": {"cookie": "cookie_token_v2=cn;", "stoken": "StokenError", "stuid": "", "mid": ""},
    })
    row = get_account_row(conn, account_id)
    credentials = decrypt_account_credentials(box, row)
    assert row["stuid"] == "10001"
    assert row["mid"] == "mid-1"
    assert credentials["stoken"] == "stoken-value"
    conn.close()


def test_persist_account_state_can_clear_invalid_cloud_tokens(tmp_path):
    from mhy_web.runner import persist_account_state
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "runner-cloud-state.db")
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(
        display_name="cloud-runner",
        credentials=CredentialsIn(cloud_genshin_cn_token="cloud-cn", cloud_zzz_cn_token="cloud-zzz"),
    ))

    persist_account_state(conn, box, account_id, {
        "account": {},
        "cloud_tokens": {"cn_genshin": "", "cn_zzz": "cloud-zzz", "os_genshin": ""},
    })
    row = get_account_row(conn, account_id)
    credentials = decrypt_account_credentials(box, row)
    assert credentials["cloud_tokens"] == {"cn_zzz": "cloud-zzz"}
    assert row["cloud_token_keys"] == "cn_zzz"
    conn.close()


def test_runner_passes_explicit_context_on_stdin_and_persists_encrypted_refreshed_credentials(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    from mhy_web.security import SecretBox
    from mhy_web.runner import RunnerManager
    from mhy_web.settings import Settings

    box = SecretBox.from_keys([key])
    db_path = tmp_path / "runner-context.db"
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(
        display_name="context-runner",
        credentials=CredentialsIn(cn_cookie="cookie_token_v2=old;", stoken="stoken-value", stuid="10001", mid="mid-1"),
    ))
    from mhy_web.repository import insert_run_record
    run_id = insert_run_record(conn, account_id, "manual")
    conn.commit()
    conn.close()

    exported_state_tokens = []

    def fake_run(*args, **kwargs):
        assert "input" in kwargs
        payload = json.loads(kwargs["input"])
        assert payload["config"]["account"]["cookie"] == "cookie_token_v2=old;"
        assert "AutoMihoyoBBS_config_path" not in kwargs["env"]
        state_key = payload["state_key"].encode("ascii")
        state = {"account": {"cookie": "cookie_token_v2=refreshed;", "stoken": "stoken-value", "stuid": "10001", "mid": "mid-1"}}
        encrypted_state = Fernet(state_key).encrypt(json.dumps(state).encode("utf-8")).decode("ascii")
        exported_state_tokens.append(encrypted_state)
        result = {"status_code": 0, "message": "ok", "error_type": None, "account_state_enc": encrypted_state}
        return SimpleNamespace(stdout="__MHY_RESULT__" + json.dumps(result, ensure_ascii=False), stderr="", returncode=0)

    monkeypatch.setattr("mhy_web.runner.subprocess.run", fake_run)
    monkeypatch.setattr("mhy_web.runner.route_event_notification", lambda *args, **kwargs: {})
    monkeypatch.setattr("mhy_web.runner.send_admin_daily_digest", lambda *args, **kwargs: "skipped")
    settings = Settings(
        env="test", secret_key=key, secret_key_ring=(key,), admin_username="admin", admin_password="correct-horse",
        session_secret="test-session-secret", database_path=db_path, web_host="127.0.0.1", web_port=8000, smtp_password=None,
    )
    runner = RunnerManager(db_path, settings, box)
    try:
        runner._execute(run_id, account_id)
    finally:
        runner.shutdown()

    conn = connect(db_path)
    row = get_account_row(conn, account_id)
    credentials = decrypt_account_credentials(box, row)
    run_row = conn.execute("SELECT output_tail_safe FROM run_records WHERE id = ?", (run_id,)).fetchone()
    assert credentials["cn_cookie"] == "cookie_token_v2=refreshed;"
    assert "cookie_token_v2=refreshed" not in run_row["output_tail_safe"]
    assert exported_state_tokens[0] not in run_row["output_tail_safe"]
    conn.close()
