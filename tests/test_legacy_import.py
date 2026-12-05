import json

from mhy_web.legacy_import import convert_legacy_config


def sample_legacy_config():
    return {
        "enable": True,
        "version": 16,
        "push": "",
        "account": {"cookie": "cookie_token_v2=cn;  ", "stuid": "10001", "stoken": "stoken-value", "mid": "mid-1"},
        "device": {"name": "Xiaomi MI 6", "model": "Mi 6", "id": "device-id", "fp": "device-fp"},
        "mihoyobbs": {"enable": True, "checkin": True, "checkin_list": [5, 2], "read": True, "like": False, "cancel_like": False, "share": False},
        "games": {
            "cn": {"enable": True, "useragent": "legacy-ua", "retries": 5, "genshin": {"checkin": True, "black_list": ["100"]}, "zzz": {"checkin": True, "black_list": []}},
            "os": {"enable": True, "cookie": "ltoken_v2=os;", "lang": "zh-cn", "genshin": {"checkin": True, "black_list": []}},
        },
        "cloud_games": {
            "cn": {"enable": True, "genshin": {"enable": True, "token": "cloud-cn"}, "zzz": {"enable": False, "token": "cloud-zzz"}},
            "os": {"enable": True, "lang": "zh-cn", "genshin": {"enable": True, "token": "cloud-os"}},
        },
        "competition": {"enable": False},
        "web_activity": {"enable": True, "activities": ["activity-a"]},
    }


def test_convert_legacy_config_maps_credentials_device_and_tasks_without_secret_task_config():
    conversion = convert_legacy_config(sample_legacy_config(), "旧配置账号")
    payload = conversion.payload

    assert payload.display_name == "旧配置账号"
    assert payload.enabled is True
    assert payload.credentials.cn_cookie == "cookie_token_v2=cn;"
    assert payload.credentials.stoken == "stoken-value"
    assert payload.credentials.stuid == "10001"
    assert payload.credentials.uid == "10001"
    assert payload.credentials.mid == "mid-1"
    assert payload.credentials.os_cookie == "ltoken_v2=os;"
    assert payload.credentials.cloud_genshin_cn_token == "cloud-cn"
    assert payload.credentials.cloud_zzz_cn_token == "cloud-zzz"
    assert payload.credentials.cloud_genshin_os_token == "cloud-os"
    assert payload.device["id"] == "device-id"
    assert payload.device["fp"] == "device-fp"
    assert payload.task_config["games"]["cn"]["retries"] == 5
    assert payload.task_config["games"]["cn"]["genshin"]["black_list"] == ["100"]
    assert payload.task_config["web_activity"]["activities"] == ["activity-a"]

    task_config_raw = json.dumps(payload.task_config, ensure_ascii=False)
    assert "ltoken_v2=os" not in task_config_raw
    assert "cloud-cn" not in task_config_raw
    assert "cloud-zzz" not in task_config_raw
    assert "cloud-os" not in task_config_raw


def test_convert_legacy_config_upgrades_v13_shape_to_v16():
    data = sample_legacy_config()
    data["version"] = 13
    data.pop("web_activity", None)
    data["games"]["cn"].pop("planet", None)
    data["games"]["os"].pop("planet", None)

    conversion = convert_legacy_config(data, "旧版本账号")

    assert conversion.payload.task_config["web_activity"] == {"enable": False, "activities": []}
    assert conversion.payload.task_config["games"]["cn"]["planet"] == {"checkin": False, "black_list": []}
    assert conversion.payload.task_config["games"]["os"]["planet"] == {"checkin": False, "black_list": []}
    assert conversion.payload.device["fp"] == "device-fp"


def test_import_legacy_account_encrypts_secrets_and_preserves_task_config(tmp_path):
    from cryptography.fernet import Fernet

    from mhy_web.db import connect, init_db
    from mhy_web.legacy_import import import_legacy_account
    from mhy_web.repository import decrypt_account_credentials, get_account_row
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "legacy-import.db")
    init_db(conn)
    conversion = convert_legacy_config(sample_legacy_config(), "导入账号")

    result = import_legacy_account(conn, box, conversion, created_by="test-admin")
    conn.commit()

    assert result.action == "created"
    row = get_account_row(conn, result.account_id)
    assert row["display_name"] == "导入账号"
    assert row["created_by"] == "test-admin"
    assert row["cn_cookie_enc"].startswith("enc:v1:")
    assert "cookie_token_v2=cn" not in row["cn_cookie_enc"]
    credentials = decrypt_account_credentials(box, row)
    assert credentials["cn_cookie"] == "cookie_token_v2=cn;"
    assert credentials["cloud_tokens"]["cn_genshin"] == "cloud-cn"
    task_config_raw = row["task_config_json"]
    assert "ltoken_v2=os" not in task_config_raw
    assert "cloud-cn" not in task_config_raw
    conn.close()


def test_import_legacy_account_requires_explicit_update_existing(tmp_path):
    import pytest
    from cryptography.fernet import Fernet

    from mhy_web.db import connect, init_db
    from mhy_web.legacy_import import import_legacy_account
    from mhy_web.repository import decrypt_account_credentials, get_account_row
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "legacy-import-update.db")
    init_db(conn)
    first = convert_legacy_config(sample_legacy_config(), "同名账号")
    created = import_legacy_account(conn, box, first)

    changed_data = sample_legacy_config()
    changed_data["account"]["cookie"] = "cookie_token_v2=new;"
    changed_data["games"]["cn"]["retries"] = 1
    second = convert_legacy_config(changed_data, "同名账号")
    with pytest.raises(ValueError, match="update-existing"):
        import_legacy_account(conn, box, second)

    updated = import_legacy_account(conn, box, second, update_existing=True)
    conn.commit()
    row = get_account_row(conn, created.account_id)
    credentials = decrypt_account_credentials(box, row)
    assert updated.action == "updated"
    assert updated.account_id == created.account_id
    assert credentials["cn_cookie"] == "cookie_token_v2=new;"
    assert json.loads(row["task_config_json"])["games"]["cn"]["retries"] == 1
    conn.close()


