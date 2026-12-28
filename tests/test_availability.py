"""Unit tests for availability model and interval intersection logic."""

from datetime import date, datetime, time, timedelta, timezone

from nerananbar.availability import (
    DateException,
    MemberAvailability,
    TimeInterval,
    WeeklyRule,
    check_member_for_slot,
    compute_effective_busy_intervals,
    compute_heatmap_counts,
    generate_candidate_slots,
    intersection_of_members_free_time,
    local_dt_to_utc,
    merge_intervals,
    subtract_intervals,
)


def _ist(d: date, h: int, m: int = 0) -> datetime:
    return local_dt_to_utc(d, time(h, m), "Asia/Kolkata")


def test_merge_and_subtract_intervals():
    d = date(2026, 12, 28)
    a = TimeInterval(_ist(d, 9, 0), _ist(d, 11, 0))
    b = TimeInterval(_ist(d, 10, 30), _ist(d, 12, 0))
    c = TimeInterval(_ist(d, 13, 0), _ist(d, 14, 0))
    merged = merge_intervals([c, b, a])
    assert len(merged) == 2
    assert merged[0].start == _ist(d, 9, 0) and merged[0].end == _ist(d, 12, 0)

    free = subtract_intervals(
        [TimeInterval(_ist(d, 8, 0), _ist(d, 15, 0))],
        merged,
    )
    assert len(free) == 3
    assert free[0].duration_minutes == 60
    assert free[1].duration_minutes == 60
    assert free[2].duration_minutes == 60


def test_buffers_and_travel_time():
    d = date(2026, 12, 28)
    member = MemberAvailability(
        member_id="m1",
        display_name="Karthik",
        buffer_minutes=15,
        travel_matrix={"campus->hostel": 45},
        busy_intervals=[
            TimeInterval(_ist(d, 10, 0), _ist(d, 11, 0), location="campus", _private_category="lab")
        ],
    )
    # 11:00-12:00 at hostel: 0 min gap -> buffer violation
    st0 = check_member_for_slot(member, _ist(d, 11, 0), _ist(d, 12, 0), meeting_location="hostel")
    assert not st0.available
    assert st0.conflict_kind == "travel"

    # 11:30-12:30 at hostel: 30 min gap < 45 min travel -> travel conflict
    st1 = check_member_for_slot(member, _ist(d, 11, 30), _ist(d, 12, 30), meeting_location="hostel")
    assert not st1.available
    assert st1.conflict_kind == "travel"

    # 11:30-12:30 online: 30 min gap >= 15 min buffer, 0 travel -> available!
    st2 = check_member_for_slot(member, _ist(d, 11, 30), _ist(d, 12, 30), meeting_location="online")
    assert st2.available

    # 11:45-12:45 at hostel: 45 min gap == 45 min travel -> available!
    st3 = check_member_for_slot(member, _ist(d, 11, 45), _ist(d, 12, 45), meeting_location="hostel")
    assert st3.available


def test_midnight_crossing_sleep_rule():
    monday = date(2026, 12, 28)
    tuesday = date(2026, 12, 29)
    assert monday.weekday() == 0
    member = MemberAvailability(
        member_id="m2",
        display_name="Ananya",
        weekly_rules=[
            WeeklyRule(weekday=0, start_minute=23 * 60, end_minute=7 * 60, kind="busy", category="sleep")
        ],
    )
    # 23:30 Monday -> busy
    assert not check_member_for_slot(member, _ist(monday, 23, 30), _ist(tuesday, 0, 30)).available
    # 06:00 Tuesday -> busy
    assert not check_member_for_slot(member, _ist(tuesday, 6, 0), _ist(tuesday, 7, 0)).available
    # 07:00 Tuesday -> free
    assert check_member_for_slot(member, _ist(tuesday, 7, 0), _ist(tuesday, 8, 0)).available


def test_all_day_exception_overrides_weekly_rule():
    monday = date(2026, 12, 28)
    member = MemberAvailability(
        member_id="m3",
        display_name="Priya",
        weekly_rules=[
            WeeklyRule(weekday=0, start_minute=9 * 60, end_minute=17 * 60, kind="busy", category="class")
        ],
        exceptions=[
            DateException(day=monday, start_minute=0, end_minute=1440, kind="free", category="personal")
        ],
    )
    busy = compute_effective_busy_intervals(member, _ist(monday, 0, 0), _ist(monday, 23, 59))
    assert busy == []
    assert check_member_for_slot(member, _ist(monday, 10, 0), _ist(monday, 11, 0)).available


def test_dst_member_abroad_intersection():
    # US DST fall-back day: Nov 1, 2026 (America/New_York switches UTC-4 -> UTC-5 at 02:00)
    dst_day = date(2026, 11, 1)
    abroad = MemberAvailability(
        member_id="us",
        display_name="Vikram",
        tz="America/New_York",
        weekly_rules=[
            # Busy Sunday 09:00-11:00 EST (after fall-back = 14:00-16:00 UTC)
            WeeklyRule(weekday=6, start_minute=9 * 60, end_minute=11 * 60, tz="America/New_York")
        ],
    )
    india = MemberAvailability(
        member_id="in",
        display_name="Divya",
        tz="Asia/Kolkata",
        busy_intervals=[],
    )
    ny_busy_start_utc = local_dt_to_utc(dst_day, time(9, 0), "America/New_York")
    ny_busy_end_utc = local_dt_to_utc(dst_day, time(11, 0), "America/New_York")
    assert ny_busy_start_utc.hour == 14  # EST is UTC-5 on Nov 1, 2026 after 02:00
    assert ny_busy_end_utc.hour == 16

    common = intersection_of_members_free_time(
        [abroad, india],
        datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc),
    )
    assert len(common) == 2
    assert common[0].end == ny_busy_start_utc
    assert common[1].start == ny_busy_end_utc


def test_heatmap_counts_only_no_names_or_reasons():
    d = date(2026, 12, 28)
    m1 = MemberAvailability(
        member_id="a",
        display_name="SecretName1",
        busy_intervals=[TimeInterval(_ist(d, 10, 0), _ist(d, 11, 0), _private_category="prayer")],
    )
    m2 = MemberAvailability(member_id="b", display_name="SecretName2")
    cells = compute_heatmap_counts([m1, m2], _ist(d, 9, 0), _ist(d, 12, 0), cell_minutes=60)
    assert [c["free_count"] for c in cells] == [2, 1, 2]
    assert all("SecretName" not in str(c) and "prayer" not in str(c) for c in cells)
    assert all(set(c.keys()) == {"start", "end", "free_count", "total_count"} for c in cells)


def test_candidate_slots_midnight_crossing():
    d = date(2026, 12, 28)
    slots = generate_candidate_slots(
        window_start_date=d,
        window_end_date=d,
        day_start_minute=22 * 60,
        day_end_minute=2 * 60,  # crosses midnight
        duration_minutes=60,
        step_minutes=60,
    )
    assert len(slots) == 4
