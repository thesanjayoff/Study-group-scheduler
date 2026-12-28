# Nera Nanbar (நேர நண்பர்)

Privacy-first, mobile-first, bilingual (**English & Tamil Unicode**) study group scheduler built as a self-hostable single-container FastAPI + SQLite Progressive Web App (PWA).

- **No accounts required** for poll respondents
- **No ads, no third-party trackers, no external CDNs, no data sales**
- **Works without JavaScript** for basic poll viewing and submitting availability
- **Single config constant** to rename the entire app: `APP_NAME` / `APP_NAME_TA` in [`nerananbar/config.py`](nerananbar/config.py) (or via environment variables)
- **Pre-loaded demo data** on first run (6 fictional students with distinct timetables, a deliberate conflict poll, a recurring weekly CP-SAT poll, a confirmed updated meeting, and a cancelled meeting)

> **Legal disclaimer:** The built-in plain-language privacy notice is aligned with the principles of India's Digital Personal Data Protection (DPDP) Act, 2023. **It is not legal advice.** Consult a qualified legal advisor before deploying for an institution.

---

## Quick Start

### Local Python

```bash
pip install -r requirements.txt
uvicorn nerananbar.app:app --host 0.0.0.0 --port 8000
```

Open <http://localhost:8000> (or <http://localhost:8000/?lang=ta> for Tamil).

### Single-Container Docker

```bash
docker compose up --build
```

Data persists in the `nerananbar_data` volume (`/app/data/nerananbar.db`).

### Run Tests

```bash
python -m pytest -v
```

### Run Benchmarks

```bash
python -m evaluation.run_benchmarks
```

Results are saved to `evaluation/results.json` and displayed live on `/evaluation`.

---

## Features

1. **Polls & Groups**
   - Poll types: Find a time (grid), Classic proposed slots, Recurring weekly slot
   - Optional persistent groups with join codes, weekly templates, roles (`must_attend`, `nice_to_have`, `optional`), and secret revocable `.ics` calendar feeds
   - Duplicate and "Same poll next week" shortcuts
   - Manual venue/room availability constraints (no college booking-system scraping)
2. **Fast, Accessible Availability Input**
   - 15, 30, or 60 minute cells with drag selection, Busy/Free toggle, keyboard-accessible checkboxes, and "copy pattern" action
   - Aggregate-only heat map (`5/6 free`) — busy reasons are never shown to other members
   - Per-member buffers and symmetric travel times (`campus ↔ hostel`, `campus ↔ home`)
   - Saved weekly rules (classes, labs, tuition, travel, sleep) and per-date exceptions (including all-day overrides and midnight crossings)
   - Timezone-aware UTC storage handling DST transitions for members abroad
3. **Privacy-First Imports**
   - `.ics` file upload and SSRF-hardened subscription URL import (private/loopback/link-local/reserved IPs blocked across all redirects; `SUMMARY`, `DESCRIPTION`, `ORGANIZER`, `ATTENDEE` discarded immediately on import)
   - CSV timetable import (Tamil & English weekday headers; subject/title columns discarded)
   - On-device timetable photo OCR (Tesseract `tam+eng` / RapidOCR ONNX fallback) with a **mandatory review & confirm screen** before saving
4. **Deterministic Scheduling, Explanations & Conflict Diagnosis**
   - Ranks candidate slots by role-weighted attendance, must-attend coverage, soft preferences (late nights, meals, private quiet/prayer/festival windows), buffer comfort, and fairness across repeated polls
   - **Tie-breaking order (deterministic):**
     1. Total score (descending, rounded to 6 decimals)
     2. All `must_attend` members free (`True` before `False`)
     3. Raw attending count (descending)
     4. Weighted attendance score (descending)
     5. Preference score (descending)
     6. Buffer comfort score (descending)
     7. Fairness score (descending)
     8. Earliest UTC start time (ascending)
   - When no slot fits everyone, diagnoses blockers (without disclosing reasons) and proposes ranked relaxations (shorten duration, shift window, hold online/waive travel buffer, ask single blocker to shift, split into two sessions) with one-click apply for organisers
5. **Recurring Finder & Rescheduling (Google OR-Tools CP-SAT)**
   - Exact deterministic CP-SAT solver selecting the best recurring weekly time across `N` weeks with per-week coverage breakdown
   - Rotating weekly slot mode (up to K distinct slots) to keep fairness high when no single weekly slot fits everyone
   - Minimal-change rescheduling preserving the most original attendees with the smallest time shift
