"""Unit tests for RFC 5545 iCalendar generation, validation, and privacy-safe parsing."""

from datetime import date, datetime, time, timezone

from nerananbar.availability import local_dt_to_utc
from nerananbar.ics_engine import (
    CalendarEventSpec,
    fold_ics_line,
    generate_ics_calendar,
    parse_ics_to_busy_intervals,
    sanitize_ics_text,
    validate_ics,
)


def test_generate_and_validate_tamil_ics_request_update_cancel():
    d = date(2026, 12, 29)
    start = local_dt_to_utc(d, time(17, 0), "Asia/Kolkata")
    end = local_dt_to_utc(d, time(18, 30), "Asia/Kolkata")
    ev = CalendarEventSpec(
        uid="session-101",
        title="கணிதப் படிப்புக் குழு - Data Structures Review",
        description="அலகு 3 வினாத்தாள் விவாதம்\nBring lab notebook; pen, ruler",
        location="அண்ணா நூலகம் அறை 2",
        url="https://example.org/poll/abc",
        start_utc=start,
        end_utc=end,
        sequence=0,
        status="CONFIRMED",
        tz="Asia/Kolkata",
        alarm_minutes_before=15,
        organizer_name="Ananya",
        organizer_email="ananya@example.org",
    )
    ics = generate_ics_calendar([ev], method="REQUEST", calendar_name="நேர நண்பர்")
    ok, errors = validate_ics(ics)
    assert ok, f"Validation errors: {errors}"
    assert "METHOD:REQUEST" in ics
    assert "SEQUENCE:0" in ics
    assert "STATUS:CONFIRMED" in ics
    assert "BEGIN:VALARM" in ics
    assert "BEGIN:VTIMEZONE" in ics
    assert "TZID:Asia/Kolkata" in ics

    # Update increments sequence and keeps UID stable
    ev_upd = CalendarEventSpec(**{**ev.__dict__, "sequence": 1, "start_utc": start.replace(hour=12, minute=0), "end_utc": end.replace(hour=13, minute=30)})
    ics_upd = generate_ics_calendar([ev_upd], method="REQUEST")
    ok_u, err_u = validate_ics(ics_upd)
    assert ok_u, err_u
    assert "SEQUENCE:1" in ics_upd
    assert "UID:session-101@" in ics_upd

    # Cancel sets STATUS:CANCELLED and removes VALARM
    ev_can = CalendarEventSpec(**{**ev.__dict__, "sequence": 2, "status": "CANCELLED"})
    ics_can = generate_ics_calendar([ev_can], method="CANCEL")
    ok_c, err_c = validate_ics(ics_can)
    assert ok_c, err_c
    assert "METHOD:CANCEL" in ics_can
    assert "STATUS:CANCELLED" in ics_can
    assert "BEGIN:VALARM" not in ics_can


def test_utf8_folding_preserves_tamil_characters():
    tamil = "SUMMARY:" + "நேர நண்பர் கணிதப் படிப்புக் குழு " * 8
    folded = fold_ics_line(tamil, 75)
    for ln in folded.split("\r\n"):
        assert len(ln.encode("utf-8")) <= 75
    # Unfolding recovers exact string
    unfolded = folded.replace("\r\n ", "")
    assert unfolded == tamil


def test_ics_injection_sanitized():
    evil = "Study\r\nBEGIN:VALARM\r\nACTION:DISPLAY;bad,value\\end"
    safe = sanitize_ics_text(evil)
    assert "\r" not in safe and "\n" not in safe
    assert "\\;" in safe and "\\," in safe and "\\\\" in safe


def test_parse_rrule_exdate_recurrence_id_and_discard_titles():
    raw_ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//Test//EN",
            # Recurring Mon/Wed 10:00-11:00 IST, skip Wed Dec 30 via EXDATE, move Mon Jan 4 via RECURRENCE-ID
            "BEGIN:VEVENT",
            "UID:class-dbms",
            "DTSTART;TZID=Asia/Kolkata:20261228T100000",
            "DTEND;TZID=Asia/Kolkata:20261228T110000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4",
            "EXDATE;TZID=Asia/Kolkata:20261230T100000",
            "SUMMARY:SECRET MEDICAL APPOINTMENT",
            "DESCRIPTION:Private doctor details",
            "END:VEVENT",
            # Override Mon Jan 4 to 14:00-15:00 IST
            "BEGIN:VEVENT",
            "UID:class-dbms",
            "RECURRENCE-ID;TZID=Asia/Kolkata:20270104T100000",
            "DTSTART;TZID=Asia/Kolkata:20270104T140000",
            "DTEND;TZID=Asia/Kolkata:20270104T150000",
            "SUMMARY:SECRET RESCHEDULED TITLE",
            "END:VEVENT",
            # Transparent free event (must be ignored)
            "BEGIN:VEVENT",
            "UID:free-reminder",
            "DTSTART;TZID=Asia/Kolkata:20261229T100000",
            "DTEND;TZID=Asia/Kolkata:20261229T110000",
            "TRANSP:TRANSPARENT",
            "SUMMARY:Free Day",
            "END:VEVENT",
            # Cancelled event (must be ignored)
            "BEGIN:VEVENT",
            "UID:cancelled-lab",
            "DTSTART;TZID=Asia/Kolkata:20261229T140000",
            "DTEND;TZID=Asia/Kolkata:20261229T160000",
            "STATUS:CANCELLED",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    ws = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    we = datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
    intervals, stats = parse_ics_to_busy_intervals(raw_ics, ws, we)

    # Expected: Mon Dec 28 10:00, Mon Jan 4 14:00 (override), Wed Jan 6 10:00 (3 total!)
    assert len(intervals) == 3
    assert stats["titles_discarded"] >= 3
    assert stats["skipped_free"] == 1
    assert stats["skipped_cancelled"] == 1
    # Check Mon Jan 4 is at 14:00 IST (08:30 UTC), NOT 10:00 IST (04:30 UTC)
    jan4_starts = [iv.start for iv in intervals if iv.start.astimezone(timezone.utc).date() == date(2027, 1, 4)]
    assert jan4_starts == [local_dt_to_utc(date(2027, 1, 4), time(14, 0), "Asia/Kolkata")]
    # Check private titles never leaked
    assert "MEDICAL" not in str(intervals)
    assert "SECRET" not in str(intervals)
