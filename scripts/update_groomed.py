"""
Fetches Sun Valley's mountain report, figures out which Bald Mountain trails
are currently groomed, and writes groomed-today.json mapped to this app's
RUN ids. Pure standard library only — no pip installs needed to run this.

Usage: python3 scripts/update_groomed.py
Writes groomed-today.json in the repo root. Committing/pushing that file is
left to the caller (the scheduled job), not done by this script.
"""
import datetime
import html as html_lib
import json
import os
import re
import sys
import urllib.request
from html.parser import HTMLParser

REPORT_URL = "https://www.sunvalley.com/the-mountain/mountain-report/"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Resort trail name (normalized) -> our RUN id, for the handful of names
# that don't match automatically (punctuation/spelling differences).
NAME_ALIASES = {
    "i 80": "1-80",
    "lefty bowl": "leftys-bowl",
    "lower picabos street": "lower-picabo-street",
    "mid picabos street": "mid-picabo-street",
    "upper picabos street": "upper-picabo-street",
}

# Our LIFT id -> resort lift name(s) it physically depends on (ALL must be
# open). The resort's lift names/granularity don't match ours 1:1 (we split
# one physical lift into two "virtual" entries in a couple of places, and
# combine multi-stage rides into one in others) — confirmed with Otis.
LIFT_REQUIREMENTS = {
    "challenger-top": ["Challenger"],
    "challenger-mid": ["Challenger"],
    "flying-squirrel": ["Flying Squirrel"],
    "frenchmans": ["Frenchman's"],
    "rr-lookout": ["River Run", "Lookout Express"],
    "gondola": ["Roundhouse Express"],
    "gondola-christmas": ["Roundhouse Express", "Christmas"],
    "broadway-express": ["Broadway"],
    "broadway-christmas": ["Broadway", "Christmas"],
    "gondola-seattle": ["Roundhouse Express", "Seattle Ridge"],
    "seattle-ridge": ["Seattle Ridge"],
    "mayday-express": ["Mayday"],
}


# The scraper runs at 7am, before lifts start turning — at that hour the resort
# marks today's terrain "Expected"/"Scheduled", not "Open". All of these mean
# "operating today" for a day-planning app; only "closed" means it isn't.
TRAIL_OPEN_STATUSES = {"open", "expected", "delayed"}
LIFT_OPEN_STATUSES = {"open", "scheduled", "delayed", "hold"}


def has_status(spans, statuses):
    return any(f"mc__icon-{s}" in cls.split() for cls, _ in spans for s in statuses)


def normalize(name):
    s = name.lower().replace("'", "").replace("’", "")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return s.strip()


def load_our_runs():
    """Extract {normalized display name: run id} straight from index.html's RUNS object."""
    with open(os.path.join(REPO_ROOT, "index.html")) as f:
        html = f.read()
    m = re.search(r"const RUNS = \{(.*?)\n    \};", html, re.DOTALL)
    if not m:
        raise RuntimeError("Could not find RUNS data in index.html")
    pairs = re.findall(r'"([\w-]+)":\s*\{\s*id:"([\w-]+)",\s*name:"([^"]+)"', m.group(1))
    return {normalize(name): run_id for run_id, run_id2, name in pairs}


class TrailTableParser(HTMLParser):
    """Parses <tr><td>name</td><td>status</td><td>groomed</td>...</tr> rows."""

    def __init__(self):
        super().__init__()
        self.trails = []
        self._in_row = False
        self._cells = []
        self._in_cell = False
        self._cur_span_classes = None
        self._cur_span_text = ""
        self._span_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._in_row = True
            self._cells = []
        elif tag == "td" and self._in_row:
            self._in_cell = True
            self._span_depth = 0
            self._cells.append({"spans": []})
        elif tag == "span" and self._in_cell:
            # Some trail names carry a nested note span (e.g. "Bowl Lane <span>MANDATORY:
            # Hike thru terrain only...</span>") — only the outer span's own text is the name.
            self._span_depth += 1
            if self._span_depth == 1:
                self._cur_span_classes = attrs.get("class", "")
                self._cur_span_text = ""

    def handle_data(self, data):
        if self._cur_span_classes is not None and self._span_depth == 1:
            self._cur_span_text += data

    def handle_endtag(self, tag):
        if tag == "span" and self._span_depth > 0:
            if self._span_depth == 1 and self._cur_span_classes is not None:
                self._cells[-1]["spans"].append((self._cur_span_classes, self._cur_span_text.strip()))
                self._cur_span_classes = None
                self._cur_span_text = ""
            self._span_depth -= 1
        elif tag == "td":
            self._in_cell = False
        elif tag == "tr":
            self._finish_row()
            self._in_row = False

    def _finish_row(self):
        if len(self._cells) < 3:
            return
        name_spans = self._cells[0]["spans"]
        if not name_spans:
            return
        name = name_spans[-1][1]
        if not name:
            return
        status_spans = self._cells[1]["spans"] if len(self._cells) > 1 else []
        groomed_spans = self._cells[2]["spans"]
        is_open = has_status(status_spans, TRAIL_OPEN_STATUSES)
        is_groomed = any("mc__icon-groomed" in cls for cls, _ in groomed_spans)
        self.trails.append({"name": name, "open": is_open, "groomed": is_groomed})


