#!/usr/bin/env python3

import os
import sys
import time
import json
import logging
import requests
from datetime import datetime


def _load_dotenv() -> None:
    """Load .env file next to this script into os.environ (stdlib only)."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

EMAIL     = os.environ["EMAIL"]
PASSWORD  = os.environ["PASSWORD"]
CUSTOM_ID = os.environ["CUSTOM_ID"]

BASE_URL = os.environ["BASE_URL"]

# Session filter: type="free" targets "Jeu Libre" open sessions.
# TARGET_WEEKDAY / TARGET_TIME are matched client-side.
TARGET_TYPE    = os.environ.get("TARGET_TYPE", "free")
TARGET_WEEKDAY = os.environ.get("TARGET_WEEKDAY", "") or None   # e.g. "saturday"
TARGET_TIME    = os.environ.get("TARGET_TIME", "") or None      # e.g. "17H00" or "17:00"

RETRY_DURATION = int(os.environ.get("RETRY_DURATION", "300"))
RETRY_INTERVAL = int(os.environ.get("RETRY_INTERVAL", "5"))
NOTIFY         = os.environ.get("NOTIFY", "true").lower() not in ("0", "false", "no")

# ---------------------------------------------------------------------------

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
            "Content-Type":    "application/json",
            "Accept":          "application/json",
            "Accept-Language": "fr",
            "User-Agent":      "okhttp/4.12.0",
        })
        self.token:   str | None = None
        self.user_id: str | None = None

    # ------------------------------------------------------------------
    # Auth — two-step flow (confirmed from mitmproxy capture)
    # ------------------------------------------------------------------

    def authenticate(self) -> None:
        log.info("Step 1 – email probe…")
        r1 = self.session.post(
            f"{BASE_URL}/users/custom/authenticate/email/v2",
            params={"withCoachAuthentication": "true"},
            json={"email": EMAIL},
            timeout=15,
        )
        r1.raise_for_status()

        log.info("Step 2 – full authentication…")
        r2 = self.session.post(
            f"{BASE_URL}/users/custom/authenticate/v2",
            json={
                "credentials": {"email": EMAIL, "password": PASSWORD},
                "customId": CUSTOM_ID,
                "deviceInfo": {
                    "os":      "Android 16",
                    "model":   "Pixel 7a",
                    "brand":   "google",
                    "version": "3.6.0",
                },
                "coachAuthentication": False,
            },
            timeout=15,
        )
        r2.raise_for_status()
        data = r2.json()

        self.token   = data.get("token")
        self.user_id = data.get("userId") or data.get("user", {}).get("_id")

        if not self.token:
            raise RuntimeError(f"Auth succeeded but no token in response: {data}")

        # Raw JWT, no "Bearer" prefix — confirmed from captured headers
        self.session.headers.update({"authorization": self.token})
        log.info("Authenticated. userId=%s", self.user_id)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[dict]:
        """Return upcoming open sessions filtered by TARGET_TYPE."""
        resp = self.session.post(
            f"{BASE_URL}/nearfilters/type",
            params={"customId": CUSTOM_ID, "userId": self.user_id},
            json={
                "filters": {
                    "type":        TARGET_TYPE,
                    "price":       None,
                    "discipline":  None,
                    "date":        None,
                    "time":        None,
                    "level":       None,
                    "category":    None,
                    "pinnedSlots": None,
                    "categoryId":  None,
                    "group":       None,
                    "coordinates": None,
                },
                "coordinates": None,
                "customId": CUSTOM_ID,
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def find_target_session(self) -> dict | None:
        sessions = self.list_sessions()
        log.info("'%s' sessions available: %d", TARGET_TYPE, len(sessions))
        # For debugging: print all sessions before filtering
        #log.info(json.dumps(sessions, ensure_ascii=False, indent=2))
        #only want the date and time for each session to avoid logging too much info
        # try the first one
        for s in sessions:
            log.info("- %s at %s", s.get("sessionName"), s.get("date"))
            
        input("Press Enter to filter sessions by weekday/time…")

        for s in sessions:
            date_str = s.get("date", "")   # ISO e.g. "2026-03-28T16:00:00.000Z"
            time_str = s.get("time", "")   # e.g. "17H00"

            if TARGET_WEEKDAY:
                try:
                    dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                    if dt.strftime("%A").lower() != TARGET_WEEKDAY.lower():
                        continue
                except Exception:
                    pass

            if TARGET_TIME:
                # Accept both "hhHmm" and "hh:mm" formats
                needle = TARGET_TIME.upper().replace(":", "H")
                if needle not in time_str.upper():
                    continue

            return s

        return None

    # ------------------------------------------------------------------
    # Booking
    # ------------------------------------------------------------------

    def book_session(self, session: dict) -> dict:
        session_id = session.get("_id")
        log.info(
            "Booking '%s' (id=%s)…",
            session.get("sessionName", session_id),
            session_id,
        )
        # wait for user confirmation for testing:
        input("Press Enter to confirm booking…")
        resp = self.session.post(
            f"{BASE_URL}/sessions/book/licenseeFromClub",
            json={
                "participant": {
                    "userId":      self.user_id,
                    "isPresent":   "yes",
                    "coordinates": None,
                },
                "sessionId": session_id,
                "customId":  CUSTOM_ID,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def run(self) -> None:
        self.authenticate()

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
                log.info("No matching session yet. Retrying in %ds…", RETRY_INTERVAL)
                time.sleep(RETRY_INTERVAL)
                continue

            log.info("Found: %s", json.dumps(target, ensure_ascii=False, indent=2))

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
                if exc.response is not None and exc.response.status_code == 409:
                    log.warning("409 – slot not open yet (%s). Retrying…", body)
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
