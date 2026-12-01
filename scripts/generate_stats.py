#!/usr/bin/env python3
"""Generate styled GitHub stats cards as SVG (light + dark variants).

Self-hosted replacement for third-party stat services: no external requests
are made when the README is viewed, so the cards never rate-limit or go down.
Run by .github/workflows/update-stats.yml; uses only the Python standard library.

    python scripts/generate_stats.py --user jpsxlr8 --out stats   # real data (needs GH_TOKEN)
    python scripts/generate_stats.py --demo --out /tmp/preview     # fake data, for design checks
    python scripts/generate_stats.py --placeholder --out stats     # empty "waiting" cards

Output (in --out): overview-{light,dark}.svg, activity-{light,dark}.svg,
languages-{light,dark}.svg and stats.json.
"""
import argparse
import datetime as dt
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape

API = "https://api.github.com/graphql"
WIDTH = 840
PAD = 32
FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif'

PALETTES = {
    "light": {
        "bg": "#ffffff", "border": "#d0d7de", "surface": "#f6f8fa", "text": "#1f2328",
        "muted": "#656d76", "accent": "#5b5bd6", "accent2": "#0ea5e9",
        "heat": ["#ebedf0", "#c7d2fe", "#8b93f5", "#5b5bd6", "#3730a3"], "skeleton": "#e6e9ee",
    },
    "dark": {
        "bg": "#0d1117", "border": "#30363d", "surface": "#161b22", "text": "#e6edf3",
        "muted": "#8b949e", "accent": "#8b93ff", "accent2": "#38bdf8",
        "heat": ["#161b22", "#2a3170", "#4651c4", "#7c86ff", "#c7ccff"], "skeleton": "#21262d",
    },
}

ICONS = {
    "commit": '<circle cx="8" cy="8" r="3"/><path d="M1 8h4M11 8h4"/>',
    "pr": '<circle cx="4" cy="3.5" r="1.7"/><circle cx="4" cy="12.5" r="1.7"/><circle cx="12" cy="12.5" r="1.7"/>'
          '<path d="M4 5.2v5.6M12 10.8V6.5a2 2 0 0 0-2-2H8.5M10 2.5l-1.8 2 1.8 2"/>',
    "issue": '<circle cx="8" cy="8" r="6.2"/><circle cx="8" cy="8" r="1" fill="currentColor"/>',
    "star": '<polygon points="8,1.5 9.9,5.7 14.5,6.2 11.1,9.3 12,13.8 8,11.5 4,13.8 4.9,9.3 1.5,6.2 6.1,5.7"/>',
    "repo": '<path d="M3 2.5h8.5A1.5 1.5 0 0 1 13 4v9H4.5A1.5 1.5 0 0 1 3 11.5z"/><path d="M3 11.5A1.5 1.5 0 0 1 4.5 10H13"/>',
    "people": '<circle cx="6" cy="5" r="2.5"/><path d="M1.5 13.5c0-2.5 2-4.2 4.5-4.2s4.5 1.7 4.5 4.2M11 3.2a2.4 2.4 0 0 1 0 4.6M12.5 9.6c1.4.5 2.2 1.8 2.2 3.9"/>',
}

EN = "\u2013"  # en dash
MID = "\u00b7"  # middle dot

FALLBACK_LANG_COLORS = ["#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#a855f7", "#14b8a6", "#f97316"]


# --------------------------------------------------------------------------- helpers
def esc(value):
    return escape(str(value), {'"': "&quot;"})


def compact(n):
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{n:,}"


def fmt_date(d, year=True):
    s = f"{d.strftime('%b')} {d.day}"
    return f"{s}, {d.year}" if year else s


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


# --------------------------------------------------------------------------- data
def gql(query, variables, token):
    body = json.dumps({"query": query, "variables": variables}).encode()
    headers = {"Authorization": f"bearer {token}", "Content-Type": "application/json", "User-Agent": "profile-stats-generator"}
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(API, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.load(resp)
            if data.get("errors"):
                raise RuntimeError(json.dumps(data["errors"])[:500])
            return data["data"]
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"GitHub API HTTP {e.code}: {e.read().decode()[:300]}") from e
        except urllib.error.URLError as e:
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"GitHub API unreachable: {last}")


