"""Serial execution adapter between the web service and the legacy CLI runtime."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import config as legacy_config
from cryptography.fernet import Fernet

from .db import connect, init_db, utcnow
from .legacy_entry import RESULT_PREFIX
from .notifier import event_from_account_row, notification_not_before, route_event_notification, send_admin_daily_digest
from .repository import (
    decrypt_account_credentials,
    decrypt_cloud_tokens,
    encrypt_cloud_tokens,
    finish_run_record,
    get_account_row,
    get_notification_settings_row,
    insert_run_record,
    update_account_run_state,
)
from .security import SecretBox, redact_text
from .settings import Settings

RUN_STATUS_MAP = {
    0: "success",
    1: "failed",
    2: "partial",
    3: "captcha",
}


def deep_merge_missing_defaults(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge UI task selections into the legacy config without deleting legacy-only keys."""
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge_missing_defaults(base[key], value)
        else:
            base[key] = value
    return base


def build_legacy_config(account: sqlite3.Row, credentials: dict[str, Any]) -> dict[str, Any]:
    cfg = legacy_config.copy_config()
    cfg["enable"] = bool(account["enabled"])
    cfg["account"]["cookie"] = credentials["cn_cookie"]
    cfg["account"]["stuid"] = credentials["stuid"]
    cfg["account"]["stoken"] = credentials["stoken"]
    cfg["account"]["mid"] = credentials["mid"]

    device = json.loads(account["device_json"] or "{}")
    if device:
        deep_merge_missing_defaults(cfg["device"], device)

    task_config = json.loads(account["task_config_json"] or "{}")
    for section in ("mihoyobbs", "games", "cloud_games", "web_activity"):
        if section in task_config:
            deep_merge_missing_defaults(cfg[section], task_config[section])

    cfg["games"]["os"]["cookie"] = credentials["os_cookie"]
    cloud_tokens = credentials["cloud_tokens"]
    cfg["cloud_games"]["cn"]["genshin"]["token"] = cloud_tokens.get("cn_genshin", "")
    cfg["cloud_games"]["cn"]["zzz"]["token"] = cloud_tokens.get("cn_zzz", "")
    cfg["cloud_games"]["os"]["genshin"]["token"] = cloud_tokens.get("os_genshin", "")
    return cfg


def _extract_result(output: str) -> dict[str, Any]:
    marker_index = output.rfind(RESULT_PREFIX)
    if marker_index < 0:
        return {"status_code": 1, "message": "legacy runtime 未返回结构化结果", "error_type": "failure"}
    raw = output[marker_index + len(RESULT_PREFIX):].strip().splitlines()[0]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"status_code": 1, "message": "legacy runtime 结果解析失败", "error_type": "failure"}


def decrypt_account_state(result: dict[str, Any], state_key: str) -> dict[str, Any]:
    token = result.get("account_state_enc")
    if not token or not state_key:
        return {}
    try:
        raw = Fernet(state_key.encode("ascii")).decrypt(str(token).encode("ascii"))
        state = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def persist_account_state(conn: sqlite3.Connection, box: SecretBox, account_id: int, state: dict[str, Any]) -> bool:
    """Persist mutable credential state exported by one explicit legacy execution."""
    row = get_account_row(conn, account_id)
    if not row:
        return False
    account_cfg = state.get("account") or {}
    updates: dict[str, Any] = {}
    if account_cfg.get("cookie") and account_cfg.get("cookie") != "CookieError":
        updates["cn_cookie_enc"] = box.encrypt_secret(str(account_cfg["cookie"])) or ""
    if account_cfg.get("stoken") and account_cfg.get("stoken") != "StokenError":
        updates["stoken_enc"] = box.encrypt_secret(str(account_cfg["stoken"])) or ""
    for key in ("stuid", "mid"):
        # legacy clear_stoken() mutates these fields to empty strings after a failure;
        # never persist that destructive cleanup over the web credential store.
        if account_cfg.get(key):
            updates[key] = str(account_cfg[key])

    cloud_state = state.get("cloud_tokens")
    if isinstance(cloud_state, dict):
        existing_tokens = decrypt_cloud_tokens(box, row["cloud_tokens_enc_json"])
        changed = False
        for key in ("cn_genshin", "cn_zzz", "os_genshin"):
            if key not in cloud_state:
                continue
            value = str(cloud_state.get(key) or "")
            if value:
                if existing_tokens.get(key) != value:
                    existing_tokens[key] = value
                    changed = True
            elif key in existing_tokens:
                existing_tokens.pop(key, None)
                changed = True
        if changed:
            updates["cloud_tokens_enc_json"] = encrypt_cloud_tokens(box, existing_tokens)
            updates["cloud_token_keys"] = ",".join(sorted(existing_tokens))

    if not updates:
        return False
    updates["updated_at"] = utcnow()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    conn.execute(f"UPDATE accounts SET {assignments} WHERE id = ?", (*updates.values(), account_id))
    return True


