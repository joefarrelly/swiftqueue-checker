"""Background checker — polls SwiftQueue URLs and dispatches notifications."""

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import requests

from app.areas import AREAS
from app.db import get_db, init_db, parse_clinics
from app.notifications import (
    edit_telegram_message,
    redact_token,
    send_push,
    send_telegram,
)
from app.polling import CHECK_EVERY, next_poll_at, service_paused, throttle_pause
from app.scraper import fetch_slots

log = logging.getLogger(__name__)

_TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
_ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")
_SCRAPE_FAIL_THRESHOLD = 3
_LINK_NOT_FOUND_TEXT = (
    "⚠️ This link has expired or isn't valid any more — the subscription may have "
    "ended or been cancelled. Please register again on the website and use the new "
    "Telegram link."
)


def _short(token: str) -> str:
    """First few characters of a subscription token, for logs.

    Full tokens grant control of a subscription (unsubscribe, Telegram linking), so they
    must never be written to logs in full.
    """
    return f"{token[:6]}…"


# ── DB helpers ────────────────────────────────────────────────────────────────


def _load_previous_slots() -> dict[str, set[tuple[str, str, str]]]:
    previous: dict[str, set[tuple[str, str, str]]] = {}
    with get_db() as conn:
        rows = conn.execute(
            "SELECT url, slot_date, slot_time, clinic FROM active_slots"
        ).fetchall()
    for row in rows:
        url = row["url"]
        if url not in previous:
            previous[url] = set()
        previous[url].add((row["slot_date"], row["slot_time"], row["clinic"]))
    return previous


def _get_watched_urls() -> list[str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT area_url FROM users WHERE active=1"
        ).fetchall()
    return [row["area_url"] for row in rows]


def _get_users_for_slot(url: str, slot_date: str, clinic: str) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM users WHERE area_url=? AND target_date>=? AND active=1",
            (url, slot_date),
        ).fetchall()
    users = [dict(row) for row in rows]
    return [
        u for u in users if (c := parse_clinics(u["clinics"])) is None or clinic in c
    ]


def _telegram_message_text(body: str, url: str) -> str:
    return f'🗓 <b>SwiftQueue slot available!</b>\n\n{body}\n\n<a href="{url}">Book now →</a>'


def _telegram_gone_text(body: str) -> str:
    return f"❌ <b>Slot no longer available</b>\n\n<s>{body}</s>"