class LiftTableParser(HTMLParser):
    """Parses <tr><td>name</td><td>lift type icon</td><td>status</td><td>hours</td></tr> rows.
    Unlike trail rows, the lift name cell is plain text, not wrapped in a span."""

    def __init__(self):
        super().__init__()
        self.lifts = []
        self._in_row = False
        self._cells = []
        self._in_cell = False
        self._cur_span_classes = None
        self._cur_span_text = ""
        self._cell_text = ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._in_row = True
            self._cells = []
        elif tag == "td" and self._in_row:
            self._in_cell = True
            self._cell_text = ""
            self._cells.append({"spans": []})
        elif tag == "span" and self._in_cell:
            self._cur_span_classes = attrs.get("class", "")
            self._cur_span_text = ""

    def handle_data(self, data):
        if self._cur_span_classes is not None:
            self._cur_span_text += data
        elif self._in_cell:
            self._cell_text += data

    def handle_endtag(self, tag):
        if tag == "span" and self._cur_span_classes is not None:
            self._cells[-1]["spans"].append((self._cur_span_classes, self._cur_span_text.strip()))
            self._cur_span_classes = None
            self._cur_span_text = ""
        elif tag == "td":
            self._cells[-1]["text"] = self._cell_text.strip()
            self._in_cell = False
        elif tag == "tr":
            self._finish_row()
            self._in_row = False

    def _finish_row(self):
        if len(self._cells) < 3:
            return
        name = self._cells[0].get("text", "")
        # Lift names sometimes carry an extra note line (e.g. "Early season: Last up 3:30") —
        # only the first line is the actual name.
        name = name.split("\n")[0].strip()
        if not name:
            return
        status_spans = self._cells[2]["spans"] if len(self._cells) > 2 else []
        is_open = has_status(status_spans, LIFT_OPEN_STATUSES)
        self.lifts.append({"name": name, "open": is_open})


def extract_section(html, tab_name, other_tab_name):
    # Specific enough to match only the content div, not the nav tab button
    # that shares the same data-tab attribute value earlier in the page.
    start_marker = f'<div class="mc__tab js-mc__tab -active" data-tab="{tab_name}">'
    end_marker = f'data-tab="{other_tab_name}"'
    start = html.find(start_marker)
    end = html.find(end_marker, start)
    if start == -1:
        raise RuntimeError(f"Could not find {tab_name} section on page")
    return html[start: end if end != -1 else None]


def extract_bald_mountain_section(html):
    return extract_section(html, "trails-bald", "trails-dollar")


def extract_bald_lifts_section(html):
    return extract_section(html, "lifts-bald", "lifts-dollar")


SNOW_LABELS = {
    "overnight": "overnight",
    "24 hours": "last24h",
    "7 days": "last7d",
    "base": "base",
    "season": "season",
}
INCHES = r'(?:&#8221;|&rdquo;|”|")'


def get_snow_report(html):
    # The resort renamed this tab once (Dec 2026: "report-bald" -> "header-report-bald"),
    # so try both. extract_section takes the first match, which is the copy with numbers.
    section = None
    for tab, other in [("header-report-bald", "header-report-dollar"), ("report-bald", "report-dollar")]:
        try:
            section = extract_section(html, tab, other)
            break
        except RuntimeError:
            continue
    if section is None:
        raise RuntimeError("Could not find the snow report section on page")
    report = {}
    pattern = (r'<p class="mc__num mc__num-sm">\s*(\d+(?:\.\d+)?)\s*' + INCHES +
               r'\s*</p>\s*</div>\s*<p class="mc__heading mc__h4">\s*([^<]+?)\s*</p>')
    for value, label in re.findall(pattern, section):
        key = SNOW_LABELS.get(label.strip().lower())
        if key:
            report[key] = float(value) if "." in value else int(value)
    m = re.search(r"Last Updated:\s*([^<]+)", section)
    if m:
        report["resortUpdated"] = html_lib.unescape(m.group(1)).strip()
    if not any(k in report for k in SNOW_LABELS.values()):
        raise RuntimeError("No snowfall numbers found in report section")
    return report


