"""End-to-end FastAPI integration, privacy isolation, zero-tracker CSP, and ICS tests."""

from fastapi.testclient import TestClient

from nerananbar.app import create_app


def _make_client(tmp_path):
    app = create_app(db_path=str(tmp_path / "integration.db"), seed_demo=True)
    return TestClient(app), app.state.db


def test_home_demo_data_bilingual_and_zero_trackers(tmp_path):
    client, _ = _make_client(tmp_path)
    r_en = client.get("/?lang=en")
    assert r_en.status_code == 200
    assert "Nera Nanbar" in r_en.text
    assert "DBMS Exam Prep" in r_en.text
    # Strict CSP and no third-party script/CDN URLs
    assert "default-src 'self'" in r_en.headers["content-security-policy"]
    assert "noindex" in r_en.headers["x-robots-tag"]
    for tracker in ("googletagmanager", "google-analytics", "fonts.googleapis", "facebook", "segment", "hotjar"):
        assert tracker not in r_en.text.lower()

    # Tamil UI
    r_ta = client.get("/?lang=ta")
    assert r_ta.status_code == 200
    assert "நேர நண்பர்" in r_ta.text


def test_authorization_isolation_and_revoked_links(tmp_path):
    client, db = _make_client(tmp_path)
    m1 = db.create_member("Ananya")
    m2 = db.create_member("Karthik")
    db.add_weekly_rule(m2["id"], 0, 540, 600, category="prayer")

    # Guessing Karthik's member_id with no token or Ananya's token MUST fail with 403
    assert client.get(f"/api/members/{m2['id']}").status_code == 403
    assert client.get(f"/api/members/{m2['id']}?token={m1['member_token']}").status_code == 403
    # Valid own token succeeds
    assert client.get(f"/api/members/{m2['id']}?token={m2['member_token']}").status_code == 200

    # Member view of a poll with show_names_to_group=False must NOT leak member names or busy reasons
    p = db.create_poll("Private Poll", "2026-12-28", "2026-12-29", show_names_to_group=False)
    db.save_response(p["id"], "SecretStudent", [], member_id=m2["id"])

    anon_api = client.get(f"/api/polls/{p['share_token']}")
    assert anon_api.status_code == 200
    body = anon_api.text
    assert "SecretStudent" not in body
    assert "prayer" not in body

    # Organiser view DOES see names when using valid org token
    org_api = client.get(f"/api/polls/{p['share_token']}?org={p['organiser_token']}")
    assert "SecretStudent" in org_api.text
    assert "prayer" not in org_api.text

    # Revoking stops link immediately
    rev = client.post(f"/p/{p['share_token']}/revoke?org={p['organiser_token']}", follow_redirects=False)
    assert rev.status_code == 303
    assert client.get(f"/api/polls/{p['share_token']}").status_code == 404
    assert client.get(f"/p/{p['share_token']}").status_code == 404


def test_create_respond_no_js_confirm_and_ics_export(tmp_path):
    client, db = _make_client(tmp_path)
    # Create poll via HTML form
    r = client.post(
        "/polls/new",
        data={
            "title": "கணிதப் பயிற்சி",
            "poll_type": "grid",
            "duration_minutes": "60",
            "window_start_date": "2026-12-28",
            "window_end_date": "2026-12-28",
            "day_start": "18:00",
            "day_end": "20:00",
            "step_minutes": "60",
            "tz": "Asia/Kolkata",
            "location": "online",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    loc = r.headers["location"]
    share_token = loc.split("/p/")[1].split("?")[0]
    org_token = loc.split("org=")[1].split("&")[0]

    # View poll page without JS
    vp = client.get(f"/p/{share_token}?org={org_token}")
    assert vp.status_code == 200
    assert "கணிதப் பயிற்சி" in vp.text
    assert "<svg" in vp.text  # QR code inline SVG

    # Submit response with standard HTML checkbox form
    resp = client.post(
        f"/p/{share_token}/respond?org={org_token}",
        data={"display_name": "Sanjay", "role": "must_attend", "step_minutes": "60", "buffer_minutes": "15"},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # Confirm a slot and download ICS invite
    client.post(
        f"/p/{share_token}/confirm?org={org_token}",
        data={"start_utc": "2026-12-28T12:30:00+00:00", "end_utc": "2026-12-28T13:30:00+00:00"},
        follow_redirects=False,
    )
    ics = client.get(f"/p/{share_token}/invite.ics")
    assert ics.status_code == 200
    assert "BEGIN:VCALENDAR" in ics.text
    assert "METHOD:REQUEST" in ics.text
    assert "கணிதப் பயிற்சி" in ics.text.replace("\r\n ", "")

    # Cancel increments SEQUENCE and exports STATUS:CANCELLED
    client.post(f"/p/{share_token}/cancel?org={org_token}", follow_redirects=False)
    ics_c = client.get(f"/p/{share_token}/invite.ics")
    assert "METHOD:CANCEL" in ics_c.text
    assert "STATUS:CANCELLED" in ics_c.text


def test_pwa_manifest_sw_and_group_feed_rotation(tmp_path):
    client, db = _make_client(tmp_path)
    assert client.get("/manifest.webmanifest").status_code == 200
    assert client.get("/sw.js").status_code == 200
    assert "Disallow: /" in client.get("/robots.txt").text

    grp = db.list_groups()[0]
    old_feed = grp["feed_token"]
    assert client.get(f"/groups/{grp['id']}/feed/{old_feed}.ics").status_code == 200
    client.post(f"/groups/{grp['id']}/rotate-feed", follow_redirects=False)
    # Old secret feed URL stops working immediately
    assert client.get(f"/groups/{grp['id']}/feed/{old_feed}.ics").status_code == 404