def test_import_legacy_config_cli_creates_encrypted_account_without_printing_secrets(tmp_path):
    import os
    import subprocess
    import sys

    import yaml
    from cryptography.fernet import Fernet

    from mhy_web.db import connect
    from mhy_web.repository import decrypt_account_credentials
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(sample_legacy_config(), sort_keys=False), encoding="utf-8")
    db_path = tmp_path / "cli-import.db"
    env = os.environ.copy()
    env["MHY_SECRET_KEY"] = key
    env["PYTHONIOENCODING"] = "utf-8"
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "import_legacy_config.py")

    proc = subprocess.run(
        [sys.executable, script, str(config_path), "--database", str(db_path), "--name", "CLI导入账号"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )

    combined_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, combined_output
    assert "创建" in combined_output or "created" in combined_output
    for secret in ("cookie_token_v2=cn", "stoken-value", "ltoken_v2=os", "cloud-cn", "cloud-zzz", "cloud-os"):
        assert secret not in combined_output

    box = SecretBox.from_keys([key])
    conn = connect(db_path)
    row = conn.execute("SELECT * FROM accounts WHERE display_name = ?", ("CLI导入账号",)).fetchone()
    assert row is not None
    assert row["cn_cookie_enc"].startswith("enc:v1:")
    assert decrypt_account_credentials(box, row)["cn_cookie"] == "cookie_token_v2=cn;"
    conn.close()


def test_import_legacy_config_cli_dry_run_does_not_write_or_require_secret_key(tmp_path):
    import os
    import subprocess
    import sys

    import yaml

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(sample_legacy_config(), sort_keys=False), encoding="utf-8")
    db_path = tmp_path / "dry-run.db"
    env = os.environ.copy()
    env.pop("MHY_SECRET_KEY", None)
    env.pop("MHY_SECRET_KEY_RING", None)
    env["PYTHONIOENCODING"] = "utf-8"
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "import_legacy_config.py")

    proc = subprocess.run(
        [sys.executable, script, str(config_path), "--database", str(db_path), "--name", "干跑账号", "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )

    combined_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, combined_output
    assert "未写入数据库" in combined_output
    assert "国服Cookie:有" in combined_output
    assert "cookie_token_v2=cn" not in combined_output
    assert not db_path.exists()


def test_update_existing_replaces_missing_legacy_credentials_instead_of_keeping_stale_secrets(tmp_path):
    from cryptography.fernet import Fernet

    from mhy_web.db import connect, init_db
    from mhy_web.legacy_import import import_legacy_account
    from mhy_web.repository import create_account, decrypt_account_credentials, get_account_row
    from mhy_web.schemas import AccountCreateIn, CredentialsIn
    from mhy_web.security import SecretBox

    key = Fernet.generate_key().decode()
    box = SecretBox.from_keys([key])
    conn = connect(tmp_path / "legacy-import-replace.db")
    init_db(conn)
    account_id = create_account(conn, box, AccountCreateIn(
        display_name="替换账号",
        credentials=CredentialsIn(cn_cookie="cookie_token_v2=existing;", stoken="existing-stoken", os_cookie="ltoken_v2=existing;", cloud_genshin_cn_token="existing-cloud"),
    ))

    sparse = sample_legacy_config()
    sparse["account"]["cookie"] = "cookie_token_v2=sparse;"
    sparse["account"]["stoken"] = ""
    sparse["games"]["os"]["cookie"] = ""
    sparse["cloud_games"]["cn"]["genshin"]["token"] = ""
    sparse["cloud_games"]["cn"]["zzz"]["token"] = ""
    sparse["cloud_games"]["os"]["genshin"]["token"] = ""
    conversion = convert_legacy_config(sparse, "替换账号")
    result = import_legacy_account(conn, box, conversion, update_existing=True)
    conn.commit()

    row = get_account_row(conn, account_id)
    credentials = decrypt_account_credentials(box, row)
    assert result.account_id == account_id
    assert credentials["cn_cookie"] == "cookie_token_v2=sparse;"
    assert credentials["stoken"] == ""
    assert credentials["os_cookie"] == ""
    assert credentials["cloud_tokens"] == {}
    conn.close()


def test_convert_legacy_config_drops_unknown_task_keys_that_could_contain_secrets():
    data = sample_legacy_config()
    data["games"]["cn"]["custom_secret"] = "custom-secret-value"
    data["mihoyobbs"]["custom_token"] = "custom-token-value"
    data["cloud_games"]["cn"]["custom_field"] = "custom-cloud-secret"

    conversion = convert_legacy_config(data, "未知字段账号")
    task_config_raw = json.dumps(conversion.payload.task_config, ensure_ascii=False)

    assert "custom-secret-value" not in task_config_raw
    assert "custom-token-value" not in task_config_raw
    assert "custom-cloud-secret" not in task_config_raw
    assert "custom_secret" not in task_config_raw
    assert conversion.payload.task_config["games"]["cn"]["retries"] == 5


def test_convert_legacy_config_drops_unknown_device_keys():
    data = sample_legacy_config()
    data["device"]["custom_secret"] = "device-secret-value"

    conversion = convert_legacy_config(data, "设备字段账号")

    assert "custom_secret" not in conversion.payload.device
    assert json.dumps(conversion.payload.device, ensure_ascii=False).find("device-secret-value") == -1
