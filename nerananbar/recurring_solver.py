"""Recurring weekly slot finder (Google OR-Tools CP-SAT) and minimal-change rescheduling.

Solves:
  1. Single recurring weekly slot across N weeks maximizing weighted attendance,
     week coverage fraction, and fairness (no single member always excluded).
  2. Rotating time slots (up to K=2 or 3 distinct weekly slots across weeks) when
     no single recurring time fits everyone.
  3. Minimal-change rescheduling when a member drops out, an exam appears, or a
     venue becomes unavailable — keeping the same attending members and minimal
     time shift where possible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import Sequence

from ortools.sat.python import cp_model

from nerananbar.availability import (
    DEFAULT_TZ,
    MemberAvailability,
    check_member_for_slot,
    compute_detailed_busy_intervals,
    local_dt_to_utc,
)
from nerananbar.scheduler import Venue, check_venue_for_slot, compute_member_preference_score


DAY_NAMES_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_NAMES_TA = ("திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு")


@dataclass(frozen=True)
class RecurringOption:
    weekday: int
    start_minute: int
    duration_minutes: int
    weeks: int
    total_member_weeks: int
    attended_member_weeks: int
    coverage_fraction: float  # 0..1
    all_free_weeks: int
    avg_attending_per_week: float
    min_attending_in_any_week: int
    score: float
    label_en: str
    label_ta: str
    weekly_breakdown: list[dict] = field(default_factory=list)
    solver_used: str = "ortools_cp_sat"

    def to_dict(self) -> dict:
        return {
            "weekday": self.weekday,
            "start_minute": self.start_minute,
            "duration_minutes": self.duration_minutes,
            "weeks": self.weeks,
            "coverage_fraction": round(self.coverage_fraction, 4),
            "all_free_weeks": self.all_free_weeks,
            "avg_attending_per_week": round(self.avg_attending_per_week, 2),
            "min_attending_in_any_week": self.min_attending_in_any_week,
            "score": round(self.score, 2),
            "label_en": self.label_en,
            "label_ta": self.label_ta,
            "weekly_breakdown": self.weekly_breakdown,
            "solver_used": self.solver_used,
        }


@dataclass(frozen=True)
class RotatingPlan:
    week_assignments: list[dict]  # per week: chosen weekday/start_minute/attending_count
    total_coverage_fraction: float
    distinct_slots_used: int
    min_member_attendance_rate: float
    summary_en: str
    summary_ta: str
    solver_used: str = "ortools_cp_sat"

    def to_dict(self) -> dict:
        return {
            "week_assignments": self.week_assignments,
            "total_coverage_fraction": round(self.total_coverage_fraction, 4),
            "distinct_slots_used": self.distinct_slots_used,
            "min_member_attendance_rate": round(self.min_member_attendance_rate, 3),
            "summary_en": self.summary_en,
            "summary_ta": self.summary_ta,
            "solver_used": self.solver_used,
        }


def _build_weekly_slot_matrix(
    members: Sequence[MemberAvailability],
    start_monday: date,
    weeks: int,
    day_start_minute: int,
    day_end_minute: int,
    duration_minutes: int,
    step_minutes: int = 30,
    allowed_weekdays: Sequence[int] = (0, 1, 2, 3, 4, 5, 6),
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    venues: Sequence[Venue] | None = None,
):
    """Precompute binary availability[slot_idx][week_idx][member_idx] and preference scores."""
    monday = start_monday - timedelta(days=start_monday.weekday())
    win_start = local_dt_to_utc(monday, time(0, 0), tz_name)
    win_end = local_dt_to_utc(monday + timedelta(days=7 * weeks + 1), time(0, 0), tz_name)
    detailed_map = {m.member_id: compute_detailed_busy_intervals(m, win_start, win_end) for m in members}

    slots: list[tuple[int, int]] = []
    for wd in sorted(set(allowed_weekdays)):
        m = max(0, int(day_start_minute))
        em = int(day_end_minute)
        while m + duration_minutes <= em:
            slots.append((wd, m))
            m += step_minutes

    avail: list[list[list[int]]] = []
    pref: list[list[float]] = []
    venue_ok: list[list[int]] = []

    for wd, sm in slots:
        slot_weeks: list[list[int]] = []
        slot_prefs: list[float] = []
        slot_venues: list[int] = []
        for w in range(weeks):
            d = monday + timedelta(days=w * 7 + wd)
            s_utc = local_dt_to_utc(d, time(sm // 60, sm % 60), tz_name)
            e_utc = s_utc + timedelta(minutes=duration_minutes)
            w_row: list[int] = []
            w_pref = 0.0
            for mem in members:
                st = check_member_for_slot(
                    mem, s_utc, e_utc, meeting_location=meeting_location, detailed_busy=detailed_map[mem.member_id]
                )
                w_row.append(1 if st.available else 0)
                if st.available:
                    psc, _ = compute_member_preference_score(mem, s_utc, e_utc)
                    w_pref += psc
            slot_weeks.append(w_row)
            slot_prefs.append(w_pref)
            if venues:
                cnt = sum(w_row)
                ok = 1 if any(check_venue_for_slot(v, s_utc, e_utc, max(1, cnt)) for v in venues) else 0
            else:
                ok = 1
            slot_venues.append(ok)
        avail.append(slot_weeks)
        pref.append(slot_prefs)
        venue_ok.append(slot_venues)

    return monday, slots, avail, pref, venue_ok


def find_recurring_slots(
    members: Sequence[MemberAvailability],
    start_date: date,
    weeks: int = 4,
    day_start_minute: int = 8 * 60,
    day_end_minute: int = 22 * 60,
    duration_minutes: int = 60,
    step_minutes: int = 30,
    allowed_weekdays: Sequence[int] = (0, 1, 2, 3, 4, 5, 6),
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    top_k: int = 5,
    venues: Sequence[Venue] | None = None,
    max_solve_seconds: float = 2.0,
) -> list[RecurringOption]:
    """Use Google OR-Tools CP-SAT to select the optimal recurring weekly slot across N weeks,
    and also return top-K alternatives ranked deterministically.
    """
    if not members or weeks <= 0:
        return []

    monday, slots, avail, pref, venue_ok = _build_weekly_slot_matrix(
        members, start_date, weeks, day_start_minute, day_end_minute, duration_minutes,
        step_minutes, allowed_weekdays, meeting_location, tz_name, venues,
    )
    if not slots:
        return []

    n_slots = len(slots)
    n_members = len(members)
    weights = [int(round(m.role_weight * 100)) for m in members]
    must_mask = [1 if m.role == "must_attend" else 0 for m in members]

    # Compute exact integer objective coefficient per slot for CP-SAT
    slot_scores: list[int] = []
    for si in range(n_slots):
        total_obj = 0
        for wi in range(weeks):
            v_pen = 0 if venue_ok[si][wi] else -300
            all_must_w = all(avail[si][wi][mi] == 1 for mi in range(n_members) if must_mask[mi])
            must_bonus = 60 if all_must_w else 0
            att_w = sum(weights[mi] * avail[si][wi][mi] for mi in range(n_members))
            pref_w = int(round(pref[si][wi] * 15))
            total_obj += att_w + must_bonus + pref_w + v_pen
        slot_scores.append(total_obj)

    # Run CP-SAT to find the provably optimal slot (exact model)
    model = cp_model.CpModel()
    x = [model.NewBoolVar(f"s_{si}") for si in range(n_slots)]
    model.Add(sum(x) == 1)
    model.Maximize(sum(slot_scores[si] * x[si] for si in range(n_slots)))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max_solve_seconds
    solver.parameters.num_search_workers = 1  # deterministic!
    status = solver.Solve(model)

    optimal_idx = None
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for si in range(n_slots):
            if solver.Value(x[si]) == 1:
                optimal_idx = si
                break

    # Build rich option objects ordered with CP-SAT optimal first, then deterministic tie-break
    options: list[RecurringOption] = []
    for si, (wd, sm) in enumerate(slots):
        att_total = 0
        all_free_weeks = 0
        min_att = n_members
        breakdown: list[dict] = []
        for wi in range(weeks):
            cnt = sum(avail[si][wi])
            att_total += cnt
            min_att = min(min_att, cnt)
            if cnt == n_members:
                all_free_weeks += 1
            d = monday + timedelta(days=wi * 7 + wd)
            breakdown.append(
                {
                    "week": wi + 1,
                    "date": d.isoformat(),
                    "attending_count": cnt,
                    "total_count": n_members,
                    "venue_ok": bool(venue_ok[si][wi]),
                }
            )
        total_mw = n_members * weeks
        cov = att_total / total_mw if total_mw else 0.0
        hh, mm = sm // 60, sm % 60
        end_m = sm + duration_minutes
        eh, em = (end_m // 60) % 24, end_m % 60
        lbl_en = f"Every {DAY_NAMES_EN[wd]} {hh:02d}:{mm:02d}–{eh:02d}:{em:02d} ({all_free_weeks}/{weeks} full weeks, {cov*100:.0f}% coverage)"
        lbl_ta = f"ஒவ்வொரு {DAY_NAMES_TA[wd]} {hh:02d}:{mm:02d}–{eh:02d}:{em:02d} ({all_free_weeks}/{weeks} முழு வாரங்கள், {cov*100:.0f}% வருகை)"
        options.append(
            RecurringOption(
                weekday=wd,
                start_minute=sm,
                duration_minutes=duration_minutes,
                weeks=weeks,
                total_member_weeks=total_mw,
                attended_member_weeks=att_total,
                coverage_fraction=cov,
                all_free_weeks=all_free_weeks,
                avg_attending_per_week=att_total / weeks,
                min_attending_in_any_week=min_att,
                score=slot_scores[si] / max(1, weeks * 100),
                label_en=lbl_en,
                label_ta=lbl_ta,
                weekly_breakdown=breakdown,
                solver_used="ortools_cp_sat" if si == optimal_idx else "ranked_alternative",
            )
        )

    options.sort(
        key=lambda o: (
            0 if o.solver_used == "ortools_cp_sat" else 1,
            -round(o.score, 6),
            -o.attended_member_weeks,
            -o.all_free_weeks,
            o.weekday,
            o.start_minute,
        )
    )
    return options[:top_k] if top_k > 0 else options


def find_rotating_recurring_plan(
    members: Sequence[MemberAvailability],
    start_date: date,
    weeks: int = 4,
    max_distinct_slots: int = 2,
    day_start_minute: int = 8 * 60,
    day_end_minute: int = 22 * 60,
    duration_minutes: int = 60,
    step_minutes: int = 60,
    allowed_weekdays: Sequence[int] = (0, 1, 2, 3, 4, 5, 6),
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    max_solve_seconds: float = 3.0,
) -> RotatingPlan | None:
    """Use Google OR-Tools CP-SAT to pick up to `max_distinct_slots` weekly slots rotating
    across N weeks so that every member gets fair participation when no single slot fits all.
    """
    if not members or weeks <= 0:
        return None
    monday, slots, avail, pref, _ = _build_weekly_slot_matrix(
        members, start_date, weeks, day_start_minute, day_end_minute, duration_minutes,
        step_minutes, allowed_weekdays, meeting_location, tz_name, None,
    )
    if not slots:
        return None

    # Keep top candidate slots to keep CP-SAT fast on large grids (deterministic prune)
    n_members = len(members)
    scored_indices = sorted(
        range(len(slots)),
        key=lambda si: (-sum(sum(avail[si][wi]) for wi in range(weeks)), slots[si][0], slots[si][1]),
    )[:36]

    model = cp_model.CpModel()
    # y[w][k] = 1 if week w uses candidate slot scored_indices[k]
    n_cand = len(scored_indices)
    y = [[model.NewBoolVar(f"y_{wi}_{ki}") for ki in range(n_cand)] for wi in range(weeks)]
    # u[k] = 1 if candidate slot k is used in at least one week
    u = [model.NewBoolVar(f"u_{ki}") for ki in range(n_cand)]

    for wi in range(weeks):
        model.Add(sum(y[wi]) == 1)
    for ki in range(n_cand):
        for wi in range(weeks):
            model.Add(y[wi][ki] <= u[ki])
    model.Add(sum(u) <= max(1, max_distinct_slots))

    # Fairness: track minimum weeks attended by any member
    min_att = model.NewIntVar(0, weeks, "min_member_weeks")
    for mi in range(n_members):
        mem_attended = sum(
            avail[scored_indices[ki]][wi][mi] * y[wi][ki]
            for wi in range(weeks)
            for ki in range(n_cand)
        )
        model.Add(min_att <= mem_attended)

    total_att = sum(
        int(round(members[mi].role_weight * 100)) * avail[scored_indices[ki]][wi][mi] * y[wi][ki]
        for wi in range(weeks)
        for ki in range(n_cand)
        for mi in range(n_members)
    )
    # Objective: weighted total attendance + strong fairness bonus for raising minimum member attendance
    model.Maximize(total_att + 220 * min_att - 10 * sum(u))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max_solve_seconds
    solver.parameters.num_search_workers = 1
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None

    assignments: list[dict] = []
    used_slots: set[tuple[int, int]] = set()
    total_cnt = 0
    per_member = [0] * n_members
    for wi in range(weeks):
        chosen_k = next(ki for ki in range(n_cand) if solver.Value(y[wi][ki]) == 1)
        si = scored_indices[chosen_k]
        wd, sm = slots[si]
        used_slots.add((wd, sm))
        cnt = sum(avail[si][wi])
        total_cnt += cnt
        for mi in range(n_members):
            per_member[mi] += avail[si][wi][mi]
        d = monday + timedelta(days=wi * 7 + wd)
        assignments.append(
            {
                "week": wi + 1,
                "date": d.isoformat(),
                "weekday": wd,
                "start_minute": sm,
                "time_label": f"{DAY_NAMES_EN[wd]} {sm//60:02d}:{sm%60:02d}",
                "time_label_ta": f"{DAY_NAMES_TA[wd]} {sm//60:02d}:{sm%60:02d}",
                "attending_count": cnt,
                "total_count": n_members,
            }
        )

    cov = total_cnt / (weeks * n_members)
    min_rate = min(per_member) / weeks if per_member else 0.0
    return RotatingPlan(
        week_assignments=assignments,
        total_coverage_fraction=cov,
        distinct_slots_used=len(used_slots),
        min_member_attendance_rate=min_rate,
        summary_en=f"Rotating across {len(used_slots)} slot(s) reaches {cov*100:.0f}% attendance (every member gets at least {min_rate*100:.0f}% of weeks).",
        summary_ta=f"{len(used_slots)} சுழற்சி நேரங்களில் {cov*100:.0f}% வருகை (ஒவ்வொருவருக்கும் குறைந்தது {min_rate*100:.0f}% வாரங்கள்).",
    )


@dataclass(frozen=True)
class RescheduleOption:
    start_utc: str
    end_utc: str
    local_label: str
    attending_count: int
    total_count: int
    kept_members_count: int
    shift_minutes_from_original: int
    venue_name: str | None
    explanation_en: str
    explanation_ta: str

    def to_dict(self) -> dict:
        return {
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "local_label": self.local_label,
            "attending_count": self.attending_count,
            "total_count": self.total_count,
            "kept_members_count": self.kept_members_count,
            "shift_minutes_from_original": self.shift_minutes_from_original,
            "venue_name": self.venue_name,
            "explanation_en": self.explanation_en,
            "explanation_ta": self.explanation_ta,
        }


def suggest_minimal_change_reschedule(
    members: Sequence[MemberAvailability],
    original_start_utc,
    original_end_utc,
    original_attending_ids: set[str],
    candidate_slots: Sequence[tuple],
    meeting_location: str | None = None,
    tz_name: str = DEFAULT_TZ,
    venues: Sequence[Venue] | None = None,
    top_k: int = 5,
) -> list[RescheduleOption]:
    """Find replacement slots that minimize disruption: preserve as many original
    attendees as possible and keep the smallest time shift from the original slot.
    """
    from nerananbar.availability import get_zoneinfo

    tz = get_zoneinfo(tz_name)
    win_start = min(s for s, _ in candidate_slots) if candidate_slots else original_start_utc
    win_end = max(e for _, e in candidate_slots) if candidate_slots else original_end_utc
    detailed_map = {m.member_id: compute_detailed_busy_intervals(m, win_start, win_end) for m in members}
    total = len(members)
    options: list[tuple[tuple, RescheduleOption]] = []

    for ss, se in candidate_slots:
        if ss == original_start_utc and se == original_end_utc:
            continue
        att_ids: set[str] = set()
        for m in members:
            st = check_member_for_slot(m, ss, se, meeting_location=meeting_location, detailed_busy=detailed_map[m.member_id])
            if st.available:
                att_ids.add(m.member_id)
        kept = len(att_ids & original_attending_ids)
        shift_min = abs(int((ss - original_start_utc).total_seconds() // 60))
        venue_name = None
        venue_ok = True
        if venues:
            avail_v = [v for v in venues if check_venue_for_slot(v, ss, se, max(1, len(att_ids)))]
            if avail_v:
                avail_v.sort(key=lambda v: (v.capacity, v.name.lower()))
                venue_name = avail_v[0].name
            else:
                venue_ok = False

        s_loc = ss.astimezone(tz)
        e_loc = se.astimezone(tz)
        label = f"{s_loc.strftime('%a %d %b, %H:%M')}–{e_loc.strftime('%H:%M')}"
        shift_str = f"{shift_min} min" if shift_min < 180 else f"{shift_min/60:.1f} hrs"
        exp_en = f"Keeps {kept} of {len(original_attending_ids)} original attendees; {len(att_ids)}/{total} free; moved by {shift_str}."
        exp_ta = f"முந்தைய {len(original_attending_ids)} பேரில் {kept} பேர் தொடர்வார்கள்; {total}-இல் {len(att_ids)} பேர் இலவசம்; மாற்றம் {shift_str}."
        if venue_name:
            exp_en += f" Venue: {venue_name}."
            exp_ta += f" இடம்: {venue_name}."

        # Sort key: venue available, highest attending, highest kept original attendees, smallest shift, earliest start
        sort_key = (
            0 if venue_ok else 1,
            -len(att_ids),
            -kept,
            shift_min,
            ss,
        )
        options.append(
            (
                sort_key,
                RescheduleOption(
                    start_utc=ss.isoformat(),
                    end_utc=se.isoformat(),
                    local_label=label,
                    attending_count=len(att_ids),
                    total_count=total,
                    kept_members_count=kept,
                    shift_minutes_from_original=shift_min,
                    venue_name=venue_name,
                    explanation_en=exp_en,
                    explanation_ta=exp_ta,
                ),
            )
        )

    options.sort(key=lambda x: x[0])
    return [opt for _, opt in options[:top_k]]
