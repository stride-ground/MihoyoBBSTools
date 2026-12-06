import sqlite3
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from mhy_web.main import create_app
from mhy_web.settings import Settings


@pytest.fixture()
def key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture()
def client(tmp_path: Path, key: str) -> TestClient:
    db_path = tmp_path / "test.db"
    settings = Settings(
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
    return TestClient(create_app(settings=settings, database_path=db_path))


def login(client: TestClient) -> str:
    response = client.post("/api/auth/login", json={"username": "admin", "password": "correct-horse"})
    assert response.status_code == 200
    return response.json()["csrf_token"]


def legacy_yaml(cookie_value: str = "cookie_token_v2=batch-secret;") -> str:
    return yaml.safe_dump(
        {
            "enable": True,
            "version": 16,
            "account": {"cookie": cookie_value, "stuid": "10001", "stoken": "stoken-batch-secret", "mid": "mid-1"},
            "device": {"name": "Xiaomi MI 6", "model": "Mi 6", "id": "device-id", "fp": "device-fp"},
            "mihoyobbs": {"enable": True, "checkin": True, "checkin_list": [5, 2]},
            "games": {"cn": {"enable": True, "genshin": {"checkin": True}}, "os": {"enable": False}},
            "cloud_games": {"cn": {"enable": False}, "os": {"enable": False}},
            "web_activity": {"enable": False, "activities": []},
        },
        allow_unicode=True,
        sort_keys=False,
    )


def import_payload(items, update_existing=False):
    return {
        "update_existing": update_existing,
        "items": [
            {"filename": filename, "display_name": display_name, "content": content}
            for filename, display_name, content in items
        ],
    }


def test_batch_import_creates_multiple_accounts_in_order_without_echoing_secrets(client: TestClient, tmp_path: Path):
    csrf = login(client)
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([
            ("a.yaml", "账号A", legacy_yaml("cookie_token_v2=batch-a;")),
            ("b.yaml", "账号B", legacy_yaml("cookie_token_v2=batch-b;")),
        ]),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert body["succeeded"] == 2
    assert body["failed"] == 0
    assert [item["filename"] for item in body["results"]] == ["a.yaml", "b.yaml"]
    assert [item["status"] for item in body["results"]] == ["created", "created"]
    assert all(item["account_id"] for item in body["results"])
    assert "batch-a" not in response.text
    assert "batch-b" not in response.text
    assert "stoken-batch-secret" not in response.text

    rows = sqlite3.connect(tmp_path / "test.db").execute(
        "SELECT display_name, cn_cookie_enc, stoken_enc FROM accounts ORDER BY id"
    ).fetchall()
    assert [row[0] for row in rows] == ["账号A", "账号B"]
    assert all(row[1].startswith("enc:v1:") for row in rows)
    assert "batch-a" not in "".join(row[1] for row in rows)
    assert "stoken-batch-secret" not in "".join(row[2] for row in rows)


def test_failed_item_does_not_stop_later_items_and_errors_do_not_echo_yaml(client: TestClient):
    csrf = login(client)
    bad_yaml = "account:\n  cookie: 'cookie_token_v2=unclosed-secret;\n  stoken: 'stoken-unclosed-secret'"
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([
            ("bad.yaml", "坏文件", bad_yaml),
            ("good.yaml", "好文件", legacy_yaml("cookie_token_v2=good-secret;")),
        ]),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["status"] for item in body["results"]] == ["failed", "created"]
    assert body["results"][0]["error"] == "YAML 解析失败；请检查文件格式"
    assert "unclosed-secret" not in response.text
    assert "good-secret" not in response.text


def test_unsupported_version_error_does_not_echo_version_content(client: TestClient):
    csrf = login(client)
    secret_like_version = "version-cookie_token_v2=version-secret"
    content = legacy_yaml().replace("version: 16", f"version: {secret_like_version}")
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([("old.yaml", "旧版本", content)]),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["status"] == "failed"
    assert "version-secret" not in response.text


def test_items_are_processed_sequentially_so_later_duplicate_sees_earlier_create(client: TestClient):
    csrf = login(client)
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([
            ("first.yaml", "同名账号", legacy_yaml("cookie_token_v2=first-secret;")),
            ("second.yaml", "同名账号", legacy_yaml("cookie_token_v2=second-secret;")),
        ]),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["status"] for item in body["results"]] == ["created", "failed"]
    assert body["results"][1]["error"] == "同名账号已存在；如确认覆盖凭据、设备和任务配置，请显式允许更新既有账号"
    assert "first-secret" not in response.text
    assert "second-secret" not in response.text