def _store_telegram_message(
    token: str,
    chat_id: str,
    message_id: int,
    url: str,
    slot_date: str,
    slot_time: str,
    clinic: str,
) -> None:
    with get_db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO telegram_messages
               (token, chat_id, message_id, area_url, slot_date, slot_time, clinic)
               VALUES (?,?,?,?,?,?,?)""",
            (token, chat_id, message_id, url, slot_date, slot_time, clinic),
        )


# ── Subscription expiry ───────────────────────────────────────────────────────


def _expire_stale_subscriptions() -> None:
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    notifications: list[tuple[str, str]] = []
    with get_db() as conn:
        expired = conn.execute(
            "SELECT token, area_url, target_date FROM users WHERE active=1 AND target_date < ?",
            (today,),
        ).fetchall()
        if not expired:
            return
        for user in expired:
            token = user["token"]
            area_name = next(
                (k for k, v in AREAS.items() if v == user["area_url"]),
                user["area_url"],
            )
            target_friendly = (
                datetime.strptime(user["target_date"], "%Y-%m-%d")
                .replace(tzinfo=UTC)
                .strftime("%-d %B %Y")
            )
            subscribers = conn.execute(
                "SELECT chat_id FROM telegram_subscribers WHERE token=?",
                (token,),
            ).fetchall()
            conn.execute("UPDATE users SET active=0 WHERE token=?", (token,))
            conn.execute("DELETE FROM telegram_subscribers WHERE token=?", (token,))
            conn.execute("DELETE FROM telegram_messages WHERE token=?", (token,))
            log.info(
                "Expired subscription %s (target date %s passed)",
                _short(token),
                user["target_date"],
            )
            msg = (
                f"⏰ Your target date of {target_friendly} for <b>{area_name}</b> has passed, "
                f"so we've stopped watching for slots.\n\n"
                f"Visit the website if you'd like to register for a new date."
            )
            for sub in subscribers:
                notifications.append((sub["chat_id"], msg))
    for chat_id, msg in notifications:
        send_telegram(chat_id, msg)


def _prune_stale_slots(previous: dict[str, set[tuple[str, str, str]]]) -> None:
    """Drop slots that can no longer matter, from the DB and from the checker's memory.

    Removes slots dated before today and slots for URLs nobody actively watches. Each DB
    delete is one statement with a subquery, so a sign-up landing mid-prune can't lose the
    slots its immediate scrape just seeded. Forgetting unwatched URLs in `previous` makes a
    later re-subscribe reload that URL's state from the DB instead of diffing against a
    stale in-memory set (which would re-announce every current slot as new).
    """
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    with get_db() as conn:
        past = conn.execute(
            "DELETE FROM active_slots WHERE slot_date < ?", (today,)
        ).rowcount
        conn.execute("DELETE FROM telegram_messages WHERE slot_date < ?", (today,))
        unwatched = conn.execute(
            """DELETE FROM active_slots
               WHERE url NOT IN (SELECT area_url FROM users WHERE active=1)"""
        ).rowcount
        watched = {
            r["area_url"]
            for r in conn.execute("SELECT DISTINCT area_url FROM users WHERE active=1")
        }
    for url in previous.keys() - watched:
        del previous[url]
    for url, slots in previous.items():
        previous[url] = {slot for slot in slots if slot[0] >= today}
    if past or unwatched:
        log.info(
            "Pruned %d past slot(s) and %d slot(s) nobody watches", past, unwatched
        )


# ── Poll ──────────────────────────────────────────────────────────────────────


def _poll_url(url: str, previous: dict[str, set[tuple[str, str, str]]]) -> None:
    """Scrape `url`, diff against `previous`, notify users, and persist slot state."""
    slots = fetch_slots(url)
    current = {(dt.strftime("%Y-%m-%d"), t, c) for dt, t, c, _u in slots}
    booking_urls = {(dt.strftime("%Y-%m-%d"), t, c): _u for dt, t, c, _u in slots}
    if url not in previous:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT slot_date, slot_time, clinic FROM active_slots WHERE url=?",
                (url,),
            ).fetchall()
        previous[url] = {(r["slot_date"], r["slot_time"], r["clinic"]) for r in rows}
    prev = previous[url]
    new_slots = current - prev
    gone_slots = prev - current
    now = datetime.now(UTC).isoformat()

    for slot_date, slot_time, clinic in sorted(new_slots):
        users = _get_users_for_slot(url, slot_date, clinic)
        if not users:
            continue
        dt_display = (
            datetime.strptime(slot_date, "%Y-%m-%d")
            .replace(tzinfo=UTC)
            .strftime("%d %b %Y")
        )
        body = f"{dt_display} at {slot_time} — {clinic}"
        log.info("New slot: %s @ %s — notifying %d user(s)", body, url, len(users))
        for user in users:
            with get_db() as conn:
                subscribers = conn.execute(
                    "SELECT chat_id FROM telegram_subscribers WHERE token=?",
                    (user["token"],),
                ).fetchall()
            booking_url = booking_urls.get((slot_date, slot_time, clinic), url)
            for sub in subscribers:
                msg_id = send_telegram(
                    sub["chat_id"], _telegram_message_text(body, booking_url)
                )
                if msg_id:
                    log.info(
                        "Telegram alert sent to chat %s (sub %s): %s",
                        sub["chat_id"],
                        _short(user["token"]),
                        body,
                    )
                    _store_telegram_message(
                        user["token"],
                        sub["chat_id"],
                        msg_id,
                        url,
                        slot_date,
                        slot_time,
                        clinic,
                    )
            if user.get("push_subscription"):
                still_active = send_push(
                    user["push_subscription"],
                    "SwiftQueue slot available!",
                    body,
                    booking_url,
                )
                log.info(
                    "Push alert %s (sub %s): %s",
                    "sent"
                    if still_active
                    else "rejected — subscription expired, removing",
                    _short(user["token"]),
                    body,
                )
                if not still_active:
                    with get_db() as conn:
                        conn.execute(
                            "UPDATE users SET push_subscription=NULL WHERE token=?",
                            (user["token"],),
                        )

    with get_db() as conn:
        for slot_date, slot_time, clinic in new_slots:
            conn.execute(
                """INSERT OR IGNORE INTO active_slots
                   (url, slot_date, slot_time, clinic, booking_url, first_seen_at, seen_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    url,
                    slot_date,
                    slot_time,
                    clinic,
                    booking_urls.get((slot_date, slot_time, clinic), ""),
                    now,
                    now,
                ),
            )
        for slot_date, slot_time, clinic in current & prev:
            conn.execute(
                """UPDATE active_slots SET seen_at=?, booking_url=?
                   WHERE url=? AND slot_date=? AND slot_time=? AND clinic=?""",
                (
                    now,
                    booking_urls.get((slot_date, slot_time, clinic), ""),
                    url,
                    slot_date,
                    slot_time,
                    clinic,
                ),
            )
        for slot_date, slot_time, clinic in gone_slots:
            conn.execute(
                """DELETE FROM active_slots
                   WHERE url=? AND slot_date=? AND slot_time=? AND clinic=?""",
                (url, slot_date, slot_time, clinic),
            )
            msgs = conn.execute(
                """SELECT chat_id, message_id FROM telegram_messages
                   WHERE area_url=? AND slot_date=? AND slot_time=? AND clinic=?""",
                (url, slot_date, slot_time, clinic),
            ).fetchall()
            dt_display = (
                datetime.strptime(slot_date, "%Y-%m-%d")
                .replace(tzinfo=UTC)
                .strftime("%d %b %Y")
            )
            gone_body = f"{dt_display} at {slot_time} — {clinic}"
            for msg in msgs:
                edit_telegram_message(
                    msg["chat_id"],
                    msg["message_id"],
                    _telegram_gone_text(gone_body),
                )
                log.info(
                    "Telegram alert marked gone in chat %s: %s",
                    msg["chat_id"],
                    gone_body,
                )
            conn.execute(
                """DELETE FROM telegram_messages
                   WHERE area_url=? AND slot_date=? AND slot_time=? AND clinic=?""",
                (url, slot_date, slot_time, clinic),
            )

    previous[url] = current