PROFILE_Q = """
query($login:String!, $cursor:String) {
  user(login:$login) {
    login name createdAt
    followers { totalCount }
    following { totalCount }
    pullRequests { totalCount }
    issues { totalCount }
    repositories(first:100, after:$cursor, ownerAffiliations:OWNER, isFork:false) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        stargazerCount forkCount
        languages(first:10, orderBy:{field:SIZE, direction:DESC}) { edges { size node { name color } } }
      }
    }
  }
}"""

YEAR_Q = """
query($login:String!, $from:DateTime!, $to:DateTime!) {
  user(login:$login) {
    contributionsCollection(from:$from, to:$to) {
      totalCommitContributions
      contributionCalendar { weeks { contributionDays { date contributionCount } } }
    }
  }
}"""


def fetch_stats(login, token, today):
    repos, langs, cursor = 0, {}, None
    stars = forks = 0
    profile = None
    while True:
        data = gql(PROFILE_Q, {"login": login, "cursor": cursor}, token)["user"]
        profile = profile or data
        block = data["repositories"]
        repos = block["totalCount"]
        for node in block["nodes"]:
            stars += node["stargazerCount"]
            forks += node["forkCount"]
            for edge in node["languages"]["edges"]:
                name = edge["node"]["name"]
                entry = langs.setdefault(name, {"size": 0, "color": edge["node"]["color"]})
                entry["size"] += edge["size"]
        if not block["pageInfo"]["hasNextPage"]:
            break
        cursor = block["pageInfo"]["endCursor"]

    created = dt.datetime.fromisoformat(profile["createdAt"].replace("Z", "+00:00")).date()
    days, commits = {}, 0
    for year in range(created.year, today.year + 1):
        start = f"{year}-01-01T00:00:00Z"
        end = f"{year}-12-31T23:59:59Z" if year < today.year else today.strftime("%Y-%m-%dT23:59:59Z")
        col = gql(YEAR_Q, {"login": login, "from": start, "to": end}, token)["user"]["contributionsCollection"]
        commits += col["totalCommitContributions"]
        for week in col["contributionCalendar"]["weeks"]:
            for day in week["contributionDays"]:
                days[dt.date.fromisoformat(day["date"])] = day["contributionCount"]

    return build_stats(
        login=profile["login"], name=profile["name"] or profile["login"], days=days, today=today,
        commits=commits, prs=profile["pullRequests"]["totalCount"], issues=profile["issues"]["totalCount"],
        stars=stars, forks=forks, repos=repos, followers=profile["followers"]["totalCount"],
        following=profile["following"]["totalCount"], langs=langs,
    )


def compute_streaks(days, today):
    """Return ((current_len, start, end), (longest_len, start, end)); days = {date: count}."""
    if not days:
        return (0, None, None), (0, None, None)
    longest = (0, None, None)
    run_len, run_start, prev = 0, None, None
    for d in sorted(days):
        if days[d] > 0:
            if prev is not None and (d - prev).days == 1 and run_len:
                run_len += 1
            else:
                run_len, run_start = 1, d
            if run_len > longest[0]:
                longest = (run_len, run_start, d)
            prev = d
        else:
            run_len, prev = 0, None
    # current streak: a quiet "today" does not break it yet
    cursor = today if days.get(today, 0) > 0 else today - dt.timedelta(days=1)
    if days.get(cursor, 0) <= 0:
        return (0, None, None), longest
    end = cursor
    n = 0
    while days.get(cursor, 0) > 0:
        n += 1
        cursor -= dt.timedelta(days=1)
    return (n, cursor + dt.timedelta(days=1), end), longest


def build_stats(login, name, days, today, commits, prs, issues, stars, forks, repos, followers, following, langs):
    last_year_start = today - dt.timedelta(days=364)
    year_total = sum(c for d, c in days.items() if last_year_start <= d <= today)
    current, longest = compute_streaks(days, today)
    total_bytes = sum(v["size"] for v in langs.values()) or 1
    ranked = sorted(langs.items(), key=lambda kv: kv[1]["size"], reverse=True)
    languages = []
    for i, (n, v) in enumerate(ranked):
        languages.append({"name": n, "pct": 100.0 * v["size"] / total_bytes,
                          "color": v["color"] or FALLBACK_LANG_COLORS[i % len(FALLBACK_LANG_COLORS)]})
    return {
        "login": login, "name": name, "generated": today.isoformat(), "days": days, "today": today,
        "commits": commits, "prs": prs, "issues": issues, "stars": stars, "forks": forks, "repos": repos,
        "followers": followers, "following": following, "year_total": year_total,
        "current": current, "longest": longest, "languages": languages,
    }


