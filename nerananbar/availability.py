"""Reusable availability model and interval-intersection engine.

All internal computation uses timezone-aware UTC datetimes (or integer epoch
minutes) so midnight crossings, all-day events, buffers, travel times, and DST
transitions for members abroad are handled cleanly and deterministically.

Privacy rule: busy block titles/reasons are intentionally NOT carried into
shared AvailabilityResult / SlotOverlap objects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo


UTC = timezone.utc
DEFAULT_TZ = "Asia/Kolkata"

# Standard role weights for ranking and display
ROLE_WEIGHTS: dict[str, float] = {
    "must_attend": 1.5,
    "nice_to_have": 1.0,
    "optional": 0.6,
}

# Category tags for member-private saved availability (never disclosed to others)
PRIVATE_CATEGORIES = ("class", "lab", "tuition", "travel", "sleep", "exam", "personal", "prayer", "meal", "busy")


def get_zoneinfo(tz_name: str | None) -> ZoneInfo:
    if not tz_name:
        return ZoneInfo(DEFAULT_TZ)
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def ensure_utc(dt: datetime, fallback_tz: str = DEFAULT_TZ) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=get_zoneinfo(fallback_tz)).astimezone(UTC)
    return dt.astimezone(UTC)


def local_dt_to_utc(d: date, t: time, tz_name: str = DEFAULT_TZ, fold: int = 0) -> datetime:
    """Convert a local date + time in tz_name to UTC (DST-safe)."""
    tz = get_zoneinfo(tz_name)
    return datetime.combine(d, t, tzinfo=tz).replace(fold=fold).astimezone(UTC)


@dataclass(frozen=True, order=True)
class TimeInterval:
    """Half-open UTC interval [start, end)."""

    start: datetime
    end: datetime
    kind: str = "busy"  # "busy" | "free"
    location: str | None = None
    # Strictly private metadata: never returned by public/group overlap helpers
    _private_category: str = field(default="busy", compare=False, repr=False)
    _private_source: str = field(default="manual", compare=False, repr=False)

    def __post_init__(self) -> None:
        s = ensure_utc(self.start)
        e = ensure_utc(self.end)
        object.__setattr__(self, "start", s)
        object.__setattr__(self, "end", e)
        if e < s:
            raise ValueError(f"Interval end {e.isoformat()} is before start {s.isoformat()}")

    @property
    def duration_minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    def overlaps(self, other: "TimeInterval") -> bool:
        return self.start < other.end and other.start < self.end

    def expanded(self, before_minutes: int = 0, after_minutes: int = 0) -> "TimeInterval":
        return TimeInterval(
            start=self.start - timedelta(minutes=max(0, before_minutes)),
            end=self.end + timedelta(minutes=max(0, after_minutes)),
            kind=self.kind,
            location=self.location,
            _private_category=self._private_category,
            _private_source=self._private_source,
        )

    def to_utc_pair(self) -> tuple[datetime, datetime]:
        return (self.start, self.end)


def merge_intervals(intervals: Iterable[TimeInterval]) -> list[TimeInterval]:
    """Merge overlapping or adjacent intervals into sorted disjoint intervals."""
    non_empty = sorted((iv for iv in intervals if iv.end > iv.start), key=lambda x: (x.start, x.end))
    if not non_empty:
        return []
    merged: list[TimeInterval] = [non_empty[0]]
    for iv in non_empty[1:]:
        last = merged[-1]
        if iv.start <= last.end:
            new_end = max(last.end, iv.end)
            merged[-1] = TimeInterval(start=last.start, end=new_end, kind=last.kind)
        else:
            merged.append(iv)
    return merged


def subtract_intervals(
    base: Iterable[TimeInterval],
    subtract: Iterable[TimeInterval],
) -> list[TimeInterval]:
    """Return base intervals minus all subtract intervals (sorted, merged)."""
    base_m = merge_intervals(base)
    sub_m = merge_intervals(subtract)
    if not base_m:
        return []
    if not sub_m:
        return base_m

    out: list[TimeInterval] = []
    j = 0
    for b in base_m:
        cur = b.start
        while j < len(sub_m) and sub_m[j].end <= cur:
            j += 1
        k = j
        while k < len(sub_m) and sub_m[k].start < b.end:
            s = sub_m[k]
            if s.start > cur:
                out.append(TimeInterval(start=cur, end=min(s.start, b.end), kind=b.kind))
            cur = max(cur, s.end)
            if cur >= b.end:
                break
            k += 1
        if cur < b.end:
            out.append(TimeInterval(start=cur, end=b.end, kind=b.kind))
    return out


def intersect_interval_lists(
    a: Iterable[TimeInterval],
    b: Iterable[TimeInterval],
) -> list[TimeInterval]:
    """Intersect two sets of intervals."""
    am = merge_intervals(a)
    bm = merge_intervals(b)
    out: list[TimeInterval] = []
    i = j = 0
    while i < len(am) and j < len(bm):
        s = max(am[i].start, bm[j].start)
        e = min(am[i].end, bm[j].end)
        if e > s:
            out.append(TimeInterval(start=s, end=e, kind="free"))
        if am[i].end < bm[j].end:
            i += 1
        else:
            j += 1
    return out


def normalize_location(loc: str | None) -> str:
    if not loc:
        return ""
    return loc.strip().lower()


def travel_minutes_between(
    travel_matrix: Mapping[str, int] | None,
    loc_a: str | None,
    loc_b: str | None,
) -> int:
    """Lookup symmetric travel time between two named locations (e.g., campus<->hostel).

    Keys in travel_matrix can be 'campus->hostel' or 'campus|hostel'.
    Online meetings require 0 travel time.
    """
    a = normalize_location(loc_a)
    b = normalize_location(loc_b)
    if not a or not b or a == b or a == "online" or b == "online":
        return 0
    if not travel_matrix:
        return 0
    for key in (f"{a}->{b}", f"{b}->{a}", f"{a}|{b}", f"{b}|{a}"):
        val = travel_matrix.get(key)
        if val is not None:
            return max(0, int(val))
    return 0


@dataclass(frozen=True)
class WeeklyRule:
    """Recurring weekly busy or free rule in the member's local timezone.

    weekday: 0=Monday .. 6=Sunday.
    Supports midnight crossing when end_minute <= start_minute (e.g. sleep 23:00-07:00).
    """

    weekday: int
    start_minute: int  # 0..1439
    end_minute: int    # 1..1440 (if <= start_minute, crosses midnight into next day)
    kind: str = "busy"  # "busy" | "free"
    category: str = "busy"
    location: str | None = None
    tz: str = DEFAULT_TZ


@dataclass(frozen=True)
class DateException:
    """Per-date override for a member's weekly availability."""

    day: date
    start_minute: int  # 0..1440
    end_minute: int    # 0..1440 (can be 0..1440 for all-day)
    kind: str = "busy"  # "busy" | "free"
    category: str = "busy"
    location: str | None = None
    tz: str = DEFAULT_TZ