def _record_poll_success(url: str, duration_ms: int) -> None:
    now = datetime.now(UTC).isoformat()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO area_meta
                   (url, last_scraped_at, last_attempt_at, last_error,
                    consecutive_failures, last_duration_ms)
               VALUES (?,?,?,NULL,0,?)
               ON CONFLICT(url) DO UPDATE SET
                   last_scraped_at=excluded.last_scraped_at,
                   last_attempt_at=excluded.last_attempt_at,
                   last_error=NULL,
                   consecutive_failures=0,
                   last_duration_ms=excluded.last_duration_ms""",
            (url, now, now, duration_ms),
        )


def _record_poll_failure(url: str, duration_ms: int, error: str) -> int:
    """Persist a failed poll and return the URL's consecutive failure count."""
    now = datetime.now(UTC).isoformat()
    with get_db() as conn:
        row = conn.execute(
            """INSERT INTO area_meta
                   (url, last_attempt_at, last_error, consecutive_failures, last_duration_ms)
               VALUES (?,?,?,1,?)
               ON CONFLICT(url) DO UPDATE SET
                   last_attempt_at=excluded.last_attempt_at,
                   last_error=excluded.last_error,
                   consecutive_failures=consecutive_failures + 1,
                   last_duration_ms=excluded.last_duration_ms
               RETURNING consecutive_failures""",
            (url, now, error[:500], duration_ms),
        ).fetchone()
    return row["consecutive_failures"]


def _is_throttled(error: Exception) -> bool:
    response = getattr(error, "response", None)
    return response is not None and response.status_code in (403, 429)


