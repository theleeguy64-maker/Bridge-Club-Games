"""Generate distributable HTML of Lee's endorsed bridge clubs.

Spec: docs/superpowers/specs/2026-05-22-endorsed-html-page.md

Reads ENDORSED.md + clubs.json + DB. Writes reports/dist/endorsed.html.

Exit codes:
  0  clean run
  1  hard-fail (gate tripped, validation failed; no output written)
  2  soft-fail (output written, but stderr warnings emitted)
"""

import html
import json
import os
import statistics
import sys
from datetime import datetime, date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_db
from bridge_finder import slug_from_url

PROJECT_DIR = Path(__file__).resolve().parent.parent
ENDORSED_MD = PROJECT_DIR / "ENDORSED.md"
CLUBS_JSON = PROJECT_DIR / "clubs.json"
OUTPUT_PATH = PROJECT_DIR / "docs" / "index.html"

DAY_TO_SQLITE_WEEKDAY = {
    "Sun": "0", "Mon": "1", "Tue": "2", "Wed": "3",
    "Thu": "4", "Fri": "5", "Sat": "6",
}

# Display order: Mon-first weekly calendar
DAY_DISPLAY_ORDER = {
    "Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6,
}

EXIT_OK = 0
EXIT_HARD_FAIL = 1
EXIT_SOFT_FAIL = 2

_warnings = []


def warn(msg):
    print(f"WARN: {msg}", file=sys.stderr)
    _warnings.append(msg)


def die(msg):
    print(f"FATAL: {msg}", file=sys.stderr)
    sys.exit(EXIT_HARD_FAIL)


def normalize(s):
    return (s or "").replace("\xa0", " ").strip()


