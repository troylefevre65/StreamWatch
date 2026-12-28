# SPDX-License-Identifier: GPL-3.0-only
"""The page of the week's masters: which of the tracks that played were mastered loudest, and which most dynamically.

It is for the listener, at the Mac that plays, so it names the tracks. The collector writes it into its own folder,
where its database has the names already, and nothing sends it anywhere. The numbers are Music's own, which RateCue
reads in Music's log. This module only makes the page: it is given the plays and reads nothing.
"""
import html
import os
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

MOST_ROWS = 25


def tracks(plays):
    """One entry for each track, whatever album it came from, with how often it played. Of its plays it keeps the one
    that Music turned down most, since that is what the loudness cost."""
    found = {}
    for play in plays:
        key = (str(play["name"]).casefold(), str(play["artist"]).casefold(), play["loudness"], play["true_peak"])
        entry = found.get(key)
        if entry is None:
            found[key] = {**play, "plays": 1}
            continue
        entry["plays"] += 1
        if (play["level"] or 1000) < (entry["level"] or 1000):
            entry.update(level=play["level"], bits_kept=play["bits_kept"], track_depth=play["track_depth"])
    return list(found.values())


def number(value):
    """One decimal, a half rounded away from zero as RateCue does, with a real minus."""
    if value is None:
        return "—"
    rounded = Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{abs(rounded)}" if rounded >= 0 else f"−{abs(rounded)}"


def _day(ts):
    at = datetime.fromtimestamp(ts)
    return f"{at:%b} {at.day}, {at.year}"


def _bits(row):
    """What reached the device of a track's bits. "All" only where RateCue gave all of them: none given is not known."""
    kept, depth = row["bits_kept"], row["track_depth"]
    if kept is None or depth is None:
        return "—"
    return "all" if kept >= depth else f"{number(kept)} of {depth}"


def _table(rows):
    lines = []
    for row in rows:
        lines.append(
            f"<tr><td>{html.escape(str(row['name'] or '—'))}<small>{html.escape(str(row['artist'] or ''))}</small></td>"
            f"<td>{number(row['loudness'])}</td><td>{number(row['peaks_above_average'])}</td>"
            f"<td>{number(row['peaks_above_passage'])}</td>"
            f"<td>{'—' if row['level'] is None else str(row['level']) + '%'}</td><td>{_bits(row)}</td><td>{row['plays']}</td></tr>")
    return ("<table><thead><tr><th>Track</th><th>LUFS</th><th>Peaks above average, dB</th>"
            "<th>Peaks above loudest passage, dB</th><th>Music plays it at</th><th>Bits that get through</th>"
            "<th>Plays</th></tr></thead><tbody>" + "".join(lines) + "</tbody></table>")


STYLE = """
:root { color-scheme: light dark; --quiet: #6b6b70; --line: #d9d9de; }
@media (prefers-color-scheme: dark) { :root { --quiet: #9a9aa0; --line: #3a3a3e; } }
body { font: 15px/1.5 -apple-system, sans-serif; max-width: 60rem; margin: 2.5rem auto; padding: 0 1.5rem; }
h1 { font-size: 1.7rem; margin: 0 0 .3rem; } h2 { font-size: 1.15rem; margin: 2.2rem 0 .6rem; }
p { margin: .4rem 0; max-width: 46rem; } footer, small { color: var(--quiet); } footer { margin-top: 2.5rem; font-size: .87rem; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { text-align: right; vertical-align: top; padding: .45rem .5rem; border-bottom: 1px solid var(--line); }
th { font-size: .78rem; font-weight: 600; color: var(--quiet); vertical-align: bottom; }
th:first-child, td:first-child { text-align: left; padding-left: 0; width: 38%; } td small { display: block; }
"""


def page(plays, since, now):
    """The page as HTML, or None when RateCue gave no master of any play."""
    found = tracks(plays)
    if not found:
        return None
    loud = sorted((t for t in found if t["kind"] == "loudness_war"),
                  key=lambda t: (-t["loudness"], t["peaks_above_average"] or 0))
    dynamic = sorted((t for t in found if t["kind"] == "dynamic"), key=lambda t: -t["peaks_above_average"])

    def section(title, rows, none):
        more = f"<p><small>The first {MOST_ROWS} of {len(rows)}.</small></p>" if len(rows) > MOST_ROWS else ""
        return f"<h2>{title}</h2>" + (_table(rows[:MOST_ROWS]) + more if rows else f"<p>{none}</p>")

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>The week's masters</title><style>{STYLE}</style></head><body>
<h1>The week's masters</h1>
<p>{_day(since)} to {_day(now)}. Different tracks with a known master: {len(found)}. Loudness war: {len(loud)}.
Dynamic: {len(dynamic)}. Neither: {len(found) - len(loud) - len(dynamic)}.</p>
{section("The loudest", loud, "None at −9 LUFS or louder.")}
{section("The most dynamic", dynamic, "None by the rule below.")}
<footer>
<p><b>Loudness war:</b> mastered at −9 LUFS or louder. Music turns such a track down again in a station. As a rule a
track is made that loud by pressing its peaks down, and what is pressed out does not come back. The numbers do not say
whether that was done to this one: a steady sound has small peaks by nature.</p>
<p><b>Dynamic:</b> the highest peak stands 14 dB or more above the average, and 8 dB or more above the loudest three
seconds. No standard draws these lines. They are RateCue's.</p>
<p><b>Bits that get through:</b> how many of the track's own reach the device, as Music's level leaves them. RateCue works
that out, one bit for every 6 dB down, and nobody has measured it. A dash stands where RateCue does not know, as for a
lossy track or with Music's volume below 100%.</p>
<p>The numbers are Music's own, which RateCue reads in Music's log. This page is made on this Mac and is sent nowhere.</p>
</footer></body></html>
"""


def write(path, text):
    """Puts the page in place in one step, for this account alone to read: it names what was played."""
    new = path + ".new"
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
        out.write(text)
    os.replace(new, path)
