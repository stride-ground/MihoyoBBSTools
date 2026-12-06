"""Email notification routing for per-account and optional admin alerts."""

from __future__ import annotations

import smtplib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.message import EmailMessage

import pytz

from .db import utcnow

MAIL_START_HOUR = 8
MAIL_START_MINUTE = 45
from .security import SecretBox, mask_identifier


@dataclass(frozen=True)
class NotificationEvent:
    account_id: int | None
    display_name: str
    masked_uid: str
    event_type: str
    module: str
    message: str
    suggested_action: str = "请登录签到平台查看详情。"


def _aware_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _mail_start_local(day, tz) -> datetime:
    naive = datetime.combine(day, time(MAIL_START_HOUR, MAIL_START_MINUTE))
    localize = getattr(tz, "localize", None)
    if localize:
        return localize(naive)
    return naive.replace(tzinfo=tz)


def notification_window_open(now: datetime | None = None, *, timezone_name: str = "Asia/Shanghai") -> bool:
    now_utc = _aware_utc(now)
    tz = pytz.timezone(timezone_name)
    local_now = now_utc.astimezone(tz)
    return local_now >= _mail_start_local(local_now.date(), tz)


def notification_not_before(now: datetime | None = None, *, timezone_name: str = "Asia/Shanghai") -> str:
    """Return the earliest UTC time when a sign-in notification may be sent."""
    now_utc = _aware_utc(now)
    tz = pytz.timezone(timezone_name)
    local_now = now_utc.astimezone(tz)
    earliest = _mail_start_local(local_now.date(), tz)
    chosen = local_now if local_now >= earliest else earliest
    return chosen.astimezone(timezone.utc).isoformat()


def _event_enabled_on_account(account: sqlite3.Row, event_type: str) -> bool:
    mapping = {
        "failure": "notify_on_failure",
        "captcha": "notify_on_captcha",
        "credential_expired": "notify_on_credential_expired",
        "success": "notify_on_success",
    }
    return bool(account["notify_email_enabled"] and account["notify_email"] and account[mapping.get(event_type, "notify_on_failure")])


def _event_enabled_for_admin(settings: sqlite3.Row, event_type: str) -> bool:
    mapping = {
        "failure": "admin_notify_on_failure",
        "captcha": "admin_notify_on_captcha",
        "credential_expired": "admin_notify_on_credential_expired",
    }
    column = mapping.get(event_type)
    if not column:
        return False
    return bool(
        settings["admin_notify_enabled"]
        and settings["admin_notify_email"]
        and settings[column]
    )


def _recently_sent(conn: sqlite3.Connection, account_id: int | None, event_type: str, recipient: str, minutes: int) -> bool:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    row = conn.execute(
        """
        SELECT id FROM notification_events
        WHERE account_id IS ? AND event_type = ? AND recipient = ?
          AND (
            status = 'queued'
            OR (status = 'sent' AND COALESCE(processed_at, created_at) >= ?)
          )
        LIMIT 1
        """,
        (account_id, event_type, recipient, cutoff),
    ).fetchone()
    return row is not None


def _record_notification(
    conn: sqlite3.Connection,
    account_id: int | None,
    event_type: str,
    recipient: str,
    status: str,
    error: str | None = None,
    *,
    subject: str = "",
    body: str = "",
    not_before: str | None = None,
    processed_at: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO notification_events(
            account_id, event_type, recipient, status, error_message_safe,
            subject, body, not_before, processed_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (account_id, event_type, recipient, status, error, subject, body, not_before, processed_at, utcnow()),
    )


def smtp_password_for_settings(box: SecretBox, settings: sqlite3.Row, env_password: str | None = None) -> str:
    if settings["smtp_password_enc"]:
        return box.decrypt_secret(settings["smtp_password_enc"]) or ""
    return env_password or ""


def send_email(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    use_tls: bool,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    timeout: int = 20,
) -> None:
    if not host or not sender or not recipient:
        raise ValueError("SMTP host、发件人或收件人未配置")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=timeout) as smtp:
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as smtp:
            if use_tls:
                smtp.starttls()
            if username:
                smtp.login(username, password)
            smtp.send_message(message)


USER_EVENT_COPY = {
    "failure": ("自动签到失败", "请登录签到平台查看处理结果，并按页面提示重新签到或检查账号状态。"),
    "captcha": ("自动签到未完成：需要完成验证码", "签到过程中需要验证码确认。请登录签到平台或米游社 App 完成验证后重试。"),
    "credential_expired": ("自动签到失败：登录状态已失效", "该账号的登录状态已失效，自动签到无法继续。请重新扫码授权，或确认后再更新凭据。"),
    "success": ("自动签到成功", "本次自动签到已完成，无需额外操作。"),
}