def parse_endorsed_md(path):
    """Parse ENDORSED.md. Returns (endorsed_rows, to_play_rows).

    The file has two markdown tables under `## Endorsed` and
    `## To be played` headings. A `##` heading whose text contains
    'to be played' switches subsequent table rows into the to-play list;
    any other heading (or the first table) feeds the endorsed list. Each
    table carries its own header row, so the column-zip resets per table.
    """
    endorsed, to_play = [], []
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    header = None
    target = endorsed
    for line in lines:
        line = line.rstrip("\n")
        if line.startswith("##"):
            target = to_play if "to be played" in line.lower() else endorsed
            header = None  # next table supplies its own header
            continue
        if not line.startswith("|"):
            continue
        cells = [normalize(c) for c in line.strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if all(set(c) <= set("-: ") for c in cells):  # separator row
            continue
        target.append(dict(zip(header, cells)))
    return endorsed, to_play


def load_clubs(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate_clubs_unique(clubs):
    seen = {}
    for c in clubs:
        key = normalize(c["name"]).casefold()
        if key in seen:
            die(f"duplicate club name in clubs.json: {c['name']!r} (also {seen[key]!r})")
        seen[key] = c["name"]


def validate_clubs_json_keys(endorsed, clubs):
    """A row may opt out of the clubs.json join by leaving clubs_json_key blank
    AND supplying both pairs_override and ngs_override. Rows with a key must
    match exactly one clubs.json entry."""
    by_name = {normalize(c["name"]): c for c in clubs}
    offenders = []
    for row in endorsed:
        key = normalize(row.get("clubs_json_key", ""))
        if not key:
            if normalize(row.get("pairs_override", "")) and normalize(row.get("ngs_override", "")):
                continue  # override-only row, no clubs.json lookup needed
            offenders.append(f"{row.get('Club','?')} ({row.get('Day','?')}): empty clubs_json_key (and no pairs_override + ngs_override)")
        elif key not in by_name:
            offenders.append(f"{row.get('Club','?')} ({row.get('Day','?')}): no clubs.json match for {key!r}")
    if offenders:
        for o in offenders:
            print(f"FATAL: {o}", file=sys.stderr)
        sys.exit(EXIT_HARD_FAIL)


def required_fields_gate(endorsed):
    """clubs_json_key may be blank only if both overrides are provided."""
    required = ["Day", "Time", "Club", "Platform"]
    offenders = []
    for row in endorsed:
        for f in required:
            if not normalize(row.get(f, "")):
                offenders.append(f"{row.get('Club','?')}: missing {f}")
        if not normalize(row.get("clubs_json_key", "")):
            if not (normalize(row.get("pairs_override", "")) and normalize(row.get("ngs_override", ""))):
                offenders.append(f"{row.get('Club','?')}: missing clubs_json_key and no overrides")
    if offenders:
        for o in offenders:
            print(f"FATAL: {o}", file=sys.stderr)
        sys.exit(EXIT_HARD_FAIL)


def mean_or_none(values):
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return statistics.mean(clean)


def build_rows(endorsed, clubs, conn):
    by_name = {normalize(c["name"]): c for c in clubs}
    out = []
    today = date.today()
    for row in endorsed:
        key = normalize(row.get("clubs_json_key", ""))
        pairs_override = normalize(row.get("pairs_override", ""))
        ngs_override = normalize(row.get("ngs_override", ""))

        # Override-only row (no clubs.json join, no DB lookup, no warnings)
        if not key and pairs_override and ngs_override:
            out.append({
                "Day": row["Day"], "Time": row["Time"], "Club": row["Club"],
                "Platform": row["Platform"], "Note": row.get("Note", ""),
                "url": "",
                "pairs_mean": pairs_override, "ngs_mean": ngs_override,
                "partial": False, "stale": False, "max_date": None,
            })
            continue

        club = by_name[key]
        url = club.get("results_url", "")
        if not url:
            warn(f"{row['Club']} ({row['Day']}): no results_url in clubs.json")
        slug = slug_from_url(url) if url else None
        weekday = DAY_TO_SQLITE_WEEKDAY[row["Day"]]
        sessions = bridge_db.rolling_4w(conn, slug, weekday) if slug else []

        pairs_vals = [s[1] for s in sessions]
        ngs_vals = [s[2] for s in sessions]
        non_null_pairs = [v for v in pairs_vals if v is not None]
        non_null_ngs = [v for v in ngs_vals if v is not None]

        pairs_mean = mean_or_none(pairs_vals)
        ngs_mean = mean_or_none(ngs_vals)
        # Per-cell override wins over computed value
        if pairs_override:
            pairs_mean = pairs_override
        if ngs_override:
            ngs_mean = ngs_override
        partial = 0 < len(non_null_pairs) < 4 or 0 < len(non_null_ngs) < 4

        max_date = max((s[0] for s in sessions), default=None)
        stale = False
        if max_date:
            try:
                d = datetime.strptime(max_date, "%Y-%m-%d").date()
                stale = (today - d).days > 28
            except ValueError:
                pass

        if not sessions and not (pairs_override and ngs_override):
            warn(f"{row['Club']} ({row['Day']}): no DB sessions in 4wk window")

        out.append({
            "Day": row["Day"],
            "Time": row["Time"],
            "Club": row["Club"],
            "Platform": row["Platform"],
            "Note": row.get("Note", ""),
            "url": url,
            "pairs_mean": pairs_mean,
            "ngs_mean": ngs_mean,
            "partial": partial,
            "stale": stale,
            "max_date": max_date,
        })
    return out


def fmt_num(v, partial):
    if v is None:
        return "—"
    if isinstance(v, str):  # literal override from ENDORSED.md
        return html.escape(v)
    s = f"{v:.1f}"
    if partial:
        s += ' <span class="partial">(partial)</span>'
    return s


def _render_rows(rows, *, italic):
    """Render a list of row dicts to <tr> markup. italic=True for the
    'to be played' section (whole row styled italic)."""
    tr_class = ' class="to-play"' if italic else ""
    trs = []
    for r in rows:
        club_cell = html.escape(r["Club"])
        if r["url"]:
            club_cell = f'<a href="{html.escape(r["url"], quote=True)}">{html.escape(r["Club"])}</a>'
        stale_badge = ' <span class="stale">stale</span>' if r["stale"] else ""
        trs.append(
            f'<tr{tr_class}>'
            f'<td>{html.escape(r["Day"])}</td>'
            f'<td>{html.escape(r["Time"])}</td>'
            f'<td>{club_cell}</td>'
            f'<td class="num">{fmt_num(r["pairs_mean"], r["partial"])}{stale_badge}</td>'
            f'<td class="num">{fmt_num(r["ngs_mean"], r["partial"])}</td>'
            f'<td>{html.escape(r["Note"])}</td>'
            f'</tr>'
        )
    return "\n".join(trs)


def render_html(endorsed_rows, to_play_rows, *, endorsed_count, to_play_count, build_version):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    all_rows = endorsed_rows + to_play_rows
    max_dates = [r["max_date"] for r in all_rows if r["max_date"]]
    data_as_of = max(max_dates) if max_dates else "—"

    endorsed_body = _render_rows(endorsed_rows, italic=False)
    to_play_body = _render_rows(to_play_rows, italic=True)

    if len(endorsed_rows) != endorsed_count or len(to_play_rows) != to_play_count:
        die(f"row-count gate: rendered {len(endorsed_rows)}+{len(to_play_rows)} != "
            f"ENDORSED.md {endorsed_count}+{to_play_count}")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RealBridge Bridge Club Games</title>
<link rel="manifest" href="manifest.json">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Bridge">
<meta name="theme-color" content="#0e1217">
<meta name="build-version" content="{build_version}">
<script>
  // Auto-update flow:
  //   1. On page load, register/update SW. Forces SW update check past the 10-min
  //      max-age cache that GitHub Pages serves for sw.js.
  //   2. If a new SW is found, it installs + skipWaiting + claims clients + posts
  //      SW_UPDATED. The page listens via 'controllerchange' AND the message —
  //      either way, reload once.
  //   3. The reload-once guard (sessionStorage) prevents infinite loops.
  (function() {{
    if (!('serviceWorker' in navigator)) return;
    var BUILD = "{build_version}";
    var reloadOnce = function(reason) {{
      if (sessionStorage.getItem('bcg_reloaded_for') === BUILD) return;
      sessionStorage.setItem('bcg_reloaded_for', BUILD);
      console.log('[bcg] reload:', reason);
      location.reload();
    }};
    navigator.serviceWorker.addEventListener('controllerchange', function() {{
      reloadOnce('controllerchange');
    }});
    navigator.serviceWorker.addEventListener('message', function(e) {{
      if (e.data && e.data.type === 'SW_UPDATED' && e.data.version !== BUILD) {{
        reloadOnce('SW_UPDATED ' + e.data.version);
      }}
    }});
    window.addEventListener('load', function() {{
      navigator.serviceWorker.register('sw.js').then(function(reg) {{
        // Force an update check on every page open — bypasses sw.js HTTP cache.
        reg.update().catch(function(){{}});
      }});
    }});
  }})();
</script>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    background: #0e1217; color: #e6e6e6;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    margin: 0; padding: 1.5rem; line-height: 1.5;
  }}
  h1 {{ font-size: 1.4rem; margin: 0 0 0.25rem; }}
  .ts {{ color: #8a96a3; font-size: 0.85rem; margin-bottom: 1rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.95rem; }}
  th, td {{ padding: 0.5rem 0.6rem; text-align: left; border-bottom: 1px solid #232a33; vertical-align: top; }}
  th {{ background: #161c24; color: #b8c2cc; font-weight: 600; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  a {{ color: #6cb4ff; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .stale {{ display: inline-block; background: #5a2a2a; color: #ffb4b4; font-size: 0.7rem; padding: 0.05rem 0.4rem; border-radius: 0.25rem; margin-left: 0.4rem; }}
  .partial {{ color: #b8b86c; font-size: 0.8rem; }}
  tr.to-play td {{ font-style: italic; color: #b8c2cc; }}
  h2 {{ font-size: 1.1rem; color: #b8c2cc; margin: 1.6rem 0 0.5rem; }}
  h2 .sub {{ font-weight: 400; font-size: 0.85rem; color: #8a96a3; font-style: italic; }}
  footer {{ color: #8a96a3; font-size: 0.85rem; margin-top: 1rem; }}
  @media (max-width: 600px) {{
    body {{ padding: 0.75rem; }}
    th, td {{ padding: 0.4rem 0.35rem; font-size: 0.85rem; }}
    th {{ font-size: 0.7rem; }}
  }}
</style>
</head>
<body>
<h1>RealBridge Bridge Club Games</h1>
<div class="ts">Generated {now} (UK time)</div>
<h2>Endorsed <span class="sub">— played &amp; rated worth returning to</span></h2>
<table>
  <thead>
    <tr><th>Day</th><th>Time</th><th>Club</th><th>4wk pairs</th><th>4wk NGS</th><th>Note</th></tr>
  </thead>
  <tbody>
{endorsed_body}
  </tbody>
</table>
<h2>To be played <span class="sub">— candidates, not yet played</span></h2>
<table>
  <thead>
    <tr><th>Day</th><th>Time</th><th>Club</th><th>4wk pairs</th><th>4wk NGS</th><th>Note</th></tr>
  </thead>
  <tbody>
{to_play_body}
  </tbody>
</table>
<footer>
<strong>No Saturday-night games.</strong> A sweep of all 537 EBU clubs (Dec 2026) found no
Saturday-evening RealBridge session anywhere — Saturday online bridge is afternoon, BBO, or
other weekdays only.<br>
Data as of {html.escape(data_as_of)} — newest session across all rows. Pairs/NGS from bridgewebs.com rolling 4-week window.<br>
<span class="partial">(partial)</span> = fewer than 4 same-weekday sessions in the last 28 days, so the average is based on less data than usual.<br>
<em>To be played</em> = meets the criteria and worth a try, but not yet played to a standard worth confirming.
</footer>
</body>
</html>
"""


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def main():
    endorsed, to_play = parse_endorsed_md(ENDORSED_MD)
    if not endorsed:
        die("no rows parsed from ENDORSED.md (Endorsed section)")

    clubs = load_clubs(CLUBS_JSON)
    validate_clubs_unique(clubs)
    validate_clubs_json_keys(endorsed + to_play, clubs)
    required_fields_gate(endorsed + to_play)

    conn = bridge_db.connect()
    try:
        endorsed_rows = build_rows(endorsed, clubs, conn)
        to_play_rows = build_rows(to_play, clubs, conn)
    finally:
        conn.close()

    sort_key = lambda r: (DAY_DISPLAY_ORDER.get(r["Day"], 99), r["Time"])
    endorsed_rows.sort(key=sort_key)
    to_play_rows.sort(key=sort_key)
    build_version = datetime.now().strftime("%Y%m%d-%H%M%S")
    html_out = render_html(
        endorsed_rows, to_play_rows,
        endorsed_count=len(endorsed), to_play_count=len(to_play),
        build_version=build_version,
    )
    atomic_write(OUTPUT_PATH, html_out)

    # Bump the service-worker version on every regen so iOS home-screen PWAs
    # refresh on next open. Same version string as the HTML build tag.
    sw_path = PROJECT_DIR / "docs" / "sw.js"
    if sw_path.exists():
        sw_text = sw_path.read_text(encoding="utf-8")
        import re as _re
        # Refuse to touch a file carrying merge-conflict markers. The version
        # rewrite below is count=1, so on a conflicted file it would patch the
        # first marker-wrapped line and leave the wreckage in place — which is
        # how sw.js shipped broken for 7 commits (fixed 2026-07-21).
        if _re.search(r"^(<{7}|={7}|>{7})", sw_text, _re.M):
            warn("docs/sw.js has merge-conflict markers — version NOT bumped. "
                 "Resolve the conflict, then re-run.")
            sw_text = None
        sw_text_new = None if sw_text is None else _re.sub(
            r"const VERSION = '[^']*';",
            f"const VERSION = '{build_version}';",
            sw_text,
            count=1,
        )
        if sw_text_new != sw_text:
            atomic_write(sw_path, sw_text_new)

    print(f"Wrote {OUTPUT_PATH.relative_to(PROJECT_DIR)} "
          f"({len(endorsed_rows)} endorsed + {len(to_play_rows)} to-play, {len(_warnings)} warnings)")
    sys.exit(EXIT_SOFT_FAIL if _warnings else EXIT_OK)


if __name__ == "__main__":
    main()
