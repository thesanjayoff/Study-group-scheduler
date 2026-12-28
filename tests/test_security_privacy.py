"""Privacy, authorization, link-revocation, retention, and reminder-cap tests."""

import os
from datetime import datetime, timedelta, timezone

from nerananbar.db import Database
from nerananbar.security import (
    build_sms_click_to_chat,
    build_whatsapp_click_to_chat,
    draft_polite_reminder_message,
    is_quiet_hours,
    sanitize_text,
    strict_csp_header,
)


def _temp_db(tmp_path) -> Database:
    return Database(str(tmp_path / "test.db"))


def test_revoked_and_expired_links_stop_working_immediately(tmp_path):
    db = _temp_db(tmp_path)
    p = db.create_poll("Test", "2026-12-28", "2026-12-30")
    assert db.get_poll_by_share_token(p["share_token"]) is not None

    # Revoke immediately stops access
    db.update_poll(p["id"], status="revoked", revoked_at=datetime.now(timezone.utc).isoformat())
    assert db.get_poll_by_share_token(p["share_token"]) is None

    # Expired poll stops access
    p2 = db.create_poll("Old", "2026-12-01", "2026-12-02", expiry_days=-1)
    assert db.get_poll_by_share_token(p2["share_token"]) is None


def test_member_isolation_cannot_delete_other_members_rules(tmp_path):
    db = _temp_db(tmp_path)
    m1 = db.create_member("Ananya")
    m2 = db.create_member("Karthik")
    r2 = db.add_weekly_rule(m2["id"], 0, 540, 600, category="prayer")

    # m1 attempting to delete m2's rule MUST fail
    assert not db.delete_weekly_rule(m1["id"], r2)
    assert len(db.get_member_by_id(m2["id"])["weekly_rules"]) == 1

    # m2 deleting own rule succeeds
    assert db.delete_weekly_rule(m2["id"], r2)
    assert len(db.get_member_by_id(m2["id"])["weekly_rules"]) == 0


def test_dpdp_deletion_and_retention_cleanup(tmp_path):
    db = _temp_db(tmp_path)
    m = db.create_member("Divya")
    db.add_weekly_rule(m["id"], 1, 600, 660, category="tuition")
    p = db.create_poll("Group", "2026-12-28", "2026-12-30")
    db.save_response(p["id"], "Divya", [], member_id=m["id"])

    # Delete member wipes rules & responses
    assert db.delete_member_and_data(m["id"])
    assert db.get_member_by_id(m["id"]) is None
    assert db.list_poll_responses(p["id"]) == []

    # Retention deletes expired & old confirmed polls
    old_p = db.create_poll("Expired", "2026-01-01", "2026-01-02", expiry_days=-5)
    old_conf = db.create_poll("PastEvent", "2026-01-01", "2026-01-02")
    db.update_poll(
        old_conf["id"],
        status="confirmed",
        confirmed_end_utc=(datetime.now(timezone.utc) - timedelta(days=45)).isoformat(),
    )
    res = db.run_retention_cleanup()
    assert res["expired_polls_deleted"] >= 1
    assert res["past_event_polls_deleted"] >= 1
    assert db.get_poll_by_id(old_p["id"]) is None
    assert db.get_poll_by_id(old_conf["id"]) is None


def test_reminder_caps_quiet_hours_and_click_to_chat(tmp_path):
    db = _temp_db(tmp_path)
    p = db.create_poll("Maths", "2026-12-28", "2026-12-30")
    ok, _ = db.can_send_reminder(p["id"], "user_a")
    assert ok
    db.log_reminder(p["id"], "user_a", "whatsapp")
    ok2, reason = db.can_send_reminder(p["id"], "user_a")
    assert not ok2 and "Daily" in reason

    # Quiet hours: 23:00 IST (17:30 UTC) -> quiet; 11:00 IST (05:30 UTC) -> allowed
    assert is_quiet_hours(datetime(2026, 12, 28, 17, 30, tzinfo=timezone.utc), "Asia/Kolkata")
    assert not is_quiet_hours(datetime(2026, 12, 28, 5, 30, tzinfo=timezone.utc), "Asia/Kolkata")

    msg_ta = draft_polite_reminder_message("கணிதம்", "https://example.org/p/1", locale="ta", kind="nudge")
    wa = build_whatsapp_click_to_chat(msg_ta)
    sms = build_sms_click_to_chat(msg_ta)
    assert wa.startswith("https://wa.me/?text=")
    assert sms.startswith("sms:?body=")
    assert "default-src 'self'" in strict_csp_header()
    assert "\r" not in sanitize_text("Hi\r\nBad")
