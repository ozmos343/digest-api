#!/usr/bin/env python3
"""publish digest editions from the space db to digest-api.

the daily edition is built by the daily-tech-digest space's
refreshDigest action (~12:28 UTC cron) into its app.db on the muse
vm. this script is the bridge: read that db read-only (immutable
uri, never written), shape each edition exactly like the space's
getDigest action, and POST it to https://api.casuconsulto.click/digest
ingest (upsert by date, so re-running is a no-op refresh).

usage:
    python3 publish.py            # publish every edition (seed/backfill)
    python3 publish.py --latest   # publish only the newest (daily step)
    python3 publish.py --dry-run  # print what would be sent, send nothing

token: $DIGEST_WRITE_TOKEN, else ~/.config/digest/write-token
(mode 600, minted by the deployment driver manifest). never printed.
api base: $DIGEST_API_BASE, else https://api.casuconsulto.click/digest.
space db: $DIGEST_SPACE_DB, else ~/workspace/ts-spaces/daily-tech-digest/app.db.

interim daily step (dec 12, 2026): until the refresh path publishes
itself, a daily agent cron after the 12:28 UTC build runs
`python3 ~/workspace/digest-api/publish.py --latest` and verifies
GET /digest/health shows today's date. see README "publishing".
"""

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_DB = os.path.expanduser(
    "~/workspace/ts-spaces/daily-tech-digest/app.db")
DEFAULT_BASE = "https://api.casuconsulto.click/digest"
TOKEN_FILE = os.path.expanduser("~/.config/digest/write-token")


def read_editions(db_path, latest_only=False):
    """Editions from the space db, read-only, getDigest-shaped."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM digests ORDER BY date DESC").fetchall()
        if latest_only:
            rows = rows[:1]
        editions = []
        for d in rows:
            stories = [{
                "rank": s["rank"], "title": s["title"], "url": s["url"],
                "discussionUrl": s["discussion_url"], "source": s["source"],
                "points": s["points"], "comments": s["comments"],
                "category": s["category"], "summary": s["summary"],
                "keyDetail": s["key_detail"],
            } for s in conn.execute(
                "SELECT * FROM stories WHERE digest_id=? ORDER BY rank",
                (d["id"],))]
            projects = [{
                "name": p["name"], "url": p["url"],
                "description": p["description"],
            } for p in conn.execute(
                "SELECT * FROM projects WHERE digest_id=? ORDER BY id",
                (d["id"],))]
            # generated_at is epoch ms in the space db (drizzle
            # timestamp_ms); getDigest serves it as iso.
            gen = d["generated_at"]
            if isinstance(gen, (int, float)):
                gen = datetime.fromtimestamp(
                    gen / 1000, tz=timezone.utc).isoformat().replace(
                        "+00:00", "Z")
            editions.append({
                "date": d["date"], "overview": d["overview"],
                "notes": d["notes"], "generatedAt": gen,
                "stories": stories, "projects": projects})
        return editions
    finally:
        conn.close()


def token():
    """Ingest token from env or the mode-600 vm file; never printed."""
    t = os.environ.get("DIGEST_WRITE_TOKEN", "").strip()
    if t:
        return t
    with open(TOKEN_FILE) as f:
        return f.read().strip()


def publish(base, tok, edition, attempts=3):
    """POST one edition to ingest; returns the api's json reply.

    Retries transient connection drops (the vm egress proxy flakes);
    safe because ingest is an idempotent upsert by date — a retry
    after a landed-but-unacknowledged post just replaces itself.
    """
    last = None
    for i in range(attempts):
        req = urllib.request.Request(
            f"{base}/editions",
            data=json.dumps(edition).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {tok}"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError:
            raise  # a real answer (401/400) — retrying won't change it
        except OSError as e:  # connection drop / timeout
            last = e
            if i < attempts - 1:
                time.sleep(2 * (i + 1))
    raise last


def main(argv=None):
    """CLI entry: publish editions, print one line per edition."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--latest", action="store_true",
                    help="only the newest edition")
    ap.add_argument("--dry-run", action="store_true",
                    help="print dates/counts, send nothing")
    args = ap.parse_args(argv)
    db = os.environ.get("DIGEST_SPACE_DB", DEFAULT_DB)
    base = os.environ.get("DIGEST_API_BASE", DEFAULT_BASE).rstrip("/")
    editions = read_editions(db, latest_only=args.latest)
    if not editions:
        print("no editions in space db", file=sys.stderr)
        return 1
    for ed in editions:
        line = (f"{ed['date']}: {len(ed['stories'])} stories, "
                f"{len(ed['projects'])} projects")
        if args.dry_run:
            print(f"dry-run would publish {line}")
            continue
        reply = publish(base, token(), ed)
        print(f"published {line} -> created={reply.get('created')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
