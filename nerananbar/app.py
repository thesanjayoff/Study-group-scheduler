"""Main FastAPI application for Nera Nanbar (single-container, PWA, zero trackers).

Serves both:
  - Progressive-enhancement Jinja2 HTML pages (works without JavaScript!)
  - Clean JSON API endpoints for poll creation, responses, ranking, imports, and health
"""

from __future__ import annotations

import io
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import qrcode
import qrcode.image.svg
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from nerananbar.availability import (
    TimeInterval,
    compute_heatmap_counts,
    ensure_utc,
    generate_candidate_slots,
    get_zoneinfo,
    local_dt_to_utc,
)
from nerananbar.config import APP_NAME, APP_VERSION, settings
from nerananbar.db import Database
from nerananbar.demo_data import seed_demo_data_if_empty
from nerananbar.i18n import get_app_display_name, normalize_lang, translator
from nerananbar.ics_engine import CalendarEventSpec, generate_ics_calendar
from nerananbar.importers import (
    extract_timetable_blocks_from_image,
    fetch_ics_url_safely,
    import_ics_bytes,
    parse_csv_timetable,
    parse_time_to_minute,
)
from nerananbar.recurring_solver import (
    DAY_NAMES_EN,
    DAY_NAMES_TA,
    find_recurring_slots,
    find_rotating_recurring_plan,
    suggest_minimal_change_reschedule,
)
from nerananbar.scheduler import diagnose_conflicts, rank_candidate_slots
from nerananbar.security import (
    build_sms_click_to_chat,
    build_whatsapp_click_to_chat,
    draft_polite_reminder_message,
    is_quiet_hours,
    rate_limiter,
    safe_url_or_empty,
    sanitize_text,
    strict_csp_header,
)


BASE_DIR = Path(__file__).parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
EVAL_RESULTS_PATH = BASE_DIR.parent / "evaluation" / "results.json"


