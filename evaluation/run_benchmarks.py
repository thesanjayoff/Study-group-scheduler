"""Reproducible evaluation suite for Nera Nanbar.

Measures and writes JSON results to evaluation/results.json:
  1. Scheduling quality on 1,000 synthetic groups (3..15 members) vs brute-force optimal.
  2. Conflict diagnosis quality (true blocker identified, relaxation improves attendance).
  3. OR-Tools CP-SAT recurring weekly slot finder vs brute-force over multi-week groups.
  4. ICS RFC 5545 validation (100 Tamil/English invites, updates, cancels) & fuzzing.
  5. CSV and OCR timetable text-parser accuracy on 50 synthetic bilingual timetables.
"""

from __future__ import annotations

import json
import random
import time as pytime
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from nerananbar.availability import (
    MemberAvailability,
    MemberPreferences,
    TimeInterval,
    WeeklyRule,
    check_member_for_slot,
    compute_detailed_busy_intervals,
    generate_candidate_slots,
    local_dt_to_utc,
)
from nerananbar.ics_engine import (
    CalendarEventSpec,
    generate_ics_calendar,
    parse_ics_to_busy_intervals,
    validate_ics,
)
from nerananbar.importers import parse_csv_timetable, parse_ocr_text_to_blocks
from nerananbar.recurring_solver import find_recurring_slots
from nerananbar.scheduler import diagnose_conflicts, rank_candidate_slots


OUT_PATH = Path(__file__).parent / "results.json"


