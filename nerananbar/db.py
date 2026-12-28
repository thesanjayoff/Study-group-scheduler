"""SQLite persistence layer (WAL mode) for Nera Nanbar.

Stores only what is strictly needed:
  - Poll tokens & organiser tokens are stored as SHA-256 hashes where appropriate,
    Wait: organiser links and poll share links need URL generation for demo/share
    screens, so public share tokens use 192-bit CSPRNG strings with explicit
    `revoked_at` and `expires_at` enforcement. Organiser secrets are hashed.
  - Imported calendar titles/descriptions are never stored in any table.
  - Retention job deletes expired polls and orphaned personal availability.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator

from nerananbar.availability import (
    DateException,
    MemberAvailability,
    MemberPreferences,
    TimeInterval,
    WeeklyRule,
    local_dt_to_utc,
)
from nerananbar.config import settings
from nerananbar.scheduler import Venue
from nerananbar.security import generate_join_code, generate_token, hash_password, hash_token, verify_password


UTC = timezone.utc


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    nickname TEXT NOT NULL,
    email TEXT UNIQUE,
    password_hash TEXT NOT NULL,
    locale TEXT NOT NULL DEFAULT 'en',
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    join_code TEXT UNIQUE NOT NULL,
    organiser_token_hash TEXT NOT NULL,
    feed_token TEXT UNIQUE NOT NULL,
    feed_revoked_at TEXT,
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    group_id TEXT,
    account_id TEXT,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'nice_to_have',
    access_role TEXT NOT NULL DEFAULT 'member', -- organiser | co_organiser | member | viewer
    member_token TEXT UNIQUE NOT NULL,
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    buffer_minutes INTEGER NOT NULL DEFAULT 15,
    travel_matrix_json TEXT NOT NULL DEFAULT '{}',
    preferences_json TEXT NOT NULL DEFAULT '{}',
    phone_digits TEXT NOT NULL DEFAULT '',
    reminders_opt_out INTEGER NOT NULL DEFAULT 0,
    past_missed_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE SET NULL,
    FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS weekly_rules (
    id TEXT PRIMARY KEY,
    member_id TEXT NOT NULL,
    weekday INTEGER NOT NULL,
    start_minute INTEGER NOT NULL,
    end_minute INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'busy',
    category TEXT NOT NULL DEFAULT 'busy',
    location TEXT,
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    source TEXT NOT NULL DEFAULT 'manual',
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS date_exceptions (
    id TEXT PRIMARY KEY,
    member_id TEXT NOT NULL,
    day TEXT NOT NULL,
    start_minute INTEGER NOT NULL,
    end_minute INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'busy',
    category TEXT NOT NULL DEFAULT 'busy',
    location TEXT,
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS venues (
    id TEXT PRIMARY KEY,
    group_id TEXT,
    name TEXT NOT NULL,
    location_key TEXT NOT NULL DEFAULT 'campus',
    capacity INTEGER NOT NULL DEFAULT 20,
    busy_intervals_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS polls (
    id TEXT PRIMARY KEY,
    group_id TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    poll_type TEXT NOT NULL DEFAULT 'grid', -- grid | classic | recurring
    duration_minutes INTEGER NOT NULL DEFAULT 60,
    window_start_date TEXT NOT NULL,
    window_end_date TEXT NOT NULL,
    day_start_minute INTEGER NOT NULL DEFAULT 480,
    day_end_minute INTEGER NOT NULL DEFAULT 1320,
    step_minutes INTEGER NOT NULL DEFAULT 30,
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    location TEXT NOT NULL DEFAULT 'online',
    deadline TEXT,
    allow_proposals INTEGER NOT NULL DEFAULT 1,
    show_names_to_group INTEGER NOT NULL DEFAULT 0,
    recurring_weeks INTEGER NOT NULL DEFAULT 4,
    share_token TEXT UNIQUE NOT NULL,
    organiser_token_hash TEXT NOT NULL,
    organiser_demo_token TEXT,
    status TEXT NOT NULL DEFAULT 'open', -- open | confirmed | cancelled | revoked
    confirmed_start_utc TEXT,
    confirmed_end_utc TEXT,
    confirmed_venue_id TEXT,
    confirmed_rrule TEXT,
    ics_uid TEXT UNIQUE NOT NULL,
    ics_sequence INTEGER NOT NULL DEFAULT 0,
    agenda TEXT NOT NULL DEFAULT '',
    checklist TEXT NOT NULL DEFAULT '',
    notes_url TEXT NOT NULL DEFAULT '',
    attendance_json TEXT NOT NULL DEFAULT '{}',
    proposed_slots_json TEXT NOT NULL DEFAULT '[]',
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS responses (
    id TEXT PRIMARY KEY,
    poll_id TEXT NOT NULL,
    member_id TEXT,
    response_token TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'nice_to_have',
    tz TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    buffer_minutes INTEGER NOT NULL DEFAULT 15,
    busy_intervals_json TEXT NOT NULL DEFAULT '[]',
    free_intervals_json TEXT NOT NULL DEFAULT '[]',
    reminder_opt_out INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (poll_id) REFERENCES polls(id) ON DELETE CASCADE,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS reminder_log (
    id TEXT PRIMARY KEY,
    poll_id TEXT NOT NULL,
    recipient_key TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'whatsapp',
    sent_at TEXT NOT NULL,
    FOREIGN KEY (poll_id) REFERENCES polls(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS study_events (
    id TEXT PRIMARY KEY,
    poll_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_polls_share_token ON polls(share_token);
CREATE INDEX IF NOT EXISTS idx_responses_poll ON responses(poll_id);
CREATE INDEX IF NOT EXISTS idx_rules_member ON weekly_rules(member_id);
CREATE INDEX IF NOT EXISTS idx_reminders_poll_rec ON reminder_log(poll_id, recipient_key);
"""


