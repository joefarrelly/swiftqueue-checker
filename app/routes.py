import json
import logging
import os
import secrets
import threading
from datetime import UTC, datetime

import requests
from flask import Blueprint, jsonify, render_template, request

from app.areas import AREAS
from app.db import get_db, parse_clinics
from app.notifications import redact_token, send_telegram
from app.polling import CHECK_EVERY, poll_phase, service_paused
from app.scraper import fetch_clinics, fetch_slots

log = logging.getLogger(__name__)

bp = Blueprint("main", __name__)


@bp.route("/sw.js")
def service_worker():
    from flask import current_app

    return current_app.send_static_file("sw.js")


@bp.route("/robots.txt")
def robots():
    from flask import current_app

    return current_app.send_static_file("robots.txt")


@bp.route("/sitemap.xml")
def sitemap():
    from flask import current_app

    resp = current_app.send_static_file("sitemap.xml")
    resp.content_type = "application/xml"
    return resp


@bp.route("/")
def index():
    from flask import current_app

    return render_template(
        "index.html",
        areas=AREAS,
        telegram_bot=os.environ.get("TELEGRAM_BOT_USERNAME", ""),
        vapid_public_key=current_app.config.get("VAPID_PUBLIC_KEY", ""),
        service_paused=service_paused(),
    )


@bp.route("/clinics")
def clinics():
    area_url = request.args.get("area_url", "").strip()
    if area_url not in AREAS.values():
        return jsonify({"error": "Invalid area"}), 400
    if service_paused():
        return jsonify({"clinics": [], "error": "paused"})
    try:
        names = fetch_clinics(area_url)
    except (requests.RequestException, ValueError) as e:
        log.warning("Clinic list scrape failed for %s: %s", area_url, e)
        return jsonify({"clinics": [], "error": "scrape_failed"})
    return jsonify({"clinics": names})


@bp.route("/register", methods=["POST"])
def register():
    if service_paused():
        return jsonify({"error": "New sign-ups are paused at the moment."}), 503
    data = request.get_json(silent=True) or {}
    area_url = data.get("area_url", "").strip()
    target_date = data.get("target_date", "").strip()
    clinics_in = data.get("clinics")

    if area_url not in AREAS.values():
        return jsonify({"error": "Invalid area"}), 400
    try:
        target_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return jsonify({"error": "Invalid date — use YYYY-MM-DD"}), 400
    if clinics_in is not None and (
        not isinstance(clinics_in, list)
        or not clinics_in
        or not all(isinstance(c, str) for c in clinics_in)
    ):
        return jsonify({"error": "Invalid clinics"}), 400
    clinics_json = json.dumps(clinics_in) if clinics_in else None

    token = secrets.token_urlsafe(32)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users (token, area_url, target_date, clinics) VALUES (?,?,?,?)",
            (token, area_url, target_date, clinics_json),
        )

    with get_db() as conn:
        other_active = conn.execute(
            "SELECT COUNT(*) FROM users WHERE area_url=? AND active=1 AND token!=?",
            (area_url, token),
        ).fetchone()[0]

    threading.Thread(
        target=_notify_existing_slots,
        args=(token, area_url, target_dt, other_active == 0),
        daemon=True,
    ).start()

    return jsonify({"token": token})


@bp.route("/registration/<token>")
def registration(token: str):
    with get_db() as conn:
        user = conn.execute(
            "SELECT area_url, target_date, clinics FROM users WHERE token=? AND active=1",
            (token,),
        ).fetchone()
    if not user:
        return jsonify({"error": "not found"}), 404
    area_name = next(
        (k for k, v in AREAS.items() if v == user["area_url"]), user["area_url"]
    )
    with get_db() as conn:
        telegram_linked = bool(
            conn.execute(
                "SELECT 1 FROM telegram_subscribers WHERE token=?", (token,)
            ).fetchone()
        )
        push_row = conn.execute(
            "SELECT push_subscription FROM users WHERE token=? AND active=1", (token,)
        ).fetchone()
        push_subscribed = bool(push_row and push_row["push_subscription"])
    clinics_set = parse_clinics(user["clinics"])
    return jsonify(
        {
            "area_name": area_name,
            "target_date": user["target_date"],
            "telegram_linked": telegram_linked,
            "push_subscribed": push_subscribed,
            "clinics": sorted(clinics_set) if clinics_set else None,
        }
    )


@bp.route("/status")
def status():
    """Admin view: one row per watched source with poll health, plus all tracked slots."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT u.area_url AS url, COUNT(*) AS subscribers,
                      m.last_scraped_at, m.last_attempt_at, m.last_error,
                      COALESCE(m.consecutive_failures, 0) AS failures, m.last_duration_ms,
                      (SELECT COUNT(*) FROM active_slots s WHERE s.url = u.area_url) AS slots
               FROM users u LEFT JOIN area_meta m ON m.url = u.area_url
               WHERE u.active = 1
               GROUP BY u.area_url"""
        ).fetchall()
        slots = conn.execute(
            """SELECT url, slot_date, slot_time, clinic, first_seen_at, seen_at
               FROM active_slots
               ORDER BY slot_date, slot_time"""
        ).fetchall()
    names = {url: name for name, url in AREAS.items()}
    now = datetime.now(UTC)
    sources = sorted(
        (
            {
                **dict(r),
                "name": names.get(r["url"], r["url"]),
                "phase": poll_phase(r["url"]),
                "last_ok_ago": _seconds_since(r["last_scraped_at"], now),
            }
            for r in rows
        ),
        key=lambda s: (-s["failures"], s["phase"]),
    )
    return render_template(
        "status.html",
        sources=sources,
        slots=[{**dict(s), "name": names.get(s["url"], s["url"])} for s in slots],
        check_every=CHECK_EVERY,
        failing=sum(1 for s in sources if s["failures"]),
    )


