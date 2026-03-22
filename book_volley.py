#!/usr/bin/env python3
"""
MonClub volleyball session auto-booker.

Fill in the CONFIG section below, then run:
    python3 book_volley.py

For cron (e.g. every Monday at 08:00):
    0 8 * * 1 /usr/bin/python3 /home/ninou/Documents/Dev/Scripts/ReverseMonClub/book_volley.py
"""

import sys
import time
import json
import logging
import requests
from datetime import datetime

# ---------------------------------------------------------------------------
# CONFIG – fill these in after capturing traffic with mitmproxy
# ---------------------------------------------------------------------------

EMAIL = "your@email.com"
PASSWORD = "yourpassword"

# The customId of your club (captured from GET /coaches?customId=... or /nearfilters)
CUSTOM_ID = "FILL_ME"

# Target session: filter by activity name, coach, or weekday+time
# These are matched case-insensitively against what the API returns.
# Leave as None to skip that filter.
TARGET_ACTIVITY = "volleyball"   # e.g. "volleyball", "volley"
TARGET_WEEKDAY  = None           # e.g. "monday", "tuesday" (None = any)
TARGET_TIME     = None           # e.g. "19:00" (None = any)

# How long to keep retrying when the slot isn't open yet (seconds)
RETRY_DURATION  = 300   # 5 minutes
RETRY_INTERVAL  = 5     # poll every 5 s

# Desktop notification on result (requires `notify-send`)
NOTIFY = True

# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

BASE_URL = "https://datis6p17flf3.cloudfront.net"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def notify(title: str, body: str) -> None:
    if not NOTIFY:
        return
    import subprocess
    try:
        subprocess.run(["notify-send", title, body], check=False)
    except FileNotFoundError:
        pass


class MonClubClient:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept":       "application/json",
            "User-Agent":   "eu.teamr.custom/3.6.0",
        })
        self.token: str | None = None
        self.user_id: str | None = None
        self.membership_id: str | None = None

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def authenticate(self) -> None:
        log.info("Authenticating…")
        resp = self.session.post(
            f"{BASE_URL}/users/custom/authenticate/email/v2",
            params={"withCoachAuthentication": "true"},
            json={"email": EMAIL, "password": PASSWORD},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        # Exact field names depend on what you capture with mitmproxy –
        # update these if your capture shows different keys.
        self.token   = data.get("token") or data.get("accessToken") or data.get("jwt")
        self.user_id = (
            data.get("userId")
            or data.get("id")
            or data.get("user", {}).get("id")
        )

        if not self.token:
            raise RuntimeError(f"Auth succeeded but no token found in response: {data}")

        self.session.headers.update({
            "Authorization": f"Bearer {self.token}",
            "csrf-token":    self.token,
        })
        log.info("Authenticated. userId=%s", self.user_id)

    # ------------------------------------------------------------------
    # Memberships
    # ------------------------------------------------------------------

    def fetch_membership(self) -> None:
        log.info("Fetching membership…")
        resp = self.session.get(
            f"{BASE_URL}/users/custom/v2/memberships",
            params={"showMembershipsWithLimitedSeasons": "true"},
            timeout=15,
        )
        resp.raise_for_status()
        memberships = resp.json()
        if isinstance(memberships, dict):
            memberships = memberships.get("memberships") or memberships.get("data") or []

        if not memberships:
            raise RuntimeError("No memberships found – check your account.")

        # Pick the first active one (update logic if you have several)
        first = memberships[0]
        self.membership_id = first.get("id") or first.get("membershipId")
        log.info("Using membershipId=%s", self.membership_id)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[dict]:
        resp = self.session.get(
            f"{BASE_URL}/sessions",
            params={"temporality": "future", "customId": CUSTOM_ID},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            data = data.get("sessions") or data.get("data") or []
        return data

    def find_target_session(self) -> dict | None:
        sessions = self.list_sessions()
        log.info("Total future sessions: %d", len(sessions))

        for s in sessions:
            # Try common field names; adjust after capturing real traffic.
            activity = (
                s.get("activityName") or s.get("activity", {}).get("name") or ""
            ).lower()
            slot_date = s.get("startDate") or s.get("date") or s.get("slotDate") or ""
            slot_time = s.get("startTime") or s.get("time") or str(slot_date)

            if TARGET_ACTIVITY and TARGET_ACTIVITY.lower() not in activity:
                continue

            if TARGET_WEEKDAY:
                try:
                    dt = datetime.fromisoformat(slot_date.replace("Z", "+00:00"))
                    if dt.strftime("%A").lower() != TARGET_WEEKDAY.lower():
                        continue
                except Exception:
                    pass

            if TARGET_TIME and TARGET_TIME not in str(slot_time):
                continue

            return s

        return None

    # ------------------------------------------------------------------
    # Booking
    # ------------------------------------------------------------------

    def book_session(self, session: dict) -> dict:
        slot_id = (
            session.get("slotId")
            or session.get("id")
            or session.get("sessionId")
        )
        log.info("Booking slotId=%s …", slot_id)

        payload: dict = {
            "slotId":       slot_id,
            "membershipId": self.membership_id,
        }
        if self.user_id:
            payload["userId"] = self.user_id

        resp = self.session.post(
            f"{BASE_URL}/sessions/book/licenseeFromClubV2",
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def run(self) -> None:
        self.authenticate()
        self.fetch_membership()

        deadline = time.time() + RETRY_DURATION
        attempt  = 0

        while True:
            attempt += 1
            log.info("Attempt %d – searching for target session…", attempt)

            target = self.find_target_session()

            if target is None:
                if time.time() >= deadline:
                    msg = "Session not found after retries. Giving up."
                    log.error(msg)
                    notify("MonClub – FAILED", msg)
                    sys.exit(1)
                log.info("Session not available yet. Retrying in %ds…", RETRY_INTERVAL)
                time.sleep(RETRY_INTERVAL)
                continue

            log.info(
                "Found session: %s",
                json.dumps(target, ensure_ascii=False, indent=2),
            )

            try:
                result = self.book_session(target)
                msg = f"Booking confirmed! {json.dumps(result, ensure_ascii=False)}"
                log.info(msg)
                notify("MonClub – Booked!", "Volleyball session confirmed.")
                sys.exit(0)
            except requests.HTTPError as exc:
                body = ""
                try:
                    body = exc.response.text
                except Exception:
                    pass
                # 409 = already booked, session full, or not yet open
                if exc.response is not None and exc.response.status_code == 409:
                    log.warning("409 – slot may not be open yet (%s). Retrying…", body)
                    if time.time() >= deadline:
                        notify("MonClub – FAILED", "Booking window expired.")
                        sys.exit(1)
                    time.sleep(RETRY_INTERVAL)
                else:
                    log.error("Booking failed: %s – %s", exc, body)
                    notify("MonClub – ERROR", str(exc))
                    sys.exit(1)


if __name__ == "__main__":
    MonClubClient().run()