def _poll_and_record(url: str, previous: dict[str, set[tuple[str, str, str]]]) -> bool:
    """Poll `url`, record its health in area_meta, and alert the admin on repeated failure.

    Returns:
        True if SwiftQueue throttled us (HTTP 403/429), so the caller can back off.
    """
    started = time.monotonic()
    try:
        _poll_url(url, previous)
    except Exception as e:  # noqa: BLE001 — background poll loop, must never crash silently
        duration_ms = int((time.monotonic() - started) * 1000)
        log.warning("Poll error for %s: %s", url, e)
        failures = _record_poll_failure(url, duration_ms, f"{type(e).__name__}: {e}")
        if failures == _SCRAPE_FAIL_THRESHOLD and _ADMIN_CHAT_ID:
            send_telegram(
                _ADMIN_CHAT_ID,
                f"⚠️ <b>Scrape failing</b>\n\n{url}\n\n"
                f"has failed {_SCRAPE_FAIL_THRESHOLD} times in a row.\n\n{e}",
            )
        return _is_throttled(e)
    _record_poll_success(url, int((time.monotonic() - started) * 1000))
    return False


# ── Telegram helpers ─────────────────────────────────────────────────────────


def _send_current_slots_to_telegram(token: str, chat_id: str) -> None:
    """Send all currently available matching slots to a newly linked Telegram account."""
    try:
        with get_db() as conn:
            user = conn.execute(
                "SELECT area_url, target_date, clinics FROM users WHERE token=? AND active=1",
                (token,),
            ).fetchone()
            if not user:
                return
            slots = conn.execute(
                """SELECT slot_date, slot_time, clinic, booking_url FROM active_slots
                   WHERE url=? AND slot_date <= ?
                   ORDER BY slot_date, slot_time""",
                (user["area_url"], user["target_date"]),
            ).fetchall()
        clinics = parse_clinics(user["clinics"])
        if clinics is not None:
            slots = [s for s in slots if s["clinic"] in clinics]
        log.info(
            "Sending %d existing slot(s) to newly linked chat %s (sub %s, target_date=%s): %s",
            len(slots),
            chat_id,
            _short(token),
            user["target_date"],
            [(s["slot_date"], s["slot_time"], s["clinic"]) for s in slots],
        )
        for slot in slots:
            dt_display = (
                datetime.strptime(slot["slot_date"], "%Y-%m-%d")
                .replace(tzinfo=UTC)
                .strftime("%d %b %Y")
            )
            body = f"{dt_display} at {slot['slot_time']} — {slot['clinic']}"
            booking_url = slot["booking_url"] or user["area_url"]
            msg_id = send_telegram(chat_id, _telegram_message_text(body, booking_url))
            if msg_id:
                _store_telegram_message(
                    token,
                    chat_id,
                    msg_id,
                    user["area_url"],
                    slot["slot_date"],
                    slot["slot_time"],
                    slot["clinic"],
                )
    except Exception as e:  # noqa: BLE001 — must never crash silently
        log.warning("_send_current_slots_to_telegram error: %s", redact_token(e))


# ── Telegram account-linking listener ────────────────────────────────────────