def build_event_message(event: NotificationEvent, *, for_admin: bool = False) -> tuple[str, str]:
    title, user_action = USER_EVENT_COPY.get(event.event_type, ("签到状态需要关注", event.suggested_action))
    nl = chr(10)
    if not for_admin:
        subject = f"签到提醒：{event.display_name} {title}"
        body = (
            f"{event.display_name} 的自动签到结果如下。" + nl + nl
            + f"账号：{event.display_name}（{event.masked_uid or '未绑定 UID'}）" + nl
            + f"结果：{title}" + nl + nl
            + f"建议你：{user_action}" + nl + nl
            + "如果你已经手动处理，可以忽略本邮件。" + nl
            + "本邮件不包含 Cookie、SToken、Token、完整请求头或内部错误细节。"
        )
        return subject, body

    subject = f"管理员同步提醒：{event.display_name} {event.event_type}"
    body = (
        f"{event.display_name} 的自动签到状态需要关注。" + nl + nl
        + f"账号：{event.display_name}（{event.masked_uid or '未绑定 UID'}）" + nl
        + f"用户可见结果：{title}" + nl
        + f"事件类型：{event.event_type}" + nl
        + f"模块：{event.module}" + nl
        + f"内部说明（已脱敏）：{event.message}" + nl + nl
        + f"建议操作：{event.suggested_action}" + nl + nl
        + "本邮件不包含 Cookie、SToken、Token 或完整请求头。"
    )
    return subject, body


def route_event_notification(
    conn: sqlite3.Connection,
    box: SecretBox,
    *,
    account: sqlite3.Row | None,
    settings: sqlite3.Row,
    event: NotificationEvent,
    env_smtp_password: str | None = None,
    not_before: str | None = None,
) -> dict[str, str]:
    """Route account/admin notifications and record delivery attempts.

    When ``not_before`` is provided, each recipient becomes one persistent queued
    email instead of an immediate SMTP attempt. Missing configuration is reported
    as skipped rather than raising so sign-in execution is never hidden by
    notification failure.
    """
    recipients: list[tuple[str, bool]] = []
    if account is not None and _event_enabled_on_account(account, event.event_type):
        recipients.append((account["notify_email"], False))
    if _event_enabled_for_admin(settings, event.event_type):
        recipients.append((settings["admin_notify_email"], True))

    if not recipients:
        return {}
    if not settings["smtp_host"] or not settings["smtp_from"]:
        for recipient, _ in recipients:
            _record_notification(conn, event.account_id, event.event_type, recipient, "skipped", "SMTP 未配置")
        return {recipient: "skipped" for recipient, _ in recipients}

    password: str | None = None
    results: dict[str, str] = {}
    for recipient, for_admin in recipients:
        if _recently_sent(conn, event.account_id, event.event_type, recipient, int(settings["rate_limit_minutes"])):
            _record_notification(conn, event.account_id, event.event_type, recipient, "rate_limited", "通知限流，未重复发送")
            results[recipient] = "rate_limited"
            continue
        subject, body = build_event_message(event, for_admin=for_admin)
        if not_before:
            _record_notification(
                conn,
                event.account_id,
                event.event_type,
                recipient,
                "queued",
                subject=subject,
                body=body,
                not_before=not_before,
            )
            results[recipient] = "queued"
            continue
        if password is None:
            password = smtp_password_for_settings(box, settings, env_smtp_password)
        try:
            send_email(
                host=settings["smtp_host"],
                port=int(settings["smtp_port"]),
                username=settings["smtp_username"],
                password=password,
                use_tls=bool(settings["smtp_use_tls"]),
                sender=settings["smtp_from"],
                recipient=recipient,
                subject=subject,
                body=body,
            )
        except Exception as exc:
            safe_error = exc.__class__.__name__
            _record_notification(
                conn,
                event.account_id,
                event.event_type,
                recipient,
                "failed",
                safe_error,
                subject=subject,
                body=body,
                processed_at=utcnow(),
            )
            results[recipient] = "failed"
        else:
            _record_notification(
                conn,
                event.account_id,
                event.event_type,
                recipient,
                "sent",
                subject=subject,
                body=body,
                processed_at=utcnow(),
            )
            results[recipient] = "sent"
    return results


