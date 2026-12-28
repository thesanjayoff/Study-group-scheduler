"""Reusable RFC 5545 iCalendar engine (generation, validation, and safe parsing).

Supports:
  - Outgoing invites (METHOD:REQUEST, stable UID, incremented SEQUENCE, STATUS:CONFIRMED/CANCELLED)
  - Recurring events with RRULE, EXDATE, RECURRENCE-ID
  - Proper UTF-8 Tamil line folding (never splitting multi-byte UTF-8 sequences)
  - Optional VALARM reminders
  - VTIMEZONE block for Asia/Kolkata plus standard TZID handling & UTC DTSTART/DTEND
  - CRLF line endings & RFC 5545 text escaping / ICS injection hardening
  - Safe privacy-stripping parser (expands RRULE/EXDATE/RECURRENCE-ID into UTC intervals,
    explicitly discarding SUMMARY/DESCRIPTION/ORGANIZER/ATTENDEE on privacy import)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Sequence

from dateutil.rrule import rrulestr

from nerananbar.availability import TimeInterval, get_zoneinfo
from nerananbar.config import APP_NAME, APP_SLUG


UTC = timezone.utc

# Hard limits to guard against DoS / zip-bomb / malformed ICS files
MAX_RRULE_INSTANCES = 1000
MAX_ICS_LINES = 50_000
MAX_LINE_LENGTH = 4096

# Standard IANA VTIMEZONE definition for Asia/Kolkata (IST, no DST)
VTIMEZONE_KOLKATA = "\r\n".join(
    [
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Kolkata",
        "X-LIC-LOCATION:Asia/Kolkata",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0530",
        "TZOFFSETTO:+0530",
        "TZNAME:IST",
        "DTSTART:19700101T000000",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
)


def sanitize_ics_text(value: str | None, max_len: int = 500) -> str:
    """Strip control chars & escape RFC 5545 TEXT delimiters to prevent ICS injection."""
    if not value:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(value))
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    cleaned = (
        cleaned.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )
    return cleaned


def sanitize_ics_param(value: str | None, max_len: int = 120) -> str:
    """Sanitize a quoted parameter value (e.g., CN=...) against header/line injection."""
    if not value:
        return ""
    cleaned = re.sub(r'[\x00-\x1f\x7f";:\r\n]', " ", str(value)).strip()
    return cleaned[:max_len]


def sanitize_ics_uri(uri: str | None) -> str:
    """Allow only safe URI schemes for URL/mailto lines."""
    if not uri:
        return ""
    u = re.sub(r"[\x00-\x1f\x7f\r\n]", "", str(uri)).strip()
    low = u.lower()
    if low.startswith(("https://", "http://", "mailto:")):
        return u[:500]
    return ""


def fold_ics_line(line: str, limit_octets: int = 75) -> str:
    """Fold an RFC 5545 content line at 75 UTF-8 octets without splitting characters."""
    encoded = line.encode("utf-8")
    if len(encoded) <= limit_octets:
        return line

    parts: list[str] = []
    cur_chars: list[str] = []
    cur_bytes = 0
    first = True
    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        max_b = limit_octets if first else (limit_octets - 1)
        if cur_bytes + ch_len > max_b and cur_chars:
            parts.append("".join(cur_chars))
            cur_chars = [ch]
            cur_bytes = ch_len
            first = False
        else:
            cur_chars.append(ch)
            cur_bytes += ch_len
    if cur_chars:
        parts.append("".join(cur_chars))
    return "\r\n ".join(parts)


def unfold_ics_lines(raw_text: str) -> list[str]:
    """Unfold CRLF/LF folded content lines according to RFC 5545 section 3.1."""
    if len(raw_text) > 5 * 1024 * 1024:
        raise ValueError("ICS file exceeds maximum size")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")
    if len(raw_lines) > MAX_ICS_LINES:
        raise ValueError("ICS file contains too many lines")
    out: list[str] = []
    for line in raw_lines:
        if not line:
            continue
        if len(line) > MAX_LINE_LENGTH:
            raise ValueError("ICS content line too long")
        if (line.startswith(" ") or line.startswith("\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def format_utc_dt(dt: datetime) -> str:
    u = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return u.strftime("%Y%m%dT%H%M%SZ")


def format_local_dt(dt: datetime, tz_name: str) -> str:
    tz = get_zoneinfo(tz_name)
    loc = dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)
    return loc.strftime("%Y%m%dT%H%M%S")


@dataclass(frozen=True)
class CalendarEventSpec:
    uid: str
    title: str
    start_utc: datetime
    end_utc: datetime
    description: str = ""
    location: str = ""
    url: str = ""
    sequence: int = 0
    status: str = "CONFIRMED"  # "CONFIRMED" | "TENTATIVE" | "CANCELLED"
    tz: str = "Asia/Kolkata"
    rrule: str | None = None
    exdates_utc: tuple[datetime, ...] = ()
    recurrence_id_utc: datetime | None = None
    organizer_name: str = ""
    organizer_email: str = ""
    alarm_minutes_before: int | None = 15
    dtstamp_utc: datetime | None = None
    categories: str = "Study Session"


def generate_ics_event_lines(ev: CalendarEventSpec, use_local_tzid: bool = True) -> list[str]:
    now_utc = ev.dtstamp_utc or datetime.now(UTC)
    safe_uid = sanitize_ics_param(ev.uid, 180).replace(" ", "-")
    if "@" not in safe_uid:
        safe_uid = f"{safe_uid}@{APP_SLUG}.local"

    lines = [
        "BEGIN:VEVENT",
        f"UID:{safe_uid}",
        f"DTSTAMP:{format_utc_dt(now_utc)}",
        f"SEQUENCE:{max(0, int(ev.sequence))}",
        f"STATUS:{ev.status if ev.status in ('CONFIRMED', 'TENTATIVE', 'CANCELLED') else 'CONFIRMED'}",
        f"SUMMARY:{sanitize_ics_text(ev.title, 200)}",
    ]

    if use_local_tzid and ev.tz == "Asia/Kolkata":
        lines.append(f"DTSTART;TZID=Asia/Kolkata:{format_local_dt(ev.start_utc, ev.tz)}")
        lines.append(f"DTEND;TZID=Asia/Kolkata:{format_local_dt(ev.end_utc, ev.tz)}")
        if ev.recurrence_id_utc is not None:
            lines.append(f"RECURRENCE-ID;TZID=Asia/Kolkata:{format_local_dt(ev.recurrence_id_utc, ev.tz)}")
    else:
        lines.append(f"DTSTART:{format_utc_dt(ev.start_utc)}")
        lines.append(f"DTEND:{format_utc_dt(ev.end_utc)}")
        if ev.recurrence_id_utc is not None:
            lines.append(f"RECURRENCE-ID:{format_utc_dt(ev.recurrence_id_utc)}")

    if ev.description:
        lines.append(f"DESCRIPTION:{sanitize_ics_text(ev.description, 1000)}")
    if ev.location:
        lines.append(f"LOCATION:{sanitize_ics_text(ev.location, 250)}")
    if ev.url:
        safe_u = sanitize_ics_uri(ev.url)
        if safe_u:
            lines.append(f"URL:{safe_u}")
    if ev.categories:
        lines.append(f"CATEGORIES:{sanitize_ics_text(ev.categories, 100)}")

    if ev.rrule:
        clean_rule = re.sub(r"[^A-Za-z0-9;=,_\-]", "", ev.rrule.strip().upper())
        if clean_rule.startswith("RRULE:"):
            clean_rule = clean_rule[6:]
        if clean_rule:
            lines.append(f"RRULE:{clean_rule}")

    if ev.exdates_utc:
        if use_local_tzid and ev.tz == "Asia/Kolkata":
            ex_str = ",".join(format_local_dt(d, ev.tz) for d in ev.exdates_utc)
            lines.append(f"EXDATE;TZID=Asia/Kolkata:{ex_str}")
        else:
            ex_str = ",".join(format_utc_dt(d) for d in ev.exdates_utc)
            lines.append(f"EXDATE:{ex_str}")

    if ev.organizer_email and "@" in ev.organizer_email:
        mail = sanitize_ics_param(ev.organizer_email, 160).replace(" ", "")
        cn = sanitize_ics_param(ev.organizer_name or APP_NAME, 120)
        lines.append(f'ORGANIZER;CN="{cn}":mailto:{mail}')

    lines.append("TRANSP:OPAQUE")
    if ev.status != "CANCELLED" and ev.alarm_minutes_before is not None and ev.alarm_minutes_before >= 0:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:-PT{int(ev.alarm_minutes_before)}M",
                f"DESCRIPTION:{sanitize_ics_text(ev.title, 120)}",
                "END:VALARM",
            ]
        )

    lines.append("END:VEVENT")
    return lines


def generate_ics_calendar(
    events: Sequence[CalendarEventSpec],
    method: str = "REQUEST",
    calendar_name: str | None = None,
    use_local_tzid: bool = True,
) -> str:
    """Build a complete RFC 5545 VCALENDAR string with CRLF line endings."""
    safe_method = method.upper() if method.upper() in ("REQUEST", "PUBLISH", "CANCEL") else "REQUEST"
    cal_name = sanitize_ics_text(calendar_name or APP_NAME, 120)
    header = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:-//{APP_NAME}//Study Group Scheduler//EN",
        "CALSCALE:GREGORIAN",
        f"METHOD:{safe_method}",
        f"X-WR-CALNAME:{cal_name}",
    ]
    needs_kolkata = use_local_tzid and any(ev.tz == "Asia/Kolkata" for ev in events)
    folded: list[str] = [fold_ics_line(ln) for ln in header]
    if needs_kolkata:
        for tz_ln in VTIMEZONE_KOLKATA.split("\r\n"):
            folded.append(fold_ics_line(tz_ln))
    for ev in events:
        for ln in generate_ics_event_lines(ev, use_local_tzid=use_local_tzid):
            folded.append(fold_ics_line(ln))
    folded.append("END:VCALENDAR")
    return "\r\n".join(folded) + "\r\n"


def _parse_ics_params(prop_part: str) -> tuple[str, dict[str, str]]:
    """Split 'DTSTART;TZID=Asia/Kolkata' into ('DTSTART', {'TZID': 'Asia/Kolkata'})."""
    segments = prop_part.split(";")
    name = segments[0].upper().strip()
    params: dict[str, str] = {}
    for seg in segments[1:]:
        if "=" in seg:
            k, v = seg.split("=", 1)
            params[k.upper().strip()] = v.strip().strip('"')
    return name, params


def _parse_ics_datetime(raw: str, params: dict[str, str], default_tz: str = "Asia/Kolkata") -> tuple[datetime, bool]:
    """Parse an ICS DATE or DATE-TIME value into (UTC datetime, is_all_day)."""
    val = raw.strip()
    is_date_only = params.get("VALUE", "").upper() == "DATE" or (len(val) == 8 and val.isdigit())
    tzid = params.get("TZID", default_tz)
    tz = get_zoneinfo(tzid)

    if is_date_only:
        d = date(int(val[0:4]), int(val[4:6]), int(val[6:8]))
        return datetime.combine(d, time(0, 0), tzinfo=tz).astimezone(UTC), True

    if val.endswith("Z"):
        dt = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        return dt, False

    if "T" in val:
        core = val[:15]
        dt = datetime.strptime(core, "%Y%m%dT%H%M%S").replace(tzinfo=tz)
        return dt.astimezone(UTC), False

    raise ValueError(f"Unsupported ICS datetime value: {val!r}")


def _parse_duration_iso(dur: str) -> timedelta:
    """Parse simple RFC 5545 DURATION like PT1H30M, P1D, P2W."""
    m = re.fullmatch(
        r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
        dur.strip().upper(),
    )
    if not m:
        return timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    weeks = int(m.group(2) or 0)
    days = int(m.group(3) or 0)
    hours = int(m.group(4) or 0)
    minutes = int(m.group(5) or 0)
    seconds = int(m.group(6) or 0)
    return sign * timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


@dataclass
class _RawVEvent:
    uid: str = ""
    dtstart: tuple[datetime, bool, dict[str, str]] | None = None
    dtend: tuple[datetime, bool, dict[str, str]] | None = None
    duration: timedelta | None = None
    rrule: str | None = None
    exdates: list[datetime] = field(default_factory=list)
    recurrence_id: datetime | None = None
    transp: str = "OPAQUE"
    status: str = "CONFIRMED"
    # Privacy: SUMMARY/DESCRIPTION/ORGANIZER/ATTENDEE intentionally not stored


def parse_ics_to_busy_intervals(
    raw_text: str,
    window_start_utc: datetime,
    window_end_utc: datetime,
    default_tz: str = "Asia/Kolkata",
) -> tuple[list[TimeInterval], dict[str, int]]:
    """Parse an ICS string into privacy-stripped busy TimeIntervals in [window_start_utc, window_end_utc).

    Privacy guarantee: titles (SUMMARY), DESCRIPTION, ORGANIZER, ATTENDEE, and
    LOCATION are discarded immediately and never returned.
    Properly handles:
      - TRANSP:TRANSPARENT (ignored as free)
      - STATUS:CANCELLED (ignored)
      - All-day DATE events
      - RRULE expansion bounded to window
      - EXDATE exclusions
      - RECURRENCE-ID overrides (replaces the matching instance of the same UID)
    """
    ws = window_start_utc.astimezone(UTC) if window_start_utc.tzinfo else window_start_utc.replace(tzinfo=UTC)
    we = window_end_utc.astimezone(UTC) if window_end_utc.tzinfo else window_end_utc.replace(tzinfo=UTC)

    lines = unfold_ics_lines(raw_text)
    events: list[_RawVEvent] = []
    cur: _RawVEvent | None = None
    in_alarm = False
    stats = {
        "vevents_seen": 0,
        "skipped_free": 0,
        "skipped_cancelled": 0,
        "skipped_invalid": 0,
        "titles_discarded": 0,
        "busy_blocks_imported": 0,
    }

    for line in lines:
        up = line.upper().strip()
        if up == "BEGIN:VEVENT":
            cur = _RawVEvent()
            in_alarm = False
            stats["vevents_seen"] += 1
            continue
        if up == "END:VEVENT":
            if cur is not None:
                events.append(cur)
            cur = None
            in_alarm = False
            continue
        if cur is None:
            continue
        if up == "BEGIN:VALARM":
            in_alarm = True
            continue
        if up == "END:VALARM":
            in_alarm = False
            continue
        if in_alarm or ":" not in line:
            continue

        prop_part, value = line.split(":", 1)
        name, params = _parse_ics_params(prop_part)

        try:
            if name == "UID":
                cur.uid = value.strip()
            elif name == "DTSTART":
                dt, is_all = _parse_ics_datetime(value, params, default_tz)
                cur.dtstart = (dt, is_all, params)
            elif name == "DTEND":
                dt, is_all = _parse_ics_datetime(value, params, default_tz)
                cur.dtend = (dt, is_all, params)
            elif name == "DURATION":
                cur.duration = _parse_duration_iso(value)
            elif name == "RRULE":
                cur.rrule = value.strip()
            elif name == "EXDATE":
                for part in value.split(","):
                    part = part.strip()
                    if part:
                        dt, _ = _parse_ics_datetime(part, params, default_tz)
                        cur.exdates.append(dt)
            elif name == "RECURRENCE-ID":
                dt, _ = _parse_ics_datetime(value, params, default_tz)
                cur.recurrence_id = dt
            elif name == "TRANSP":
                cur.transp = value.strip().upper()
            elif name == "STATUS":
                cur.status = value.strip().upper()
            elif name in ("SUMMARY", "DESCRIPTION", "COMMENT", "ORGANIZER", "ATTENDEE"):
                # Explicitly discard private text on import
                stats["titles_discarded"] += 1
        except Exception:
            stats["skipped_invalid"] += 1

    # Collect RECURRENCE-ID overrides per UID so master RRULE drops the replaced occurrence
    overrides_by_uid: dict[str, set[datetime]] = {}
    for ev in events:
        if ev.uid and ev.recurrence_id is not None:
            overrides_by_uid.setdefault(ev.uid, set()).add(ev.recurrence_id)

    intervals: list[TimeInterval] = []
    for ev in events:
        if ev.dtstart is None:
            stats["skipped_invalid"] += 1
            continue
        if ev.status == "CANCELLED":
            stats["skipped_cancelled"] += 1
            continue
        if ev.transp == "TRANSPARENT":
            stats["skipped_free"] += 1
            continue

        start_utc, is_all_day, s_params = ev.dtstart
        if ev.dtend is not None:
            end_utc = ev.dtend[0]
        elif ev.duration is not None:
            end_utc = start_utc + ev.duration
        else:
            end_utc = start_utc + (timedelta(days=1) if is_all_day else timedelta(hours=1))

        if end_utc <= start_utc:
            stats["skipped_invalid"] += 1
            continue
        dur = end_utc - start_utc

        if ev.rrule:
            try:
                tzid = s_params.get("TZID", default_tz)
                tz = get_zoneinfo(tzid)
                local_start = start_utc.astimezone(tz).replace(tzinfo=None)
                # Ensure UNTIL is converted cleanly to local naive if present in UTC Z format
                rule_str = ev.rrule
                if "UNTIL=" in rule_str.upper():
                    def _fix_until(m: re.Match[str]) -> str:
                        u_val = m.group(1)
                        if u_val.endswith("Z") and len(u_val) == 16:
                            u_dt = datetime.strptime(u_val, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
                            return "UNTIL=" + u_dt.astimezone(tz).strftime("%Y%m%dT%H%M%S")
                        return m.group(0)
                    rule_str = re.sub(r"UNTIL=([0-9TZ]+)", _fix_until, rule_str, flags=re.IGNORECASE)

                rule = rrulestr(rule_str, dtstart=local_start, ignoretz=True)
                win_s_loc = (ws - dur).astimezone(tz).replace(tzinfo=None)
                win_e_loc = we.astimezone(tz).replace(tzinfo=None)
                ex_set = {d.replace(second=0, microsecond=0) for d in ev.exdates}
                ovr_set = {d.replace(second=0, microsecond=0) for d in overrides_by_uid.get(ev.uid, set())}

                count = 0
                for occ_naive in rule.between(win_s_loc, win_e_loc, inc=True):
                    count += 1
                    if count > MAX_RRULE_INSTANCES:
                        break
                    occ_utc = occ_naive.replace(tzinfo=tz).astimezone(UTC)
                    occ_key = occ_utc.replace(second=0, microsecond=0)
                    if occ_key in ex_set or occ_key in ovr_set:
                        continue
                    o_end = occ_utc + dur
                    if o_end > ws and occ_utc < we:
                        intervals.append(
                            TimeInterval(
                                start=max(occ_utc, ws),
                                end=min(o_end, we),
                                kind="busy",
                                _private_category="busy",
                                _private_source="ics_import",
                            )
                        )
            except Exception:
                stats["skipped_invalid"] += 1
        else:
            if end_utc > ws and start_utc < we:
                intervals.append(
                    TimeInterval(
                        start=max(start_utc, ws),
                        end=min(end_utc, we),
                        kind="busy",
                        _private_category="busy",
                        _private_source="ics_import",
                    )
                )

    stats["busy_blocks_imported"] = len(intervals)
    return sorted(intervals, key=lambda x: (x.start, x.end)), stats


def validate_ics(ics_text: str) -> tuple[bool, list[str]]:
    """Lightweight RFC 5545 structural validator used in tests and evaluation."""
    errors: list[str] = []
    if "\r\n" not in ics_text:
        errors.append("Missing CRLF line endings (RFC 5545 requires CRLF).")
    lines = unfold_ics_lines(ics_text)
    if not lines or lines[0] != "BEGIN:VCALENDAR":
        errors.append("Must begin with BEGIN:VCALENDAR.")
    if not lines or lines[-1] != "END:VCALENDAR":
        errors.append("Must end with END:VCALENDAR.")

    has_version = any(ln == "VERSION:2.0" for ln in lines)
    has_prodid = any(ln.startswith("PRODID:") for ln in lines)
    if not has_version:
        errors.append("Missing VERSION:2.0.")
    if not has_prodid:
        errors.append("Missing PRODID.")

    # Check raw line octet length (<= 75 octets per RFC 5545 section 3.1)
    for raw_ln in ics_text.split("\r\n"):
        if len(raw_ln.encode("utf-8")) > 75:
            errors.append(f"Line exceeds 75 UTF-8 octets: {raw_ln[:40]}...")

    # Check balanced BEGIN/END VEVENT blocks and required UID/DTSTAMP/DTSTART
    stack: list[str] = []
    vevent_props: set[str] = set()
    for ln in lines:
        if ln.startswith("BEGIN:"):
            comp = ln[6:].strip().upper()
            stack.append(comp)
            if comp == "VEVENT":
                vevent_props = set()
        elif ln.startswith("END:"):
            comp = ln[4:].strip().upper()
            if not stack or stack[-1] != comp:
                errors.append(f"Mismatched END:{comp}.")
            else:
                stack.pop()
                if comp == "VEVENT":
                    for req in ("UID", "DTSTAMP", "DTSTART"):
                        if req not in vevent_props:
                            errors.append(f"VEVENT missing required {req}.")
        elif stack and stack[-1] == "VEVENT" and ":" in ln:
            pname = ln.split(":", 1)[0].split(";", 1)[0].upper()
            vevent_props.add(pname)

    if stack:
        errors.append(f"Unclosed component(s): {stack}")
    return (len(errors) == 0, errors)