def demo_stats(today):
    rnd = random.Random(7)
    days = {}
    d = today - dt.timedelta(days=3 * 365)
    streak_boost = 0
    while d <= today:
        busy = 0.55 if d.year >= today.year - 1 else 0.3
        n = 0
        if streak_boost > 0:
            n, streak_boost = rnd.randint(1, 9), streak_boost - 1
        elif rnd.random() < busy and d.weekday() < 6:
            n = int(rnd.expovariate(1 / 3.5)) + 1
            if rnd.random() < 0.06:
                streak_boost = rnd.randint(8, 40)
        days[d] = n
        d += dt.timedelta(days=1)
    for k in range(11):  # guarantee a live current streak
        days[today - dt.timedelta(days=k)] = max(days[today - dt.timedelta(days=k)], rnd.randint(1, 6))
    langs = {"Python": {"size": 520, "color": "#3572A5"}, "JavaScript": {"size": 300, "color": "#f1e05a"},
             "Jupyter Notebook": {"size": 240, "color": "#DA5B0B"}, "C++": {"size": 160, "color": "#f34b7d"},
             "HTML": {"size": 110, "color": "#e34c26"}, "Java": {"size": 70, "color": "#b07219"},
             "CSS": {"size": 40, "color": "#563d7c"}, "Shell": {"size": 18, "color": "#89e051"}}
    return build_stats("jpsxlr8", "Jai Pratap Singh", days, today, commits=1284, prs=47, issues=12, stars=38,
                       forks=9, repos=31, followers=64, following=40, langs=langs)


