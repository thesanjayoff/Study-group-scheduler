"""Privacy-first importers for ICS files/URLs, CSV timetables, and timetable photos (on-device OCR).

Security and privacy guarantees:
  - No scraping and no third-party logins.
  - ICS import discards SUMMARY/DESCRIPTION/ORGANIZER/ATTENDEE immediately.
  - ICS subscription URL fetching is SSRF-hardened: blocks private/loopback/
    link-local/multicast/reserved IPs, validates every DNS resolution & redirect
    hop, enforces strict HTTPS/HTTP scheme & max byte limit, and runs ONLY on
    explicit user action.
  - CSV import enforces file size limits and discards title/subject columns.
  - Image OCR runs locally on-device (RapidOCR ONNX / Tesseract fallback when
    available) and ALWAYS returns candidate blocks marked `needs_confirmation=True`
    so the user confirms or edits before anything is saved.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from nerananbar.availability import DEFAULT_TZ, TimeInterval, WeeklyRule
from nerananbar.config import settings
from nerananbar.ics_engine import parse_ics_to_busy_intervals


DAY_MAP: dict[str, int] = {
    "mon": 0, "monday": 0, "mo": 0, "திங்கள்": 0, "திங்": 0,
    "tue": 1, "tuesday": 1, "tu": 1, "செவ்வாய்": 1, "செவ்": 1,
    "wed": 2, "wednesday": 2, "we": 2, "புதன்": 2, "புத": 2,
    "thu": 3, "thursday": 3, "th": 3, "வியாழன்": 3, "வியா": 3,
    "fri": 4, "friday": 4, "fr": 4, "வெள்ளி": 4, "வெள்": 4,
    "sat": 5, "saturday": 5, "sa": 5, "சனி": 5,
    "sun": 6, "sunday": 6, "su": 6, "ஞாயிறு": 6, "ஞா": 6,
}

CATEGORY_ALIASES: dict[str, str] = {
    "class": "class", "lecture": "class", "வகுப்பு": "class",
    "lab": "lab", "practical": "lab", "ஆய்வகம்": "lab",
    "tuition": "tuition", "coaching": "tuition",
    "travel": "travel", "commute": "travel", "பயணம்": "travel",
    "sleep": "sleep", "உறக்கம்": "sleep",
    "meal": "meal", "lunch": "meal", "dinner": "meal",
    "prayer": "prayer",
    "exam": "exam", "தேர்வு": "exam",
}


def parse_time_to_minute(raw: str) -> int | None:
    """Parse '09:30', '9.30 AM', '2:15pm', '1430', etc. into minutes from midnight."""
    s = raw.strip().lower().replace(".", ":").replace(" ", "")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(am|pm)?", s)
    if m:
        hh, mm, ap = int(m.group(1)), int(m.group(2)), m.group(3)
        if mm >= 60:
            return None
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 24:
            val = hh * 60 + mm
            return val if val <= 1440 else None
    m2 = re.fullmatch(r"(\d{1,2})(am|pm)", s)
    if m2:
        hh, ap = int(m2.group(1)), m2.group(2)
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        return hh * 60 if 0 <= hh <= 24 else None
    return None


def parse_weekday(raw: str) -> int | None:
    key = raw.strip().lower()
    if key in DAY_MAP:
        return DAY_MAP[key]
    for prefix, wd in DAY_MAP.items():
        if len(prefix) >= 3 and key.startswith(prefix):
            return wd
    return None


def is_ip_public_and_safe(ip_str: str) -> bool:
    """Reject loopback, private, link-local, multicast, reserved, and unspecified IPs."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_subscription_url(url: str) -> tuple[bool, str]:
    """Validate URL scheme, host, and resolved IP addresses against SSRF attacks."""
    u = url.strip()
    if len(u) > 1000:
        return (False, "URL is too long.")
    parsed = urlparse(u)
    if parsed.scheme.lower() not in ("https", "http"):
        return (False, "Only http:// or https:// calendar URLs are allowed.")
    host = parsed.hostname
    if not host:
        return (False, "URL is missing a hostname.")
    if host.lower() in ("localhost", "localhost.localdomain", "metadata.google.internal"):
        return (False, "Private or local addresses are blocked.")

    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
        if not is_ip_public_and_safe(host):
            return (False, "Private or internal IP addresses are blocked.")
        return (True, "")
    except ValueError:
        pass

    # DNS resolution check
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        return (False, "Could not resolve hostname.")
    if not infos:
        return (False, "Hostname did not resolve to any address.")
    for info in infos:
        ip_str = info[4][0]
        if not is_ip_public_and_safe(ip_str):
            return (False, "Resolved IP address is private or blocked.")
    return (True, "")