@dataclass(frozen=True)
class MemberPreferences:
    """Soft constraints — never exposed with reasons to other group members."""

    preferred_windows: tuple[tuple[int, int], ...] = ()  # (start_min, end_min) in member's local TZ
    avoid_late_night: bool = True
    late_night_start_minute: int = 21 * 60 + 30  # 21:30
    avoid_meals: bool = False
    meal_windows: tuple[tuple[int, int], ...] = (
        (7 * 60 + 30, 8 * 60 + 30),   # breakfast
        (12 * 60 + 30, 14 * 60),      # lunch
        (19 * 60 + 30, 21 * 60),      # dinner
    )
    # Member-chosen quiet / prayer / festival windows (never disclosed as such)
    avoid_custom_windows: tuple[tuple[int, int], ...] = ()
    avoid_custom_dates: tuple[date, ...] = ()
    max_sessions_per_day: int = 2


@dataclass
class MemberAvailability:
    """A single member's complete availability profile."""

    member_id: str
    display_name: str
    role: str = "nice_to_have"  # "must_attend" | "nice_to_have" | "optional"
    tz: str = DEFAULT_TZ
    buffer_minutes: int = 0
    travel_matrix: dict[str, int] = field(default_factory=dict)
    # Direct busy/free overrides (e.g. from poll grid response or imported ICS)
    busy_intervals: list[TimeInterval] = field(default_factory=list)
    explicit_free_intervals: list[TimeInterval] = field(default_factory=list)
    # Saved weekly template + date exceptions
    weekly_rules: list[WeeklyRule] = field(default_factory=list)
    exceptions: list[DateException] = field(default_factory=list)
    preferences: MemberPreferences = field(default_factory=MemberPreferences)
    # Fairness tracking: how many past sessions were inconvenient/missed for this member
    past_missed_count: int = 0
    past_disadvantaged_score: float = 0.0
    # Has the member actually replied to this poll?
    has_responded: bool = True
    # Current location hint for travel calculations (optional)
    default_location: str | None = None

    @property
    def role_weight(self) -> float:
        return ROLE_WEIGHTS.get(self.role, 1.0)


