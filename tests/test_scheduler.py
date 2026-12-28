"""Unit tests for deterministic ranking, explanations, fairness, venues, and conflict diagnosis."""

from datetime import date, time

from nerananbar.availability import (
    MemberAvailability,
    MemberPreferences,
    TimeInterval,
    local_dt_to_utc,
)
from nerananbar.scheduler import (
    Venue,
    diagnose_conflicts,
    rank_candidate_slots,
)
from nerananbar.availability import generate_candidate_slots


def _ist(d: date, h: int, m: int = 0):
    return local_dt_to_utc(d, time(h, m), "Asia/Kolkata")


def test_deterministic_ranking_and_tie_break():
    d = date(2026, 12, 28)
    members = [
        MemberAvailability("a", "Ananya", role="must_attend"),
        MemberAvailability("b", "Karthik", role="nice_to_have", preferences=MemberPreferences(avoid_late_night=True)),
    ]
    cands = generate_candidate_slots(d, d, 18 * 60, 23 * 60, 60, 60)
    r1 = rank_candidate_slots(members, cands, top_k=5)
    r2 = rank_candidate_slots(members, cands, top_k=5)
    assert [x.start_utc for x in r1] == [x.start_utc for x in r2]
    assert [x.score for x in r1] == [x.score for x in r2]
    # Earlier non-late slot (18:00) beats late-night slot (22:00)
    assert r1[0].start_utc == _ist(d, 18, 0)


def test_fairness_prefers_member_who_missed_previously():
    d = date(2026, 12, 28)
    # m1 missed 5 previous sessions; m2 missed 0. Only one can attend each slot.
    m1 = MemberAvailability(
        "m1", "Divya", past_missed_count=5,
        busy_intervals=[TimeInterval(_ist(d, 10, 0), _ist(d, 11, 0))],
    )
    m2 = MemberAvailability(
        "m2", "Arjun", past_missed_count=0,
        busy_intervals=[TimeInterval(_ist(d, 11, 0), _ist(d, 12, 0))],
    )
    cands = [(_ist(d, 10, 0), _ist(d, 11, 0)), (_ist(d, 11, 0), _ist(d, 12, 0))]
    ranked = rank_candidate_slots([m1, m2], cands, top_k=2)
    assert ranked[0].start_utc == _ist(d, 11, 0)  # Divya gets priority for fairness!


def test_venue_availability_constraint():
    d = date(2026, 12, 28)
    members = [MemberAvailability("m1", "A"), MemberAvailability("m2", "B")]
    room = Venue(
        venue_id="v1",
        name="Library Room 2",
        location_key="campus",
        capacity=6,
        busy_intervals=(TimeInterval(_ist(d, 10, 0), _ist(d, 11, 0)),),
    )
    cands = [(_ist(d, 10, 0), _ist(d, 11, 0)), (_ist(d, 11, 0), _ist(d, 12, 0))]
    ranked = rank_candidate_slots(members, cands, venues=[room], top_k=2)
    assert ranked[0].start_utc == _ist(d, 11, 0)
    assert ranked[0].venue_name == "Library Room 2"
    assert ranked[1].venue_name is None


def test_conflict_diagnosis_and_relaxations():
    d = date(2026, 12, 28)
    # 90-min meeting can't fit everyone, but shortening to 60 min (10:00-11:00) fits all 3!
    m1 = MemberAvailability("m1", "Ananya", role="must_attend")
    m2 = MemberAvailability("m2", "Karthik", busy_intervals=[TimeInterval(_ist(d, 11, 0), _ist(d, 12, 0), _private_category="prayer")])
    m3 = MemberAvailability("m3", "Meera", busy_intervals=[TimeInterval(_ist(d, 11, 0), _ist(d, 12, 0))])
    diag = diagnose_conflicts([m1, m2, m3], d, d, 10 * 60, 12 * 60, duration_minutes=90, step_minutes=30)
    assert not diag.has_perfect_slot
    assert diag.best_attending == 1
    assert any(s.kind == "shorten_duration" and s.expected_attending == 3 for s in diag.suggestions)
    # Ensure private category never leaks into diagnosis output
    assert "prayer" not in str(diag.to_dict(include_names=True)).lower()
    assert "Karthik" not in str(diag.to_dict(include_names=False))
