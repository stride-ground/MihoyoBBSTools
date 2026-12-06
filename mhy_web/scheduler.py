"""Persistent daily scheduling for automatic sign-in waves."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path

import pytz

from .db import connect, init_db, utcnow
from .notifier import (
    event_from_account_row,
    latest_notification_attempt_at,
    notification_not_before,
    notification_window_open,
    process_due_notifications,
    route_event_notification,
    send_admin_daily_digest,
)
from .repository import get_notification_settings_row
from .security import SecretBox

FIRST_WAVE_START_MINUTE = 4 * 60 + 30
FIRST_WAVE_END_MINUTE = 6 * 60
RETRY_WAVE_START_MINUTE = 6 * 60 + 30
RETRY_WAVE_END_MINUTE = 8 * 60 + 30
MAIL_START_MINUTE = 8 * 60 + 45
FIRST_WAVE_SLOT_COUNT = FIRST_WAVE_END_MINUTE - FIRST_WAVE_START_MINUTE
RETRY_WAVE_SLOT_COUNT = RETRY_WAVE_END_MINUTE - RETRY_WAVE_START_MINUTE


def _stable_int(*parts: object) -> int:
    payload = "|".join(str(part) for part in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def assign_minute_slots(
    account_ids: Sequence[int],
    *,
    slot_count: int,
    seed: str,
    earliest_index: int = 0,
    occupied_slots: Iterable[int] = (),
) -> tuple[dict[int, int], list[int]]:
    """Assign each account a unique minute slot using deterministic pseudo-random order.

    The assignment is stable for the same inputs, which keeps the schedule auditable
    and reproducible while still avoiding a fixed account-order or exact-minute pattern.
    Slots are half-open window indexes: 0 is the first minute in the window and
    ``slot_count - 1`` is the last minute that still finishes inside the window.
    """
    if slot_count <= 0:
        raise ValueError("slot_count must be positive")
    earliest = max(0, earliest_index)
    used = set(occupied_slots)
    ordered = sorted(account_ids, key=lambda account_id: (_stable_int(seed, "order", account_id), account_id))
    assignments: dict[int, int] = {}
    overflow: list[int] = []

    for account_id in ordered:
        preferred = _stable_int(seed, "slot", account_id) % slot_count
        if preferred < earliest:
            candidates = list(range(earliest, slot_count))
        else:
            candidates = list(range(preferred, slot_count)) + list(range(earliest, preferred))
        chosen: int | None = None
        for candidate in candidates:
            if candidate not in used:
                chosen = candidate
                break
        if chosen is None:
            overflow.append(account_id)
            continue
        assignments[account_id] = chosen
        used.add(chosen)
    return assignments, overflow


def _normalize_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _window_datetime(day: date, minute_of_day: int, tz: tzinfo) -> datetime:
    naive = datetime.combine(day, time.min) + timedelta(minutes=minute_of_day)
    localize = getattr(tz, "localize", None)
    if localize:
        return localize(naive)
    return naive.replace(tzinfo=tz)


def _earliest_slot_index(now: datetime, day: date, start_minute: int, end_minute: int, tz: tzinfo) -> int:
    start = _window_datetime(day, start_minute, tz).astimezone(timezone.utc)
    end = _window_datetime(day, end_minute, tz).astimezone(timezone.utc)
    slot_count = end_minute - start_minute
    if now <= start:
        return 0
    if now >= end:
        return slot_count
    return int((now - start).total_seconds() // 60)


def _jitter_seconds(job_date: date, wave: str, account_id: int) -> int:
    return 20 + _stable_int(job_date.isoformat(), wave, "jitter", account_id) % 20


def requires_user_action(run_status: str | None, error_type: str | None) -> bool:
    return run_status == "captcha" or error_type == "credential_expired"


def is_retryable_run(run_status: str | None, error_type: str | None) -> bool:
    return run_status in {"failed", "partial"} and not requires_user_action(run_status, error_type)


def _scheduled_time(job_date: date, wave: str, start_minute: int, slot_index: int, account_id: int, tz: tzinfo) -> datetime:
    local = _window_datetime(job_date, start_minute, tz) + timedelta(
        minutes=slot_index,
        seconds=_jitter_seconds(job_date, wave, account_id),
    )
    return local.astimezone(timezone.utc)


class SigninScheduler:
    """Small interface for the persistent automatic sign-in scheduler.

    ``run_once`` performs one complete scheduling iteration synchronously; ``start``
    runs that same iteration in a background thread for the web service. The
    implementation hides slot planning, retry orchestration and notification pacing
    behind those two operations so callers do not need to know scheduler internals.
    """

    def __init__(
        self,
        database_path: str | Path,
        box: SecretBox,
        runner: object | None,
        *,
        smtp_password: str | None = None,
        timezone_name: str = "Asia/Shanghai",
        interval_seconds: float = 10.0,
    ):
        self.database_path = Path(database_path)
        self.box = box
        self.runner = runner
        self.smtp_password = smtp_password
        self.tz = pytz.timezone(timezone_name)
        self.timezone_name = timezone_name
        self.interval_seconds = interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""
        self._state_lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="mhy-signin-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
                with self._state_lock:
                    self._last_error = ""
            except Exception as exc:  # keep the service alive; surface the error through status()
                with self._state_lock:
                    self._last_error = exc.__class__.__name__
            self._stop_event.wait(self.interval_seconds)

    def run_once(self, now: datetime | None = None) -> None:
        now_utc = _normalize_utc(now)
        conn = connect(self.database_path)
        try:
            init_db(conn)
            self._ensure_first_wave_plan(conn, now_utc)
            self._launch_due_jobs(conn, now_utc)
            self._reconcile_finished_jobs(conn, now_utc)
            self._enqueue_daily_digest(conn, now_utc)
            self._dispatch_due_notifications(conn, now_utc)
            conn.commit()
        finally:
            conn.close()

    def status(self, *, limit: int = 12) -> dict[str, object]:
        now_utc = datetime.now(timezone.utc)
        today = now_utc.astimezone(self.tz).date().isoformat()
        conn = connect(self.database_path)
        try:
            init_db(conn)
            rows = conn.execute(
                """
                SELECT j.*, COALESCE(a.display_name, '已删除账号') AS display_name
                FROM schedule_jobs j
                LEFT JOIN accounts a ON a.id = j.account_id
                WHERE j.job_date = ?
                ORDER BY j.scheduled_at, j.id
                LIMIT ?
                """,
                (today, max(1, min(limit, 100))),
            ).fetchall()
            count_rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM schedule_jobs WHERE job_date = ? GROUP BY status",
                (today,),
            ).fetchall()
            pending_notifications = conn.execute(
                "SELECT COUNT(*) AS count FROM notification_events WHERE status = 'queued'",
            ).fetchone()["count"]
            next_row = conn.execute(
                """
                SELECT scheduled_at FROM schedule_jobs
                WHERE job_date = ? AND status = 'pending'
                ORDER BY scheduled_at LIMIT 1
                """,
                (today,),
            ).fetchone()
        finally:
            conn.close()
        with self._state_lock:
            last_error = self._last_error
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "timezone": self.timezone_name,
            "date": today,
            "next_run_at": next_row["scheduled_at"] if next_row else None,
            "pending_notifications": int(pending_notifications),
            "status_counts": {row["status"]: int(row["count"]) for row in count_rows},
            "jobs": [
                {
                    "id": row["id"],
                    "wave": row["wave"],
                    "account_id": row["account_id"],
                    "display_name": row["display_name"],
                    "slot_index": row["slot_index"],
                    "scheduled_at": row["scheduled_at"],
                    "status": row["status"],
                    "run_id": row["run_id"],
                    "result_status": row["result_status"],
                    "result_error_type": row["result_error_type"],
                }
                for row in rows
            ],
            "last_error": last_error,
        }

    def _ensure_first_wave_plan(self, conn, now_utc: datetime) -> None:
        local_now = now_utc.astimezone(self.tz)
        job_date = local_now.date()
        window_end = _window_datetime(job_date, FIRST_WAVE_END_MINUTE, self.tz).astimezone(timezone.utc)
        if now_utc >= window_end:
            return

        account_rows = conn.execute("SELECT id FROM accounts WHERE enabled = 1 ORDER BY id").fetchall()
        account_ids = [int(row["id"]) for row in account_rows]
        if not account_ids:
            return
        existing_rows = conn.execute(
            "SELECT account_id, slot_index FROM schedule_jobs WHERE job_date = ? AND wave = 'first'",
            (job_date.isoformat(),),
        ).fetchall()
        existing_accounts = {int(row["account_id"]) for row in existing_rows}
        missing = [account_id for account_id in account_ids if account_id not in existing_accounts]
        if not missing:
            return
        occupied = [int(row["slot_index"]) for row in existing_rows if row["slot_index"] is not None]
        earliest = _earliest_slot_index(now_utc, job_date, FIRST_WAVE_START_MINUTE, FIRST_WAVE_END_MINUTE, self.tz)
        assignments, overflow = assign_minute_slots(
            missing,
            slot_count=FIRST_WAVE_SLOT_COUNT,
            seed=f"{job_date.isoformat()}|first",
            earliest_index=earliest,
            occupied_slots=occupied,
        )
        for account_id, slot_index in assignments.items():
            self._insert_schedule_job(
                conn,
                job_date=job_date,
                wave="first",
                account_id=account_id,
                slot_index=slot_index,
                scheduled_at=_scheduled_time(job_date, "first", FIRST_WAVE_START_MINUTE, slot_index, account_id, self.tz),
                status="pending",
            )
        for account_id in overflow:
            self._insert_schedule_job(
                conn,
                job_date=job_date,
                wave="first",
                account_id=account_id,
                slot_index=None,
                scheduled_at=window_end,
                status="skipped",
                result_error_type="slot_exhausted",
            )

    def _reconcile_finished_jobs(self, conn, now_utc: datetime) -> None:
        rows = conn.execute(
            """
            SELECT j.*, r.status AS run_status, r.error_type AS run_error_type, r.error_message_safe AS run_error_message
            FROM schedule_jobs j
            JOIN run_records r ON r.id = j.run_id
            WHERE j.status = 'queued' AND r.status != 'running'
            ORDER BY j.id
            """,
        ).fetchall()
        for row in rows:
            run_status = row["run_status"]
            error_type = row["run_error_type"]
            retryable_first_failure = row["wave"] == "first" and is_retryable_run(run_status, error_type)
            if run_status == "success":
                next_status = "succeeded"
            elif retryable_first_failure:
                retry_id = self._ensure_retry_job(conn, row, now_utc)
                next_status = "retry_scheduled" if retry_id else "failed_final"
            else:
                next_status = "failed_final"
            self._update_schedule_job(
                conn,
                row["id"],
                status=next_status,
                result_status=run_status,
                result_error_type=error_type,
            )
            if run_status == "success" or next_status == "failed_final":
                self._queue_run_notification(conn, row, now_utc)

    def _enqueue_daily_digest(self, conn, now_utc: datetime) -> None:
        if not notification_window_open(now_utc, timezone_name=self.timezone_name):
            return
        settings = get_notification_settings_row(conn)
        recipient = settings["admin_notify_email"]
        if not (settings["admin_notify_enabled"] and settings["admin_notify_digest"] and recipient):
            return
        cutoff = (now_utc - timedelta(hours=20)).isoformat()
        existing = conn.execute(
            """
            SELECT id FROM notification_events
            WHERE event_type = 'digest' AND recipient = ?
              AND status IN ('queued', 'sent', 'failed') AND created_at >= ?
            LIMIT 1
            """,
            (recipient, cutoff),
        ).fetchone()
        if existing:
            return
        send_admin_daily_digest(
            conn,
            self.box,
            settings=settings,
            env_smtp_password=self.smtp_password,
            not_before=notification_not_before(now_utc, timezone_name=self.timezone_name),
        )

    def _dispatch_due_notifications(self, conn, now_utc: datetime) -> int:
        if not notification_window_open(now_utc, timezone_name=self.timezone_name):
            return 0
        last_attempt = latest_notification_attempt_at(conn)
        if last_attempt and (now_utc - last_attempt).total_seconds() < 60:
            return 0
        return process_due_notifications(
            conn,
            self.box,
            settings=get_notification_settings_row(conn),
            env_smtp_password=self.smtp_password,
            now=now_utc,
            limit=1,
        )

    def _queue_run_notification(self, conn, job_row, now_utc: datetime) -> None:
        account = conn.execute("SELECT * FROM accounts WHERE id = ?", (job_row["account_id"],)).fetchone()
        if not account:
            return
        run_status = job_row["run_status"]
        error_type = job_row["run_error_type"]
        if run_status == "success":
            event_type = "success"
            default_message = "签到成功。"
        elif run_status == "captcha":
            event_type = "captcha"
            default_message = "签到过程中需要验证码确认。"
        elif error_type == "credential_expired":
            event_type = "credential_expired"
            default_message = "账号登录状态已失效。"
        else:
            event_type = "failure"
            default_message = "签到失败，需要手动处理。"
        event = event_from_account_row(
            account,
            event_type=event_type,
            module="auto_schedule",
            message=job_row["run_error_message"] or default_message,
        )
        route_event_notification(
            conn,
            self.box,
            account=account,
            settings=get_notification_settings_row(conn),
            event=event,
            env_smtp_password=self.smtp_password,
            not_before=notification_not_before(now_utc, timezone_name=self.timezone_name),
        )

    def _ensure_retry_job(self, conn, first_job, now_utc: datetime) -> int | None:
        existing = conn.execute(
            "SELECT id FROM schedule_jobs WHERE job_date = ? AND wave = 'retry' AND account_id = ?",
            (first_job["job_date"], first_job["account_id"]),
        ).fetchone()
        if existing:
            return int(existing["id"])
        job_date = date.fromisoformat(first_job["job_date"])
        window_end = _window_datetime(job_date, RETRY_WAVE_END_MINUTE, self.tz).astimezone(timezone.utc)
        if now_utc >= window_end:
            return None
        occupied_rows = conn.execute(
            "SELECT slot_index FROM schedule_jobs WHERE job_date = ? AND wave = 'retry' AND slot_index IS NOT NULL",
            (job_date.isoformat(),),
        ).fetchall()
        earliest = _earliest_slot_index(now_utc, job_date, RETRY_WAVE_START_MINUTE, RETRY_WAVE_END_MINUTE, self.tz)
        assignments, overflow = assign_minute_slots(
            [int(first_job["account_id"])],
            slot_count=RETRY_WAVE_SLOT_COUNT,
            seed=f"{job_date.isoformat()}|retry",
            earliest_index=earliest,
            occupied_slots=[int(row["slot_index"]) for row in occupied_rows],
        )
        account_id = int(first_job["account_id"])
        if overflow or account_id not in assignments:
            return None
        slot_index = assignments[account_id]
        return self._insert_schedule_job(
            conn,
            job_date=job_date,
            wave="retry",
            account_id=account_id,
            slot_index=slot_index,
            scheduled_at=_scheduled_time(job_date, "retry", RETRY_WAVE_START_MINUTE, slot_index, account_id, self.tz),
            status="pending",
            parent_job_id=int(first_job["id"]),
        )

    def _update_schedule_job(
        self,
        conn,
        job_id: int,
        *,
        status: str | None = None,
        result_status: str | None = None,
        result_error_type: str | None = None,
    ) -> None:
        conn.execute(
            """
            UPDATE schedule_jobs
            SET status = COALESCE(?, status),
                result_status = COALESCE(?, result_status),
                result_error_type = COALESCE(?, result_error_type),
                updated_at = ?
            WHERE id = ?
            """,
            (status, result_status, result_error_type, utcnow(), job_id),
        )

    def _launch_due_jobs(self, conn, now_utc: datetime) -> None:
        if self.runner is None:
            return
        rows = conn.execute(
            """
            SELECT * FROM schedule_jobs
            WHERE status = 'pending' AND scheduled_at <= ?
            ORDER BY scheduled_at, id
            """,
            (now_utc.isoformat(),),
        ).fetchall()
        for row in rows:
            account = conn.execute("SELECT id, enabled FROM accounts WHERE id = ?", (row["account_id"],)).fetchone()
            if not account or not account["enabled"]:
                conn.execute(
                    """
                    UPDATE schedule_jobs
                    SET status = 'skipped', result_error_type = 'account_disabled', updated_at = ?
                    WHERE id = ?
                    """,
                    (utcnow(), row["id"]),
                )
                conn.commit()
                continue

            trigger_type = "schedule" if row["wave"] == "first" else "retry"
            try:
                # RunnerManager opens its own SQLite connection. Commit first so this
                # scheduler connection never holds a write transaction across that seam.
                conn.commit()
                run_id = self.runner.start(int(row["account_id"]), trigger_type)
            except Exception as exc:
                with self._state_lock:
                    self._last_error = exc.__class__.__name__
                continue
            conn.execute(
                """
                UPDATE schedule_jobs
                SET status = 'queued', run_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (run_id, utcnow(), row["id"]),
            )
            conn.commit()

    def _insert_schedule_job(
        self,
        conn,
        *,
        job_date: date,
        wave: str,
        account_id: int,
        slot_index: int | None,
        scheduled_at: datetime,
        status: str,
        parent_job_id: int | None = None,
        result_error_type: str | None = None,
    ) -> int:
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO schedule_jobs(
                job_date, wave, account_id, slot_index, scheduled_at, status,
                parent_job_id, result_error_type, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_date.isoformat(),
                wave,
                account_id,
                slot_index,
                scheduled_at.astimezone(timezone.utc).isoformat(),
                status,
                parent_job_id,
                result_error_type,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)