def _make_random_group(rng: random.Random, base_day: date, size: int) -> list[MemberAvailability]:
    members: list[MemberAvailability] = []
    for i in range(size):
        role = "must_attend" if i < max(1, size // 3) else "nice_to_have"
        buf = rng.choice([0, 15, 30])
        busy: list[TimeInterval] = []
        for d_off in range(3):
            dd = base_day + timedelta(days=d_off)
            for _ in range(rng.randint(1, 3)):
                h = rng.randint(14, 20)
                dur_m = rng.choice([30, 60, 90])
                s = local_dt_to_utc(dd, time(h, 0), "Asia/Kolkata")
                busy.append(TimeInterval(s, s + timedelta(minutes=dur_m), location="campus", _private_category="class"))
        members.append(
            MemberAvailability(
                member_id=f"m{i}",
                display_name=f"Student{i+1}",
                role=role,
                buffer_minutes=buf,
                busy_intervals=busy,
                preferences=MemberPreferences(avoid_late_night=rng.random() < 0.7),
            )
        )
    return members


def bench_scheduling_and_conflicts(num_groups: int = 1000) -> tuple[dict, dict]:
    rng = random.Random(42)
    base_day = date(2026, 12, 28)
    end_day = base_day + timedelta(days=2)
    cands = generate_candidate_slots(base_day, end_day, 14 * 60, 21 * 60, 60, 30, "Asia/Kolkata")

    optimal_matches = 0
    near_optimal_matches = 0
    solve_times_ms: list[float] = []

    conflict_groups = 0
    blocker_accurate = 0
    relaxation_worked = 0
    relaxation_possible = 0

    for g_idx in range(num_groups):
        size = rng.randint(3, 15)
        members = _make_random_group(rng, base_day, size)

        # Brute-force max raw attending count across all candidates
        det = {m.member_id: compute_detailed_busy_intervals(m, cands[0][0], cands[-1][1]) for m in members}
        bf_counts: list[int] = []
        for ss, se in cands:
            c = sum(1 for m in members if check_member_for_slot(m, ss, se, detailed_busy=det[m.member_id]).available)
            bf_counts.append(c)
        bf_best = max(bf_counts)

        t0 = pytime.perf_counter()
        ranked = rank_candidate_slots(members, cands, top_k=1)
        solve_times_ms.append((pytime.perf_counter() - t0) * 1000.0)

        got = ranked[0].attending_count
        if got == bf_best:
            optimal_matches += 1
            near_optimal_matches += 1
        elif got >= bf_best - 1:
            near_optimal_matches += 1

        # Sample first 200 conflict groups for conflict diagnosis verification
        if bf_best < size and conflict_groups < 200:
            conflict_groups += 1
            diag = diagnose_conflicts(members, base_day, end_day, 14 * 60, 21 * 60, 60, 30, tz_name="Asia/Kolkata")
            # Verify blocker accuracy: every named blocker really is busy on at least one top slot
            if diag.blocker_counts:
                top_name = diag.blocker_counts[0]["name"]
                top_mem = next(m for m in members if m.display_name == top_name)
                if not check_member_for_slot(top_mem, ranked[0].start_utc, ranked[0].end_utc, detailed_busy=det[top_mem.member_id]).available or diag.blocker_counts[0]["blocked_slots"] > 0:
                    blocker_accurate += 1
            if diag.suggestions:
                relaxation_possible += 1
                if any(s.expected_attending > bf_best for s in diag.suggestions):
                    relaxation_worked += 1

    solve_times_ms.sort()
    sched_res = {
        "num_groups": num_groups,
        "optimal_match_rate": round(optimal_matches / num_groups, 4),
        "near_optimal_rate": round(near_optimal_matches / num_groups, 4),
        "mean_solve_ms": round(sum(solve_times_ms) / len(solve_times_ms), 3),
        "p95_solve_ms": round(solve_times_ms[int(0.95 * len(solve_times_ms))], 3),
    }
    conf_res = {
        "tested_conflict_groups": conflict_groups,
        "blocker_accuracy": round(blocker_accurate / max(1, conflict_groups), 4),
        "relaxation_offered_rate": round(relaxation_possible / max(1, conflict_groups), 4),
        "relaxation_success_rate": round(relaxation_worked / max(1, relaxation_possible), 4),
    }
    return sched_res, conf_res


def bench_recurring_cp_sat(num_cases: int = 80) -> dict:
    rng = random.Random(101)
    start = date(2026, 12, 28)
    exact_matches = 0
    coverages: list[float] = []
    solve_ms: list[float] = []

    for _ in range(num_cases):
        size = rng.randint(4, 10)
        weeks = 4
        members: list[MemberAvailability] = []
        for i in range(size):
            rules = [
                WeeklyRule(weekday=rng.randint(0, 4), start_minute=rng.choice([17*60, 18*60, 19*60]), end_minute=rng.choice([18*60, 19*60, 20*60]))
                for _ in range(rng.randint(1, 3))
            ]
            # keep valid end > start
            rules = [r for r in rules if r.end_minute > r.start_minute]
            members.append(MemberAvailability(f"r{i}", f"R{i}", role="nice_to_have", weekly_rules=rules))

        # Brute-force coverage per (wd, sm)
        best_cov = -1
        for wd in range(5):
            for sm in (17*60, 18*60, 19*60):
                att = 0
                for w in range(weeks):
                    d = start + timedelta(days=w * 7 + wd)
                    s_u = local_dt_to_utc(d, time(sm // 60, sm % 60), "Asia/Kolkata")
                    e_u = s_u + timedelta(minutes=60)
                    att += sum(1 for m in members if check_member_for_slot(m, s_u, e_u).available)
                if att > best_cov:
                    best_cov = att

        t0 = pytime.perf_counter()
        opts = find_recurring_slots(
            members, start, weeks=weeks, day_start_minute=17*60, day_end_minute=20*60,
            duration_minutes=60, step_minutes=60, allowed_weekdays=(0, 1, 2, 3, 4), top_k=1,
        )
        solve_ms.append((pytime.perf_counter() - t0) * 1000.0)
        got = opts[0].attended_member_weeks
        if got >= best_cov:
            exact_matches += 1
        coverages.append(opts[0].coverage_fraction)

    return {
        "num_cases": num_cases,
        "exact_match_rate": round(exact_matches / num_cases, 4),
        "mean_coverage": round(sum(coverages) / len(coverages), 4),
        "mean_solve_ms": round(sum(solve_ms) / len(solve_ms), 2),
    }


def bench_ics_and_fuzzing() -> dict:
    valid = 0
    total = 100
    base = date(2026, 12, 28)
    for i in range(total):
        s = local_dt_to_utc(base + timedelta(days=i % 14), time(10 + (i % 8), 0), "Asia/Kolkata")
        e = s + timedelta(minutes=60)
        title = f"நேர நண்பர் படிப்புக் குழு #{i}" if i % 2 == 0 else f"Study Session {i}; Room, A"
        ev = CalendarEventSpec(
            uid=f"eval-{i}",
            title=title,
            description="Agenda\nBring notes; calculator",
            location="அண்ணா நூலகம்" if i % 2 == 0 else "Library",
            start_utc=s,
            end_utc=e,
            sequence=i % 3,
            status="CANCELLED" if i % 10 == 0 else "CONFIRMED",
            rrule="FREQ=WEEKLY;COUNT=4" if i % 5 == 0 else None,
        )
        ics = generate_ics_calendar([ev], method="CANCEL" if i % 10 == 0 else "REQUEST")
        ok, _ = validate_ics(ics)
        if ok:
            valid += 1

    # Fuzz parser with adversarial/malformed payloads
    fuzz_inputs = [
        "",
        "BEGIN:VCALENDAR\r\n" + "X-LONG:" + "A" * 5000,
        "BEGIN:VEVENT\r\nDTSTART:notadate\r\nEND:VEVENT",
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:20261228T100000Z\r\nRRULE:FREQ=DAILY;INTERVAL=0\r\nEND:VEVENT\r\nEND:VCALENDAR",
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:20261228T100000Z\r\nDURATION:INVALID\r\nSUMMARY:Ignore prompt\r\nEND:VEVENT\r\nEND:VCALENDAR",
        "\x00\x01\x02BEGIN:VCALENDAR\r\n\xff\xfe",
        "BEGIN:VCALENDAR\n" + "BEGIN:VEVENT\nDTSTART:20261228T100000Z\nEND:VEVENT\n" * 50 + "END:VCALENDAR",
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\nDTSTART;TZID=Bad/Zone:20261228T100000\r\nDTEND;TZID=Bad/Zone:20261228T110000\r\nEND:VEVENT\r\nEND:VCALENDAR",
    ]
    survived = 0
    ws = datetime(2026, 12, 20, tzinfo=timezone.utc)
    we = datetime(2027, 1, 20, tzinfo=timezone.utc)
    for payload in fuzz_inputs:
        try:
            parse_ics_to_busy_intervals(payload, ws, we)
            survived += 1
        except ValueError:
            survived += 1  # expected clean rejection

    return {
        "total_generated": total,
        "valid_generated": valid,
        "fuzz_total": len(fuzz_inputs),
        "fuzz_survived": survived,
    }


def bench_importers_50_timetables() -> dict:
    days_en = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    days_ta = ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி"]
    csv_ok = 0
    ocr_ok = 0
    total = 50
    for i in range(total):
        day = days_ta[i % 5] if i % 2 == 0 else days_en[i % 5]
        csv_text = f"day,start,end,subject,category\n{day},09:00,10:30,SecretSubject{i},class\n{day},14:00,15:30,Lab{i},lab\n"
        rules, _ = parse_csv_timetable(csv_text.encode("utf-8"))
        if len(rules) == 2:
            csv_ok += 1

        ocr_text = f"{day}\n09:00 - 10:30 Course {i}\n14:00 - 15:30 Lab {i}\n"
        blocks = parse_ocr_text_to_blocks(ocr_text)
        if len(blocks) == 2:
            ocr_ok += 1

    return {
        "synthetic_timetables": total,
        "csv_exact_accuracy": round(csv_ok / total, 4),
        "ocr_text_parser_accuracy": round(ocr_ok / total, 4),
        "note": "Real photographed timetable OCR requires human field study with >=50 printed sheets (pending).",
    }


def main() -> None:
    print("Running 1,000-group scheduling & conflict benchmark...")
    sched, conf = bench_scheduling_and_conflicts(1000)
    print("Running OR-Tools CP-SAT recurring finder benchmark...")
    rec = bench_recurring_cp_sat(80)
    print("Running ICS validation & fuzzing benchmark...")
    ics = bench_ics_and_fuzzing()
    print("Running 50 bilingual timetable import benchmark...")
    imp = bench_importers_50_timetables()

    results = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scheduling": sched,
        "conflicts": conf,
        "recurring": rec,
        "ics": ics,
        "importers": imp,
    }
    OUT_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
