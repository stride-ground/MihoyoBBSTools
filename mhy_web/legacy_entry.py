"""Subprocess entrypoint for executing the legacy flat-module sign-in runtime.

The parent process passes one explicit account execution context as JSON on
stdin. Legacy modules still use their internal global config object, but this
entrypoint owns the process boundary: no plaintext YAML is read or written, and
mutable credential state is exported in the structured result.
"""

from __future__ import annotations

import json
import sys
import traceback
from copy import deepcopy
from typing import Any

import config as legacy_config
import main as legacy_main
from cryptography.fernet import Fernet
from error import CookieError, StokenError

RESULT_PREFIX = "__MHY_RESULT__"


def _export_account_state() -> dict[str, Any]:
    account = legacy_config.config.get("account") or {}
    cloud_games = legacy_config.config.get("cloud_games") or {}
    cn_cloud = cloud_games.get("cn") or {}
    os_cloud = cloud_games.get("os") or {}
    return {
        "account": {
            "cookie": str(account.get("cookie") or ""),
            "stoken": str(account.get("stoken") or ""),
            "stuid": str(account.get("stuid") or ""),
            "mid": str(account.get("mid") or ""),
        },
        "cloud_tokens": {
            "cn_genshin": str((cn_cloud.get("genshin") or {}).get("token") or ""),
            "cn_zzz": str((cn_cloud.get("zzz") or {}).get("token") or ""),
            "os_genshin": str((os_cloud.get("genshin") or {}).get("token") or ""),
        },
    }


def _encrypt_account_state(state_key: str) -> str:
    state = _export_account_state()
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Fernet(state_key.encode("ascii")).encrypt(raw).decode("ascii")


def execute_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute one explicit account context inside this disposable subprocess."""
    previous_config = deepcopy(legacy_config.config)
    previous_serverless = legacy_config.serverless
    legacy_config.serverless = True
    try:
        try:
            runtime_config = payload.get("config")
            if not isinstance(runtime_config, dict):
                raise ValueError("缺少显式执行上下文")
            status_code, message = legacy_main.main(runtime_config)
            result: dict[str, Any] = {"status_code": status_code, "message": message, "error_type": None}
        except CookieError as exc:
            result = {"status_code": 1, "message": str(exc), "error_type": "credential_expired"}
        except StokenError as exc:
            result = {"status_code": 1, "message": str(exc), "error_type": "credential_expired"}
        except Exception as exc:  # subprocess boundary: convert unexpected failures into structured output
            result = {
                "status_code": 1,
                "message": f"{exc.__class__.__name__}: {exc}",
                "error_type": "failure",
                "traceback_tail": traceback.format_exc()[-2000:],
            }

        state_key = str(payload.get("state_key") or "")
        if state_key:
            try:
                result["account_state_enc"] = _encrypt_account_state(state_key)
            except Exception:
                result["account_state_export_error"] = "账号状态导出失败"
        return result
    finally:
        legacy_config.serverless = previous_serverless
        legacy_config.config = previous_config


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload.get("config"), dict):
            raise ValueError("缺少显式执行上下文")
        result = execute_payload(payload)
    except Exception as exc:
        result = {
            "status_code": 1,
            "message": f"执行上下文读取失败: {exc.__class__.__name__}",
            "error_type": "failure",
        }
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
