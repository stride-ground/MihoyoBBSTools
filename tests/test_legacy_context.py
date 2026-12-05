import json
from copy import deepcopy

import config as legacy_config
from cryptography.fernet import Fernet

from mhy_web.legacy_entry import execute_payload


def test_execute_payload_uses_explicit_context_and_exports_encrypted_state_without_global_leakage(monkeypatch):
    original_config = deepcopy(legacy_config.config)
    original_serverless = legacy_config.serverless
    captured = {}

    def fake_main(runtime_config):
        captured["runtime_config"] = deepcopy(runtime_config)
        legacy_config.config = deepcopy(runtime_config)
        legacy_config.config["account"]["cookie"] = "cookie_token_v2=refreshed;"
        legacy_config.config["cloud_games"]["cn"]["genshin"]["token"] = ""
        return 0, "ok"

    monkeypatch.setattr("mhy_web.legacy_entry.legacy_main.main", fake_main)
    state_key = Fernet.generate_key().decode("ascii")
    payload = {
        "state_key": state_key,
        "config": {
            "enable": True,
            "account": {"cookie": "cookie_token_v2=old;", "stoken": "stoken-value", "stuid": "10001", "mid": "mid-1"},
            "cloud_games": {"cn": {"genshin": {"token": "cloud-cn"}, "zzz": {"token": ""}}, "os": {"genshin": {"token": ""}}},
        },
    }

    result = execute_payload(payload)

    assert captured["runtime_config"]["account"]["cookie"] == "cookie_token_v2=old;"
    state_raw = Fernet(state_key.encode("ascii")).decrypt(result["account_state_enc"].encode("ascii"))
    state = json.loads(state_raw.decode("utf-8"))
    assert state["account"]["cookie"] == "cookie_token_v2=refreshed;"
    assert state["cloud_tokens"]["cn_genshin"] == ""
    assert legacy_config.serverless == original_serverless
    assert legacy_config.config == original_config


def test_initialize_config_uses_explicit_runtime_config_without_loading_yaml(monkeypatch):
    import main as legacy_main

    original_config = deepcopy(legacy_config.config)
    monkeypatch.setattr(legacy_config, "load_config", lambda: (_ for _ in ()).throw(AssertionError("不应读取 YAML")))
    runtime_config = {"enable": True, "account": {"cookie": "cookie_token_v2=cn;  ", "stoken": "", "stuid": "", "mid": ""}}
    try:
        success, message = legacy_main.initialize_config(runtime_config)
        assert success is True
        assert message is None
        assert legacy_config.config["enable"] is True
        assert legacy_config.config["account"]["cookie"] == "cookie_token_v2=cn;"
        legacy_config.config["enable"] = False
        assert runtime_config["enable"] is True
    finally:
        legacy_config.config = original_config


def test_legacy_entry_subprocess_reads_stdin_context_and_does_not_need_config_file(tmp_path):
    import os
    import subprocess
    import sys

    state_key = Fernet.generate_key().decode("ascii")
    payload = {
        "state_key": state_key,
        "config": {
            "enable": False,
            "account": {"cookie": "", "stoken": "", "stuid": "", "mid": ""},
            "device": {"name": "Xiaomi MI 6", "model": "Mi 6", "id": "", "fp": ""},
            "mihoyobbs": {"enable": False},
            "games": {"cn": {"enable": False}, "os": {"enable": False}},
            "cloud_games": {"cn": {"enable": False}, "os": {"enable": False}},
            "web_activity": {"enable": False},
        },
    }
    env = os.environ.copy()
    env["AutoMihoyoBBS_config_path"] = str(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("GITHUB_ACTIONS", None)
    repo_root = os.path.dirname(os.path.dirname(__file__))

    proc = subprocess.run(
        [sys.executable, "-m", "mhy_web.legacy_entry"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=repo_root,
        env=env,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stderr
    assert "__MHY_RESULT__" in proc.stdout
    result = json.loads(proc.stdout[proc.stdout.rfind("__MHY_RESULT__") + len("__MHY_RESULT__"):].strip().splitlines()[0])
    assert result["status_code"] == 1
    assert "Config" in result["message"]
    assert result["account_state_enc"]
    assert list(tmp_path.iterdir()) == []


def test_execute_payload_rejects_missing_explicit_config_instead_of_falling_back_to_yaml(monkeypatch):
    monkeypatch.setattr(legacy_config, "load_config", lambda: (_ for _ in ()).throw(AssertionError("不应读取 YAML")))

    result = execute_payload({"state_key": Fernet.generate_key().decode("ascii")})

    assert result["status_code"] == 1
    assert "缺少显式执行上下文" in result["message"]
    assert "不应读取 YAML" not in result["message"]
