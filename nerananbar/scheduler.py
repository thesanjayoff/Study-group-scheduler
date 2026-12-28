"""Deterministic slot ranking, plain-language explanations, venue constraints,
and conflict diagnosis with ranked one-click relaxations.

Tie-breaking order (documented and strictly deterministic):
  1. Total score (descending, rounded to 6 decimals)
  2. All must-attend members available (True before False)
  3. Raw attending count (descending)
  4. Weighted attendance score (descending)
  5. Preference score (descending)
  6. Buffer comfort score (descending)
  7. Fairness score (descending)
  8. Earlier slot start UTC (ascending)

Privacy rule:
  - Public/group explanations show ONLY counts, aggregate trade-offs, and
    optional member names if `show_names_to_group=True`.
  - Busy block reasons/categories (e.g., prayer, medical, tuition) are NEVER
    included in any shared output or relaxation text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Sequence

from nerananbar.availability import (
    DEFAULT_TZ,
    MemberAvailability,
    MemberSlotStatus,
    TimeInterval,
    check_member_for_slot,
    compute_detailed_busy_intervals,
    ensure_utc,
    generate_candidate_slots,
    get_zoneinfo,
)


@dataclass(frozen=True)
class Venue:
    venue_id: str
    name: str
    location_key: str  # e.g. "campus", "library", "online"
    capacity: int = 20
    # Busy intervals (e.g. room already booked, entered by organiser — no external scraping)
    busy_intervals: tuple[TimeInterval, ...] = ()
    available_windows: tuple[TimeInterval, ...] = ()  # empty => always open


@dataclass(frozen=True)
class ScoringWeights:
    attendance: float = 100.0
    must_attend_bonus: float = 40.0
    must_attend_penalty: float = 65.0
    preference: float = 18.0
    buffer_comfort: float = 10.0
    fairness: float = 14.0
    venue_unavailable_penalty: float = 80.0


DEFAULT_WEIGHTS = ScoringWeights()


@dataclass
class RankedSlot:
    start_utc: datetime
    end_utc: datetime
    score: float
    attending_count: int
    total_count: int
    weighted_attendance: float
    max_possible_weight: float
    all_must_attend_free: bool
    preference_score: float       # 0..1
    buffer_comfort_score: float   # 0..1
    fairness_score: float         # 0..1
    venue_id: str | None = None
    venue_name: str | None = None
    # Public-safe summaries
    explanation_en: str = ""
    explanation_ta: str = ""
    tradeoffs_en: list[str] = field(default_factory=list)
    tradeoffs_ta: list[str] = field(default_factory=list)
    # Only populated for organiser or when poll explicitly permits showing names
    attending_names: list[str] = field(default_factory=list)
    missing_names: list[str] = field(default_factory=list)
    missing_must_attend_names: list[str] = field(default_factory=list)
    member_statuses: list[MemberSlotStatus] = field(default_factory=list)

    def to_public_dict(self, include_names: bool = False, tz_name: str = DEFAULT_TZ) -> dict:
        tz = get_zoneinfo(tz_name)
        s_loc = self.start_utc.astimezone(tz)
        e_loc = self.end_utc.astimezone(tz)
        data = {
            "start_utc": self.start_utc.isoformat(),
            "end_utc": self.end_utc.isoformat(),
            "local_date": s_loc.strftime("%Y-%m-%d"),
            "local_start": s_loc.strftime("%H:%M"),
            "local_end": e_loc.strftime("%H:%M"),
            "local_label": f"{s_loc.strftime('%a %d %b, %H:%M')}–{e_loc.strftime('%H:%M')}",
            "score": round(self.score, 2),
            "attending_count": self.attending_count,
            "total_count": self.total_count,
            "all_must_attend_free": self.all_must_attend_free,
            "preference_score": round(self.preference_score, 3),
            "buffer_comfort_score": round(self.buffer_comfort_score, 3),
            "fairness_score": round(self.fairness_score, 3),
            "venue_id": self.venue_id,
            "venue_name": self.venue_name,
            "explanation_en": self.explanation_en,
            "explanation_ta": self.explanation_ta,
            "tradeoffs_en": self.tradeoffs_en,
            "tradeoffs_ta": self.tradeoffs_ta,
        }
        if include_names:
            data["attending_names"] = list(self.attending_names)
            data["missing_names"] = list(self.missing_names)
            data["missing_must_attend_names"] = list(self.missing_must_attend_names)
        return data


@dataclass(frozen=True)
class RelaxationSuggestion:
    kind: str  # "shorten_duration" | "shift_start" | "relax_buffer" | "ask_member_shift" | "split_sessions"
    label_en: str
    label_ta: str
    expected_attending: int
    total_count: int
    gain_attending: int
    params: dict  # structured action payload for one-click apply
    preview_start_utc: str | None = None
    preview_end_utc: str | None = None

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "label_en": self.label_en,
            "label_ta": self.label_ta,
            "expected_attending": self.expected_attending,
            "total_count": self.total_count,
            "gain_attending": self.gain_attending,
            "params": self.params,
            "preview_start_utc": self.preview_start_utc,
            "preview_end_utc": self.preview_end_utc,
        }


@dataclass
class ConflictDiagnosis:
    has_perfect_slot: bool
    best_attending: int
    total_count: int
    summary_en: str
    summary_ta: str
    blocker_counts: list[dict]  # aggregate blocker info (names only for organiser/consent)
    suggestions: list[RelaxationSuggestion]

    def to_dict(self, include_names: bool = False) -> dict:
        clean_blockers = []
        for b in self.blocker_counts:
            if include_names:
                clean_blockers.append(b)
            else:
                clean_blockers.append(
                    {
                        "role": b["role"],
                        "conflict_kind": b["conflict_kind"],
                        "blocked_slots": b["blocked_slots"],
                    }
                )
        return {
            "has_perfect_slot": self.has_perfect_slot,
            "best_attending": self.best_attending,
            "total_count": self.total_count,
            "summary_en": self.summary_en,
            "summary_ta": self.summary_ta,
            "blockers": clean_blockers,
            "suggestions": [s.to_dict() for s in self.suggestions],
        }


def _minute_overlap(a0: int, a1: int, b0: int, b1: int) -> int:
    return max(0, min(a1, b1) - max(a0, b0))


def compute_member_preference_score(
    member: MemberAvailability,
    slot_start_utc: datetime,
    slot_end_utc: datetime,
) -> tuple[float, list[str]]:
    """Compute a 0..1 soft preference score without leaking private reasons."""
    tz = get_zoneinfo(member.tz)
    s_loc = slot_start_utc.astimezone(tz)
    e_loc = slot_end_utc.astimezone(tz)
    sm = s_loc.hour * 60 + s_loc.minute
    em = sm + int((slot_end_utc - slot_start_utc).total_seconds() // 60)
    prefs = member.preferences

    score = 0.72
    flags: list[str] = []

    if prefs.preferred_windows:
        best_frac = 0.0
        dur = max(1, em - sm)
        for ws, we in prefs.preferred_windows:
            ov = _minute_overlap(sm, em, ws, we)
            best_frac = max(best_frac, ov / dur)
        score = 0.45 + 0.55 * best_frac
        if best_frac >= 0.8:
            flags.append("preferred")

    if prefs.avoid_late_night and em > prefs.late_night_start_minute:
        score -= 0.35
        flags.append("late_night")

    if prefs.avoid_meals:
        for ms, me in prefs.meal_windows:
            if _minute_overlap(sm, em, ms, me) > 0:
                score -= 0.25
                flags.append("meal_time")
                break

    # Custom private quiet/prayer/festival preferences: affect score only, generic flag!
    if prefs.avoid_custom_windows:
        for cs, ce in prefs.avoid_custom_windows:
            if _minute_overlap(sm, em, cs, ce) > 0:
                score -= 0.30
                flags.append("soft_conflict")
                break
    if prefs.avoid_custom_dates and s_loc.date() in prefs.avoid_custom_dates:
        score -= 0.45
        flags.append("soft_conflict")

    return (max(0.0, min(1.0, score)), flags)


def check_venue_for_slot(
    venue: Venue,
    slot_start_utc: datetime,
    slot_end_utc: datetime,
    group_size: int,
) -> bool:
    if venue.capacity < group_size:
        return False
    ss = ensure_utc(slot_start_utc)
    se = ensure_utc(slot_end_utc)
    if venue.available_windows:
        covered = any(w.start <= ss and se <= w.end for w in venue.available_windows)
        if not covered:
            return False
    for b in venue.busy_intervals:
        if b.start < se and b.end > ss:
            return False
    return True


def _pick_best_venue(
    venues: Sequence[Venue] | None,
    slot_start_utc: datetime,
    slot_end_utc: datetime,
    attending_count: int,
) -> tuple[Venue | None, bool]:
    if not venues:
        return (None, True)
    # Prefer in-person rooms with smallest sufficient capacity, deterministic by name
    available = [
        v for v in venues if check_venue_for_slot(v, slot_start_utc, slot_end_utc, max(1, attending_count))
    ]
    if not available:
        return (None, False)
    available.sort(key=lambda v: (v.capacity, v.name.lower(), v.venue_id))
    return (available[0], True)


def rank_candidate_slots(
    members: Sequence[MemberAvailability],
    candidate_slots: Sequence[tuple[datetime, datetime]],
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    top_k: int = 8,
    weights: ScoringWeights = DEFAULT_WEIGHTS,
    venues: Sequence[Venue] | None = None,
    include_buffers: bool = True,
) -> list[RankedSlot]:
    """Deterministically evaluate and rank every candidate slot."""
    if not members or not candidate_slots:
        return []

    win_start = min(s for s, _ in candidate_slots)
    win_end = max(e for _, e in candidate_slots)
    detailed_map = {
        m.member_id: compute_detailed_busy_intervals(m, win_start, win_end)
        for m in members
    }
    max_weight = sum(m.role_weight for m in members) or 1.0
    max_missed = max((m.past_missed_count for m in members), default=0)

    ranked: list[RankedSlot] = []
    for ss, se in candidate_slots:
        statuses: list[MemberSlotStatus] = []
        attending_names: list[str] = []
        missing_names: list[str] = []
        missing_must: list[str] = []
        weighted_att = 0.0
        pref_sum = 0.0
        pref_w = 0.0
        buf_sum = 0.0
        buf_cnt = 0
        fairness_bonus = 0.0
        fairness_norm = 0.0
        late_count = 0
        meal_count = 0
        soft_count = 0
        buffer_conflicts = 0
        travel_conflicts = 0

        for m in members:
            st = check_member_for_slot(
                m,
                ss,
                se,
                meeting_location=meeting_location,
                detailed_busy=detailed_map[m.member_id],
                include_buffers=include_buffers,
            )
            statuses.append(st)
            if st.available:
                attending_names.append(m.display_name)
                weighted_att += m.role_weight
                p_sc, flags = compute_member_preference_score(m, ss, se)
                pref_sum += p_sc * m.role_weight
                pref_w += m.role_weight
                if "late_night" in flags:
                    late_count += 1
                if "meal_time" in flags:
                    meal_count += 1
                if "soft_conflict" in flags:
                    soft_count += 1

                # Buffer comfort: full comfort when clearance >= required + 15 min
                if st.actual_clearance_minutes is None:
                    buf_sum += 1.0
                else:
                    extra = st.actual_clearance_minutes - st.required_clearance_minutes
                    buf_sum += max(0.0, min(1.0, (extra + 10.0) / 40.0))
                buf_cnt += 1

                # Fairness: favor slots attended by members who missed past sessions
                if max_missed > 0:
                    fairness_bonus += (m.past_missed_count / max_missed) * m.role_weight
                    fairness_norm += m.role_weight
            else:
                missing_names.append(m.display_name)
                if m.role == "must_attend":
                    missing_must.append(m.display_name)
                if st.conflict_kind == "buffer":
                    buffer_conflicts += 1
                elif st.conflict_kind == "travel":
                    travel_conflicts += 1

        attending_count = len(attending_names)
        total_count = len(members)
        all_must = len(missing_must) == 0
        att_ratio = weighted_att / max_weight
        pref_score = (pref_sum / pref_w) if pref_w > 0 else 0.0
        buf_score = (buf_sum / buf_cnt) if buf_cnt > 0 else 0.0
        fair_score = (fairness_bonus / fairness_norm) if fairness_norm > 0 else 0.5

        venue, venue_ok = _pick_best_venue(venues, ss, se, attending_count)
        effective_loc_note = ""
        if venues and not venue_ok:
            effective_loc_note = "no_venue"

        score = (
            weights.attendance * att_ratio
            + (weights.must_attend_bonus if all_must else -weights.must_attend_penalty * (len(missing_must) / max(1, sum(1 for m in members if m.role == "must_attend"))))
            + weights.preference * pref_score
            + weights.buffer_comfort * buf_score
            + weights.fairness * fair_score
            - (weights.venue_unavailable_penalty if (venues and not venue_ok) else 0.0)
        )

        # Plain-language bilingual explanation (no private reasons ever revealed)
        tradeoffs_en: list[str] = []
        tradeoffs_ta: list[str] = []
        if not all_must:
            tradeoffs_en.append(f"{len(missing_must)} must-attend member(s) unavailable")
            tradeoffs_ta.append(f"{len(missing_must)} கட்டாய உறுப்பினர்(கள்) வர இயலாது")
        if buffer_conflicts:
            tradeoffs_en.append(f"{buffer_conflicts} member(s) short on break buffer")
            tradeoffs_ta.append(f"{buffer_conflicts} பேருக்கு இடைவெளி நேரம் குறைவு")
        if travel_conflicts:
            tradeoffs_en.append(f"{travel_conflicts} member(s) short on travel time")
            tradeoffs_ta.append(f"{travel_conflicts} பேருக்கு பயண நேரம் குறைவு")
        if late_count:
            tradeoffs_en.append(f"Late night for {late_count} member(s)")
            tradeoffs_ta.append(f"{late_count} பேருக்கு இரவு நேரமாக அமைகிறது")
        if meal_count:
            tradeoffs_en.append(f"Overlaps meal time for {meal_count} member(s)")
            tradeoffs_ta.append(f"{meal_count} பேருக்கு உணவு நேரத்தில் வருகிறது")
        if soft_count:
            tradeoffs_en.append(f"Soft preference conflict for {soft_count} member(s)")
            tradeoffs_ta.append(f"{soft_count} பேருக்கு விருப்ப நேர மாற்றம் தேவை")
        if effective_loc_note == "no_venue":
            tradeoffs_en.append("No venue free for this slot")
            tradeoffs_ta.append("இந்த நேரத்தில் அறை காலியாக இல்லை")

        if attending_count == total_count:
            exp_en = f"Everyone can attend ({attending_count} of {total_count} free)."
            exp_ta = f"அனைவரும் பங்கேற்கலாம் ({total_count}-இல் {attending_count} பேர் இலவசம்)."
        else:
            miss_cnt = total_count - attending_count
            exp_en = f"{attending_count} of {total_count} free ({miss_cnt} unavailable)."
            exp_ta = f"{total_count}-இல் {attending_count} பேர் வரலாம் ({miss_cnt} பேர் இயலாது)."

        if venue:
            exp_en += f" Venue: {venue.name}."
            exp_ta += f" இடம்: {venue.name}."
        if buf_score >= 0.75 and attending_count > 0:
            exp_en += " Comfortable breaks."
            exp_ta += " போதிய இடைவெளி உள்ளது."

        ranked.append(
            RankedSlot(
                start_utc=ensure_utc(ss),
                end_utc=ensure_utc(se),
                score=score,
                attending_count=attending_count,
                total_count=total_count,
                weighted_attendance=weighted_att,
                max_possible_weight=max_weight,
                all_must_attend_free=all_must,
                preference_score=pref_score,
                buffer_comfort_score=buf_score,
                fairness_score=fair_score,
                venue_id=venue.venue_id if venue else None,
                venue_name=venue.name if venue else None,
                explanation_en=exp_en,
                explanation_ta=exp_ta,
                tradeoffs_en=tradeoffs_en,
                tradeoffs_ta=tradeoffs_ta,
                attending_names=attending_names,
                missing_names=missing_names,
                missing_must_attend_names=missing_must,
                member_statuses=statuses,
            )
        )

    # Strictly deterministic tie-break
    ranked.sort(
        key=lambda r: (
            -round(r.score, 6),
            0 if r.all_must_attend_free else 1,
            -r.attending_count,
            -round(r.weighted_attendance, 6),
            -round(r.preference_score, 6),
            -round(r.buffer_comfort_score, 6),
            -round(r.fairness_score, 6),
            r.start_utc,
        )
    )
    return ranked[:top_k] if top_k > 0 else ranked


def diagnose_conflicts(
    members: Sequence[MemberAvailability],
    window_start_date: date,
    window_end_date: date,
    day_start_minute: int,
    day_end_minute: int,
    duration_minutes: int,
    step_minutes: int = 30,
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    venues: Sequence[Venue] | None = None,
) -> ConflictDiagnosis:
    """Explain why no slot works for everyone and propose ranked actionable relaxations."""
    total = len(members)
    if total == 0:
        return ConflictDiagnosis(
            has_perfect_slot=False,
            best_attending=0,
            total_count=0,
            summary_en="No members have been added yet.",
            summary_ta="இன்னும் உறுப்பினர்கள் சேர்க்கப்படவில்லை.",
            blocker_counts=[],
            suggestions=[],
        )

    candidates = generate_candidate_slots(
        window_start_date, window_end_date, day_start_minute, day_end_minute, duration_minutes, step_minutes, tz_name
    )
    ranked = rank_candidate_slots(
        members, candidates, meeting_location=meeting_location, tz_name=tz_name, top_k=0, venues=venues
    )
    if not ranked:
        return ConflictDiagnosis(
            has_perfect_slot=False,
            best_attending=0,
            total_count=total,
            summary_en="No candidate slots fit inside this date and time window.",
            summary_ta="இந்த தேதி மற்றும் நேர வரம்பில் பொருத்தமான நேரம் எதுவும் இல்லை.",
            blocker_counts=[],
            suggestions=[],
        )

    best = ranked[0]
    if best.attending_count == total and best.all_must_attend_free:
        return ConflictDiagnosis(
            has_perfect_slot=True,
            best_attending=total,
            total_count=total,
            summary_en="Great news — at least one slot works for everyone.",
            summary_ta="மகிழ்ச்சி — அனைவரும் பங்கேற்கக்கூடிய நேரம் உள்ளது.",
            blocker_counts=[],
            suggestions=[],
        )

    # Identify blockers on top near-optimal slots (never expose busy reasons!)
    top_window = [r for r in ranked if r.attending_count >= max(1, best.attending_count - 1)][:10]
    member_by_id = {m.member_id: m for m in members}
    blocker_map: dict[str, dict] = {}
    for r in top_window:
        for st in r.member_statuses:
            if not st.available:
                entry = blocker_map.setdefault(
                    st.member_id,
                    {
                        "member_id": st.member_id,
                        "name": member_by_id[st.member_id].display_name,
                        "role": member_by_id[st.member_id].role,
                        "conflict_kind": st.conflict_kind,
                        "blocked_slots": 0,
                        "min_shift_minutes": st._blocker_shift_minutes,
                    },
                )
                entry["blocked_slots"] += 1
                if st._blocker_shift_minutes > 0 and (
                    entry["min_shift_minutes"] == 0 or st._blocker_shift_minutes < entry["min_shift_minutes"]
                ):
                    entry["min_shift_minutes"] = st._blocker_shift_minutes
                # Upgrade conflict_kind priority if buffer/travel is the main issue on best slot
                if r is best:
                    entry["conflict_kind"] = st.conflict_kind

    blocker_list = sorted(
        blocker_map.values(),
        key=lambda x: (-x["blocked_slots"], 0 if x["role"] == "must_attend" else 1, x["name"].lower()),
    )

    suggestions: list[RelaxationSuggestion] = []
    tz = get_zoneinfo(tz_name)

    # 1. Shorten duration relaxation
    for factor in (30, 15):
        shorter = duration_minutes - factor
        if shorter >= 30:
            s_cands = generate_candidate_slots(
                window_start_date, window_end_date, day_start_minute, day_end_minute, shorter, step_minutes, tz_name
            )
            s_ranked = rank_candidate_slots(members, s_cands, meeting_location=meeting_location, tz_name=tz_name, top_k=1, venues=venues)
            if s_ranked and s_ranked[0].attending_count > best.attending_count:
                sr = s_ranked[0]
                suggestions.append(
                    RelaxationSuggestion(
                        kind="shorten_duration",
                        label_en=f"Shorten meeting to {shorter} minutes ({sr.attending_count} of {total} free at {sr.start_utc.astimezone(tz).strftime('%a %H:%M')})",
                        label_ta=f"கூட்டத்தை {shorter} நிமிடமாக குறைக்கவும் ({sr.start_utc.astimezone(tz).strftime('%a %H:%M')} - {total}-இல் {sr.attending_count} பேர் வரலாம்)",
                        expected_attending=sr.attending_count,
                        total_count=total,
                        gain_attending=sr.attending_count - best.attending_count,
                        params={"duration_minutes": shorter},
                        preview_start_utc=sr.start_utc.isoformat(),
                        preview_end_utc=sr.end_utc.isoformat(),
                    )
                )
                break

    # 2. Shift window start/end by 30 or 60 minutes
    for shift_lbl, new_sm, new_em in (
        ("Start window 60 min earlier", max(0, day_start_minute - 60), day_end_minute),
        ("Extend window 60 min later", day_start_minute, min(1440, day_end_minute + 60)),
    ):
        if new_sm == day_start_minute and new_em == day_end_minute:
            continue
        sh_cands = generate_candidate_slots(
            window_start_date, window_end_date, new_sm, new_em, duration_minutes, step_minutes, tz_name
        )
        sh_ranked = rank_candidate_slots(members, sh_cands, meeting_location=meeting_location, tz_name=tz_name, top_k=1, venues=venues)
        if sh_ranked and sh_ranked[0].attending_count > best.attending_count:
            sr = sh_ranked[0]
            ta_lbl = "நேர வரம்பை 60 நிமிடம் முன்னதாக்கவும்" if "earlier" in shift_lbl else "நேர வரம்பை 60 நிமிடம் நீட்டிக்கவும்"
            suggestions.append(
                RelaxationSuggestion(
                    kind="shift_window",
                    label_en=f"{shift_lbl} ({sr.attending_count} of {total} free at {sr.start_utc.astimezone(tz).strftime('%a %H:%M')})",
                    label_ta=f"{ta_lbl} ({sr.start_utc.astimezone(tz).strftime('%a %H:%M')} - {total}-இல் {sr.attending_count} பேர் வரலாம்)",
                    expected_attending=sr.attending_count,
                    total_count=total,
                    gain_attending=sr.attending_count - best.attending_count,
                    params={"day_start_minute": new_sm, "day_end_minute": new_em},
                    preview_start_utc=sr.start_utc.isoformat(),
                    preview_end_utc=sr.end_utc.isoformat(),
                )
            )

    # 3. Relax buffers / switch to online (eliminates travel time)
    nb_ranked = rank_candidate_slots(
        members, candidates, meeting_location="online", tz_name=tz_name, top_k=1, venues=None, include_buffers=False
    )
    if nb_ranked and nb_ranked[0].attending_count > best.attending_count:
        sr = nb_ranked[0]
        suggestions.append(
            RelaxationSuggestion(
                kind="relax_buffer",
                label_en=f"Hold online / waive travel buffer ({sr.attending_count} of {total} free at {sr.start_utc.astimezone(tz).strftime('%a %H:%M')})",
                label_ta=f"ஆன்லைனில் நடத்தவும் / பயண இடைவெளியை தளர்த்தவும் ({sr.start_utc.astimezone(tz).strftime('%a %H:%M')} - {total}-இல் {sr.attending_count} பேர் வரலாம்)",
                expected_attending=sr.attending_count,
                total_count=total,
                gain_attending=sr.attending_count - best.attending_count,
                params={"include_buffers": False, "location": "online"},
                preview_start_utc=sr.start_utc.isoformat(),
                preview_end_utc=sr.end_utc.isoformat(),
            )
        )

    # 4. Ask a single blocker on the best slot to shift slightly
    best_missing = [st for st in best.member_statuses if not st.available]
    if len(best_missing) == 1:
        bm = best_missing[0]
        mem = member_by_id[bm.member_id]
        shift_m = bm._blocker_shift_minutes or 30
        b_time = best.start_utc.astimezone(tz).strftime("%a %H:%M")
        if bm.conflict_kind in ("buffer", "travel"):
            suggestions.append(
                RelaxationSuggestion(
                    kind="ask_member_shift",
                    label_en=f"Ask {mem.display_name} to trim {shift_m} min of buffer/travel near {b_time} (reaches {total} of {total})",
                    label_ta=f"{mem.display_name}-ஐ {b_time} அருகே {shift_m} நிமிட இடைவெளியை மாற்றக் கேட்கலாம் ({total}/{total})",
                    expected_attending=total,
                    total_count=total,
                    gain_attending=1,
                    params={"member_id": mem.member_id, "shift_minutes": shift_m, "slot_start_utc": best.start_utc.isoformat()},
                    preview_start_utc=best.start_utc.isoformat(),
                    preview_end_utc=best.end_utc.isoformat(),
                )
            )
        else:
            suggestions.append(
                RelaxationSuggestion(
                    kind="ask_member_shift",
                    label_en=f"Ask {mem.display_name} if they can shift their block by {shift_m} min around {b_time} (reaches {total} of {total})",
                    label_ta=f"{mem.display_name}-ஐ {b_time} நேரத்திலுள்ள தடையை {shift_m} நிமிடம் மாற்ற முடியுமா எனக் கேட்கலாம் ({total}/{total})",
                    expected_attending=total,
                    total_count=total,
                    gain_attending=1,
                    params={"member_id": mem.member_id, "shift_minutes": shift_m, "slot_start_utc": best.start_utc.isoformat()},
                    preview_start_utc=best.start_utc.isoformat(),
                    preview_end_utc=best.end_utc.isoformat(),
                )
            )

    # 5. Split into two shorter sessions covering everyone
    if duration_minutes >= 60:
        half = max(30, duration_minutes // 2)
        h_cands = generate_candidate_slots(
            window_start_date, window_end_date, day_start_minute, day_end_minute, half, step_minutes, tz_name
        )
        h_ranked = rank_candidate_slots(members, h_cands, meeting_location=meeting_location, tz_name=tz_name, top_k=12, venues=venues)
        best_pair: tuple[int, RankedSlot, RankedSlot] | None = None
        for i in range(len(h_ranked)):
            for j in range(i + 1, len(h_ranked)):
                a, b = h_ranked[i], h_ranked[j]
                if a.start_utc < b.end_utc and b.start_utc < a.end_utc:
                    continue
                covered = len(set(a.attending_names) | set(b.attending_names))
                if covered > best.attending_count:
                    if best_pair is None or covered > best_pair[0]:
                        best_pair = (covered, a, b)
        if best_pair:
            cov, a, b = best_pair
            suggestions.append(
                RelaxationSuggestion(
                    kind="split_sessions",
                    label_en=f"Split into two {half}-min sessions ({a.start_utc.astimezone(tz).strftime('%a %H:%M')} & {b.start_utc.astimezone(tz).strftime('%a %H:%M')}) to reach {cov} of {total}",
                    label_ta=f"இரண்டு {half}-நிமிட அமர்வுகளாகப் பிரிக்கவும் ({a.start_utc.astimezone(tz).strftime('%a %H:%M')} & {b.start_utc.astimezone(tz).strftime('%a %H:%M')}) - {total}-இல் {cov} பேர்",
                    expected_attending=cov,
                    total_count=total,
                    gain_attending=cov - best.attending_count,
                    params={
                        "duration_minutes": half,
                        "sessions": [a.start_utc.isoformat(), b.start_utc.isoformat()],
                    },
                    preview_start_utc=a.start_utc.isoformat(),
                    preview_end_utc=a.end_utc.isoformat(),
                )
            )

    suggestions.sort(key=lambda s: (-s.expected_attending, -s.gain_attending, s.kind))

    if best.attending_count == total and not best.all_must_attend_free:
        sum_en = "Not all must-attend members can make the current window."
        sum_ta = "கட்டாய உறுப்பினர்கள் அனைவரும் இந்த நேரத்தில் வர இயலவில்லை."
    else:
        sum_en = f"No single slot fits everyone. Best available reaches {best.attending_count} of {total} members."
        sum_ta = f"அனைவருக்கும் பொருந்தும் ஒரே நேரம் இல்லை. சிறந்த நேரத்தில் {total}-இல் {best.attending_count} பேர் வரலாம்."

    return ConflictDiagnosis(
        has_perfect_slot=False,
        best_attending=best.attending_count,
        total_count=total,
        summary_en=sum_en,
        summary_ta=sum_ta,
        blocker_counts=blocker_list,
        suggestions=suggestions[:5],
    )