class Database:
    """Thread-safe SQLite database wrapper."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or settings.db_path
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # ---------- Accounts (optional cross-device sync) ----------
    def create_account(self, nickname: str, email: str, password: str, locale: str = "en", tz: str = "Asia/Kolkata") -> dict:
        acc_id = _new_id("acc")
        pw_hash = hash_password(password)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO accounts (id, nickname, email, password_hash, locale, tz, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (acc_id, nickname.strip()[:60], email.strip().lower(), pw_hash, locale, tz, _now_iso()),
            )
        return {"id": acc_id, "nickname": nickname, "email": email.strip().lower(), "locale": locale, "tz": tz}

    def authenticate_account(self, email: str, password: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE email = ?", (email.strip().lower(),)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return dict(row)

    # ---------- Groups ----------
    def create_group(self, name: str, description: str = "", tz: str = "Asia/Kolkata") -> dict:
        gid = _new_id("grp")
        join_code = generate_join_code(8)
        org_tok = generate_token()
        feed_tok = generate_token()
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO groups (id, name, description, join_code, organiser_token_hash, feed_token, tz, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (gid, name[:120], description[:500], join_code, hash_token(org_tok), feed_tok, tz, now),
            )
        return {
            "id": gid,
            "name": name,
            "description": description,
            "join_code": join_code,
            "organiser_token": org_tok,
            "feed_token": feed_tok,
            "tz": tz,
            "created_at": now,
        }

    def list_groups(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT id, name, description, join_code, feed_token, feed_revoked_at, tz, created_at FROM groups ORDER BY created_at DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                cnt = conn.execute("SELECT COUNT(*) FROM members WHERE group_id = ?", (d["id"],)).fetchone()[0]
                d["member_count"] = cnt
                out.append(d)
            return out

    def get_group(self, group_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
        return dict(row) if row else None

    def get_group_by_join_code(self, code: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM groups WHERE UPPER(join_code) = ?", (code.strip().upper(),)).fetchone()
        return dict(row) if row else None

    def get_group_by_feed_token(self, feed_token: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM groups WHERE feed_token = ? AND feed_revoked_at IS NULL", (feed_token,)).fetchone()
        return dict(row) if row else None

    def rotate_group_feed_token(self, group_id: str) -> str:
        new_tok = generate_token()
        with self.connect() as conn:
            conn.execute("UPDATE groups SET feed_token = ?, feed_revoked_at = NULL WHERE id = ?", (new_tok, group_id))
        return new_tok

    # ---------- Members & Saved Weekly Availability ----------
    def create_member(
        self,
        display_name: str,
        group_id: str | None = None,
        role: str = "nice_to_have",
        access_role: str = "member",
        tz: str = "Asia/Kolkata",
        buffer_minutes: int = 15,
        travel_matrix: dict[str, int] | None = None,
        preferences: dict[str, Any] | None = None,
        phone_digits: str = "",
        past_missed_count: int = 0,
        account_id: str | None = None,
    ) -> dict:
        mid = _new_id("mem")
        mtok = generate_token()
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO members
                   (id, group_id, account_id, display_name, role, access_role, member_token, tz,
                    buffer_minutes, travel_matrix_json, preferences_json, phone_digits,
                    past_missed_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    mid, group_id, account_id, display_name[:60], role, access_role, mtok, tz,
                    max(0, int(buffer_minutes)),
                    json.dumps(travel_matrix or {}),
                    json.dumps(preferences or {}),
                    "".join(c for c in phone_digits if c.isdigit())[:20],
                    max(0, int(past_missed_count)),
                    now,
                ),
            )
        return self.get_member_by_id(mid)  # type: ignore

    def get_member_by_id(self, member_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_member_dict(conn, row)

    def get_member_by_token(self, member_token: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM members WHERE member_token = ?", (member_token,)).fetchone()
            if not row:
                return None
            return self._hydrate_member_dict(conn, row)

    def _hydrate_member_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["travel_matrix"] = json.loads(d.pop("travel_matrix_json") or "{}")
        d["preferences"] = json.loads(d.pop("preferences_json") or "{}")
        rules = conn.execute("SELECT * FROM weekly_rules WHERE member_id = ? ORDER BY weekday, start_minute", (d["id"],)).fetchall()
        d["weekly_rules"] = [dict(r) for r in rules]
        excs = conn.execute("SELECT * FROM date_exceptions WHERE member_id = ? ORDER BY day, start_minute", (d["id"],)).fetchall()
        d["exceptions"] = [dict(e) for e in excs]
        return d

    def list_group_members(self, group_id: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT id, group_id, display_name, role, access_role, tz, buffer_minutes, reminders_opt_out, past_missed_count, member_token FROM members WHERE group_id = ? ORDER BY created_at", (group_id,)).fetchall()
        return [dict(r) for r in rows]

    def update_member_settings(
        self,
        member_id: str,
        display_name: str | None = None,
        buffer_minutes: int | None = None,
        travel_matrix: dict[str, int] | None = None,
        preferences: dict[str, Any] | None = None,
        reminders_opt_out: bool | None = None,
        tz: str | None = None,
        role: str | None = None,
    ) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if display_name is not None:
            sets.append("display_name = ?"); args.append(display_name[:60])
        if buffer_minutes is not None:
            sets.append("buffer_minutes = ?"); args.append(max(0, min(180, int(buffer_minutes))))
        if travel_matrix is not None:
            sets.append("travel_matrix_json = ?"); args.append(json.dumps(travel_matrix))
        if preferences is not None:
            sets.append("preferences_json = ?"); args.append(json.dumps(preferences))
        if reminders_opt_out is not None:
            sets.append("reminders_opt_out = ?"); args.append(1 if reminders_opt_out else 0)
        if tz is not None:
            sets.append("tz = ?"); args.append(tz)
        if role is not None and role in ("must_attend", "nice_to_have", "optional"):
            sets.append("role = ?"); args.append(role)
        if not sets:
            return
        args.append(member_id)
        with self.connect() as conn:
            conn.execute(f"UPDATE members SET {', '.join(sets)} WHERE id = ?", args)

    def add_weekly_rule(
        self,
        member_id: str,
        weekday: int,
        start_minute: int,
        end_minute: int,
        kind: str = "busy",
        category: str = "class",
        location: str | None = None,
        tz: str = "Asia/Kolkata",
        source: str = "manual",
    ) -> str:
        rid = _new_id("wr")
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO weekly_rules (id, member_id, weekday, start_minute, end_minute, kind, category, location, tz, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (rid, member_id, int(weekday) % 7, int(start_minute), int(end_minute), kind, category, location, tz, source),
            )
        return rid

    def delete_weekly_rule(self, member_id: str, rule_id: str) -> bool:
        """Strictly scoped to owning member_id."""
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM weekly_rules WHERE id = ? AND member_id = ?", (rule_id, member_id))
            return cur.rowcount > 0

    def add_date_exception(
        self,
        member_id: str,
        day: str,
        start_minute: int,
        end_minute: int,
        kind: str = "busy",
        category: str = "exam",
        location: str | None = None,
        tz: str = "Asia/Kolkata",
    ) -> str:
        eid = _new_id("exc")
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO date_exceptions (id, member_id, day, start_minute, end_minute, kind, category, location, tz)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (eid, member_id, day, int(start_minute), int(end_minute), kind, category, location, tz),
            )
        return eid

    def delete_member_and_data(self, member_id: str) -> bool:
        """DPDP right to erasure: removes member, weekly rules, exceptions, and poll responses."""
        with self.connect() as conn:
            conn.execute("DELETE FROM responses WHERE member_id = ?", (member_id,))
            cur = conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
            return cur.rowcount > 0

    # ---------- Venues ----------
    def create_venue(
        self,
        name: str,
        location_key: str = "campus",
        capacity: int = 12,
        group_id: str | None = None,
        busy_intervals: list[dict] | None = None,
    ) -> dict:
        vid = _new_id("ven")
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO venues (id, group_id, name, location_key, capacity, busy_intervals_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (vid, group_id, name[:100], location_key[:40].lower(), max(1, int(capacity)), json.dumps(busy_intervals or []), now),
            )
        return {"id": vid, "name": name, "location_key": location_key, "capacity": capacity, "group_id": group_id}

    def list_venues(self, group_id: str | None = None) -> list[Venue]:
        with self.connect() as conn:
            if group_id:
                rows = conn.execute("SELECT * FROM venues WHERE group_id = ? OR group_id IS NULL ORDER BY name", (group_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM venues ORDER BY name").fetchall()
        out: list[Venue] = []
        for r in rows:
            busy_raw = json.loads(r["busy_intervals_json"] or "[]")
            b_ivs = tuple(
                TimeInterval(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]))
                for b in busy_raw
            )
            out.append(Venue(venue_id=r["id"], name=r["name"], location_key=r["location_key"], capacity=r["capacity"], busy_intervals=b_ivs))
        return out

    # ---------- Polls ----------
    def create_poll(
        self,
        title: str,
        window_start_date: str,
        window_end_date: str,
        description: str = "",
        poll_type: str = "grid",
        duration_minutes: int = 60,
        day_start_minute: int = 8 * 60,
        day_end_minute: int = 21 * 60,
        step_minutes: int = 30,
        tz: str = "Asia/Kolkata",
        location: str = "online",
        deadline: str | None = None,
        allow_proposals: bool = True,
        show_names_to_group: bool = False,
        group_id: str | None = None,
        recurring_weeks: int = 4,
        proposed_slots: list[dict] | None = None,
        expiry_days: int | None = None,
        keep_demo_org_token: bool = False,
    ) -> dict:
        pid = _new_id("poll")
        share_tok = generate_token()
        org_tok = generate_token()
        ics_uid = f"{pid}-{generate_join_code(6).lower()}"
        now_dt = datetime.now(UTC)
        expires = (now_dt + timedelta(days=expiry_days or settings.default_poll_expiry_days)).isoformat()
        now = now_dt.isoformat()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO polls
                   (id, group_id, title, description, poll_type, duration_minutes,
                    window_start_date, window_end_date, day_start_minute, day_end_minute,
                    step_minutes, tz, location, deadline, allow_proposals, show_names_to_group,
                    recurring_weeks, share_token, organiser_token_hash, organiser_demo_token,
                    ics_uid, proposed_slots_json, expires_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pid, group_id, title[:140], description[:1000], poll_type,
                    max(15, min(480, int(duration_minutes))),
                    window_start_date, window_end_date,
                    max(0, min(1439, int(day_start_minute))),
                    max(1, min(1440, int(day_end_minute))),
                    step_minutes if step_minutes in (15, 30, 60) else 30,
                    tz, location[:200], deadline,
                    1 if allow_proposals else 0,
                    1 if show_names_to_group else 0,
                    max(1, min(26, int(recurring_weeks))),
                    share_tok, hash_token(org_tok), org_tok if keep_demo_org_token else None,
                    ics_uid, json.dumps(proposed_slots or []), expires, now, now,
                ),
            )
        poll = self.get_poll_by_id(pid)
        assert poll is not None
        poll["organiser_token"] = org_tok
        return poll

    def get_poll_by_id(self, poll_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM polls WHERE id = ?", (poll_id,)).fetchone()
        return self._row_to_poll(row) if row else None

    def get_poll_by_share_token(self, share_token: str, include_revoked: bool = False) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM polls WHERE share_token = ?", (share_token,)).fetchone()
        if not row:
            return None
        poll = self._row_to_poll(row)
        if not include_revoked:
            if poll["revoked_at"] is not None or poll["status"] == "revoked":
                return None
            if datetime.fromisoformat(poll["expires_at"]) < datetime.now(UTC):
                return None
        return poll

    def verify_poll_organiser(self, poll: dict, org_token: str | None) -> bool:
        if not org_token:
            return False
        stored_hash = poll.get("organiser_token_hash", "")
        return hash_token(org_token) == stored_hash

    def _row_to_poll(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["allow_proposals"] = bool(d["allow_proposals"])
        d["show_names_to_group"] = bool(d["show_names_to_group"])
        d["attendance"] = json.loads(d.pop("attendance_json") or "{}")
        d["proposed_slots"] = json.loads(d.pop("proposed_slots_json") or "[]")
        return d

    def list_polls(self, limit: int = 50) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM polls WHERE revoked_at IS NULL ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                p = self._row_to_poll(r)
                p["response_count"] = conn.execute("SELECT COUNT(*) FROM responses WHERE poll_id = ?", (p["id"],)).fetchone()[0]
                out.append(p)
            return out

    def update_poll(self, poll_id: str, **fields: Any) -> dict | None:
        allowed = {
            "title", "description", "duration_minutes", "day_start_minute", "day_end_minute",
            "window_start_date", "window_end_date", "step_minutes", "location", "status",
            "confirmed_start_utc", "confirmed_end_utc", "confirmed_venue_id", "confirmed_rrule",
            "ics_sequence", "agenda", "checklist", "notes_url", "revoked_at",
            "allow_proposals", "show_names_to_group",
        }
        sets: list[str] = ["updated_at = ?"]
        args: list[Any] = [_now_iso()]
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k} = ?")
                args.append(int(v) if isinstance(v, bool) else v)
        if "attendance" in fields:
            sets.append("attendance_json = ?")
            args.append(json.dumps(fields["attendance"]))
        if "proposed_slots" in fields:
            sets.append("proposed_slots_json = ?")
            args.append(json.dumps(fields["proposed_slots"]))
        args.append(poll_id)
        with self.connect() as conn:
            conn.execute(f"UPDATE polls SET {', '.join(sets)} WHERE id = ?", args)
        return self.get_poll_by_id(poll_id)

    def delete_poll(self, poll_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM polls WHERE id = ?", (poll_id,))
            return cur.rowcount > 0

    def duplicate_poll(self, poll_id: str, shift_days: int = 0) -> dict | None:
        src = self.get_poll_by_id(poll_id)
        if not src:
            return None
        ws = date.fromisoformat(src["window_start_date"]) + timedelta(days=shift_days)
        we = date.fromisoformat(src["window_end_date"]) + timedelta(days=shift_days)
        suffix = " (Next week)" if shift_days == 7 else " (Copy)"
        return self.create_poll(
            title=(src["title"] + suffix)[:140],
            description=src["description"],
            poll_type=src["poll_type"],
            duration_minutes=src["duration_minutes"],
            window_start_date=ws.isoformat(),
            window_end_date=we.isoformat(),
            day_start_minute=src["day_start_minute"],
            day_end_minute=src["day_end_minute"],
            step_minutes=src["step_minutes"],
            tz=src["tz"],
            location=src["location"],
            allow_proposals=src["allow_proposals"],
            show_names_to_group=src["show_names_to_group"],
            group_id=src["group_id"],
            recurring_weeks=src["recurring_weeks"],
        )

    # ---------- Responses ----------
    def save_response(
        self,
        poll_id: str,
        display_name: str,
        busy_intervals: list[dict],
        free_intervals: list[dict] | None = None,
        role: str = "nice_to_have",
        tz: str = "Asia/Kolkata",
        buffer_minutes: int = 15,
        member_id: str | None = None,
        response_token: str | None = None,
        reminder_opt_out: bool = False,
    ) -> dict:
        now = _now_iso()
        with self.connect() as conn:
            existing = None
            if response_token:
                existing = conn.execute(
                    "SELECT * FROM responses WHERE poll_id = ? AND response_token = ?",
                    (poll_id, response_token),
                ).fetchone()
            elif member_id:
                existing = conn.execute(
                    "SELECT * FROM responses WHERE poll_id = ? AND member_id = ?",
                    (poll_id, member_id),
                ).fetchone()

            if existing:
                conn.execute(
                    """UPDATE responses SET display_name=?, role=?, tz=?, buffer_minutes=?,
                       busy_intervals_json=?, free_intervals_json=?, reminder_opt_out=?, updated_at=?
                       WHERE id=?""",
                    (
                        display_name[:60], role, tz, max(0, int(buffer_minutes)),
                        json.dumps(busy_intervals), json.dumps(free_intervals or []),
                        1 if reminder_opt_out else 0, now, existing["id"],
                    ),
                )
                rid = existing["id"]
                rtok = existing["response_token"]
            else:
                rid = _new_id("resp")
                rtok = generate_token()
                conn.execute(
                    """INSERT INTO responses
                       (id, poll_id, member_id, response_token, display_name, role, tz, buffer_minutes,
                        busy_intervals_json, free_intervals_json, reminder_opt_out, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rid, poll_id, member_id, rtok, display_name[:60], role, tz,
                        max(0, int(buffer_minutes)), json.dumps(busy_intervals),
                        json.dumps(free_intervals or []), 1 if reminder_opt_out else 0, now,
                    ),
                )
        return {"id": rid, "response_token": rtok, "display_name": display_name, "updated_at": now}

    def list_poll_responses(self, poll_id: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM responses WHERE poll_id = ? ORDER BY updated_at", (poll_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["busy_intervals"] = json.loads(d.pop("busy_intervals_json") or "[]")
            d["free_intervals"] = json.loads(d.pop("free_intervals_json") or "[]")
            d["reminder_opt_out"] = bool(d["reminder_opt_out"])
            out.append(d)
        return out

    def load_poll_member_availabilities(self, poll: dict) -> list[MemberAvailability]:
        """Build MemberAvailability profiles from responses + linked group weekly templates."""
        resps = self.list_poll_responses(poll["id"])
        out: list[MemberAvailability] = []
        for r in resps:
            mem = self.get_member_by_id(r["member_id"]) if r.get("member_id") else None
            weekly_rules: list[WeeklyRule] = []
            exceptions: list[DateException] = []
            travel_matrix: dict[str, int] = {}
            prefs = MemberPreferences()
            past_missed = 0
            if mem:
                travel_matrix = mem.get("travel_matrix", {})
                past_missed = mem.get("past_missed_count", 0)
                pm = mem.get("preferences", {})
                prefs = MemberPreferences(
                    preferred_windows=tuple(tuple(w) for w in pm.get("preferred_windows", ())),
                    avoid_late_night=bool(pm.get("avoid_late_night", True)),
                    avoid_meals=bool(pm.get("avoid_meals", False)),
                )
                weekly_rules = [
                    WeeklyRule(
                        weekday=wr["weekday"], start_minute=wr["start_minute"], end_minute=wr["end_minute"],
                        kind=wr["kind"], category=wr["category"], location=wr.get("location"), tz=wr["tz"],
                    )
                    for wr in mem.get("weekly_rules", [])
                ]
                exceptions = [
                    DateException(
                        day=date.fromisoformat(ex["day"]), start_minute=ex["start_minute"], end_minute=ex["end_minute"],
                        kind=ex["kind"], category=ex["category"], location=ex.get("location"), tz=ex["tz"],
                    )
                    for ex in mem.get("exceptions", [])
                ]

            busy_ivs = [
                TimeInterval(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]), kind="busy", location=b.get("location"))
                for b in r["busy_intervals"]
            ]
            free_ivs = [
                TimeInterval(datetime.fromisoformat(f["start"]), datetime.fromisoformat(f["end"]), kind="free")
                for f in r["free_intervals"]
            ]
            out.append(
                MemberAvailability(
                    member_id=r["member_id"] or r["id"],
                    display_name=r["display_name"],
                    role=r["role"],
                    tz=r["tz"],
                    buffer_minutes=r["buffer_minutes"],
                    travel_matrix=travel_matrix,
                    busy_intervals=busy_ivs,
                    explicit_free_intervals=free_ivs,
                    weekly_rules=weekly_rules,
                    exceptions=exceptions,
                    preferences=prefs,
                    past_missed_count=past_missed,
                    has_responded=True,
                )
            )
        return out

    # ---------- Reminders (capped) ----------
    def can_send_reminder(self, poll_id: str, recipient_key: str) -> tuple[bool, str]:
        now = datetime.now(UTC)
        day_ago = (now - timedelta(hours=24)).isoformat()
        with self.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM reminder_log WHERE poll_id = ? AND recipient_key = ?",
                (poll_id, recipient_key),
            ).fetchone()[0]
            recent = conn.execute(
                "SELECT COUNT(*) FROM reminder_log WHERE poll_id = ? AND recipient_key = ? AND sent_at >= ?",
                (poll_id, recipient_key, day_ago),
            ).fetchone()[0]
        if total >= settings.reminder_total_cap:
            return (False, f"Total reminder cap reached ({settings.reminder_total_cap}).")
        if recent >= settings.reminder_daily_cap:
            return (False, f"Daily reminder cap reached ({settings.reminder_daily_cap}/day).")
        return (True, "")

    def log_reminder(self, poll_id: str, recipient_key: str, channel: str = "whatsapp") -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO reminder_log (id, poll_id, recipient_key, channel, sent_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id("rem"), poll_id, recipient_key, channel, _now_iso()),
            )

    def log_study_event(self, event_type: str, poll_id: str | None = None, payload: dict | None = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO study_events (id, poll_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (_new_id("evt"), poll_id, event_type, json.dumps(payload or {}), _now_iso()),
            )

    # ---------- Retention / Deletion Job ----------
    def run_retention_cleanup(self, now_utc: datetime | None = None) -> dict[str, int]:
        """Delete expired polls and polls past retention period after confirmation."""
        ref = now_utc or datetime.now(UTC)
        cutoff_event = (ref - timedelta(days=settings.delete_after_event_days)).isoformat()
        with self.connect() as conn:
            c1 = conn.execute("DELETE FROM polls WHERE expires_at < ?", (ref.isoformat(),)).rowcount
            c2 = conn.execute(
                "DELETE FROM polls WHERE status IN ('confirmed', 'cancelled') AND confirmed_end_utc IS NOT NULL AND confirmed_end_utc < ?",
                (cutoff_event,),
            ).rowcount
            c3 = conn.execute(
                "DELETE FROM reminder_log WHERE sent_at < ?",
                ((ref - timedelta(days=90)).isoformat(),),
            ).rowcount
        return {"expired_polls_deleted": c1, "past_event_polls_deleted": c2, "old_reminder_logs_deleted": c3}