def test_update_existing_requires_explicit_flag_and_then_replaces_credentials(client: TestClient, tmp_path: Path, key: str):
    csrf = login(client)
    created = client.post(
        "/api/accounts/manual",
        json={"display_name": "覆盖目标", "credentials": {"cn_cookie": "cookie_token_v2=old-secret;", "stoken": "old-stoken", "stuid": "10001", "mid": "mid-1"}},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201, created.text
    account_id = created.json()["id"]

    payload = import_payload([("new.yaml", "覆盖目标", legacy_yaml("cookie_token_v2=new-secret;"))])
    rejected = client.post("/api/accounts/import-legacy", json=payload, headers={"X-CSRF-Token": csrf})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["results"][0]["status"] == "failed"

    payload["update_existing"] = True
    updated = client.post("/api/accounts/import-legacy", json=payload, headers={"X-CSRF-Token": csrf})
    assert updated.status_code == 200, updated.text
    result = updated.json()["results"][0]
    assert result["status"] == "updated"
    assert result["account_id"] == account_id
    assert "new-secret" not in updated.text

    from mhy_web.repository import decrypt_account_credentials, get_account_row
    from mhy_web.security import SecretBox

    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    credentials = decrypt_account_credentials(SecretBox.from_keys([key]), row)
    assert credentials["cn_cookie"] == "cookie_token_v2=new-secret;"
    conn.close()


def test_import_audit_logs_do_not_contain_yaml_secrets(client: TestClient, tmp_path: Path):
    csrf = login(client)
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([
            ("bad.yaml", "坏文件", "account:\n  cookie: 'cookie_token_v2=audit-secret;\n"),
            ("good.yaml", "好文件", legacy_yaml("cookie_token_v2=audit-good-secret;")),
        ]),
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200, response.text

    rows = sqlite3.connect(tmp_path / "test.db").execute(
        "SELECT action, detail_json_safe FROM audit_logs WHERE action LIKE 'account.import_legacy%'"
    ).fetchall()
    assert {row[0] for row in rows} == {"account.import_legacy", "account.import_legacy.failed"}
    serialized = "\n".join(row[1] for row in rows)
    assert "audit-secret" not in serialized
    assert "audit-good-secret" not in serialized
    assert "cookie_token" not in serialized
    assert "bad.yaml" in serialized
    assert "good.yaml" in serialized


def test_legacy_import_requires_login_csrf_and_enforces_batch_limits(client: TestClient):
    payload = import_payload([("a.yaml", "账号A", legacy_yaml())])
    assert client.post("/api/accounts/import-legacy", json=payload).status_code == 401

    login(client)
    assert client.post("/api/accounts/import-legacy", json=payload).status_code == 403

    too_many = {
        "update_existing": False,
        "items": [{"filename": f"{index}.yaml", "display_name": f"账号{index}", "content": legacy_yaml()} for index in range(51)],
    }
    csrf = login(client)
    response = client.post("/api/accounts/import-legacy", json=too_many, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 422

    too_large = import_payload([("large.yaml", "大文件", "x" * (256 * 1024 + 1))])
    response = client.post("/api/accounts/import-legacy", json=too_large, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 422


def test_signin_page_contains_legacy_yaml_batch_import_ui(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200
    assert "YAML 转换导入" in response.text
    assert "legacyYamlFiles" in response.text
    assert 'id="legacyYamlFiles"' in response.text
    assert 'aria-hidden="true"' in response.text
    assert 'tabindex="-1"' in response.text
    assert "legacyImportOverwrite" in response.text
    assert "legacyImportRows" in response.text
    assert "startLegacyImport" in response.text
    assert "每次最多 50 个文件" in response.text

    app_js = (Path(__file__).parents[1] / "mhy_web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "/api/accounts/import-legacy" in app_js
    assert "readLegacyYamlFiles" in app_js
    assert "renderLegacyImportRows" in app_js
    assert "submitLegacyYamlImport" in app_js
    assert "覆盖同名账号" in app_js


def test_legacy_import_content_size_limit_is_enforced_as_utf8_bytes(client: TestClient):
    csrf = login(client)
    multibyte_content = "界" * 90000
    assert len(multibyte_content) < 256 * 1024
    assert len(multibyte_content.encode("utf-8")) > 256 * 1024
    response = client.post(
        "/api/accounts/import-legacy",
        json=import_payload([("large.yaml", "大文件", multibyte_content)]),
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert multibyte_content not in response.text
    assert "界界界" not in response.text


def test_validation_errors_do_not_echo_secret_input_values(client: TestClient):
    csrf = login(client)
    response = client.post(
        "/api/accounts/manual",
        json={"display_name": "验证错误", "credentials": {"custom_secret": "cookie_token_v2=validation-secret;"}},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert "validation-secret" not in response.text
    assert "custom_secret" in response.text
