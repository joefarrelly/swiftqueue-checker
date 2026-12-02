import re
from datetime import UTC, datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

_TIME_RE = re.compile(r"^\d{2}:\d{2}$")

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    )
}

_CLINIC_ROW = ".search-result"


def _fetch_network_page(url: str) -> BeautifulSoup:
    """Fetch a SwiftQueue network page, failing loudly if it lists no clinics.

    Every network page renders one `.search-result` row per clinic, even when that
    clinic is fully booked. Zero rows means the URL is a group-picker page (needs a
    `?group=` param) or SwiftQueue changed its markup, so we raise instead of silently
    reporting "no slots" forever. The checker counts this as a scrape failure, which
    triggers the admin alert.

    Raises:
        requests.RequestException: on network or HTTP errors.
        ValueError: if the page contains no clinic rows.
    """
    resp = requests.get(url, headers=_HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    if not soup.select(_CLINIC_ROW):
        raise ValueError(
            f"No clinic rows found on {url} - it may be a group-picker page "
            "(use a ?group= URL) or SwiftQueue changed its page structure"
        )
    return soup


def fetch_clinics(url: str) -> list[str]:
    """Return every clinic listed on the page, including ones with no free slots."""
    soup = _fetch_network_page(url)
    names = (h3.get_text(strip=True) for h3 in soup.select(f"{_CLINIC_ROW} h3"))
    return sorted({name for name in names if "Next available" not in name})


def fetch_slots(url: str) -> list[tuple[datetime, str, str, str]]:
    """Return all available slots as (date, time, clinic, booking_url) tuples."""
    soup = _fetch_network_page(url)

    results: list[tuple[datetime, str, str, str]] = []
    current_clinic = "Unknown clinic"
    last_time = ""
    last_booking_url = ""

    for tag in soup.find_all(["h3", "h4"]):
        if tag.name == "h3":
            text = tag.get_text(strip=True)
            if "Next available" not in text:
                current_clinic = text
                last_time = ""
                last_booking_url = ""
        elif tag.name == "h4":
            text = tag.get_text(strip=True)
            if _TIME_RE.match(text):
                last_time = text
                a = tag.find("a")
                if a and a.get("href"):
                    last_booking_url = urljoin(url, a["href"])
            else:
                try:
                    dt = datetime.strptime(text, "%d-%m-%Y").replace(tzinfo=UTC)
                    results.append((dt, last_time, current_clinic, last_booking_url))
                    last_time = ""
                    last_booking_url = ""
                except ValueError:
                    pass

    return results
