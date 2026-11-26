#!/usr/bin/env python3
"""Decide whether dist/ needs publishing, by comparing it with the live site.

Most days the wiki has not moved, and the bundle export.py builds differs from
the one already live in a single field: the generated_at stamp. Publishing it
anyway changes nothing a visitor can see, and it is not free. Every deploy is
followed by checks against live infrastructure - GitHub Pages, then Cloudflare -
and each of those can fail for reasons that have nothing to do with this
project. In November 2026 four runs went red that way, and three of the four
(the 16th, 24th and 25th) were on days with nothing new to publish: a burst of
503s from the CDN, a Pages deployment that reported success and never went
live, and a declared GitHub incident. Each was a red tick over a site that was
serving exactly what it should.

So the daily job asks first. This script fetches every file in dist/ from the
live site and compares bytes. The data file is compared with generated_at set
aside, since that is the one thing a rebuild always changes.

It answers "publish" unless every file matches. A file that cannot be fetched,
a live data file that will not parse, a mismatch of one byte: all of them
publish. Being wrong in that direction costs one unnecessary deploy, which is
what every run did before this existed. Being wrong in the other would leave a
real change unpublished, so nothing here is allowed to guess "unchanged".

That rule is also what makes a failed deploy heal itself. If a publish does not
land, the live site still differs from the next day's build, and the next run
publishes again without anyone asking it to.

Each request carries a query string unique to this run. Cloudflare keys its
cache on the query string and Pages ignores it, so every fetch is a miss at the
edge and reads what the origin is serving now - not what the edge has held for
up to a month.

    python3 livecheck.py                 # prints the verdict
    python3 livecheck.py --dist dist     # the same, spelled out

Always exits 0: the verdict is an answer, not a pass or a fail. In GitHub
Actions it is also written to $GITHUB_OUTPUT as publish=true or publish=false.
"""

import argparse
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import export

# Compared after parsing, with VOLATILE_KEYS removed. Everything else is bytes.
DATA_FILE = "data/venues.json"
VOLATILE_KEYS = ("generated_at",)

# Fetched like any other file, but its absence from the live site is not a
# difference. Pages reads the custom domain out of CNAME and may or may not
# also serve it; either is fine, and a 404 here must not force a daily deploy.
NOT_NECESSARILY_SERVED = ("CNAME",)

# Cloudflare writes its own block ("Cloudflare Managed content": content signals
# and crawler rules) above whatever robots.txt the origin serves. Ours arrives
# intact underneath it. For these files the live copy matches if it ends with
# ours; a change to our part still shows, because then it no longer does.
EDGE_MAY_PREPEND = ("robots.txt",)

# Cloudflare also adds a line to HTML on its way out: the script tag for its
# Web Analytics beacon, when that feature is on for the zone. Which visitors get
# it depends on where they are, and the Actions runner is one of them. Left in,
# it makes both pages differ from the build on every run, and this script would
# say "publish" daily for a reason that publishing cannot change.
#
# So that one tag is removed from the live copy before comparing, and only that
# tag: a script element whose src is on static.cloudflareinsights.com. Each time
# it is found the log says so, because the page's own Content-Security-Policy
# forbids the script and the privacy page says there is no analytics. The
# setting that adds it is in the Cloudflare dashboard, not in this repository.
EDGE_BEACON = re.compile(
    rb"<script\b[^>]*\bsrc=[\"']https://static\.cloudflareinsights\.com/"
    rb"[^>]*>\s*</script>")

ATTEMPTS = 3
RETRY_DELAY = 5     # seconds; Pages' CDN answers 503 in short bursts
TIMEOUT = 30


class Missing(Exception):
    """The live site answered 404 for a file."""