def _make_qr_svg(url: str) -> str:
    """Generate a self-contained inline SVG QR code with zero external network requests."""
    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(url, image_factory=factory, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "local"


def _switch_lang_url(request: Request, lang: str) -> str:
    other = "ta" if lang == "en" else "en"
    params = dict(request.query_params)
    params["lang"] = other
    return f"{request.url.path}?{urlencode(params)}"


def create_app(db_path: str | None = None, seed_demo: bool | None = None) -> FastAPI:
    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url="/api/docs", redoc_url=None)
    db = Database(db_path or settings.db_path)
    app.state.db = db

    should_seed = settings.seed_demo_data if seed_demo is None else seed_demo
    app.state.demo_loaded = seed_demo_data_if_empty(db) if should_seed else bool(db.list_polls())

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = strict_csp_header()
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        return response

    def render(request: Request, template: str, ctx: dict[str, Any], status_code: int = 200) -> HTMLResponse:
        lang = normalize_lang(request.query_params.get("lang") or request.cookies.get("nn_lang"))
        base = {
            "request": request,
            "lang": lang,
            "app_name": get_app_display_name(lang),
            "t": translator(lang),
            "switch_lang_url": _switch_lang_url(request, lang),
            "active": ctx.get("active", ""),
            "flash": request.query_params.get("flash"),
            "flash_kind": request.query_params.get("flash_kind", "info"),
        }
        base.update(ctx)
        resp = templates.TemplateResponse(request, template, base, status_code=status_code)
        resp.set_cookie("nn_lang", lang, max_age=86400 * 180, httponly=False, samesite="lax")
        return resp

    def get_or_create_active_member(request: Request, response: Response | None = None) -> dict | None:
        mtok = request.cookies.get("nn_member_token")
        if mtok:
            mem = db.get_member_by_token(mtok)
            if mem:
                return mem
        return None

    # ---------- PWA root endpoints ----------
    @app.get("/manifest.webmanifest")
    def manifest():
        return JSONResponse(
            {
                "name": settings.app_name,
                "short_name": settings.app_name,
                "description": "Privacy-first bilingual (English & Tamil) study group scheduler",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#f6f7f9",
                "theme_color": "#0f766e",
                "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
            },
            media_type="application/manifest+json",
        )

    @app.get("/sw.js")
    def service_worker():
        sw_path = STATIC_DIR / "sw.js"
        return PlainTextResponse(sw_path.read_text(encoding="utf-8"), media_type="application/javascript")

    @app.get("/robots.txt")
    def robots():
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.get("/health")
    def health():
        return {"status": "ok", "app": settings.app_name, "version": APP_VERSION, "ai_enabled": settings.ai_enabled}

    # ---------- Home ----------
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        polls = db.list_polls(limit=30)
        return render(
            request,
            "index.html",
            {"active": "home", "polls": polls, "demo_loaded": app.state.demo_loaded},
        )

    # ---------- Create Poll ----------
    @app.get("/polls/new", response_class=HTMLResponse)
    def new_poll_form(request: Request):
        today = date.today()
        return render(
            request,
            "poll_new.html",
            {
                "active": "new",
                "groups": db.list_groups(),
                "default_start": today.isoformat(),
                "default_end": (today + timedelta(days=4)).isoformat(),
            },
        )

    @app.post("/polls/new")
    def create_poll_submit(
        request: Request,
        title: str = Form(...),
        description: str = Form(""),
        poll_type: str = Form("grid"),
        duration_minutes: int = Form(60),
        window_start_date: str = Form(...),
        window_end_date: str = Form(...),
        day_start: str = Form("17:00"),
        day_end: str = Form("21:00"),
        step_minutes: int = Form(30),
        tz: str = Form("Asia/Kolkata"),
        location: str = Form("online"),
        group_id: str = Form(""),
        deadline: str = Form(""),
        allow_proposals: str = Form(""),
        show_names_to_group: str = Form(""),
    ):
        ip = _client_ip(request)
        if not rate_limiter.allow(f"create:{ip}", settings.rate_limit_create_poll, settings.rate_limit_window_s):
            raise HTTPException(status_code=429, detail="Rate limit exceeded. Please try again later.")

        lang = normalize_lang(request.query_params.get("lang"))
        sm = parse_time_to_minute(day_start)
        em = parse_time_to_minute(day_end)
        sm = 1020 if sm is None else sm
        em = 1260 if em is None else em
        safe_title = sanitize_text(title, 140)
        if not safe_title:
            raise HTTPException(status_code=400, detail="Title is required.")

        poll = db.create_poll(
            title=safe_title,
            description=sanitize_text(description, 1000, allow_newlines=True),
            poll_type=poll_type if poll_type in ("grid", "classic", "recurring") else "grid",
            duration_minutes=duration_minutes,
            window_start_date=window_start_date,
            window_end_date=window_end_date,
            day_start_minute=sm,
            day_end_minute=em,
            step_minutes=step_minutes,
            tz=tz,
            location=sanitize_text(location, 200) or "online",
            deadline=deadline or None,
            allow_proposals=bool(allow_proposals),
            show_names_to_group=bool(show_names_to_group),
            group_id=group_id or None,
        )
        db.log_study_event("poll_created", poll["id"], {"poll_type": poll["poll_type"], "lang": lang})
        return RedirectResponse(
            url=f"/p/{poll['share_token']}?lang={lang}&org={poll['organiser_token']}&flash=Poll+created&flash_kind=ok",
            status_code=303,
        )

    # ---------- Poll View (No-JS Ready + Organiser/Member Isolation) ----------
    def _build_grid_data(poll: dict, members, step_minutes: int, lang: str):
        tz_name = poll["tz"]
        ws_d = date.fromisoformat(poll["window_start_date"])
        we_d = date.fromisoformat(poll["window_end_date"])
        # Limit visual grid to at most 7 days so mobile phones stay snappy
        if (we_d - ws_d).days > 6:
            we_d = ws_d + timedelta(days=6)
        day_names = DAY_NAMES_TA if lang == "ta" else DAY_NAMES_EN
        grid_days = []
        d = ws_d
        while d <= we_d:
            grid_days.append({"date": d, "label": f"{day_names[d.weekday()]} {d.day}"})
            d += timedelta(days=1)

        sm = int(poll["day_start_minute"])
        em = int(poll["day_end_minute"])
        if em <= sm:
            em = 1440

        # Precompute per-day heatmap counts
        day_counts: dict[tuple[date, int], tuple[int, int]] = {}
        total = len(members)
        for gd in grid_days:
            dd = gd["date"]
            w_s = local_dt_to_utc(dd, time(sm // 60, sm % 60), tz_name)
            w_e = local_dt_to_utc(dd, time(0, 0), tz_name) + timedelta(minutes=em)
            cells = compute_heatmap_counts(members, w_s, w_e, cell_minutes=step_minutes, meeting_location=poll["location"])
            m = sm
            for c in cells:
                day_counts[(dd, m)] = (c["free_count"], c["total_count"])
                m += step_minutes

        rows = []
        m = sm
        while m + step_minutes <= em:
            time_lbl = f"{m // 60:02d}:{m % 60:02d}"
            row_cells = []
            for gd in grid_days:
                dd = gd["date"]
                s_utc = local_dt_to_utc(dd, time(m // 60, m % 60), tz_name)
                e_utc = s_utc + timedelta(minutes=step_minutes)
                fc, tc = day_counts.get((dd, m), (0, total))
                if tc == 0 or fc == 0:
                    heat = 0
                else:
                    ratio = fc / tc
                    heat = 4 if ratio >= 0.99 else (3 if ratio >= 0.66 else (2 if ratio >= 0.33 else 1))
                row_cells.append(
                    {
                        "start_iso": s_utc.isoformat(),
                        "end_iso": e_utc.isoformat(),
                        "free_count": fc,
                        "total_count": tc,
                        "heat": heat,
                        "default_free": True,
                        "aria_label": f"{gd['label']} {time_lbl}, {fc} of {tc} free",
                    }
                )
            rows.append({"time_label": time_lbl, "cells": row_cells})
            m += step_minutes
        return grid_days, rows

    @app.get("/p/{share_token}", response_class=HTMLResponse)
    def view_poll(
        request: Request,
        share_token: str,
        org: str = Query(""),
        step: int = Query(0),
    ):
        poll = db.get_poll_by_share_token(share_token)
        if not poll:
            return render(
                request,
                "privacy.html",
                {"flash": "This poll link has expired, been revoked, or does not exist.", "flash_kind": "danger"},
                status_code=404,
            )

        lang = normalize_lang(request.query_params.get("lang") or request.cookies.get("nn_lang"))
        is_org = db.verify_poll_organiser(poll, org)
        show_names = bool(is_org or poll["show_names_to_group"])
        members = db.load_poll_member_availabilities(poll)
        venues = db.list_venues(poll["group_id"])
        step_m = step if step in (15, 30, 60) else int(poll["step_minutes"])

        ws_d = date.fromisoformat(poll["window_start_date"])
        we_d = date.fromisoformat(poll["window_end_date"])
        cands = generate_candidate_slots(
            ws_d, min(we_d, ws_d + timedelta(days=13)),
            poll["day_start_minute"], poll["day_end_minute"],
            poll["duration_minutes"], step_minutes=30, tz_name=poll["tz"],
        )
        ranked = rank_candidate_slots(
            members, cands, meeting_location=poll["location"], tz_name=poll["tz"], top_k=6, venues=venues
        )
        ranked_dicts = [r.to_public_dict(include_names=show_names, tz_name=poll["tz"]) for r in ranked]

        diagnosis = None
        if members:
            diag_obj = diagnose_conflicts(
                members, ws_d, min(we_d, ws_d + timedelta(days=6)),
                poll["day_start_minute"], poll["day_end_minute"],
                poll["duration_minutes"], step_minutes=30,
                meeting_location=poll["location"], tz_name=poll["tz"], venues=venues,
            )
            diagnosis = diag_obj.to_dict(include_names=show_names)

        recurring_opts = []
        rotating_plan = None
        if poll["poll_type"] == "recurring" and members:
            r_objs = find_recurring_slots(
                members, ws_d, weeks=poll["recurring_weeks"],
                day_start_minute=poll["day_start_minute"], day_end_minute=poll["day_end_minute"],
                duration_minutes=poll["duration_minutes"], step_minutes=60,
                allowed_weekdays=(0, 1, 2, 3, 4), meeting_location=poll["location"],
                tz_name=poll["tz"], top_k=4, venues=venues,
            )
            recurring_opts = [o.to_dict() for o in r_objs]
            if r_objs and r_objs[0].all_free_weeks < poll["recurring_weeks"]:
                rp = find_rotating_recurring_plan(
                    members, ws_d, weeks=poll["recurring_weeks"], max_distinct_slots=2,
                    day_start_minute=poll["day_start_minute"], day_end_minute=poll["day_end_minute"],
                    duration_minutes=poll["duration_minutes"], step_minutes=60,
                    allowed_weekdays=(0, 1, 2, 3, 4), tz_name=poll["tz"],
                )
                rotating_plan = rp.to_dict() if rp else None

        reschedule_opts = []
        confirmed_label = ""
        if poll["confirmed_start_utc"] and poll["confirmed_end_utc"]:
            cs = datetime.fromisoformat(poll["confirmed_start_utc"])
            ce = datetime.fromisoformat(poll["confirmed_end_utc"])
            tz = get_zoneinfo(poll["tz"])
            confirmed_label = f"{cs.astimezone(tz).strftime('%a %d %b %Y, %H:%M')}–{ce.astimezone(tz).strftime('%H:%M')} ({poll['tz']})"
            if poll["status"] == "confirmed" and members:
                orig_ids = {m.member_id for m in members}
                rs = suggest_minimal_change_reschedule(
                    members, cs, ce, orig_ids, cands,
                    meeting_location=poll["location"], tz_name=poll["tz"], venues=venues, top_k=3,
                )
                reschedule_opts = [o.to_dict() for o in rs]

        grid_days, grid_rows = _build_grid_data(poll, members, step_m, lang)

        base_url = str(request.base_url).rstrip("/")
        share_url = f"{base_url}/p/{poll['share_token']}?lang={lang}"
        share_msg = draft_polite_reminder_message(poll["title"], share_url, locale=lang, kind="share")
        nudge_msg = draft_polite_reminder_message(poll["title"], share_url, locale=lang, kind="nudge")
        qr_svg = _make_qr_svg(share_url)

        return render(
            request,
            "poll_view.html",
            {
                "poll": poll,
                "is_organiser": is_org,
                "org_token": org if is_org else "",
                "show_names": show_names,
                "step_minutes": step_m,
                "grid_days": grid_days,
                "grid_rows": grid_rows,
                "ranked_slots": ranked_dicts,
                "diagnosis": diagnosis,
                "recurring_options": recurring_opts,
                "rotating_plan": rotating_plan,
                "reschedule_options": reschedule_opts,
                "confirmed_label": confirmed_label,
                "share_url": share_url,
                "whatsapp_share_url": build_whatsapp_click_to_chat(share_msg),
                "sms_share_url": build_sms_click_to_chat(share_msg),
                "reminder_preview": nudge_msg,
                "whatsapp_nudge_url": build_whatsapp_click_to_chat(nudge_msg),
                "sms_nudge_url": build_sms_click_to_chat(nudge_msg),
                "quiet_hours_now": is_quiet_hours(datetime.now(timezone.utc), poll["tz"]),
                "qr_svg": qr_svg,
            },
        )

    @app.post("/p/{share_token}/respond")
    async def submit_response(request: Request, share_token: str, org: str = Query("")):
        ip = _client_ip(request)
        if not rate_limiter.allow(f"respond:{ip}", settings.rate_limit_respond, settings.rate_limit_window_s):
            raise HTTPException(status_code=429, detail="Rate limit exceeded.")
        poll = db.get_poll_by_share_token(share_token)
        if not poll:
            raise HTTPException(status_code=404, detail="Poll unavailable or revoked.")

        form = await request.form()
        lang = normalize_lang(request.query_params.get("lang"))
        display_name = sanitize_text(str(form.get("display_name", "")), 60)
        if not display_name:
            raise HTTPException(status_code=400, detail="Name is required.")
        role = str(form.get("role", "nice_to_have"))
        if role not in ("must_attend", "nice_to_have", "optional"):
            role = "nice_to_have"
        buffer_minutes = max(0, min(120, int(str(form.get("buffer_minutes", "15") or "15"))))
        opt_out = bool(form.get("reminder_opt_out"))
        step_m = int(str(form.get("step_minutes", str(poll["step_minutes"])) or str(poll["step_minutes"])))
        free_cells = set(form.getlist("free_cell"))

        # Compute busy intervals as the complement of checked free cells in the displayed grid
        ws_d = date.fromisoformat(poll["window_start_date"])
        we_d = min(date.fromisoformat(poll["window_end_date"]), ws_d + timedelta(days=6))
        sm = int(poll["day_start_minute"])
        em = int(poll["day_end_minute"]) if int(poll["day_end_minute"]) > sm else 1440
        busy_list: list[dict] = []
        free_list: list[dict] = []
        cur_d = ws_d
        while cur_d <= we_d:
            m = sm
            while m + step_m <= em:
                s_iso = local_dt_to_utc(cur_d, time(m // 60, m % 60), poll["tz"]).isoformat()
                e_iso = (local_dt_to_utc(cur_d, time(m // 60, m % 60), poll["tz"]) + timedelta(minutes=step_m)).isoformat()
                key = f"{s_iso}|{e_iso}"
                if key in free_cells:
                    free_list.append({"start": s_iso, "end": e_iso})
                else:
                    busy_list.append({"start": s_iso, "end": e_iso})
                m += step_m
            cur_d += timedelta(days=1)

        active_mem = get_or_create_active_member(request)
        db.save_response(
            poll_id=poll["id"],
            display_name=display_name,
            busy_intervals=busy_list,
            free_intervals=free_list,
            role=role,
            tz=poll["tz"],
            buffer_minutes=buffer_minutes,
            member_id=active_mem["id"] if active_mem else None,
            reminder_opt_out=opt_out,
        )
        db.log_study_event("poll_response", poll["id"], {"lang": lang})
        q = f"lang={lang}&flash=Response+saved&flash_kind=ok"
        if org:
            q += f"&org={org}"
        return RedirectResponse(url=f"/p/{share_token}?{q}", status_code=303)

    def _require_organiser(share_token: str, org: str) -> dict:
        poll = db.get_poll_by_share_token(share_token, include_revoked=True)
        if not poll:
            raise HTTPException(status_code=404, detail="Poll not found.")
        if not db.verify_poll_organiser(poll, org):
            raise HTTPException(status_code=403, detail="Organiser token required.")
        return poll

    @app.post("/p/{share_token}/confirm")
    def confirm_slot(
        request: Request,
        share_token: str,
        org: str = Query(""),
        start_utc: str = Form(...),
        end_utc: str = Form(...),
        venue_id: str = Form(""),
    ):
        poll = _require_organiser(share_token, org)
        seq = int(poll["ics_sequence"]) + (1 if poll["confirmed_start_utc"] else 0)
        db.update_poll(
            poll["id"],
            status="confirmed",
            confirmed_start_utc=start_utc,
            confirmed_end_utc=end_utc,
            confirmed_venue_id=venue_id or None,
            ics_sequence=seq,
        )
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(
            url=f"/p/{share_token}?lang={lang}&org={org}&flash=Slot+confirmed&flash_kind=ok",
            status_code=303,
        )

    @app.post("/p/{share_token}/cancel")
    def cancel_poll(request: Request, share_token: str, org: str = Query("")):
        poll = _require_organiser(share_token, org)
        db.update_poll(poll["id"], status="cancelled", ics_sequence=int(poll["ics_sequence"]) + 1)
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(
            url=f"/p/{share_token}?lang={lang}&org={org}&flash=Meeting+cancelled&flash_kind=warn",
            status_code=303,
        )

    @app.post("/p/{share_token}/apply-relaxation")
    def apply_relaxation(
        request: Request,
        share_token: str,
        org: str = Query(""),
        kind: str = Form(...),
        params_json: str = Form(...),
    ):
        poll = _require_organiser(share_token, org)
        params = json.loads(params_json)
        updates: dict[str, Any] = {}
        if kind == "shorten_duration" and "duration_minutes" in params:
            updates["duration_minutes"] = max(15, int(params["duration_minutes"]))
        elif kind == "shift_window":
            if "day_start_minute" in params:
                updates["day_start_minute"] = max(0, min(1439, int(params["day_start_minute"])))
            if "day_end_minute" in params:
                updates["day_end_minute"] = max(1, min(1440, int(params["day_end_minute"])))
        if updates:
            db.update_poll(poll["id"], **updates)
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(
            url=f"/p/{share_token}?lang={lang}&org={org}&flash=Relaxation+applied&flash_kind=ok",
            status_code=303,
        )

    @app.post("/p/{share_token}/extras")
    def update_extras(
        request: Request,
        share_token: str,
        org: str = Query(""),
        agenda: str = Form(""),
        checklist: str = Form(""),
        notes_url: str = Form(""),
    ):
        poll = _require_organiser(share_token, org)
        db.update_poll(
            poll["id"],
            agenda=sanitize_text(agenda, 1500, allow_newlines=True),
            checklist=sanitize_text(checklist, 1000, allow_newlines=True),
            notes_url=safe_url_or_empty(notes_url),
        )
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(
            url=f"/p/{share_token}?lang={lang}&org={org}&flash=Saved&flash_kind=ok",
            status_code=303,
        )

    @app.post("/p/{share_token}/duplicate")
    def duplicate_poll_route(request: Request, share_token: str, org: str = Query(""), shift: int = Query(0)):
        poll = _require_organiser(share_token, org)
        new_p = db.duplicate_poll(poll["id"], shift_days=7 if shift == 7 else 0)
        assert new_p is not None
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(
            url=f"/p/{new_p['share_token']}?lang={lang}&org={new_p['organiser_token']}&flash=Poll+copied&flash_kind=ok",
            status_code=303,
        )

    @app.post("/p/{share_token}/revoke")
    def revoke_poll_route(request: Request, share_token: str, org: str = Query("")):
        poll = _require_organiser(share_token, org)
        db.update_poll(poll["id"], status="revoked", revoked_at=datetime.now(timezone.utc).isoformat())
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(url=f"/?lang={lang}&flash=Link+revoked&flash_kind=warn", status_code=303)

    @app.post("/p/{share_token}/delete")
    def delete_poll_route(request: Request, share_token: str, org: str = Query("")):
        poll = _require_organiser(share_token, org)
        db.delete_poll(poll["id"])
        lang = normalize_lang(request.query_params.get("lang"))
        return RedirectResponse(url=f"/?lang={lang}&flash=Poll+deleted&flash_kind=warn", status_code=303)

    # ---------- ICS Calendar Invite Export & Secret Group Feed ----------
    @app.get("/p/{share_token}/invite.ics")
    def download_poll_ics(share_token: str):
        poll = db.get_poll_by_share_token(share_token)
        if not poll or not poll.get("confirmed_start_utc"):
            raise HTTPException(status_code=404, detail="No confirmed meeting to export.")
        method = "CANCEL" if poll["status"] == "cancelled" else "REQUEST"
        status = "CANCELLED" if poll["status"] == "cancelled" else "CONFIRMED"
        ev = CalendarEventSpec(
            uid=poll["ics_uid"],
            title=poll["title"],
            description="\n".join(x for x in (poll["description"], poll["agenda"], poll["checklist"]) if x),
            location=poll["location"],
            start_utc=datetime.fromisoformat(poll["confirmed_start_utc"]),
            end_utc=datetime.fromisoformat(poll["confirmed_end_utc"]),
            sequence=int(poll["ics_sequence"]),
            status=status,
            tz=poll["tz"],
            rrule=poll.get("confirmed_rrule"),
            alarm_minutes_before=15,
        )
        ics = generate_ics_calendar([ev], method=method, calendar_name=settings.app_name)
        return Response(
            content=ics.encode("utf-8"),
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{poll["id"]}.ics"'},
        )

    @app.get("/groups/{group_id}/feed/{feed_token}.ics")
    def group_calendar_feed(group_id: str, feed_token: str):
        grp = db.get_group_by_feed_token(feed_token)
        if not grp or grp["id"] != group_id:
            raise HTTPException(status_code=404, detail="Feed token invalid or revoked.")
        events: list[CalendarEventSpec] = []
        for p in db.list_polls(limit=100):
            if p["group_id"] == group_id and p.get("confirmed_start_utc"):
                events.append(
                    CalendarEventSpec(
                        uid=p["ics_uid"],
                        title=p["title"],
                        description=p["description"],
                        location=p["location"],
                        start_utc=datetime.fromisoformat(p["confirmed_start_utc"]),
                        end_utc=datetime.fromisoformat(p["confirmed_end_utc"]),
                        sequence=int(p["ics_sequence"]),
                        status="CANCELLED" if p["status"] == "cancelled" else "CONFIRMED",
                        tz=p["tz"],
                        rrule=p.get("confirmed_rrule"),
                    )
                )
        ics = generate_ics_calendar(events, method="PUBLISH", calendar_name=grp["name"])
        return Response(content=ics.encode("utf-8"), media_type="text/calendar; charset=utf-8")

    # ---------- Saved Availability & Importers (ICS, CSV, On-device OCR) ----------
    @app.get("/availability", response_class=HTMLResponse)
    def availability_page(request: Request):
        mem = get_or_create_active_member(request)
        lang = normalize_lang(request.query_params.get("lang") or request.cookies.get("nn_lang"))
        day_names = DAY_NAMES_TA if lang == "ta" else DAY_NAMES_EN
        return render(
            request,
            "availability.html",
            {"active": "availability", "member": mem, "day_names": day_names, "ocr_result": None},
        )

    @app.post("/availability/profile")
    def save_availability_profile(
        request: Request,
        display_name: str = Form(...),
        buffer_minutes: int = Form(15),
        travel_campus_hostel: int = Form(15),
        travel_campus_home: int = Form(35),
        avoid_late_night: str = Form(""),
        avoid_meals: str = Form(""),
    ):
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request)
        travel = {"campus->hostel": max(0, travel_campus_hostel), "campus->home": max(0, travel_campus_home)}
        prefs = {"avoid_late_night": bool(avoid_late_night), "avoid_meals": bool(avoid_meals)}
        if not mem:
            mem = db.create_member(
                display_name=sanitize_text(display_name, 60),
                buffer_minutes=buffer_minutes,
                travel_matrix=travel,
                preferences=prefs,
            )
        else:
            db.update_member_settings(
                mem["id"],
                display_name=sanitize_text(display_name, 60),
                buffer_minutes=buffer_minutes,
                travel_matrix=travel,
                preferences=prefs,
            )
        resp = RedirectResponse(url=f"/availability?lang={lang}&flash=Saved&flash_kind=ok", status_code=303)
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/availability/import-ics")
    async def import_ics_route(
        request: Request,
        file: UploadFile | None = File(None),
        ics_url: str = Form(""),
    ):
        ip = _client_ip(request)
        if not rate_limiter.allow(f"import:{ip}", settings.rate_limit_import, settings.rate_limit_window_s):
            raise HTTPException(status_code=429, detail="Rate limit exceeded.")
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request)
        if not mem:
            mem = db.create_member(display_name="Member")
        try:
            if file and file.filename:
                data = await file.read()
                ivs, stats = import_ics_bytes(data, default_tz=mem["tz"])
            elif ics_url.strip():
                raw = fetch_ics_url_safely(ics_url.strip())
                ivs, stats = import_ics_bytes(raw.encode("utf-8"), default_tz=mem["tz"])
            else:
                raise ValueError("Provide an .ics file or URL.")
            for iv in ivs[:200]:
                loc = iv.start.astimezone(get_zoneinfo(mem["tz"]))
                eloc = iv.end.astimezone(get_zoneinfo(mem["tz"]))
                sm = loc.hour * 60 + loc.minute
                em = eloc.hour * 60 + eloc.minute
                if em <= sm:
                    em = 1440
                db.add_weekly_rule(mem["id"], loc.weekday(), sm, em, kind="busy", category="busy", tz=mem["tz"], source="ics_import")
            msg = f"Imported+{stats['busy_blocks_imported']}+blocks+(discarded+{stats['titles_discarded']}+titles)"
            resp = RedirectResponse(url=f"/availability?lang={lang}&flash={msg}&flash_kind=ok", status_code=303)
        except Exception as exc:
            resp = RedirectResponse(url=f"/availability?lang={lang}&flash={quote(str(exc))}&flash_kind=danger", status_code=303)
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/availability/import-csv")
    async def import_csv_route(request: Request, file: UploadFile = File(...)):
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request) or db.create_member(display_name="Member")
        try:
            data = await file.read()
            rules, stats = parse_csv_timetable(data, default_tz=mem["tz"])
            for r in rules:
                db.add_weekly_rule(mem["id"], r.weekday, r.start_minute, r.end_minute, r.kind, r.category, r.location, r.tz, source="csv_import")
            msg = f"Imported+{stats['rows_imported']}+CSV+blocks+(discarded+{stats['titles_discarded']}+titles)"
            resp = RedirectResponse(url=f"/availability?lang={lang}&flash={msg}&flash_kind=ok", status_code=303)
        except Exception as exc:
            resp = RedirectResponse(url=f"/availability?lang={lang}&flash={quote(str(exc))}&flash_kind=danger", status_code=303)
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/availability/import-photo", response_class=HTMLResponse)
    async def import_photo_route(request: Request, file: UploadFile = File(...)):
        mem = get_or_create_active_member(request) or db.create_member(display_name="Member")
        lang = normalize_lang(request.query_params.get("lang") or request.cookies.get("nn_lang"))
        day_names = DAY_NAMES_TA if lang == "ta" else DAY_NAMES_EN
        try:
            data = await file.read()
            ocr_result = extract_timetable_blocks_from_image(data)
        except Exception as exc:
            ocr_result = {"engine": "error", "needs_confirmation": True, "blocks": [], "warning": str(exc)}
        resp = render(
            request,
            "availability.html",
            {"active": "availability", "member": mem, "day_names": day_names, "ocr_result": ocr_result},
        )
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/availability/confirm-ocr")
    async def confirm_ocr_route(request: Request):
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request) or db.create_member(display_name="Member")
        form = await request.form()
        keep = set(form.getlist("keep_idx"))
        count = 0
        for idx_str in keep:
            wd = int(str(form.get(f"wd_{idx_str}", "0")))
            sm = int(str(form.get(f"sm_{idx_str}", "540")))
            em = int(str(form.get(f"em_{idx_str}", "600")))
            if 0 <= wd <= 6 and 0 <= sm < 1440 and 0 < em <= 1440:
                db.add_weekly_rule(mem["id"], wd, sm, em, kind="busy", category="class", tz=mem["tz"], source="ocr_confirmed")
                count += 1
        resp = RedirectResponse(url=f"/availability?lang={lang}&flash=Added+{count}+confirmed+blocks&flash_kind=ok", status_code=303)
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/availability/rules/{rule_id}/delete")
    def delete_rule_route(request: Request, rule_id: str):
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request)
        if not mem:
            raise HTTPException(status_code=403, detail="No active member session.")
        if not db.delete_weekly_rule(mem["id"], rule_id):
            raise HTTPException(status_code=403, detail="Cannot delete another member's rule.")
        return RedirectResponse(url=f"/availability?lang={lang}&flash=Rule+removed&flash_kind=ok", status_code=303)

    @app.post("/availability/delete-me")
    def delete_me_route(request: Request):
        lang = normalize_lang(request.query_params.get("lang"))
        mem = get_or_create_active_member(request)
        if mem:
            db.delete_member_and_data(mem["id"])
        resp = RedirectResponse(url=f"/?lang={lang}&flash=Personal+availability+deleted&flash_kind=ok", status_code=303)
        resp.delete_cookie("nn_member_token")
        return resp

    # ---------- Groups & Venues ----------
    @app.get("/groups", response_class=HTMLResponse)
    def groups_page(request: Request):
        return render(request, "groups.html", {"active": "groups", "groups": db.list_groups(), "venues": db.list_venues()})

    @app.post("/groups/new")
    def create_group_route(request: Request, name: str = Form(...), description: str = Form("")):
        lang = normalize_lang(request.query_params.get("lang"))
        grp = db.create_group(sanitize_text(name, 120), sanitize_text(description, 300))
        return RedirectResponse(url=f"/groups?lang={lang}&flash=Group+created+(code:+{grp['join_code']})&flash_kind=ok", status_code=303)

    @app.post("/groups/join")
    def join_group_route(request: Request, join_code: str = Form(...), display_name: str = Form(...)):
        lang = normalize_lang(request.query_params.get("lang"))
        grp = db.get_group_by_join_code(join_code)
        if not grp:
            return RedirectResponse(url=f"/groups?lang={lang}&flash=Invalid+join+code&flash_kind=danger", status_code=303)
        mem = db.create_member(display_name=sanitize_text(display_name, 60), group_id=grp["id"], tz=grp["tz"])
        resp = RedirectResponse(url=f"/availability?lang={lang}&flash=Joined+{quote(grp['name'])}&flash_kind=ok", status_code=303)
        resp.set_cookie("nn_member_token", mem["member_token"], max_age=86400 * 180, httponly=True, samesite="lax")
        return resp

    @app.post("/groups/{group_id}/rotate-feed")
    def rotate_feed_route(request: Request, group_id: str):
        lang = normalize_lang(request.query_params.get("lang"))
        db.rotate_group_feed_token(group_id)
        return RedirectResponse(url=f"/groups?lang={lang}&flash=Feed+URL+regenerated&flash_kind=ok", status_code=303)

    @app.post("/venues/new")
    def new_venue_route(request: Request, name: str = Form(...), location_key: str = Form("campus"), capacity: int = Form(8)):
        lang = normalize_lang(request.query_params.get("lang"))
        db.create_venue(sanitize_text(name, 100), sanitize_text(location_key, 40) or "campus", max(1, capacity))
        return RedirectResponse(url=f"/groups?lang={lang}&flash=Venue+added&flash_kind=ok", status_code=303)

    # ---------- Privacy & Evaluation pages ----------
    @app.get("/privacy", response_class=HTMLResponse)
    def privacy_page(request: Request):
        return render(request, "privacy.html", {"active": "privacy"})

    @app.get("/evaluation", response_class=HTMLResponse)
    def evaluation_page(request: Request):
        eval_data = json.loads(EVAL_RESULTS_PATH.read_text(encoding="utf-8")) if EVAL_RESULTS_PATH.exists() else None
        return render(request, "evaluation.html", {"active": "eval", "eval_data": eval_data})

    # ---------- Privacy-Safe JSON API (for automation & authorization testing) ----------
    @app.get("/api/polls/{share_token}")
    def api_get_poll(share_token: str, org: str = Query("")):
        poll = db.get_poll_by_share_token(share_token)
        if not poll:
            raise HTTPException(status_code=404, detail="Poll unavailable or revoked.")
        is_org = db.verify_poll_organiser(poll, org)
        show_names = bool(is_org or poll["show_names_to_group"])
        members = db.load_poll_member_availabilities(poll)
        ws_d = date.fromisoformat(poll["window_start_date"])
        we_d = min(date.fromisoformat(poll["window_end_date"]), ws_d + timedelta(days=6))
        cands = generate_candidate_slots(ws_d, we_d, poll["day_start_minute"], poll["day_end_minute"], poll["duration_minutes"], 30, poll["tz"])
        ranked = rank_candidate_slots(members, cands, meeting_location=poll["location"], tz_name=poll["tz"], top_k=5)
        ws_utc = local_dt_to_utc(ws_d, time(poll["day_start_minute"] // 60, poll["day_start_minute"] % 60), poll["tz"])
        we_utc = local_dt_to_utc(we_d, time(23, 59), poll["tz"])
        return {
            "id": poll["id"],
            "title": poll["title"],
            "status": poll["status"],
            "duration_minutes": poll["duration_minutes"],
            "heatmap": compute_heatmap_counts(members, ws_utc, we_utc, cell_minutes=60, meeting_location=poll["location"])[:48],
            "ranked_slots": [r.to_public_dict(include_names=show_names, tz_name=poll["tz"]) for r in ranked],
            "response_count": len(members),
        }

    @app.get("/api/members/{member_id}")
    def api_get_member_private(member_id: str, token: str = Query("")):
        """Strict member isolation: guessing member_id NEVER reveals availability or reasons."""
        mem = db.get_member_by_token(token) if token else None
        if not mem or mem["id"] != member_id:
            raise HTTPException(status_code=403, detail="Forbidden: invalid member token.")
        return mem

    return app


app = create_app()