class RunnerManager:
    """One-worker serial executor. The legacy runtime mutates global config, so parallel execution is unsafe."""

    def __init__(self, database_path: str | Path, settings: Settings, box: SecretBox, *, repo_root: str | Path | None = None):
        self.database_path = Path(database_path)
        self.settings = settings
        self.box = box
        self.repo_root = Path(repo_root or Path(__file__).resolve().parents[1])
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mhy-runner")

    def start(self, account_id: int, trigger_type: str = "manual") -> int:
        conn = connect(self.database_path)
        try:
            init_db(conn)
            if not get_account_row(conn, account_id):
                raise ValueError("账号不存在")
            run_id = insert_run_record(conn, account_id, trigger_type)
            conn.commit()
        finally:
            conn.close()
        self.executor.submit(self._execute, run_id, account_id)
        return run_id

    def _execute(self, run_id: int, account_id: int) -> None:
        started = time.monotonic()
        conn = connect(self.database_path)
        plaintext_secrets: list[str | None] = []
        try:
            init_db(conn)
            account = get_account_row(conn, account_id)
            if not account:
                raise ValueError("账号不存在")
            run_row = conn.execute("SELECT trigger_type FROM run_records WHERE id = ?", (run_id,)).fetchone()
            trigger_type = run_row["trigger_type"] if run_row else "manual"
            credentials = decrypt_account_credentials(self.box, account)
            plaintext_secrets = [
                credentials["cn_cookie"],
                credentials["stoken"],
                credentials["os_cookie"],
                *credentials["cloud_tokens"].values(),
            ]
            cfg = build_legacy_config(account, credentials)

            state_key = Fernet.generate_key().decode("ascii")
            payload_json = json.dumps({"config": cfg, "state_key": state_key}, ensure_ascii=False)
            env = os.environ.copy()
            env.pop("AutoMihoyoBBS_config_path", None)
            env["PYTHONIOENCODING"] = "utf-8"
            env.pop("GITHUB_ACTIONS", None)
            proc = subprocess.run(
                [sys.executable, "-m", "mhy_web.legacy_entry"],
                cwd=self.repo_root,
                env=env,
                input=payload_json,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
            )
            combined_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
            result = _extract_result(combined_output)
            account_state = decrypt_account_state(result, state_key)
            if account_state:
                state_account = account_state.get("account") or {}
                state_cloud = account_state.get("cloud_tokens") or {}
                plaintext_secrets.extend([
                    state_account.get("cookie"),
                    state_account.get("stoken"),
                    *state_cloud.values(),
                ])
                persist_account_state(conn, self.box, account_id, account_state)

            status_code = int(result.get("status_code", 1))
            status = RUN_STATUS_MAP.get(status_code, "failed")
            error_type = result.get("error_type")
            if status == "captcha":
                error_type = "captcha"
            elif status == "failed" and not error_type:
                error_type = "failure"
            if proc.returncode != 0 and status == "success":
                status = "failed"
                error_type = "failure"

            output_for_record = combined_output
            exported_state_token = result.get("account_state_enc")
            if exported_state_token:
                output_for_record = output_for_record.replace(str(exported_state_token), "[account-state-ciphertext]")
            safe_message = redact_text(str(result.get("message") or ""), plaintext_secrets)
            safe_output = redact_text(output_for_record, plaintext_secrets)[-4000:]
            duration_ms = int((time.monotonic() - started) * 1000)
            finish_run_record(
                conn,
                run_id,
                status=status,
                summary={"status_code": status_code},
                error_type=error_type,
                error_message_safe=safe_message,
                output_tail_safe=safe_output,
                duration_ms=duration_ms,
            )
            update_account_run_state(conn, account_id, status, error_type)

            if trigger_type == "manual" and status in {"failed", "partial", "captcha", "success"}:
                settings_row = get_notification_settings_row(conn)
                event_type = "success" if status == "success" else ("captcha" if status == "captcha" else ("credential_expired" if error_type == "credential_expired" else "failure"))
                event = event_from_account_row(
                    account,
                    event_type=event_type,
                    module="legacy_signin",
                    message=safe_message or ("签到成功。" if status == "success" else "签到失败，需要手动处理。"),
                )
                not_before = notification_not_before(timezone_name=self.settings.schedule_timezone)
                route_event_notification(
                    conn,
                    self.box,
                    account=account,
                    settings=settings_row,
                    event=event,
                    env_smtp_password=self.settings.smtp_password,
                    not_before=not_before,
                )
                send_admin_daily_digest(
                    conn,
                    self.box,
                    settings=settings_row,
                    env_smtp_password=self.settings.smtp_password,
                    not_before=not_before,
                )
            conn.commit()
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            safe_error = redact_text(f"{exc.__class__.__name__}: {exc}", plaintext_secrets)
            finish_run_record(
                conn,
                run_id,
                status="failed",
                error_type="failure",
                error_message_safe=safe_error,
                duration_ms=duration_ms,
            )
            update_account_run_state(conn, account_id, "failed", "failure")
            conn.commit()
        finally:
            conn.close()

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)
