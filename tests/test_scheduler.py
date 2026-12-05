from datetime import datetime, timezone

import pytz
import pytest
from cryptography.fernet import Fernet

from mhy_web.db import connect, init_db
from mhy_web.repository import create_account, finish_run_record, insert_run_record, update_notification_settings
from mhy_web.scheduler import SigninScheduler, assign_minute_slots
from mhy_web.schemas import AccountCreateIn, NotificationSettingsIn
from mhy_web.security import SecretBox


SHANGHAI = pytz.timezone("Asia/Shanghai")


def utc_at_shanghai(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return SHANGHAI.localize(datetime(2026, 12, day, hour, minute, second)).astimezone(timezone.utc)


def make_box() -> SecretBox:
    return SecretBox.from_keys([Fernet.generate_key().decode()])


def create_enabled_accounts(conn, box, count: int) -> list[int]:
    return [create_account(conn, box, AccountCreateIn(display_name=f"账号{index}")) for index in range(count)]


class ImmediateRunner:
    def __init__(self, database_path, outcomes=None):
        self.database_path = database_path
        self.outcomes = outcomes or {}
        self.calls = []

    def start(self, account_id: int, trigger_type: str = "manual") -> int:
        self.calls.append((account_id, trigger_type))
        conn = connect(self.database_path)
        try:
            init_db(conn)
            run_id = insert_run_record(conn, account_id, trigger_type)
            outcome = self.outcomes.get((account_id, trigger_type), self.outcomes.get(account_id, {"status": "success"}))
            finish_run_record(
                conn,
                run_id,
                status=outcome.get("status", "success"),
                error_type=outcome.get("error_type"),
                error_message_safe=outcome.get("message", "测试完成"),
                duration_ms=1,
            )
            conn.commit()
            return run_id
        finally:
            conn.close()


def test_minute_slot_assignment_is_unique_deterministic_and_not_sequential():
    account_ids = [1, 2, 3, 4, 5, 6]

    first, overflow = assign_minute_slots(account_ids, slot_count=90, seed="2026-12-06|first")
    second, second_overflow = assign_minute_slots(account_ids, slot_count=90, seed="2026-12-06|first")

    assert overflow == []
    assert second_overflow == []
    assert first == second
    assert sorted(first) == account_ids
    assert len(set(first.values())) == len(account_ids)
    assert all(0 <= slot < 90 for slot in first.values())
    assert [first[account_id] for account_id in account_ids] != list(range(len(account_ids)))


def test_first_wave_plan_is_persistent_inside_local_window_with_jitter(tmp_path):
    db_path = tmp_path / "schedule.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_ids = create_enabled_accounts(conn, box, 4)
    create_account(conn, box, AccountCreateIn(display_name="停用账号", enabled=False))
    conn.commit()
    conn.close()

    scheduler = SigninScheduler(db_path, box, runner=None, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))

    conn = connect(db_path)
    rows = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'first'").fetchall()
    assert len(rows) == len(account_ids)
    assert {row["account_id"] for row in rows} == set(account_ids)
    assert len({row["slot_index"] for row in rows}) == len(account_ids)
    assert all(row["status"] == "pending" for row in rows)
    assert all(row["job_date"] == "2026-12-06" for row in rows)
    for row in rows:
        local = datetime.fromisoformat(row["scheduled_at"]).astimezone(SHANGHAI)
        assert (local.hour, local.minute) >= (4, 30)
        assert (local.hour, local.minute) < (6, 0)
        assert 20 <= local.second <= 39
    conn.close()

    scheduler.run_once(utc_at_shanghai(6, 4, 25))
    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM schedule_jobs WHERE wave = 'first'").fetchone()[0] == len(account_ids)
    conn.close()


def test_due_first_wave_jobs_enter_runner_as_schedule(tmp_path):
    db_path = tmp_path / "launch.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_ids = create_enabled_accounts(conn, box, 2)
    conn.commit()
    conn.close()

    runner = ImmediateRunner(db_path)
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    assert runner.calls == []

    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))
    assert sorted(runner.calls) == sorted((account_id, "schedule") for account_id in account_ids)

    conn = connect(db_path)
    job_rows = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'first'").fetchall()
    assert all(row["status"] in {"queued", "succeeded"} for row in job_rows)
    assert all(row["run_id"] for row in job_rows)
    run_rows = conn.execute("SELECT trigger_type FROM run_records").fetchall()
    assert len(run_rows) == len(account_ids)
    assert all(row["trigger_type"] == "schedule" for row in run_rows)
    conn.close()