def _seconds_since(iso: str | None, now: datetime) -> int | None:
    return int((now - datetime.fromisoformat(iso)).total_seconds()) if iso else None


@bp.route("/slots/<token>")
def slots(token: str):
    with get_db() as conn:
        user = conn.execute(
            "SELECT area_url, target_date, clinics FROM users WHERE token=? AND active=1",
            (token,),
        ).fetchone()
        if not user:
            return jsonify({"slots": [], "last_scraped_at": None})
        rows = conn.execute(
            """SELECT slot_date, slot_time, clinic, booking_url, url as area_url
               FROM active_slots
               WHERE url=? AND slot_date <= ?
               ORDER BY slot_date, slot_time""",
            (user["area_url"], user["target_date"]),
        ).fetchall()
        meta = conn.execute(
            "SELECT last_scraped_at FROM area_meta WHERE url=?",
            (user["area_url"],),
        ).fetchone()
        telegram_linked = bool(
            conn.execute(
                "SELECT 1 FROM telegram_subscribers WHERE token=?", (token,)
            ).fetchone()
        )
    clinics_set = parse_clinics(user["clinics"])
    matching = [
        dict(r) for r in rows if clinics_set is None or r["clinic"] in clinics_set
    ]
    return jsonify(
        {
            "slots": matching,
            "last_scraped_at": meta["last_scraped_at"] if meta else None,
            "telegram_linked": telegram_linked,
        }
    )


@bp.route("/push/subscribe", methods=["POST"])
def push_subscribe():
    data = request.get_json(silent=True) or {}
    token = data.get("token")
    subscription = data.get("subscription")
    if not token or not subscription:
        return jsonify({"error": "missing fields"}), 400
    with get_db() as conn:
        user = conn.execute(
            "SELECT id FROM users WHERE token=? AND active=1", (token,)
        ).fetchone()
        if not user:
            return jsonify({"error": "not found"}), 404
        conn.execute(
            "UPDATE users SET push_subscription=? WHERE token=?",
            (json.dumps(subscription), token),
        )
    return jsonify({"ok": True})


@bp.route("/unsubscribe/<token>", methods=["GET", "POST"])
def unsubscribe(token: str):
    with get_db() as conn:
        user = conn.execute(
            "SELECT area_url, target_date FROM users WHERE token=? AND active=1",
            (token,),
        ).fetchone()

    if not user:
        return render_template("unsubscribe.html", done=True, not_found=True)

    area_name = next(
        (k for k, v in AREAS.items() if v == user["area_url"]), user["area_url"]
    )

    if request.method == "POST":
        with get_db() as conn:
            subscribers = [
                r["chat_id"]
                for r in conn.execute(
                    "SELECT chat_id FROM telegram_subscribers WHERE token=?", (token,)
                ).fetchall()
            ]
            conn.execute("DELETE FROM telegram_subscribers WHERE token=?", (token,))
            conn.execute(
                "UPDATE users SET active=0, push_subscription=NULL WHERE token=?",
                (token,),
            )
            remaining = conn.execute(
                "SELECT COUNT(*) FROM users WHERE area_url=? AND active=1",
                (user["area_url"],),
            ).fetchone()[0]
            if remaining == 0:
                conn.execute(
                    "DELETE FROM active_slots WHERE url=?", (user["area_url"],)
                )
        from datetime import datetime as _dt

        target_friendly = (
            _dt.strptime(user["target_date"], "%Y-%m-%d")
            .replace(tzinfo=UTC)
            .strftime("%-d %B %Y")
        )
        for chat_id in subscribers:
            send_telegram(
                chat_id,
                f"👋 You've been unsubscribed from SwiftQueue alerts for <b>{area_name}</b>"
                f" (slots on or before {target_friendly}).",
            )
        if request.accept_mimetypes.accept_json:
            return jsonify({"ok": True})
        return render_template("unsubscribe.html", done=True)

    return render_template(
        "unsubscribe.html",
        token=token,
        done=False,
        area_name=area_name,
        target_date=user["target_date"],
    )


def _notify_existing_slots(
    token: str, area_url: str, target_dt: datetime, scrape_now: bool
) -> None:
    try:
        if scrape_now:
            slots = fetch_slots(area_url)
            now = datetime.now(UTC).isoformat()
            rows = []
            with get_db() as conn:
                for dt, slot_time, clinic, booking_url in slots:
                    slot_date = dt.strftime("%Y-%m-%d")
                    conn.execute(
                        """INSERT OR IGNORE INTO active_slots
                           (url, slot_date, slot_time, clinic, booking_url, first_seen_at, seen_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (area_url, slot_date, slot_time, clinic, booking_url, now, now),
                    )
                    rows.append(
                        {
                            "slot_date": slot_date,
                            "slot_time": slot_time,
                            "clinic": clinic,
                        }
                    )
                conn.execute(
                    """INSERT INTO area_meta (url, last_scraped_at) VALUES (?,?)
                       ON CONFLICT(url) DO UPDATE SET last_scraped_at=excluded.last_scraped_at""",
                    (area_url, now),
                )
            log.info("Immediate scrape for %s found %d slot(s)", area_url, len(rows))
        else:
            with get_db() as conn:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT slot_date, slot_time, clinic FROM active_slots WHERE url=?",
                        (area_url,),
                    ).fetchall()
                ]

    except Exception as e:  # noqa: BLE001 — background thread, must never crash silently
        log.warning("_notify_existing_slots error: %s", redact_token(e))