def get_forecast(html):
    section = extract_section(html, "forecast-bald", "forecast-dollar")
    days = []
    for chunk in section.split('class="swiper-slide"')[1:]:
        day = re.search(r'<h3 class="mc__heading mc__h3">\s*([^<]+?)\s*</h3>', chunk)
        high = re.search(r'High</h4>\s*<p class="mc__num mc__num-sm">\s*(-?\d+)', chunk)
        low = re.search(r'Low</h4>\s*<p class="mc__num mc__num-sm">\s*(-?\d+)', chunk)
        cond = re.search(r'<(p|h4) class="mc__heading mc__h4">\s*([^<]+?)\s*</\1>', chunk)
        if not (day and high and low):
            continue
        days.append({
            "day": html_lib.unescape(day.group(1)),
            "high": int(high.group(1)),
            "low": int(low.group(1)),
            "conditions": html_lib.unescape(cond.group(2)) if cond else "",
        })
    if not days:
        raise RuntimeError("No forecast days found in forecast section")
    if not any(d["conditions"] for d in days):
        raise RuntimeError("Forecast parsed but every day's conditions are blank — markup likely changed")
    return days


def get_open_lift_ids(html):
    section = extract_bald_lifts_section(html)
    parser = LiftTableParser()
    parser.feed(section)

    resort_open = {lift["name"]: lift["open"] for lift in parser.lifts}
    open_lift_ids, unmatched = [], []
    for our_id, required in LIFT_REQUIREMENTS.items():
        statuses = [resort_open.get(name) for name in required]
        if any(s is None for s in statuses):
            missing = [n for n, s in zip(required, statuses) if s is None]
            unmatched.append(f"{our_id} (missing resort lift: {missing})")
            continue
        if all(statuses):
            open_lift_ids.append(our_id)
    return open_lift_ids, unmatched, len(parser.lifts)


def fetch_report_html():
    req = urllib.request.Request(REPORT_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def get_trail_status(html, our_runs_by_normalized_name):
    section = extract_bald_mountain_section(html)
    parser = TrailTableParser()
    parser.feed(section)

    groomed_ids, open_ids, unmatched = [], [], []
    for trail in parser.trails:
        norm = normalize(trail["name"])
        run_id = NAME_ALIASES.get(norm) or our_runs_by_normalized_name.get(norm)
        if not run_id:
            if trail["groomed"] or trail["open"]:
                unmatched.append(trail["name"])
            continue
        if trail["groomed"]:
            groomed_ids.append(run_id)
        if trail["open"]:
            open_ids.append(run_id)
    return groomed_ids, open_ids, unmatched, len(parser.trails)


def main():
    our_runs = load_our_runs()
    html = fetch_report_html()
    groomed_ids, open_ids, unmatched, total = get_trail_status(html, our_runs)
    open_lift_ids, lift_unmatched, total_lifts = get_open_lift_ids(html)

    # Weather is nice-to-have: a parse failure here shouldn't block the trail/lift
    # data that routing depends on. On failure, keep the last good value rather than
    # overwriting it with null (stale weather beats a blank panel).
    out_path = os.path.join(REPO_ROOT, "groomed-today.json")
    try:
        with open(out_path) as f:
            previous = json.load(f)
    except Exception:
        previous = {}
    try:
        snow_report = get_snow_report(html)
    except Exception as e:
        snow_report = previous.get("snowReport")
        print(f"WARNING: couldn't parse snow report ({e}); kept previous value")
    try:
        forecast = get_forecast(html)
    except Exception as e:
        forecast = previous.get("forecast")
        print(f"WARNING: couldn't parse forecast ({e}); kept previous value")

    output = {
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "groomedRunIds": sorted(groomed_ids),
        "openRunIds": sorted(open_ids),
        "openLiftIds": sorted(open_lift_ids),
        "snowReport": snow_report,
        "forecast": forecast,
    }
    with open(out_path, "w") as f:
        json.dump(output, f, indent=2)
        f.write("\n")

    print(f"Parsed {total} trails, {len(groomed_ids)} groomed runs matched, {len(open_ids)} open runs matched.")
    print(f"Parsed {total_lifts} lifts, {len(open_lift_ids)} of our {len(LIFT_REQUIREMENTS)} lifts open.")
    if snow_report:
        print(f"Snow report: {snow_report}")
    if forecast:
        print(f"Forecast: {len(forecast)} days, first = {forecast[0]}")
    if unmatched:
        print(f"Groomed/open on resort page but unrecognized (not in our RUNS data): {unmatched}")
    if lift_unmatched:
        print(f"Lift mapping issues (resort lift name not found on page): {lift_unmatched}")
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
