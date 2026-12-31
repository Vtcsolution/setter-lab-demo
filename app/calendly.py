"""The calendar the setter books on during the call.

With a Calendly token (filled in on the page): real open times from the client's Calendly event, and a real booking
through Calendly's scheduling API, so Calendly sends its own invite and the client's own automations run.
Without a token: a sample calendar (weekdays 9:00 to 17:00 in the caller's time zone), so the demo works at once.
"""

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from . import lab_store

API = "https://api.calendly.com"
TIMEOUT = 20
_cache: dict = {}
_lock = threading.Lock()

ZONES = {   # what people say on the phone -> the time zone
    "eastern": "America/New_York", "est": "America/New_York", "edt": "America/New_York", "et": "America/New_York",
    "central": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago", "ct": "America/Chicago",
    "mountain": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver", "mt": "America/Denver", "arizona": "America/Phoenix",
    "pacific": "America/Los_Angeles", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
    "alaska": "America/Anchorage", "hawaii": "Pacific/Honolulu",
}


class CalendarError(RuntimeError):
    pass


def zone(name: str) -> ZoneInfo:
    raw = (name or "").strip()
    key = re.sub(r"[^a-z]", " ", raw.lower()).split()
    for word in key:
        if word in ZONES:
            return ZoneInfo(ZONES[word])
    try:
        return ZoneInfo(raw)
    except Exception:  # noqa: BLE001
        return ZoneInfo(lab_store.details()["timezone"] or "America/Chicago")