6. **Calendar Export (RFC 5545), Sharing & Respectful Reminders**
   - Generates UTF-8 Tamil-safe folded `.ics` invites (`METHOD:REQUEST`, stable `UID`, incremented `SEQUENCE`, `STATUS:CONFIRMED`/`CANCELLED`, `VTIMEZONE` for `Asia/Kolkata`, optional `VALARM`)
   - Share via link, self-contained inline SVG QR code, or WhatsApp/SMS **click-to-chat** links (from the sender's own app — no bulk messaging provider)
   - Respectful quiet hours (`22:00–07:00 IST`), daily/total caps (`1/day`, `3 total`), and per-member opt-out
   - Optional study extras: agenda, "what to bring" checklist, private shared notes link
7. **Security & Privacy Hardening**
   - 192-bit CSPRNG share & organiser tokens, SHA-256 hashed organiser tokens, PBKDF2 password hashing for optional accounts
   - Strict CSP (`default-src 'self'`), `X-Robots-Tag: noindex, nofollow`, `Referrer-Policy: no-referrer`, sliding-window rate limiting
   - Strict member isolation (guessing `member_id` returns `403`), instant link revocation & feed rotation
   - Automated retention cleanup (`Database.run_retention_cleanup`) and DPDP-style "Delete my personal availability data" action
   - Optional local-only AI hook (`AI_ENABLED=false` by default) that wraps untrusted titles as quoted data and never modifies availability without review

---

## Calendar App Compatibility Notes (Honest Differences)

Generated `.ics` files follow RFC 5545 (`CRLF`, 75-octet UTF-8 character-safe line folding, `VTIMEZONE`, stable `UID`, `SEQUENCE`, `METHOD:REQUEST`/`CANCEL`). Known real-world app differences:

- **Google Calendar:** Imports `VTIMEZONE` and UTF-8 Tamil titles cleanly; updating an existing event works reliably only when imported via the same calendar/email invite thread with matching `UID` and higher `SEQUENCE`. Subscribed `.ics` feeds poll slowly (hours).
- **Apple Calendar:** Honours `UID` + `SEQUENCE` updates and `METHOD:CANCEL` directly from downloaded `.ics` files and handles Tamil Unicode folding cleanly.
- **Microsoft Outlook:** Handles `METHOD:REQUEST`/`CANCEL` best over email invites; manual file imports of a `SEQUENCE:1` update sometimes offer "Import as new event" instead of updating in place.
- **Mozilla Thunderbird:** Strict RFC 5545 support; handles `TZID=Asia/Kolkata`, `EXDATE`, `RECURRENCE-ID`, and `STATUS:CANCELLED` well.

---

## Evaluation Results

Measured with `python -m evaluation.run_benchmarks` on **2026-12-28** (`evaluation/results.json`):

| Evaluation | Dataset / Scope | Measured Result |
|---|---|---|
| Scheduling quality | 1,000 synthetic groups (3–15 members, varied timetables, buffers, roles, preferences) | **80.8%** exact match to max raw headcount (engine intentionally prioritizes `must_attend`, buffers, and fairness); **92.5%** within 1 member |
| Scheduling latency | 1,000 groups | **3.00 ms** mean, **5.47 ms** p95 |
| Conflict diagnosis | 200 conflict groups | **100.0%** true blocker named, **100.0%** relaxation offered, **100.0%** relaxation improved attendance |
| Recurring finder (CP-SAT) | 80 multi-week (4-week) groups vs brute force | **100.0%** exact optimal match, **99.86%** mean coverage, **4.66 ms** mean solve |
| ICS validation & fuzzing | 100 generated Tamil/English invites/updates/cancels + 8 adversarial fuzz payloads | **100/100** RFC 5545 valid; **8/8** fuzz inputs safely handled/rejected |
| Bilingual timetable import | 50 synthetic Tamil & English CSV + OCR text timetables | **100.0%** CSV parse accuracy, **100.0%** OCR text-parser accuracy |
| Automated test suite | Unit + integration + privacy isolation + zero-tracker CSP | **30/30 passing** (`python -m pytest -v`) |

### Assumptions & Pending Field Evaluations

- **Real photographed timetable OCR (≥50 printed sheets):** Not yet run with real camera photos; current metric measures only the Tamil/English text-to-block parser. Real OCR accuracy will vary with lighting, skew, and Tamil fonts, which is why the confirmation screen is mandatory.
- **Real student study (≥6 groups × 4 weeks vs WhatsApp):** Not yet executed; requires human participants. Study event hooks (`study_events` table) are included for logging poll creation/response timings without tracking personal content.
- **Low-end Android usability study (≥15 students, Tamil & English):** Not yet executed with participants. Templates avoid heavy JS frameworks and external assets to keep page weight minimal.
- **Live calendar client imports:** Structural RFC 5545 validity is verified automatically; manual interactive tests across Google Calendar, Apple Calendar, Outlook, and Thunderbird clients remain recommended before a broad campus launch.

---

## Project Structure

```text
nerananbar/
  config.py            # Single APP_NAME / APP_NAME_TA config constant & settings
  availability.py      # Interval engine, buffers, travel, weekly rules, exceptions, DST
  ics_engine.py        # RFC 5545 generator, UTF-8 Tamil folding, validator, privacy-stripping parser
  scheduler.py         # Deterministic ranking, explanations, venues, conflict diagnosis
  recurring_solver.py  # Google OR-Tools CP-SAT weekly & rotating finder, minimal-change reschedule
  importers.py         # ICS/SSRF-guarded URL, CSV, and on-device OCR importers
  security.py          # CSPRNG tokens, CSP, rate limiter, click-to-chat, optional local AI hook
  i18n.py              # English & Tamil loader
  locales/             # en.json, ta.json
  db.py                # SQLite WAL persistence & retention cleanup
  demo_data.py         # First-run demo study group and polls
  app.py               # FastAPI server (HTML no-JS forms + JSON API)
  templates/           # Jinja2 bilingual mobile-first templates
  static/              # CSS tokens, progressive-enhancement JS, PWA manifest & service worker
evaluation/
  run_benchmarks.py    # 1,000-group, CP-SAT, ICS fuzz, and 50-timetable benchmark runner
  results.json         # Latest measured results
tests/                 # Unit, integration, security, and privacy isolation tests
```