def expand_weekly_rules_to_intervals(
    rules: Sequence[WeeklyRule],
    window_start_utc: datetime,
    window_end_utc: datetime,
    default_tz: str = DEFAULT_TZ,
) -> list[TimeInterval]:
    """Expand recurring weekly rules across [window_start_utc, window_end_utc).

    Handles midnight crossings and DST shifts (including abroad members).
    """
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)
    out: list[TimeInterval] = []
    if not rules or we <= ws:
        return out

    # Iterate over local dates covering [ws - 1 day, we + 1 day] per rule timezone
    tz_dates_cache: dict[str, list[date]] = {}
    for rule in rules:
        tz_name = rule.tz or default_tz
        if tz_name not in tz_dates_cache:
            tz = get_zoneinfo(tz_name)
            start_d = ws.astimezone(tz).date() - timedelta(days=1)
            end_d = we.astimezone(tz).date() + timedelta(days=1)
            days: list[date] = []
            cur = start_d
            while cur <= end_d:
                days.append(cur)
                cur += timedelta(days=1)
            tz_dates_cache[tz_name] = days

        for d in tz_dates_cache[tz_name]:
            if d.weekday() != rule.weekday:
                continue
            sm = max(0, min(1439, int(rule.start_minute)))
            em = int(rule.end_minute)
            start_t = time(sm // 60, sm % 60)
            s_utc = local_dt_to_utc(d, start_t, tz_name)
            if em <= sm:
                # Crosses midnight into next calendar day
                next_d = d + timedelta(days=1)
                em_clamped = max(0, min(1440, em))
                if em_clamped == 1440:
                    e_utc = local_dt_to_utc(next_d + timedelta(days=1), time(0, 0), tz_name)
                else:
                    e_utc = local_dt_to_utc(next_d, time(em_clamped // 60, em_clamped % 60), tz_name)
            elif em >= 1440:
                e_utc = local_dt_to_utc(d + timedelta(days=1), time(0, 0), tz_name)
            else:
                e_utc = local_dt_to_utc(d, time(em // 60, em % 60), tz_name)

            if e_utc > ws and s_utc < we:
                out.append(
                    TimeInterval(
                        start=max(s_utc, ws),
                        end=min(e_utc, we),
                        kind=rule.kind,
                        location=rule.location,
                        _private_category=rule.category,
                        _private_source="weekly_rule",
                    )
                )
    return out


def expand_exceptions_to_intervals(
    exceptions: Sequence[DateException],
    window_start_utc: datetime,
    window_end_utc: datetime,
    default_tz: str = DEFAULT_TZ,
) -> list[TimeInterval]:
    """Expand per-date exceptions (including all-day overrides) into UTC intervals."""
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)
    out: list[TimeInterval] = []
    for exc in exceptions:
        tz_name = exc.tz or default_tz
        sm = max(0, min(1440, int(exc.start_minute)))
        em = max(0, min(1440, int(exc.end_minute)))
        if sm == 0 and em == 0:
            # Treat 0..0 as all-day
            em = 1440
        s_utc = local_dt_to_utc(exc.day, time(0, 0), tz_name) if sm == 0 else local_dt_to_utc(exc.day, time(sm // 60, sm % 60), tz_name)
        if em >= 1440:
            e_utc = local_dt_to_utc(exc.day + timedelta(days=1), time(0, 0), tz_name)
        elif em <= sm:
            e_utc = local_dt_to_utc(exc.day + timedelta(days=1), time(em // 60, em % 60), tz_name)
        else:
            e_utc = local_dt_to_utc(exc.day, time(em // 60, em % 60), tz_name)
        if e_utc > ws and s_utc < we:
            out.append(
                TimeInterval(
                    start=max(s_utc, ws),
                    end=min(e_utc, we),
                    kind=exc.kind,
                    location=exc.location,
                    _private_category=exc.category,
                    _private_source="exception",
                )
            )
    return out


def compute_effective_busy_intervals(
    member: MemberAvailability,
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> list[TimeInterval]:
    """Combine weekly rules, exceptions, and direct busy/free intervals into raw busy intervals.

    Precedence (highest to lowest):
      1. Direct poll explicit_free / busy_intervals
      2. Date exceptions (free carves out weekly busy; busy adds to busy)
      3. Weekly template busy rules (minus weekly free rules)
    """
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)

    # Expand buffer margins slightly so adjacent blocks right outside the poll window
    # still enforce buffer/travel constraints.
    pad = timedelta(hours=4)
    padded_ws = ws - pad
    padded_we = we + pad

    rule_ivs = expand_weekly_rules_to_intervals(member.weekly_rules, padded_ws, padded_we, member.tz)
    rule_busy = [iv for iv in rule_ivs if iv.kind == "busy"]
    rule_free = [iv for iv in rule_ivs if iv.kind == "free"]
    busy = subtract_intervals(rule_busy, rule_free)

    exc_ivs = expand_exceptions_to_intervals(member.exceptions, padded_ws, padded_we, member.tz)
    exc_free = [iv for iv in exc_ivs if iv.kind == "free"]
    exc_busy = [iv for iv in exc_ivs if iv.kind == "busy"]
    busy = subtract_intervals(busy, exc_free)
    busy = merge_intervals(busy + exc_busy)

    direct_busy = [
        TimeInterval(
            start=max(iv.start, padded_ws),
            end=min(iv.end, padded_we),
            kind="busy",
            location=iv.location,
            _private_category=iv._private_category,
            _private_source=iv._private_source,
        )
        for iv in member.busy_intervals
        if iv.end > padded_ws and iv.start < padded_we
    ]
    direct_free = [
        TimeInterval(
            start=max(iv.start, padded_ws),
            end=min(iv.end, padded_we),
            kind="free",
        )
        for iv in member.explicit_free_intervals
        if iv.end > padded_ws and iv.start < padded_we
    ]

    busy = subtract_intervals(busy, direct_free)
    busy = merge_intervals(busy + direct_busy)
    return busy


def compute_detailed_busy_intervals(
    member: MemberAvailability,
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> list[TimeInterval]:
    """Like compute_effective_busy_intervals, but preserves location & private category
    on individual unmerged intervals for buffer/travel and organiser-private diagnostics.
    """
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)
    pad = timedelta(hours=4)
    pws, pwe = ws - pad, we + pad

    raw_busy: list[TimeInterval] = []
    raw_free: list[TimeInterval] = []

    for iv in expand_weekly_rules_to_intervals(member.weekly_rules, pws, pwe, member.tz):
        (raw_busy if iv.kind == "busy" else raw_free).append(iv)
    exc_ivs = expand_exceptions_to_intervals(member.exceptions, pws, pwe, member.tz)
    exc_free = [iv for iv in exc_ivs if iv.kind == "free"]
    exc_busy = [iv for iv in exc_ivs if iv.kind == "busy"]

    # Carve out free overrides from busy intervals while keeping metadata on survivors
    def carve(items: list[TimeInterval], holes: list[TimeInterval]) -> list[TimeInterval]:
        hm = merge_intervals(holes)
        if not hm:
            return items
        kept: list[TimeInterval] = []
        for item in items:
            pieces = subtract_intervals([item], hm)
            for p in pieces:
                kept.append(
                    TimeInterval(
                        start=p.start,
                        end=p.end,
                        kind="busy",
                        location=item.location,
                        _private_category=item._private_category,
                        _private_source=item._private_source,
                    )
                )
        return kept

    busy = carve(raw_busy, raw_free + exc_free) + exc_busy
    busy = carve(busy, member.explicit_free_intervals)
    for iv in member.busy_intervals:
        if iv.end > pws and iv.start < pwe:
            busy.append(
                TimeInterval(
                    start=max(iv.start, pws),
                    end=min(iv.end, pwe),
                    kind="busy",
                    location=iv.location,
                    _private_category=iv._private_category,
                    _private_source=iv._private_source,
                )
            )
    return sorted(busy, key=lambda x: (x.start, x.end))


@dataclass(frozen=True)
class MemberSlotStatus:
    """Availability result for one member on one candidate slot."""

    member_id: str
    available: bool
    conflict_kind: str = "none"  # "none" | "busy" | "buffer" | "travel"
    required_clearance_minutes: int = 0
    actual_clearance_minutes: int | None = None
    # Internal/private diagnostic info — strip before returning to group viewers
    _blocker_shift_minutes: int = 0
    _blocker_duration_minutes: int = 0


def check_member_for_slot(
    member: MemberAvailability,
    slot_start_utc: datetime,
    slot_end_utc: datetime,
    meeting_location: str | None = None,
    detailed_busy: Sequence[TimeInterval] | None = None,
    include_buffers: bool = True,
) -> MemberSlotStatus:
    """Evaluate if a single member can attend [slot_start_utc, slot_end_utc).

    Accounts for:
      - direct busy overlaps (including all-day and midnight-crossing blocks)
      - member buffer_minutes before and after the meeting
      - symmetric travel time between the adjacent busy block's location and meeting_location
    """
    ss = ensure_utc(slot_start_utc)
    se = ensure_utc(slot_end_utc)
    busy_list = (
        detailed_busy
        if detailed_busy is not None
        else compute_detailed_busy_intervals(member, ss, se)
    )
    buf = max(0, int(member.buffer_minutes)) if include_buffers else 0

    best_clearance: int | None = None
    best_kind = "none"
    min_shift = 0
    req_clearance = buf

    for b in busy_list:
        if b.end <= ss - timedelta(hours=4) or b.start >= se + timedelta(hours=4):
            continue
        # Direct overlap
        if b.start < se and b.end > ss:
            # Smallest shift to avoid this block
            shift_fwd = int((b.end - ss).total_seconds() // 60) + buf
            shift_bwd = int((se - b.start).total_seconds() // 60) + buf
            return MemberSlotStatus(
                member_id=member.member_id,
                available=False,
                conflict_kind="busy",
                required_clearance_minutes=buf,
                actual_clearance_minutes=0,
                _blocker_shift_minutes=min(shift_fwd, shift_bwd),
                _blocker_duration_minutes=b.duration_minutes,
            )

        # Gap check (before or after slot)
        travel = travel_minutes_between(member.travel_matrix, b.location, meeting_location)
        required = max(buf, travel) if include_buffers else 0

        if b.end <= ss:
            gap = int((ss - b.end).total_seconds() // 60)
            if gap < required:
                kind = "travel" if travel > buf and gap < travel else "buffer"
                return MemberSlotStatus(
                    member_id=member.member_id,
                    available=False,
                    conflict_kind=kind,
                    required_clearance_minutes=required,
                    actual_clearance_minutes=gap,
                    _blocker_shift_minutes=required - gap,
                    _blocker_duration_minutes=b.duration_minutes,
                )
        elif b.start >= se:
            gap = int((b.start - se).total_seconds() // 60)
            if gap < required:
                kind = "travel" if travel > buf and gap < travel else "buffer"
                return MemberSlotStatus(
                    member_id=member.member_id,
                    available=False,
                    conflict_kind=kind,
                    required_clearance_minutes=required,
                    actual_clearance_minutes=gap,
                    _blocker_shift_minutes=required - gap,
                    _blocker_duration_minutes=b.duration_minutes,
                )
        else:
            gap = 0

        if best_clearance is None or gap < best_clearance:
            best_clearance = gap
            req_clearance = required

    return MemberSlotStatus(
        member_id=member.member_id,
        available=True,
        conflict_kind=best_kind,
        required_clearance_minutes=req_clearance,
        actual_clearance_minutes=best_clearance,
        _blocker_shift_minutes=min_shift,
    )


def generate_candidate_slots(
    window_start_date: date,
    window_end_date: date,
    day_start_minute: int,
    day_end_minute: int,
    duration_minutes: int,
    step_minutes: int = 30,
    tz_name: str = DEFAULT_TZ,
    allowed_weekdays: Sequence[int] | None = None,
) -> list[tuple[datetime, datetime]]:
    """Generate candidate UTC intervals [start, end) across a date window in tz_name.

    Handles day_end_minute > 1440 or <= day_start_minute (midnight crossing).
    """
    if duration_minutes <= 0:
        raise ValueError("duration_minutes must be positive")
    if step_minutes <= 0:
        raise ValueError("step_minutes must be positive")
    slots: list[tuple[datetime, datetime]] = []
    cur_date = window_start_date
    while cur_date <= window_end_date:
        if allowed_weekdays is None or cur_date.weekday() in allowed_weekdays:
            sm = max(0, int(day_start_minute))
            em = int(day_end_minute)
            if em <= sm:
                em += 1440
            m = sm
            while m + duration_minutes <= em:
                sd = cur_date + timedelta(days=m // 1440)
                st = time((m % 1440) // 60, (m % 1440) % 60)
                s_utc = local_dt_to_utc(sd, st, tz_name)
                e_utc = s_utc + timedelta(minutes=duration_minutes)
                slots.append((s_utc, e_utc))
                m += step_minutes
        cur_date += timedelta(days=1)
    return slots


def compute_heatmap_counts(
    members: Sequence[MemberAvailability],
    window_start_utc: datetime,
    window_end_utc: datetime,
    cell_minutes: int = 30,
    meeting_location: str | None = None,
    include_buffers: bool = True,
) -> list[dict]:
    """Compute privacy-safe aggregate overlap counts per cell (counts ONLY, no names/reasons)."""
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)
    detailed_map = {
        m.member_id: compute_detailed_busy_intervals(m, ws, we)
        for m in members
    }
    total = len(members)
    cells: list[dict] = []
    cur = ws
    delta = timedelta(minutes=cell_minutes)
    while cur + delta <= we:
        nxt = cur + delta
        free_count = 0
        for m in members:
            st = check_member_for_slot(
                m,
                cur,
                nxt,
                meeting_location=meeting_location,
                detailed_busy=detailed_map[m.member_id],
                include_buffers=include_buffers,
            )
            if st.available:
                free_count += 1
        cells.append(
            {
                "start": cur.isoformat(),
                "end": nxt.isoformat(),
                "free_count": free_count,
                "total_count": total,
            }
        )
        cur = nxt
    return cells


def intersection_of_members_free_time(
    members: Sequence[MemberAvailability],
    window_start_utc: datetime,
    window_end_utc: datetime,
) -> list[TimeInterval]:
    """Exact continuous intersection of all members' free intervals in [window_start_utc, window_end_utc)."""
    ws = ensure_utc(window_start_utc)
    we = ensure_utc(window_end_utc)
    common = [TimeInterval(start=ws, end=we, kind="free")]
    for m in members:
        busy = compute_effective_busy_intervals(m, ws, we)
        if m.buffer_minutes > 0:
            busy = merge_intervals(
                iv.expanded(m.buffer_minutes, m.buffer_minutes) for iv in busy
            )
        free = subtract_intervals([TimeInterval(start=ws, end=we, kind="free")], busy)
        common = intersect_interval_lists(common, free)
        if not common:
            break
    return common