# --------------------------------------------------------------------------- rendering
def svg_open(height, title, desc, p, extra_css=""):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" viewBox="0 0 {WIDTH} {height}" role="img" aria-labelledby="t d">
<title id="t">{esc(title)}</title>
<desc id="d">{esc(desc)}</desc>
<defs>
<linearGradient id="g" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="{p['accent']}"/><stop offset="1" stop-color="{p['accent2']}"/></linearGradient>
<clipPath id="card"><rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{height - 1}" rx="16"/></clipPath>
</defs>
<style>
text{{font-family:{FONT}}}
.h{{font-size:20px;font-weight:700;fill:{p['text']}}}
.h2{{font-size:15px;font-weight:700;fill:{p['text']}}}
.m{{font-size:12px;fill:{p['muted']}}}
.s{{font-size:11px;fill:{p['muted']}}}
.l{{font-size:12px;font-weight:600;fill:{p['muted']}}}
.v{{font-size:25px;font-weight:700;fill:{p['text']}}}
.big{{font-size:30px;font-weight:800;fill:{p['text']}}}
.acc{{fill:{p['accent']}}}
.ic{{fill:none;stroke:{p['accent']};stroke-width:1.4;stroke-linecap:round;stroke-linejoin:round;color:{p['accent']}}}
@keyframes rise{{from{{opacity:0;transform:translateY(6px)}}to{{opacity:1;transform:none}}}}
@keyframes fade{{from{{opacity:0}}to{{opacity:1}}}}
.rise{{animation:rise .6s ease both}}
.fade{{animation:fade .5s ease both}}
{extra_css}
@media (prefers-reduced-motion:reduce){{*{{animation:none!important}}}}
</style>
<rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{height - 1}" rx="16" fill="{p['bg']}" stroke="{p['border']}"/>
<g clip-path="url(#card)"><rect width="{WIDTH}" height="4" fill="url(#g)"/></g>
"""


def render_overview(s, p, placeholder):
    h = 296
    name = "GitHub overview" if placeholder else f"{s['name']}"
    handle = "@jpsxlr8" if placeholder else f"@{s['login']}"
    cur_len, cur_a, cur_b = (0, None, None) if placeholder else s["current"]
    lon_len, lon_a, lon_b = (0, None, None) if placeholder else s["longest"]
    ring_r = 27
    circ = 2 * math.pi * ring_r
    frac = 0 if (placeholder or lon_len == 0) else min(1.0, cur_len / lon_len)
    extra = f"@keyframes ring{{from{{stroke-dasharray:0 {circ:.2f}}}}}.ring{{animation:ring 1.2s ease .3s both}}"
    out = [svg_open(h, f"GitHub overview for {handle}", "All-time totals, contributions in the last year and streaks.", p, extra)]

    out.append(f'<text x="{PAD}" y="46" class="h">{esc(name)}</text>')
    sub = "Waiting for the first update" if placeholder else f"{handle} · all-time totals"
    out.append(f'<text x="{PAD}" y="66" class="m">{esc(sub)}</text>')
    stamp = "Updates automatically" if placeholder else f"Updated {fmt_date(s['today'])}"
    out.append(f'<text x="{WIDTH - PAD}" y="46" class="s" text-anchor="end">{esc(stamp)}</text>')

    tiles = [("commit", "Commits", "commits"), ("pr", "Pull requests", "prs"), ("issue", "Issues", "issues"),
             ("star", "Stars earned", "stars"), ("repo", "Repositories", "repos"), ("people", "Followers", "followers")]
    gap = 12
    tw = (WIDTH - 2 * PAD - gap * (len(tiles) - 1)) / len(tiles)
    for i, (icon, label, key) in enumerate(tiles):
        x = PAD + i * (tw + gap)
        value = "–" if placeholder else compact(s[key])
        out.append(
            f'<g class="rise" style="animation-delay:{i * 70}ms">'
            f'<rect x="{x:.1f}" y="84" width="{tw:.1f}" height="76" rx="12" fill="{p["surface"]}" stroke="{p["border"]}"/>'
            f'<g class="ic" transform="translate({x + 14:.1f} 96)">{ICONS[icon]}</g>'
            f'<text x="{x + 36:.1f}" y="108" class="l">{esc(label)}</text>'
            f'<text x="{x + 14:.1f}" y="146" class="v">{esc(value)}</text></g>'
        )

    # streak panel
    py = 176
    out.append(f'<rect x="{PAD}" y="{py}" width="{WIDTH - 2 * PAD}" height="{h - py - 20}" rx="14" fill="{p["surface"]}" stroke="{p["border"]}"/>')
    third = (WIDTH - 2 * PAD) / 3
    cx = [PAD + third * (i + 0.5) for i in range(3)]
    for i in (1, 2):
        xx = PAD + third * i
        out.append(f'<line x1="{xx:.1f}" y1="{py + 16}" x2="{xx:.1f}" y2="{h - 36}" stroke="{p["border"]}"/>')

    year_val = "–" if placeholder else compact(s["year_total"])
    out.append(f'<g class="fade" style="animation-delay:300ms"><text x="{cx[0]:.1f}" y="{py + 44}" class="big" text-anchor="middle">{esc(year_val)}</text>'
               f'<text x="{cx[0]:.1f}" y="{py + 64}" class="l" text-anchor="middle">Contributions in the last year</text>'
               f'<text x="{cx[0]:.1f}" y="{py + 80}" class="s" text-anchor="middle">'
               f'{esc("" if placeholder else fmt_date(s["today"] - dt.timedelta(days=364)) + " – " + fmt_date(s["today"]))}</text></g>')

    ring_cy = py + 38
    out.append(f'<g class="fade" style="animation-delay:400ms"><circle cx="{cx[1]:.1f}" cy="{ring_cy}" r="{ring_r}" fill="none" stroke="{p["border"]}" stroke-width="5"/>'
               f'<circle class="ring" cx="{cx[1]:.1f}" cy="{ring_cy}" r="{ring_r}" fill="none" stroke="url(#g)" stroke-width="5" stroke-linecap="round" '
               f'stroke-dasharray="{frac * circ:.2f} {circ:.2f}" transform="rotate(-90 {cx[1]:.1f} {ring_cy})"/>'
               f'<text x="{cx[1]:.1f}" y="{ring_cy + 8}" class="v" text-anchor="middle" style="font-size:22px">{esc("–" if placeholder else cur_len)}</text></g>')
    cur_range = "" if (placeholder or not cur_len) else (fmt_date(cur_a, False) + " – " + fmt_date(cur_b, False))
    out.append(f'<text x="{cx[1]:.1f}" y="{py + 82}" class="l" text-anchor="middle">Current streak'
               f'{"" if placeholder or not cur_len else " · " + plural(cur_len, "day")}</text>')
    if cur_range:
        out.append(f'<text x="{cx[1]:.1f}" y="{py + 96}" class="s" text-anchor="middle">{esc(cur_range)}</text>')

    lon_val = "–" if placeholder else plural(lon_len, "day")
    lon_range = "" if (placeholder or not lon_len) else (fmt_date(lon_a) + " – " + fmt_date(lon_b))
    out.append(f'<g class="fade" style="animation-delay:500ms"><text x="{cx[2]:.1f}" y="{py + 44}" class="big" text-anchor="middle">{esc(lon_val)}</text>'
               f'<text x="{cx[2]:.1f}" y="{py + 64}" class="l" text-anchor="middle">Longest streak</text>'
               f'<text x="{cx[2]:.1f}" y="{py + 80}" class="s" text-anchor="middle">{esc(lon_range)}</text></g>')
    out.append("</svg>\n")
    return "".join(out)


def heat_level(count, thresholds):
    if count <= 0:
        return 0
    for i, t in enumerate(thresholds):
        if count <= t:
            return i + 1
    return 4


def render_activity(s, p, placeholder):
    cell, gap = 11, 3
    pitch = cell + gap
    left, top = PAD + 30, 82
    h = 222
    today = dt.date.today() if placeholder else s["today"]
    days = {} if placeholder else s["days"]
    sunday = today - dt.timedelta(days=(today.weekday() + 1) % 7)
    start = sunday - dt.timedelta(weeks=52)
    nonzero = sorted(c for d, c in days.items() if c > 0 and start <= d <= today)
    thr = [nonzero[int(len(nonzero) * q) - 1 if len(nonzero) * q >= 1 else 0] for q in (0.25, 0.5, 0.75)] if nonzero else [1, 2, 3]

    total = 0 if placeholder else s["year_total"]
    out = [svg_open(h, "Contribution activity", f"Contribution heatmap for the last year ({total} contributions).", p)]
    out.append(f'<text x="{PAD}" y="42" class="h2">Contribution activity</text>')
    right = "Waiting for the first update" if placeholder else f"{total:,} contributions in the last year"
    out.append(f'<text x="{WIDTH - PAD}" y="42" class="s" text-anchor="end">{esc(right)}</text>')

    for r, label in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        out.append(f'<text x="{PAD}" y="{top + r * pitch + cell - 1}" class="s">{label}</text>')

    last_month, last_col = None, -10
    cells = []
    for col in range(53):
        week_start = start + dt.timedelta(weeks=col)
        if week_start.month != last_month:
            if col - last_col >= 3 and col <= 50:
                out.append(f'<text x="{left + col * pitch}" y="{top - 9}" class="s">{week_start.strftime("%b")}</text>')
                last_col = col
            last_month = week_start.month
        for row in range(7):
            d = week_start + dt.timedelta(days=row)
            if d > today:
                continue
            c = days.get(d, 0)
            lvl = heat_level(c, thr)
            tip = "" if placeholder else f"<title>{c} contribution{'s' if c != 1 else ''} on {esc(d.strftime('%a'))}, {esc(fmt_date(d))}</title>"
            fill = p["skeleton"] if placeholder else p["heat"][lvl]
            cells.append(f'<rect class="fade" style="animation-delay:{col * 14}ms" x="{left + col * pitch}" y="{top + row * pitch}" '
                         f'width="{cell}" height="{cell}" rx="2.5" fill="{fill}">{tip}</rect>')
    out.extend(cells)

    ly = top + 7 * pitch + 22
    lx = WIDTH - PAD - (5 * pitch + 62 + 34)
    out.append(f'<text x="{lx}" y="{ly + 9}" class="s">Less</text>')
    for i in range(5):
        out.append(f'<rect x="{lx + 30 + i * pitch}" y="{ly}" width="{cell}" height="{cell}" rx="2.5" fill="{p["heat"][i]}"/>')
    out.append(f'<text x="{lx + 30 + 5 * pitch + 4}" y="{ly + 9}" class="s">More</text>')
    out.append("</svg>\n")
    return "".join(out)


def render_languages(s, p, placeholder):
    langs = [] if placeholder else s["languages"]
    top = langs[:8]
    rest = sum(l["pct"] for l in langs[8:])
    if rest > 0.05:
        top = top + [{"name": "Other", "pct": rest, "color": "#8b949e"}]
    cols, rows = 3, max(1, math.ceil(len(top) / 3)) if top else 1
    bar_y = 70
    h = bar_y + 12 + 30 + rows * 30 + 14
    out = [svg_open(h, "Top languages", "Share of code by language across public repositories.", p)]
    out.append(f'<text x="{PAD}" y="42" class="h2">Top languages</text>')
    out.append(f'<text x="{WIDTH - PAD}" y="42" class="s" text-anchor="end">'
               f'{esc("Waiting for the first update" if placeholder else "By code size, owned public repositories")}</text>')
    bw = WIDTH - 2 * PAD
    out.append(f'<clipPath id="bar"><rect x="{PAD}" y="{bar_y}" width="{bw}" height="12" rx="6"/></clipPath>')
    if not top:
        out.append(f'<rect x="{PAD}" y="{bar_y}" width="{bw}" height="12" rx="6" fill="{p["skeleton"]}"/>')
    else:
        total = sum(l["pct"] for l in top) or 1
        x = PAD
        out.append('<g clip-path="url(#bar)">')
        for i, l in enumerate(top):
            w = bw * l["pct"] / total
            out.append(f'<rect class="fade" style="animation-delay:{i * 90}ms" x="{x:.2f}" y="{bar_y}" width="{max(w, 1.5):.2f}" height="12" fill="{esc(l["color"])}"/>')
            x += w
        out.append("</g>")
    colw = bw / cols
    for i, l in enumerate(top):
        cx = PAD + (i % cols) * colw
        cy = bar_y + 12 + 34 + (i // cols) * 30
        out.append(f'<g class="rise" style="animation-delay:{i * 60}ms"><circle cx="{cx + 6:.1f}" cy="{cy - 4}" r="5.5" fill="{esc(l["color"])}"/>'
                   f'<text x="{cx + 20:.1f}" y="{cy}" class="l" style="fill:{p["text"]}">{esc(l["name"])}</text>'
                   f'<text x="{cx + colw - 22:.1f}" y="{cy}" class="m" text-anchor="end">{l["pct"]:.1f}%</text></g>')
    if placeholder:
        out.append(f'<text x="{PAD}" y="{bar_y + 52}" class="m">Run the “Update GitHub stats” workflow once to generate your cards.</text>')
    out.append("</svg>\n")
    return "".join(out)


# --------------------------------------------------------------------------- main
def write_all(stats, out_dir, placeholder):
    os.makedirs(out_dir, exist_ok=True)
    renderers = {"overview": render_overview, "activity": render_activity, "languages": render_languages}
    for theme, pal in PALETTES.items():
        for name, fn in renderers.items():
            path = os.path.join(out_dir, f"{name}-{theme}.svg")
            with open(path, "w", encoding="utf-8") as f:
                f.write(fn(stats, pal, placeholder))
    if not placeholder:
        summary = {k: stats[k] for k in ("login", "generated", "commits", "prs", "issues", "stars", "forks", "repos",
                                          "followers", "following", "year_total")}
        summary["current_streak"] = stats["current"][0]
        summary["longest_streak"] = stats["longest"][0]
        summary["languages"] = [{"name": l["name"], "pct": round(l["pct"], 2)} for l in stats["languages"]]
        with open(os.path.join(out_dir, "stats.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
            f.write("\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", default=os.environ.get("GH_LOGIN", "jpsxlr8"))
    ap.add_argument("--out", default="stats")
    ap.add_argument("--demo", action="store_true", help="use synthetic data (design preview only)")
    ap.add_argument("--placeholder", action="store_true", help="write empty 'waiting' cards")
    args = ap.parse_args()

    today = dt.datetime.now(dt.timezone.utc).date()
    if args.placeholder:
        stats = {"today": today}
    elif args.demo:
        stats = demo_stats(today)
    else:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            sys.exit("GH_TOKEN (or GITHUB_TOKEN) is required to fetch real data")
        stats = fetch_stats(args.user, token, today)
    write_all(stats, args.out, args.placeholder)
    print(f"Wrote cards to {args.out}/")


if __name__ == "__main__":
    main()