def fetch_ics_url_safely(url: str, max_redirects: int = 3) -> str:
    """Fetch a user-provided ICS subscription URL with SSRF checks on every redirect hop."""
    current = url.strip()
    with httpx.Client(
        timeout=settings.url_fetch_timeout_s,
        follow_redirects=False,
        headers={"User-Agent": "NeraNanbar-ICS-Import/1.0"},
    ) as client:
        for _ in range(max_redirects + 1):
            ok, reason = validate_subscription_url(current)
            if not ok:
                raise ValueError(f"Blocked calendar URL: {reason}")
            with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise ValueError("Redirect missing Location header.")
                    current = urljoin(current, loc)
                    continue
                if resp.status_code != 200:
                    raise ValueError(f"Calendar URL returned HTTP {resp.status_code}.")
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > settings.max_url_fetch_bytes:
                        raise ValueError("Calendar file exceeds size limit.")
                    chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", errors="replace")
    raise ValueError("Too many redirects while fetching calendar URL.")


def import_ics_bytes(
    data: bytes,
    window_start_utc: datetime | None = None,
    window_end_utc: datetime | None = None,
    default_tz: str = DEFAULT_TZ,
) -> tuple[list[TimeInterval], dict[str, int]]:
    if len(data) > settings.max_ics_bytes:
        raise ValueError(f"ICS upload exceeds {settings.max_ics_bytes} byte limit.")
    text = data.decode("utf-8", errors="replace")
    ws = window_start_utc or datetime.now(timezone.utc) - timedelta(days=7)
    we = window_end_utc or datetime.now(timezone.utc) + timedelta(days=60)
    return parse_ics_to_busy_intervals(text, ws, we, default_tz=default_tz)


def parse_csv_timetable(
    raw_bytes: bytes,
    default_tz: str = DEFAULT_TZ,
) -> tuple[list[WeeklyRule], dict[str, Any]]:
    """Parse a CSV timetable into WeeklyRule objects while discarding subject/title text.

    Expected columns (case-insensitive, flexible names):
      day / weekday | start / start_time | end / end_time | [category] | [location] | [kind]
    Any title/subject/course/notes column is ignored and never stored.
    """
    if len(raw_bytes) > settings.max_csv_bytes:
        raise ValueError(f"CSV upload exceeds {settings.max_csv_bytes} byte limit.")

    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV file is empty or missing a header row.")

    col_map = {h.strip().lower(): h for h in reader.fieldnames if h}

    def pick(*names: str) -> str | None:
        for n in names:
            if n in col_map:
                return col_map[n]
        return None

    day_col = pick("day", "weekday", "நாள்")
    start_col = pick("start", "start_time", "from", "தொடக்கம்")
    end_col = pick("end", "end_time", "to", "முடிவு")
    cat_col = pick("category", "type", "வகை")
    loc_col = pick("location", "place", "இடம்")
    kind_col = pick("kind", "status")

    if not (day_col and start_col and end_col):
        raise ValueError("CSV must contain day, start, and end columns.")

    rules: list[WeeklyRule] = []
    skipped = 0
    titles_discarded = 0
    has_title_col = any(c in col_map for c in ("title", "subject", "course", "name", "notes", "reason", "summary"))

    for row in reader:
        wd = parse_weekday(str(row.get(day_col, "")))
        sm = parse_time_to_minute(str(row.get(start_col, "")))
        em = parse_time_to_minute(str(row.get(end_col, "")))
        if wd is None or sm is None or em is None:
            skipped += 1
            continue
        raw_cat = str(row.get(cat_col, "")).strip().lower() if cat_col else "class"
        cat = CATEGORY_ALIASES.get(raw_cat, "busy")
        loc = str(row.get(loc_col, "")).strip().lower() if loc_col else None
        if loc == "":
            loc = None
        raw_kind = str(row.get(kind_col, "busy")).strip().lower() if kind_col else "busy"
        kind = "free" if raw_kind == "free" else "busy"
        if has_title_col:
            titles_discarded += 1
        rules.append(
            WeeklyRule(
                weekday=wd,
                start_minute=sm,
                end_minute=em,
                kind=kind,
                category=cat,
                location=loc,
                tz=default_tz,
            )
        )

    return rules, {
        "rows_imported": len(rules),
        "rows_skipped": skipped,
        "titles_discarded": titles_discarded,
    }