def fetch(url: str) -> bytes:
    """GET url. Retries what might be weather; a 404 is an answer and is not."""
    last: Exception | None = None
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY)
        request = urllib.request.Request(
            url, headers={"User-Agent": "findmaxscreen-livecheck"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise Missing(url) from None
            last = error
        except OSError as error:        # URLError, timeouts, resets
            last = error
    raise last


def comparable(name: str, body: bytes):
    """What two copies of a file are compared by."""
    if name != DATA_FILE:
        return body
    payload = json.loads(body)
    for key in VOLATILE_KEYS:
        payload.pop(key, None)
    return payload


def without_beacon(live: bytes, ours: bytes) -> tuple[bytes, bool]:
    """The live copy with Cloudflare's beacon tag taken out, and whether it was there.

    The tag arrives on a line of its own, and which side of it the line break
    belongs to is Cloudflare's business, so both are tried.
    """
    if not EDGE_BEACON.search(live) or EDGE_BEACON.search(ours):
        return live, False
    for pattern in (EDGE_BEACON.pattern + rb"\r?\n?",
                    rb"\r?\n?" + EDGE_BEACON.pattern):
        stripped = re.sub(pattern, b"", live)
        if stripped == ours:
            return stripped, True
    return EDGE_BEACON.sub(b"", live), True


def detail(live: bytes, ours: bytes, limit: int = 12, width: int = 220) -> list[str]:
    """A few lines showing where two copies part ways, for the log.

    "index.html differs" is not something anyone can act on from a run log, and
    the live copy is gone by the time someone reads it. So the difference
    itself is printed: for text, the changed lines; for anything else, the
    sizes and the first offset at which the bytes disagree.
    """
    lines = [f"live is {len(live):,} bytes, built is {len(ours):,}"]
    try:
        a, b = live.decode("utf-8").splitlines(), ours.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        first = next((i for i, (x, y) in enumerate(zip(live, ours)) if x != y),
                     min(len(live), len(ours)))
        return lines + [f"first differing byte at offset {first:,}"]
    changed = [line for line in difflib.unified_diff(a, b, "live", "built",
                                                     n=0, lineterm="")
               if line[:1] in "+-" and line[:3] not in ("+++", "---")]
    for line in changed[:limit]:
        lines.append(line if len(line) <= width else line[:width] + " ...")
    if len(changed) > limit:
        lines.append(f"... and {len(changed) - limit} more changed lines")
    return lines


def differences(dist: Path, site_url: str, token: str, get=fetch,
                notes: list[str] | None = None) -> list[str]:
    """Every reason dist/ is not what the live site is serving. Empty: none.

    notes, if given, collects things worth saying that are not differences.
    """
    files = sorted(p for p in dist.rglob("*") if p.is_file())
    if not files:
        return [f"{dist} is empty or missing"]

    reasons = []
    for path in files:
        name = path.relative_to(dist).as_posix()
        try:
            live = get(f"{site_url}{name}?ci={token}")
        except Missing:
            if name not in NOT_NECESSARILY_SERVED:
                reasons.append(f"{name}: not on the live site")
            continue
        except Exception as error:      # noqa: BLE001 - any failure publishes
            reasons.append(f"{name}: could not be fetched ({error})")
            continue
        try:
            ours = path.read_bytes()
            if name.endswith(".html"):
                live, had_beacon = without_beacon(live, ours)
                if had_beacon and notes is not None:
                    notes.append(f"{name}: Cloudflare added its analytics "
                                 f"beacon tag to the live copy (ignored)")
            if name in EDGE_MAY_PREPEND:
                same = live.endswith(ours)
            else:
                same = comparable(name, live) == comparable(name, ours)
        except ValueError as error:
            reasons.append(f"{name}: could not be compared ({error})")
            continue
        if not same:
            reasons.append(f"{name}: differs from the live copy")
            if name == DATA_FILE:
                # One line of a quarter of a megabyte: a line diff says nothing.
                a, b = comparable(name, live), comparable(name, ours)
                keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
                reasons.append(f"    sections that differ: {', '.join(keys)}")
            else:
                reasons.extend(f"    {line}" for line in detail(live, ours))
    return reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dist", type=Path, default=export.DIST_DIR)
    parser.add_argument("--url", default=export.SITE_URL)
    parser.add_argument("--token", default=None,
                        help="cache-busting value; defaults to the run id or "
                             "the clock")
    args = parser.parse_args(argv)

    token = args.token or os.environ.get("GITHUB_RUN_ID") or str(int(time.time()))
    notes: list[str] = []
    reasons = differences(args.dist, args.url, f"{token}-livecheck", notes=notes)
    for note in notes:
        print(f"  note {note}")

    if reasons:
        print(f"publish: dist/ is not what {args.url} is serving")
        for reason in reasons:
            print(f"  ..   {reason}")
    else:
        print(f"  ok   {args.url} already serves this build "
              f"(every file identical, {', '.join(VOLATILE_KEYS)} aside)")
        print("nothing to publish")

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a") as handle:
            handle.write(f"publish={'true' if reasons else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
