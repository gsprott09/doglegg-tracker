"""Record which Doglegg Golf Huntsville bays are booked, from the public booking page.

Reads only. Never books, signs in or clicks. Writes one file per half-hour check to
data/checks/ (older checks are in data/snapshots.csv), and keeps the raw page outline in data/raw/ as a backup.
"""
import csv
import os
import re
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

VENUE_URL = "https://albaplay.com/en/venue/doglegg-golf-huntsville?date={date}"
TZ = ZoneInfo("America/Chicago")
END_DATE = os.environ.get("END_DATE", "2026-12-20")
BAYS = 4
DATA = Path(__file__).parent / "data"
CHECKS_DIR = DATA / "checks"  # one small file per half-hour check
RAW_DIR = DATA / "raw"

TIME_RE = re.compile(r"^\s*-\s*paragraph:\s*\"?(\d{1,2}:\d{2})\"?\s*$")
AMPM_RE = re.compile(r"^\s*-\s*paragraph:\s*\"?(AM|PM)\"?\s*$")
PRICE_RE = re.compile(r"\$\d+(?:\.\d{2})?")
IMG_RE = re.compile(r"^\s*-\s*img(\s+\"\")?(\s*\[[^\]]*\])*\s*:?\s*$")


def to_24h(hhmm: str, ampm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    if ampm == "PM" and h != 12:
        h += 12
    if ampm == "AM" and h == 12:
        h = 0
    return f"{h:02d}:{m:02d}"


def parse(outline: str):
    """Turn the page's accessibility outline into [(slot, 'xo?b'), ...].

    Times are listed first ('5:00' then 'PM'), then the grid cells row by row,
    left to right. A cell with a price is open ('o'); a bare image (calendar
    icon) is a customer booking ('x'). When the venue blocks a bay off (for
    example, broken equipment), the site draws ONE tall cell spanning many rows
    (a paragraph wrapping an image); later rows then skip that bay. Those slots
    are recorded as 'b' (blocked), not as bookings.
    """
    lines = outline.splitlines()
    times, last = [], -1
    for i, line in enumerate(lines[:-1]):
        t, ap = TIME_RE.match(line), AMPM_RE.match(lines[i + 1])
        if t and ap:
            times.append(to_24h(t.group(1), ap.group(1)))
            last = i + 1
    if not times:
        return None
    rest = [l for l in lines[last + 1:] if l.strip()]
    if not rest:
        return None
    indent = lambda l: len(l) - len(l.lstrip())
    base = indent(rest[0])
    tokens, cur = [], None
    for l in rest:
        d = indent(l)
        if d < base:
            break
        if d == base:
            if cur:
                tokens.append(cur)
            cur = [l]
        elif cur:
            cur.append(l)
    if cur:
        tokens.append(cur)
    kinds = []
    for tok in tokens:
        text = "\n".join(tok)
        head = tok[0].strip()
        if PRICE_RE.search(text):
            kinds.append("o")
        elif head.startswith("- img"):
            kinds.append("x")
        elif head.startswith("- paragraph") and "img" in text:
            kinds.append("B")  # start of a merged blocked cell
        else:
            break  # end of the grid
    n_rows = len(times)
    n_blocks = kinds.count("B")
    # Each block of k rows removes k-1 cells from later rows.
    missing = n_rows * BAYS - len(kinds)
    if n_blocks == 0 and missing != 0:
        return None
    rows, active, i = [], {}, 0  # active: bay -> rows left (None = solve later)
    block_len_single = missing + 1 if n_blocks == 1 else None
    for r in range(n_rows):
        st = []
        for bay in range(BAYS):
            if bay in active:
                st.append("b")
                continue
            if i >= len(kinds):
                return None
            k = kinds[i]; i += 1
            if k == "B":
                if n_blocks == 1:
                    length = block_len_single
                else:
                    length = n_rows - r  # several blocks: assume each runs to close
                if length < 1:
                    return None
                active[bay] = length
                st.append("b")
            else:
                st.append(k)
        rows.append((times[r], "".join(st)))
        for bay in list(active):
            active[bay] -= 1
            if active[bay] <= 0:
                del active[bay]
    if i != len(kinds):
        return None
    return rows


def read_day(page, date: str):
    page.goto(VENUE_URL.format(date=date), wait_until="domcontentloaded", timeout=60000)
    try:
        page.get_by_text(re.compile(r"^\$\d")).first.wait_for(timeout=30000)
    except Exception:
        page.wait_for_timeout(8000)  # maybe fully booked or slow; read whatever is there
    page.wait_for_timeout(1500)
    return page.locator("body").first.aria_snapshot()


def main():
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    if today > END_DATE:
        print("Tracking period is over; nothing to do.")
        return 0
    if now.hour < 4:
        print("Overnight; skipping.")
        return 0
    dates = [today]
    if now.hour == 21:  # once a night, also record tomorrow's advance bookings
        dates.append((now + timedelta(days=1)).strftime("%Y-%m-%d"))

    # Several runs may overlap; each half-hour is recorded only once.
    bucket = now.replace(minute=now.minute - now.minute % 30, second=0, microsecond=0)
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = CHECKS_DIR / f"{bucket:%Y-%m-%d_%H%M}.csv"
    if out_path.exists():
        print(f"Already recorded {bucket:%H:%M} by another run; skipping.")
        return 0
    captured = now.strftime("%Y-%m-%d %H:%M")
    ok = True
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(
            timezone_id="America/Chicago",
            viewport={"width": 1280, "height": 2400},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
        )
        with out_path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["captured", "date", "slot", "bay1", "bay2", "bay3", "bay4"])
            for date in dates:
                RAW_DIR.mkdir(parents=True, exist_ok=True)
                stamp = f"{date}_at_{now:%Y%m%d_%H%M}"
                try:
                    outline = read_day(page, date)
                except Exception:
                    ok = False
                    (RAW_DIR / f"{stamp}_ERROR.txt").write_text(traceback.format_exc())
                    try:
                        page.screenshot(path=str(RAW_DIR / f"{stamp}_ERROR.png"), full_page=True)
                    except Exception:
                        pass
                    print(f"{date}: failed to read page; error saved.")
                    traceback.print_exc()
                    continue
                (RAW_DIR / f"{stamp}.txt").write_text(outline)  # backup copy
                rows = parse(outline)
                if rows is None:
                    ok = False
                    print(f"{date}: could not parse; raw outline saved for later.")
                    continue
                for slot, st in rows:
                    w.writerow([captured, date, slot, *[{"x": "booked", "o": "open", "b": "blocked"}[c] for c in st]])
                booked = sum(st.count("x") for _, st in rows)
                print(f"{date}: {len(rows)} slots, {booked} bay-slots booked.")
        browser.close()
    if out_path.stat().st_size < 60:  # header only: nothing read, let another run try this half-hour
        out_path.unlink()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