def _run_telegram_listener() -> None:
    """Handles /start <token> messages to link Telegram accounts.

    Starts from offset 0 so /start messages sent while the checker was down (deploys,
    restarts) are processed rather than skipped. Telegram only keeps updates that were
    never confirmed (for up to 24h), and each getUpdates call below confirms the previous
    batch via `offset`, so the backlog is exactly the messages that arrived during downtime.
    """
    offset = 0
    log.info("Telegram listener started for account linking.")
    while True:
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{_TELEGRAM_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=35,
            )
            for update in r.json().get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                text = msg.get("text", "")
                chat_id = str(msg.get("chat", {}).get("id", ""))
                if not chat_id:
                    continue
                if text.strip() == "/start":
                    send_telegram(
                        chat_id,
                        "⚠️ No token found. Please use the link from the SwiftQueue Checker website to link your account.",
                    )
                    continue
                if not text.startswith("/start "):
                    continue
                token = text.split(" ", 1)[1].strip()
                if not token:
                    send_telegram(
                        chat_id,
                        "⚠️ No token found. Please use the link from the SwiftQueue Checker website to link your account.",
                    )
                    continue
                log.info(
                    "Telegram /start from chat %s (token %s)", chat_id, _short(token)
                )
                with get_db() as conn:
                    user = conn.execute(
                        "SELECT area_url, target_date, clinics FROM users WHERE token=? AND active=1",
                        (token,),
                    ).fetchone()
                    if not user:
                        log.info(
                            "Telegram /start from chat %s: no active subscription for token %s",
                            chat_id,
                            _short(token),
                        )
                        send_telegram(chat_id, _LINK_NOT_FOUND_TEXT)
                        continue
                    existing = conn.execute(
                        "SELECT token FROM telegram_subscribers WHERE chat_id=?",
                        (chat_id,),
                    ).fetchall()
                    existing_tokens = {r["token"] for r in existing}
                    if existing_tokens == {token}:
                        already_linked = True
                        prev_area_name = None
                    elif token in existing_tokens:
                        # linked to this token plus others — clean up the others
                        already_linked = False
                        prev_area_name = None
                        prev_target_friendly = None
                        for old_token in existing_tokens - {token}:
                            conn.execute(
                                "DELETE FROM telegram_subscribers WHERE token=? AND chat_id=?",
                                (old_token, chat_id),
                            )
                    elif existing_tokens:
                        # linked to a different subscription — switch
                        already_linked = False
                        old_token = next(iter(existing_tokens))
                        old_user = conn.execute(
                            "SELECT area_url, target_date FROM users WHERE token=?",
                            (old_token,),
                        ).fetchone()
                        if old_user:
                            prev_area_name = next(
                                (
                                    k
                                    for k, v in AREAS.items()
                                    if v == old_user["area_url"]
                                ),
                                old_user["area_url"],
                            )
                            prev_target_friendly = (
                                datetime.strptime(old_user["target_date"], "%Y-%m-%d")
                                .replace(tzinfo=UTC)
                                .strftime("%-d %B %Y")
                            )
                        else:
                            prev_area_name = None
                            prev_target_friendly = None
                        conn.execute(
                            "DELETE FROM telegram_subscribers WHERE chat_id=?",
                            (chat_id,),
                        )
                    else:
                        already_linked = False
                        prev_area_name = None
                        prev_target_friendly = None
                    if not already_linked:
                        conn.execute(
                            "INSERT OR IGNORE INTO telegram_subscribers (token, chat_id) VALUES (?,?)",
                            (token, chat_id),
                        )
                area_name = next(
                    (k for k, v in AREAS.items() if v == user["area_url"]),
                    user["area_url"],
                )
                target_friendly = (
                    datetime.strptime(user["target_date"], "%Y-%m-%d")
                    .replace(tzinfo=UTC)
                    .strftime("%-d %B %Y")
                )
                clinics = parse_clinics(user["clinics"])
                clinic_suffix = (
                    f" ({len(clinics)} clinic{'' if len(clinics) == 1 else 's'} selected)"
                    if clinics
                    else ""
                )
                watching_text = (
                    f"You're watching <b>{area_name}</b>"
                    f" for slots on or before {target_friendly}{clinic_suffix}."
                )
                if already_linked:
                    send_telegram(chat_id, f"ℹ️ Already linked! {watching_text}")
                    continue
                log.info("Linked Telegram chat %s via token", chat_id)
                if prev_area_name:
                    prev_detail = (
                        f" for slots on or before {prev_target_friendly}"
                        if prev_target_friendly
                        else ""
                    )
                    send_telegram(
                        chat_id,
                        f"🔄 Switched! You were previously watching <b>{prev_area_name}</b>{prev_detail}.\n\n"
                        f"✅ {watching_text}",
                    )
                else:
                    send_telegram(chat_id, f"✅ Telegram linked! {watching_text}")
                _send_current_slots_to_telegram(token, chat_id)
        except Exception as e:  # noqa: BLE001 — background loop, must never crash silently
            log.warning("Telegram listener error: %s", redact_token(e))
            time.sleep(5)