def spoken(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    return local.strftime("%A %B %d, ") + local.strftime("%I:%M %p").lstrip("0")


def _day_window(day: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """From now (or the start of the asked day) to the end of that day, or the next 7 days when no day is given."""
    now = datetime.now(timezone.utc) + timedelta(minutes=10)
    text = (day or "").strip().lower()
    today = datetime.now(tz).date()
    target = None
    if text in ("today", "now"):
        target = today
    elif text == "tomorrow":
        target = today + timedelta(days=1)
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        target = datetime.strptime(text, "%Y-%m-%d").date()
    else:
        names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for i, n in enumerate(names):
            if n in text:
                ahead = (i - today.weekday()) % 7
                target = today + timedelta(days=ahead)
    if target is None:
        return now, now + timedelta(days=6, hours=23)
    start = datetime.combine(target, datetime.min.time(), tz).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    return max(start, now), end


# ------------------------------------------------------------------ the sample calendar

def _sample_slots(start: datetime, end: datetime, tz: ZoneInfo) -> list[datetime]:
    taken = {b.get("start_time") for b in lab_store.bookings()}
    out, t = [], start.astimezone(tz).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while t < end and len(out) < 40:
        if t.weekday() < 5 and 9 <= t.hour < 17:
            iso = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if iso not in taken:
                out.append(t.astimezone(timezone.utc))
        t += timedelta(minutes=30)
    return out


# ------------------------------------------------------------------ Calendly

def _call(method: str, path: str, token: str, body: dict | None = None, params: dict | None = None) -> dict:
    try:
        r = httpx.request(method, path if path.startswith("http") else API + path, headers={"Authorization": f"Bearer {token}"},
                          json=body, params=params, timeout=TIMEOUT)
    except httpx.HTTPError:
        raise CalendarError("Calendly could not be reached.") from None
    if r.status_code in (401, 403):
        raise CalendarError("Calendly refused the token. Make a new Personal Access Token in Calendly and save it on the page.")
    if r.status_code >= 400:
        try:
            msg = r.json().get("message") or r.json().get("title") or r.text[:200]
        except ValueError:
            msg = r.text[:200]
        raise CalendarError(f"Calendly said: {msg}")
    return r.json() if r.content else {}


def event_type(token: str, link: str) -> dict:
    """The Calendly event the setter books: the one whose link was filled in, else the first active one."""
    mark = (token[-6:], link)
    with _lock:
        if _cache.get("mark") == mark and time.time() - _cache.get("at", 0) < 600:
            return _cache["event"]
    me = _call("GET", "/users/me", token)["resource"]
    rows = _call("GET", "/event_types", token, params={"user": me["uri"], "count": 100, "active": "true"}).get("collection", [])
    if not rows:
        raise CalendarError("No active event type in this Calendly account.")
    want = re.sub(r"^https?://", "", (link or "").strip().rstrip("/").lower())
    chosen = next((e for e in rows if want and re.sub(r"^https?://", "", e.get("scheduling_url", "").lower().rstrip("/")) == want), None)
    chosen = chosen or rows[0]
    with _lock:
        _cache.update({"mark": mark, "at": time.time(), "event": chosen})
    return chosen


def available(day: str = "", tz_name: str = "") -> str:
    """The open times, said the way the setter can read them, with the exact start time to book each one."""
    d = lab_store.details()
    tz = zone(tz_name or d["timezone"])
    start, end = _day_window(day, tz)
    if not d["calendly_token"]:
        slots = _sample_slots(start, end, tz)
        source = "sample calendar"
    else:
        ev = event_type(d["calendly_token"], d["calendly_link"])
        rows = _call("GET", "/event_type_available_times", d["calendly_token"], params={
            "event_type": ev["uri"], "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": min(end, start + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")}).get("collection", [])
        slots = [datetime.fromisoformat(r["start_time"].replace("Z", "+00:00")) for r in rows if r.get("status") == "available"][:40]
        source = "Calendly"
    if not slots:
        return f"No open times then ({source}). Ask about another day."
    lines = [f"- {spoken(s, tz)} -> start_time {s.strftime('%Y-%m-%dT%H:%M:%SZ')}" for s in slots[:12]]
    return (f"Open times in {tz.key} ({source}). Offer the earliest two that fit what they said, in their time zone. "
            "To book, pass the exact start_time.\n" + "\n".join(lines))


def book(start_time: str, name: str, email: str, tz_name: str = "", company: str = "", notes: str = "") -> str:
    d = lab_store.details()
    tz = zone(tz_name or d["timezone"])
    try:
        when = datetime.fromisoformat(start_time.strip().replace("Z", "+00:00"))
    except ValueError:
        return "That start_time is not valid. Check the open times again and pass one exactly as listed."
    if when.tzinfo is None:
        when = when.replace(tzinfo=tz)
    email = (email or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "The email does not look right. Ask for it again, read it back and confirm."
    iso = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {"start_time": iso, "when": spoken(when, tz) + f" ({tz.key})", "name": (name or "").strip()[:80], "email": email[:120],
           "company": (company or "").strip()[:80], "notes": (notes or "").strip()[:300]}
    if not d["calendly_token"]:
        if iso in {b.get("start_time") for b in lab_store.bookings()}:
            return "That time was just taken. Check the open times again."
        lab_store.add_booking({**row, "source": "sample calendar"})
        return f"Booked on the sample calendar: {row['when']} for {row['name']} ({email}). In the live version Calendly sends the invite."
    ev = event_type(d["calendly_token"], d["calendly_link"])
    body = {"event_type": ev["uri"], "start_time": iso, "invitee": {"name": row["name"] or "Guest", "email": email, "timezone": tz.key}}
    kinds = [loc.get("kind") for loc in (ev.get("locations") or []) if isinstance(loc, dict) and loc.get("kind")]
    if kinds:
        body["location"] = {"kind": kinds[0]}
    try:
        made = _call("POST", "/invitees", d["calendly_token"], body)
    except CalendarError as e:
        return f"The booking did not go through: {e} Offer another time, or say the invite will be sent by the team."
    lab_store.add_booking({**row, "source": "Calendly", "event": ((made.get("resource") or {}).get("event") or "")[:200]})
    return f"Booked in Calendly: {row['when']} for {row['name']} ({email}). Calendly is sending the invite now."
