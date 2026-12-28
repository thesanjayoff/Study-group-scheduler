"""First-run demo data so Nera Nanbar works immediately with realistic sample data.

Seeds:
  - A fictional study group of 6 students with distinct timetables (classes, labs,
    tuition, travel, sleep) and roles (must_attend, nice_to_have).
  - Two venues (Anna Library Room 2, Online Meet Link).
  - Poll 1 (grid, NO perfect slot) — demonstrates conflict diagnosis & relaxations.
  - Poll 2 (recurring weekly slot) — demonstrates OR-Tools CP-SAT weekly & rotating plans.
  - Poll 3 (confirmed meeting with an update, SEQUENCE=1, agenda & checklist).
  - Poll 4 (cancelled meeting, STATUS:CANCELLED, SEQUENCE=2).
"""

from __future__ import annotations

from datetime import date, time, timedelta

from nerananbar.availability import local_dt_to_utc
from nerananbar.db import Database
from nerananbar.ics_engine import parse_ics_to_busy_intervals
from nerananbar.availability import ensure_utc


def seed_demo_data_if_empty(db: Database) -> bool:
    if db.list_groups() or db.list_polls():
        return False

    today = date.today()
    monday = today + timedelta(days=(7 - today.weekday()) % 7 or 0)
    friday = monday + timedelta(days=4)

    group = db.create_group(
        name="CSE Sem 5 Study Circle (Demo)",
        description="Algorithms, DBMS & Networks prep group — demo data",
        tz="Asia/Kolkata",
    )
    gid = group["id"]

    # Venues (entered manually by organiser)
    lib_room = db.create_venue(
        name="Anna Library Room 2",
        location_key="campus",
        capacity=8,
        group_id=gid,
        busy_intervals=[
            {
                "start": local_dt_to_utc(monday + timedelta(days=1), time(17, 0), "Asia/Kolkata").isoformat(),
                "end": local_dt_to_utc(monday + timedelta(days=1), time(18, 0), "Asia/Kolkata").isoformat(),
            }
        ],
    )
    db.create_venue(name="Online (Group Video Call)", location_key="online", capacity=25, group_id=gid)

    # 6 fictional students with realistic timetables
    specs = [
        {
            "name": "Ananya", "role": "must_attend", "access_role": "organiser", "buffer": 15,
            "missed": 0, "travel": {"campus->hostel": 15, "campus->home": 35},
            "rules": [
                (0, 9*60, 13*60, "class", "campus"), (0, 14*60, 16*60, "lab", "campus"),
                (1, 9*60, 12*60, "class", "campus"), (2, 10*60, 13*60, "class", "campus"),
                (3, 9*60, 15*60, "class", "campus"), (4, 9*60, 12*60, "class", "campus"),
                (0, 23*60, 6*60+30, "sleep", "hostel"),
            ],
        },
        {
            "name": "Karthik", "role": "must_attend", "access_role": "member", "buffer": 30,
            "missed": 2, "travel": {"campus->hostel": 25, "campus->home": 45},
            "rules": [
                (0, 9*60, 16*60, "class", "campus"), (0, 17*60, 18*60, "lab", "campus"),
                (1, 10*60, 13*60, "class", "campus"), (1, 18*60, 19*60+30, "tuition", "home"),
                (2, 9*60, 14*60, "class", "campus"), (3, 14*60, 17*60, "lab", "campus"),
                (4, 17*60, 18*60+30, "tuition", "home"),
            ],
        },
        {
            "name": "Meera", "role": "nice_to_have", "access_role": "co_organiser", "buffer": 15,
            "missed": 1, "travel": {"campus->hostel": 10},
            "rules": [
                (0, 10*60, 15*60, "class", "campus"), (1, 17*60+30, 19*60, "tuition", "campus"),
                (2, 16*60, 17*60+30, "lab", "campus"), (3, 9*60, 12*60, "class", "campus"),
                (4, 14*60, 16*60, "lab", "campus"),
            ],
        },
        {
            "name": "Divya", "role": "must_attend", "access_role": "member", "buffer": 15,
            "missed": 3, "travel": {"campus->home": 40},
            "rules": [
                (0, 18*60, 19*60+30, "travel", "home"), (1, 9*60, 16*60, "class", "campus"),
                (2, 18*60, 19*60, "tuition", "home"), (3, 10*60, 13*60, "class", "campus"),
                (4, 9*60, 13*60, "class", "campus"),
            ],
        },
        {
            "name": "Arjun", "role": "nice_to_have", "access_role": "member", "buffer": 15,
            "missed": 0, "travel": {"campus->hostel": 20},
            "rules": [
                (0, 9*60, 12*60, "class", "campus"), (1, 14*60, 17*60, "lab", "campus"),
                (2, 17*60, 18*60+30, "class", "campus"), (3, 18*60, 19*60+30, "tuition", "campus"),
                (4, 10*60, 15*60, "class", "campus"),
            ],
        },
        {
            "name": "Priya", "role": "nice_to_have", "access_role": "member", "buffer": 20,
            "missed": 1, "travel": {"campus->hostel": 15},
            "rules": [
                (0, 16*60+30, 18*60, "class", "campus"), (1, 9*60, 11*60, "class", "campus"),
                (2, 14*60, 16*60, "lab", "campus"), (3, 17*60, 18*60, "prayer", "hostel"),
                (4, 16*60+30, 18*60, "class", "campus"),
            ],
        },
    ]

    members = []
    for sp in specs:
        m = db.create_member(
            display_name=sp["name"],
            group_id=gid,
            role=sp["role"],
            access_role=sp["access_role"],
            buffer_minutes=sp["buffer"],
            travel_matrix=sp["travel"],
            preferences={"avoid_late_night": True, "avoid_meals": False},
            past_missed_count=sp["missed"],
        )
        for wd, sm, em, cat, loc in sp["rules"]:
            db.add_weekly_rule(m["id"], wd, sm, em, kind="busy", category=cat, location=loc, source="demo")
        members.append(m)

    # Demonstrate privacy-stripping ICS import on Ananya's timetable (title discarded!)
    sample_ics = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Demo College//Timetable//EN",
        "BEGIN:VEVENT",
        "UID:demo-imp-1",
        f"DTSTART;TZID=Asia/Kolkata:{monday.strftime('%Y%m%d')}T183000",
        f"DTEND;TZID=Asia/Kolkata:{monday.strftime('%Y%m%d')}T193000",
        "SUMMARY:PRIVATE FACULTY MEETING (discarded on import)",
        "END:VEVENT",
        "END:VCALENDAR",
    ])
    ws = local_dt_to_utc(monday, time(0, 0), "Asia/Kolkata")
    we = local_dt_to_utc(friday + timedelta(days=2), time(23, 59), "Asia/Kolkata")
    imported_ivs, _ = parse_ics_to_busy_intervals(sample_ics, ws, we)

    # Poll 1: Grid poll with deliberate tight conflict (NO perfect slot for 90 min!)
    p1 = db.create_poll(
        title="DBMS Exam Prep — Unit 3 & 4 (Demo Conflict)",
        description="90-minute revision session. Notice how no single slot fits all 6 yet — check the conflict diagnosis and one-click relaxations!",
        poll_type="grid",
        duration_minutes=90,
        window_start_date=monday.isoformat(),
        window_end_date=(monday + timedelta(days=2)).isoformat(),
        day_start_minute=17 * 60,
        day_end_minute=20 * 60,
        step_minutes=30,
        location="campus",
        group_id=gid,
        show_names_to_group=False,
        keep_demo_org_token=True,
    )
    for idx, m in enumerate(members):
        extra_busy = []
        if idx == 0 and imported_ivs:
            extra_busy = [{"start": iv.start.isoformat(), "end": iv.end.isoformat()} for iv in imported_ivs]
        # Give realistic extra evening blocks so 90-min has no perfect 6/6 slot on Mon-Wed
        if idx == 1:
            extra_busy.append({
                "start": local_dt_to_utc(monday + timedelta(days=2), time(17, 30), "Asia/Kolkata").isoformat(),
                "end": local_dt_to_utc(monday + timedelta(days=2), time(19, 30), "Asia/Kolkata").isoformat(),
            })
        if idx == 3:
            extra_busy.append({
                "start": local_dt_to_utc(monday + timedelta(days=1), time(18, 30), "Asia/Kolkata").isoformat(),
                "end": local_dt_to_utc(monday + timedelta(days=1), time(20, 0), "Asia/Kolkata").isoformat(),
            })
        db.save_response(
            poll_id=p1["id"],
            display_name=m["display_name"],
            busy_intervals=extra_busy,
            role=m["role"],
            tz=m["tz"],
            buffer_minutes=m["buffer_minutes"],
            member_id=m["id"],
        )

    # Poll 2: Recurring weekly slot finder
    p2 = db.create_poll(
        title="Weekly Algorithms Practice — CP-SAT Finder",
        description="Find a repeatable weekly 60-minute slot for the next 4 weeks (plus fair rotating option).",
        poll_type="recurring",
        duration_minutes=60,
        window_start_date=monday.isoformat(),
        window_end_date=(monday + timedelta(days=27)).isoformat(),
        day_start_minute=17 * 60,
        day_end_minute=20 * 60 + 30,
        step_minutes=30,
        location="online",
        group_id=gid,
        recurring_weeks=4,
        show_names_to_group=True,
        keep_demo_org_token=True,
    )
    for m in members:
        db.save_response(
            poll_id=p2["id"],
            display_name=m["display_name"],
            busy_intervals=[],
            role=m["role"],
            tz=m["tz"],
            buffer_minutes=m["buffer_minutes"],
            member_id=m["id"],
        )

    # Poll 3: Confirmed meeting WITH update (SEQUENCE=1), agenda & checklist
    conf_s = local_dt_to_utc(monday + timedelta(days=3), time(18, 0), "Asia/Kolkata")
    conf_e = local_dt_to_utc(monday + timedelta(days=3), time(19, 0), "Asia/Kolkata")
    p3 = db.create_poll(
        title="Operating Systems Mock Viva (Confirmed)",
        description="Updated once from 17:30 to 18:00 — calendar SEQUENCE is 1 with stable UID.",
        poll_type="classic",
        duration_minutes=60,
        window_start_date=monday.isoformat(),
        window_end_date=friday.isoformat(),
        day_start_minute=17 * 60,
        day_end_minute=20 * 60,
        location="Anna Library Room 2",
        group_id=gid,
        show_names_to_group=True,
        keep_demo_org_token=True,
    )
    db.update_poll(
        p3["id"],
        status="confirmed",
        confirmed_start_utc=conf_s.isoformat(),
        confirmed_end_utc=conf_e.isoformat(),
        confirmed_venue_id=lib_room["id"],
        ics_sequence=1,
        agenda="1. Process scheduling\n2. Deadlocks & Banker's algorithm\n3. Memory paging Q&A",
        checklist="Printed notes\nPrevious year question paper\nWater bottle",
        notes_url="https://example.org/group-notes/os-viva",
        attendance={m["display_name"]: (i < 4) for i, m in enumerate(members)},
    )
    for m in members[:5]:
        db.save_response(poll_id=p3["id"], display_name=m["display_name"], busy_intervals=[], role=m["role"], member_id=m["id"])

    # Poll 4: Cancelled meeting (STATUS:CANCELLED, SEQUENCE=2)
    can_s = local_dt_to_utc(monday + timedelta(days=4), time(16, 0), "Asia/Kolkata")
    can_e = local_dt_to_utc(monday + timedelta(days=4), time(17, 0), "Asia/Kolkata")
    p4 = db.create_poll(
        title="Computer Networks Lab Recap (Cancelled)",
        description="Cancelled due to rescheduled lab exam — exports STATUS:CANCELLED with SEQUENCE:2.",
        poll_type="classic",
        duration_minutes=60,
        window_start_date=monday.isoformat(),
        window_end_date=friday.isoformat(),
        location="online",
        group_id=gid,
        keep_demo_org_token=True,
    )
    db.update_poll(
        p4["id"],
        status="cancelled",
        confirmed_start_utc=can_s.isoformat(),
        confirmed_end_utc=can_e.isoformat(),
        ics_sequence=2,
    )
    return True
