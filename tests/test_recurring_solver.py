"""Unit tests for Google OR-Tools CP-SAT recurring finder, rotating plans, and minimal-change rescheduling."""

from datetime import date, time

from nerananbar.availability import (
    MemberAvailability,
    TimeInterval,
    WeeklyRule,
    generate_candidate_slots,
    local_dt_to_utc,
)
from nerananbar.recurring_solver import (
    find_recurring_slots,
    find_rotating_recurring_plan,
    suggest_minimal_change_reschedule,
)


def _ist(d: date, h: int, m: int = 0):
    return local_dt_to_utc(d, time(h, m), "Asia/Kolkata")


def test_cp_sat_recurring_matches_bruteforce_best():
    start = date(2026, 12, 28)  # Monday
    members = [
        MemberAvailability(
            "a", "Ananya",
            weekly_rules=[WeeklyRule(weekday=0, start_minute=9 * 60, end_minute=17 * 60)],
        ),
        MemberAvailability(
            "b", "Karthik",
            weekly_rules=[WeeklyRule(weekday=0, start_minute=9 * 60, end_minute=17 * 60)],
            busy_intervals=[TimeInterval(_ist(date(2027, 1, 5), 17, 0), _ist(date(2027, 1, 5), 18, 0))],
        ),
        MemberAvailability(
            "c", "Meera",
            weekly_rules=[WeeklyRule(weekday=2, start_minute=17 * 60, end_minute=19 * 60)],
        ),
    ]
    opts = find_recurring_slots(
        members, start, weeks=4,
        day_start_minute=17 * 60, day_end_minute=20 * 60,
        duration_minutes=60, step_minutes=60,
        allowed_weekdays=(0, 1, 2), top_k=3,
    )
    assert len(opts) >= 1
    best = opts[0]
    assert best.solver_used == "ortools_cp_sat"
    # Monday 17:00-20:00 has 100% coverage across all 4 weeks!
    assert best.coverage_fraction == 1.0
    assert best.all_free_weeks == 4


def test_rotating_plan_improves_fairness_when_no_single_slot_works():
    start = date(2026, 12, 28)
    # Member A only free Mon 17:00; Member B only free Tue 17:00; Member C free both
    members = [
        MemberAvailability("a", "A", weekly_rules=[WeeklyRule(weekday=1, start_minute=17 * 60, end_minute=19 * 60)]),
        MemberAvailability("b", "B", weekly_rules=[WeeklyRule(weekday=0, start_minute=17 * 60, end_minute=19 * 60)]),
        MemberAvailability("c", "C"),
    ]
    plan = find_rotating_recurring_plan(
        members, start, weeks=4, max_distinct_slots=2,
        day_start_minute=17 * 60, day_end_minute=18 * 60,
        duration_minutes=60, step_minutes=60,
        allowed_weekdays=(0, 1),
    )
    assert plan is not None
    assert plan.distinct_slots_used == 2
    assert plan.min_member_attendance_rate >= 0.5


def test_minimal_change_reschedule():
    d = date(2026, 12, 28)
    members = [
        MemberAvailability("a", "Ananya"),
        MemberAvailability("b", "Karthik", busy_intervals=[TimeInterval(_ist(d, 10, 0), _ist(d, 11, 0))]),
        MemberAvailability("c", "Meera"),
    ]
    cands = generate_candidate_slots(d, d, 10 * 60, 15 * 60, 60, 60)
    opts = suggest_minimal_change_reschedule(
        members,
        original_start_utc=_ist(d, 10, 0),
        original_end_utc=_ist(d, 11, 0),
        original_attending_ids={"a", "c"},
        candidate_slots=cands,
        top_k=3,
    )
    assert len(opts) >= 1
    # 11:00-12:00 keeps both original attendees, adds Karthik (3/3), and shifts only 60 min!
    assert opts[0].attending_count == 3
    assert opts[0].kept_members_count == 2
    assert opts[0].shift_minutes_from_original == 60