def process_due_notifications(
    conn: sqlite3.Connection,
    box: SecretBox,
    *,
    settings: sqlite3.Row,
    env_smtp_password: str | None = None,
    now: datetime | None = None,
    limit: int = 1,
) -> int:
    """Send up to ``limit`` due queued emails and update their persistent rows."""
    now_dt = _aware_utc(now)
    now_utc = now_dt.isoformat()
    rows = conn.execute(
        """
        SELECT * FROM notification_events
        WHERE status = 'queued' AND not_before IS NOT NULL AND not_before <= ?
        ORDER BY not_before, id
        LIMIT ?
        """,
        (now_utc, max(1, limit)),
    ).fetchall()
    if not rows:
        return 0
    password = smtp_password_for_settings(box, settings, env_smtp_password)
    processed = 0
    for row in rows:
        try:
            send_email(
                host=settings["smtp_host"],
                port=int(settings["smtp_port"]),
                username=settings["smtp_username"],
                password=password,
                use_tls=bool(settings["smtp_use_tls"]),
                sender=settings["smtp_from"],
                recipient=row["recipient"],
                subject=row["subject"],
                body=row["body"],
            )
        except Exception as exc:
            conn.execute(
                "UPDATE notification_events SET status = 'failed', error_message_safe = ?, processed_at = ? WHERE id = ?",
                (exc.__class__.__name__, now_utc, row["id"]),
            )
        else:
            conn.execute(
                "UPDATE notification_events SET status = 'sent', error_message_safe = NULL, processed_at = ? WHERE id = ?",
                (now_utc, row["id"]),
            )
        processed += 1
    return processed


def latest_notification_attempt_at(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute(
        """
        SELECT processed_at FROM notification_events
        WHERE processed_at IS NOT NULL AND status IN ('sent', 'failed')
        ORDER BY processed_at DESC, id DESC
        LIMIT 1
        """,
    ).fetchone()
    if not row or not row["processed_at"]:
        return None
    return datetime.fromisoformat(row["processed_at"]).astimezone(timezone.utc)


def event_from_account_row(account: sqlite3.Row, *, event_type: str, module: str, message: str) -> NotificationEvent:
    return NotificationEvent(
        account_id=account["id"],
        display_name=account["display_name"],
        masked_uid=mask_identifier(account["uid"] or account["stuid"]),
        event_type=event_type,
        module=module,
        message=message,
    )


def send_admin_daily_digest(
    conn: sqlite3.Connection,
    box: SecretBox,
    *,
    settings: sqlite3.Row,
    env_smtp_password: str | None = None,
    not_before: str | None = None,
) -> str:
    """Send at most one admin digest per day when digest is enabled."""
    recipient = settings["admin_notify_email"]
    if not (settings["admin_notify_enabled"] and settings["admin_notify_digest"] and recipient):
        return "skipped"
    if _recently_sent(conn, None, "digest", recipient, 20 * 60):
        return "rate_limited"
    if not settings["smtp_host"] or not settings["smtp_from"]:
        _record_notification(conn, None, "digest", recipient, "skipped", "SMTP 未配置")
        return "skipped"
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    rows = conn.execute(
        """
        SELECT r.status, r.error_type, r.error_message_safe, r.started_at, a.display_name
        FROM run_records r LEFT JOIN accounts a ON a.id = r.account_id
        WHERE r.started_at >= ? ORDER BY r.id DESC LIMIT 200
        """,
        (cutoff,),
    ).fetchall()
    counts: dict[str, int] = {}
    failures = []
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        if row["status"] != "success" and len(failures) < 10:
            failures.append(f"- {row['display_name'] or '未知账号'}：{row['status']} / {row['error_type'] or 'unknown'} / {row['error_message_safe'] or ''}")
    summary = "，".join(f"{key}: {value}" for key, value in sorted(counts.items())) or "暂无签到运行"
    nl = chr(10)
    body = (
        "过去 24 小时签到摘要" + nl + nl + summary + nl + nl
        + ("需要关注：" + nl + nl.join(failures) if failures else "没有失败或验证码事件。")
        + nl + nl + "本邮件不包含 Cookie、SToken、Token 或完整请求头。"
    )
    subject = "米游社签到每日摘要"
    if not_before:
        _record_notification(
            conn,
            None,
            "digest",
            recipient,
            "queued",
            subject=subject,
            body=body,
            not_before=not_before,
        )
        return "queued"
    try:
        send_email(
            host=settings["smtp_host"], port=int(settings["smtp_port"]), username=settings["smtp_username"],
            password=smtp_password_for_settings(box, settings, env_smtp_password), use_tls=bool(settings["smtp_use_tls"]),
            sender=settings["smtp_from"], recipient=recipient, subject=subject, body=body,
        )
    except Exception as exc:
        _record_notification(conn, None, "digest", recipient, "failed", exc.__class__.__name__, subject=subject, body=body, processed_at=utcnow())
        return "failed"
    _record_notification(conn, None, "digest", recipient, "sent", subject=subject, body=body, processed_at=utcnow())
    return "sent"