# ── Entry point ───────────────────────────────────────────────────────────────


def _sync_schedule(next_due: dict[str, float], watched: set[str], now: float) -> None:
    """Add newly watched URLs at their next phase; drop URLs nobody watches any more."""
    for url in next_due.keys() - watched:
        del next_due[url]
    for url in watched - next_due.keys():
        next_due[url] = next_poll_at(url, now)


@dataclass
class _Throttle:
    """IP-wide backoff state: how many throttled polls in a row, and when polling resumes."""

    strikes: int = 0
    paused_until: float = 0.0


def _enter_backoff(throttle: _Throttle, url: str) -> None:
    throttle.strikes += 1
    pause = throttle_pause(throttle.strikes)
    throttle.paused_until = time.time() + pause
    log.warning(
        "Throttled by SwiftQueue on %s (strike %d) — pausing all polling for %ds",
        url,
        throttle.strikes,
        pause,
    )
    if throttle.strikes == 1 and _ADMIN_CHAT_ID:
        send_telegram(
            _ADMIN_CHAT_ID,
            f"🚫 <b>SwiftQueue is blocking us</b> (HTTP 403/429 on {url}).\n\n"
            "All polling is paused with backoff (2 → 30 min) until a request succeeds.",
        )


def _leave_backoff(throttle: _Throttle) -> None:
    log.info(
        "SwiftQueue unblocked after %d strike(s) — resuming polling", throttle.strikes
    )
    if _ADMIN_CHAT_ID:
        send_telegram(
            _ADMIN_CHAT_ID,
            f"✅ <b>SwiftQueue unblocked</b> after {throttle.strikes} throttled attempt(s). "
            "Polling has resumed.",
        )
    throttle.strikes = 0


def _poll_due(
    next_due: dict[str, float],
    previous: dict[str, set[tuple[str, str, str]]],
    now: float,
    throttle: _Throttle,
) -> None:
    """Poll every URL whose time has come, then book its next poll on the same phase.

    While paused by `throttle`, nothing is polled. A URL that missed its slot by more than a
    cycle (after a pause or a run of slow polls) is moved to its next phase instead of polled
    late, so resuming never bursts the backlog at SwiftQueue; the first URL to reach its phase
    acts as the probe. One throttled response pauses everything: blocks are per IP.
    """
    if now < throttle.paused_until:
        return
    due = sorted((at, url) for url, at in next_due.items() if at <= now)
    for at, url in due:
        if at < now - CHECK_EVERY:
            next_due[url] = next_poll_at(url, now)
            continue
        throttled = _poll_and_record(url, previous)
        next_due[url] = next_poll_at(url, time.time())
        if throttled:
            _enter_backoff(throttle, url)
            return
        if throttle.strikes:
            _leave_backoff(throttle)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)s  %(message)s",
        datefmt="%H:%M:%S",
    )

    from dotenv import load_dotenv

    load_dotenv()

    init_db()

    previous = _load_previous_slots()
    log.info(
        "Checker started — %d slot(s) loaded from DB as initial state.",
        sum(len(v) for v in previous.values()),
    )

    if _TELEGRAM_TOKEN:
        threading.Thread(
            target=_run_telegram_listener,
            daemon=True,
            name="telegram-listener",
        ).start()

    next_due: dict[str, float] = {}
    throttle = _Throttle()
    paused = service_paused()
    if paused:
        log.warning(
            "SERVICE_PAUSED is set — not polling SwiftQueue (expiry and Telegram still run)"
        )
    last_expiry = 0.0
    while True:
        now = time.time()
        if now - last_expiry >= CHECK_EVERY:
            _expire_stale_subscriptions()
            _prune_stale_slots(previous)
            last_expiry = now
        if not paused:
            _sync_schedule(next_due, set(_get_watched_urls()), now)
            _poll_due(next_due, previous, now, throttle)
        time.sleep(1)


if __name__ == "__main__":
    main()