@dataclass(frozen=True)
class OcrCandidateBlock:
    weekday: int
    start_minute: int
    end_minute: int
    confidence: float
    source_line: str  # kept only in memory for user confirm screen, never shared!
    category: str = "class"

    def to_dict(self) -> dict:
        return {
            "weekday": self.weekday,
            "start_minute": self.start_minute,
            "end_minute": self.end_minute,
            "confidence": round(self.confidence, 2),
            "category": self.category,
            "source_line": self.source_line[:80],
            "needs_confirmation": True,
        }


def parse_ocr_text_to_blocks(ocr_text: str) -> list[OcrCandidateBlock]:
    """Extract day + time range candidates from raw OCR text (Tamil & English).

    Always treats OCR text as untrusted input — no prompt execution, strict regex parsing.
    """
    blocks: list[OcrCandidateBlock] = []
    current_wd: int | None = None
    time_range_re = re.compile(
        r"(\d{1,2}[:.]\d{2}\s*(?:am|pm)?)\s*(?:-|–|—|to|வரை)\s*(\d{1,2}[:.]\d{2}\s*(?:am|pm)?)",
        flags=re.IGNORECASE,
    )

    for raw_line in ocr_text.splitlines():
        line = re.sub(r"[\x00-\x1f\x7f]", " ", raw_line).strip()
        if not line:
            continue
        # Detect day name in line
        for token in re.split(r"[\s,|:/]+", line):
            wd = parse_weekday(token)
            if wd is not None:
                current_wd = wd
                break
        if current_wd is None:
            continue
        for m in time_range_re.finditer(line):
            sm = parse_time_to_minute(m.group(1))
            em = parse_time_to_minute(m.group(2))
            if sm is not None and em is not None and sm != em:
                cat = "lab" if ("lab" in line.lower() or "ஆய்வகம்" in line) else "class"
                blocks.append(
                    OcrCandidateBlock(
                        weekday=current_wd,
                        start_minute=sm,
                        end_minute=em,
                        confidence=0.72,
                        source_line=line[:80],
                        category=cat,
                    )
                )
    return blocks


def extract_timetable_blocks_from_image(image_bytes: bytes) -> dict[str, Any]:
    """Run on-device OCR on a printed timetable photo and return candidate blocks for confirmation.

    Uses RapidOCR (ONNX, offline) if available, or Tesseract (with tam+eng when installed).
    Never auto-saves — returns `needs_confirmation=True`.
    """
    if len(image_bytes) > settings.max_image_bytes:
        raise ValueError(f"Image upload exceeds {settings.max_image_bytes} byte limit.")

    # Basic image validation (magic bytes + Pillow decode check)
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(image_bytes))
        img.verify()
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception as exc:
        raise ValueError("Uploaded file is not a valid image.") from exc

    # Cap resolution to protect low-end / server memory
    max_dim = 2200
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim))

    extracted_lines: list[str] = []
    engine_used = "none"

    # 1. Try Tesseract (supports Tamil + English when language pack installed)
    try:
        import pytesseract

        langs = pytesseract.get_languages(config="")
        lang_str = "tam+eng" if ("tam" in langs and "eng" in langs) else "eng"
        txt = pytesseract.image_to_string(img, lang=lang_str)
        if txt.strip():
            extracted_lines = txt.splitlines()
            engine_used = f"tesseract:{lang_str}"
    except Exception:
        pass

    # 2. Fallback to RapidOCR (pure ONNX offline)
    if not extracted_lines:
        try:
            import numpy as np
            from rapidocr_onnxruntime import RapidOCR

            ocr = RapidOCR()
            res, _ = ocr(np.array(img))
            if res:
                extracted_lines = [item[1] for item in res if len(item) >= 2]
                engine_used = "rapidocr_onnx"
        except Exception:
            pass

    raw_text = "\n".join(extracted_lines)
    blocks = parse_ocr_text_to_blocks(raw_text)
    return {
        "engine": engine_used,
        "needs_confirmation": True,
        "raw_line_count": len(extracted_lines),
        "blocks": [b.to_dict() for b in blocks],
        "warning": (
            ""
            if blocks
            else "No time blocks detected automatically. You can review or add blocks manually."
        ),
    }