def test_transient_first_wave_failure_schedules_one_retry_inside_retry_window(tmp_path):
    db_path = tmp_path / "retry-plan.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_id = create_enabled_accounts(conn, box, 1)[0]
    conn.commit()
    conn.close()

    runner = ImmediateRunner(
        db_path,
        {(account_id, "schedule"): {"status": "failed", "error_type": "failure", "message": "network timeout"}},
    )
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))

    conn = connect(db_path)
    first = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'first'").fetchone()
    retry = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'retry'").fetchone()
    assert first["status"] == "retry_scheduled"
    assert retry is not None
    assert retry["status"] == "pending"
    assert retry["parent_job_id"] == first["id"]
    retry_local = datetime.fromisoformat(retry["scheduled_at"]).astimezone(SHANGHAI)
    assert (retry_local.hour, retry_local.minute) >= (6, 30)
    assert (retry_local.hour, retry_local.minute) < (8, 30)
    assert 20 <= retry_local.second <= 39
    assert conn.execute("SELECT COUNT(*) FROM run_records WHERE trigger_type = 'retry'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0] == 0
    conn.close()


def test_retry_failure_queues_final_user_notification_until_mail_window(tmp_path):
    db_path = tmp_path / "retry-notify.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(
        conn,
        box,
        AccountCreateIn(
            display_name="重试用户",
            notify_email_enabled=True,
            notify_email="user@example.com",
        ),
    )
    update_notification_settings(conn, box, NotificationSettingsIn(smtp_host="smtp.example.com", smtp_from="bot@example.com"))
    conn.commit()
    conn.close()

    runner = ImmediateRunner(
        db_path,
        {
            (account_id, "schedule"): {"status": "failed", "error_type": "failure", "message": "network timeout"},
            (account_id, "retry"): {"status": "failed", "error_type": "failure", "message": "network timeout again"},
        },
    )
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))
    scheduler.run_once(utc_at_shanghai(6, 8, 29, 50))

    conn = connect(db_path)
    retry = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'retry'").fetchone()
    assert retry["status"] == "failed_final"
    notice = conn.execute("SELECT * FROM notification_events WHERE event_type = 'failure'").fetchone()
    assert notice is not None
    assert notice["recipient"] == "user@example.com"
    assert notice["status"] == "queued"
    assert notice["subject"]
    assert notice["body"]
    not_before = datetime.fromisoformat(notice["not_before"]).astimezone(SHANGHAI)
    assert (not_before.hour, not_before.minute) == (8, 45)
    conn.close()


@pytest.mark.parametrize(
    ("outcome", "expected_event"),
    [
        ({"status": "failed", "error_type": "credential_expired", "message": "Cookie expires"}, "credential_expired"),
        ({"status": "captcha", "error_type": "captcha", "message": "触发验证码"}, "captcha"),
    ],
)
def test_user_action_required_failures_do_not_retry_and_queue_notification(tmp_path, outcome, expected_event):
    db_path = tmp_path / "no-retry.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(
        conn,
        box,
        AccountCreateIn(display_name="明确账号问题", notify_email_enabled=True, notify_email="user@example.com"),
    )
    update_notification_settings(conn, box, NotificationSettingsIn(smtp_host="smtp.example.com", smtp_from="bot@example.com"))
    conn.commit()
    conn.close()

    runner = ImmediateRunner(db_path, {(account_id, "schedule"): outcome})
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))

    conn = connect(db_path)
    first = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'first'").fetchone()
    assert first["status"] == "failed_final"
    assert conn.execute("SELECT COUNT(*) FROM schedule_jobs WHERE wave = 'retry'").fetchone()[0] == 0
    notice = conn.execute("SELECT * FROM notification_events").fetchone()
    assert notice is not None
    assert notice["event_type"] == expected_event
    assert notice["status"] == "queued"
    conn.close()


def test_scheduler_sends_queued_mail_not_before_845_one_per_minute(tmp_path, monkeypatch):
    db_path = tmp_path / "mail-paced.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    first_id = create_account(
        conn,
        box,
        AccountCreateIn(display_name="邮件一", notify_email_enabled=True, notify_email="one@example.com"),
    )
    second_id = create_account(
        conn,
        box,
        AccountCreateIn(display_name="邮件二", notify_email_enabled=True, notify_email="two@example.com"),
    )
    update_notification_settings(conn, box, NotificationSettingsIn(smtp_host="smtp.example.com", smtp_from="bot@example.com"))
    conn.commit()
    conn.close()

    outcome = {"status": "failed", "error_type": "credential_expired", "message": "Cookie expires"}
    runner = ImmediateRunner(
        db_path,
        {
            (first_id, "schedule"): outcome,
            (second_id, "schedule"): outcome,
        },
    )
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))

    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notification_events WHERE status = 'queued'").fetchone()[0] == 2
    conn.close()

    sent = []
    monkeypatch.setattr("mhy_web.notifier.send_email", lambda **kwargs: sent.append(kwargs))
    scheduler.run_once(utc_at_shanghai(6, 8, 44, 59))
    assert sent == []

    scheduler.run_once(utc_at_shanghai(6, 8, 45))
    assert len(sent) == 1
    scheduler.run_once(utc_at_shanghai(6, 8, 45, 30))
    assert len(sent) == 1
    scheduler.run_once(utc_at_shanghai(6, 8, 46, 1))
    assert len(sent) == 2
    assert {item["recipient"] for item in sent} == {"one@example.com", "two@example.com"}


def test_retry_success_does_not_send_first_failure_notification(tmp_path):
    db_path = tmp_path / "retry-success.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    account_id = create_account(
        conn,
        box,
        AccountCreateIn(display_name="重试成功", notify_email_enabled=True, notify_email="user@example.com"),
    )
    update_notification_settings(conn, box, NotificationSettingsIn(smtp_host="smtp.example.com", smtp_from="bot@example.com"))
    conn.commit()
    conn.close()

    runner = ImmediateRunner(
        db_path,
        {
            (account_id, "schedule"): {"status": "failed", "error_type": "failure", "message": "network timeout"},
            (account_id, "retry"): {"status": "success"},
        },
    )
    scheduler = SigninScheduler(db_path, box, runner, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 4, 20))
    scheduler.run_once(utc_at_shanghai(6, 5, 59, 50))
    scheduler.run_once(utc_at_shanghai(6, 8, 29, 50))

    conn = connect(db_path)
    retry = conn.execute("SELECT * FROM schedule_jobs WHERE wave = 'retry'").fetchone()
    assert retry["status"] == "succeeded"
    assert conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0] == 0
    conn.close()


def test_admin_digest_is_queued_once_after_mail_window_opens(tmp_path, monkeypatch):
    db_path = tmp_path / "digest-schedule.db"
    box = make_box()
    conn = connect(db_path)
    init_db(conn)
    update_notification_settings(
        conn,
        box,
        NotificationSettingsIn(
            smtp_host="smtp.example.com",
            smtp_from="bot@example.com",
            admin_notify_enabled=True,
            admin_notify_email="admin@example.com",
            admin_notify_digest=True,
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr("mhy_web.notifier.send_email", lambda **kwargs: None)
    scheduler = SigninScheduler(db_path, box, runner=None, timezone_name="Asia/Shanghai")
    scheduler.run_once(utc_at_shanghai(6, 8, 44, 59))
    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM notification_events WHERE event_type = 'digest'").fetchone()[0] == 0
    conn.close()

    scheduler.run_once(utc_at_shanghai(6, 8, 45))
    scheduler.run_once(utc_at_shanghai(6, 8, 45, 30))
    conn = connect(db_path)
    rows = conn.execute("SELECT * FROM notification_events WHERE event_type = 'digest'").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] in {"queued", "sent", "failed"}
    conn.close()


def test_init_db_migrates_legacy_notification_events_before_due_index(tmp_path):
    db_path = tmp_path / "legacy-notification.db"
    conn = connect(db_path)
    conn.execute(
        """
        CREATE TABLE notification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER,
            event_type TEXT NOT NULL,
            recipient TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message_safe TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    init_db(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(notification_events)").fetchall()}
    assert {"subject", "body", "not_before", "processed_at"} <= columns
    conn.close()


def test_minute_slot_assignment_uses_full_capacity_despite_collision_wraparound():
    account_ids = list(range(1, 91))
    assignments, overflow = assign_minute_slots(account_ids, slot_count=90, seed="2026-12-06|first")
    assert overflow == []
    assert len(assignments) == 90
    assert len(set(assignments.values())) == 90
