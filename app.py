#!/usr/bin/env python3
"""digest-api — daily tech digest editions as a database + api.

why this exists (Dec 12, 2026): digest editions are built daily in
the daily-tech-digest space (app.db on the muse vm), but the
dashboard runs as vercel serverless and cannot read that db, so the
dashboard digest section was snapshot-only — baked into the kv
snapshot by a sync, stale the moment a new edition landed. oz's
rule: that stuff should come from the api. so editions get ingested
here (publish.py, bearer token) and read back at request time.

same pattern as cads-api / tasks-api: stdlib python + sqlite, one
file, systemd on the ec2 box, caddy `handle /digest*` on
api.casuconsulto.click, backend 127.0.0.1:8009. provider-agnostic:
the contract is the endpoints below.

endpoints:
  GET  /digest                          manifest (html for browsers)
  GET  /digest/health                   liveness + edition count/latest
  GET  /digest/manifest.json            machine-readable front door
  GET  /digest/latest.json              dashboard shape: {edition,
                                        previousEdition, archive}
  GET  /digest/editions.json            archive list, newest first
  GET  /digest/editions/<date>.json     one edition by YYYY-MM-DD
  POST /digest/editions                 ingest one edition (Bearer
                                        token, env only); upsert by
                                        date, idempotent
  GET  /digest/.deploy-token            driver deploy proof (public
                                        nonce, grants nothing)

reads are public: editions already render on the dashboard's public
/view, so public read changes no scope. writes need the bearer
token (DIGEST_WRITE_TOKEN env; on the vm ~/.config/digest/write-token
mode 600; never in repo or chat). ingest is allowlist-validated —
only the edition fields below are stored, so a stray token/secret
field in a payload cannot be persisted or served back.
"""

import hmac
import html
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = "/digest"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_BODY = 2 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS editions (
    date TEXT PRIMARY KEY,
    overview TEXT NOT NULL,
    notes TEXT,
    generated_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stories (
    edition_date TEXT NOT NULL REFERENCES editions(date),
    rank INTEGER NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    discussion_url TEXT,
    source TEXT NOT NULL,
    points INTEGER,
    comments INTEGER,
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    key_detail TEXT,
    PRIMARY KEY (edition_date, rank)
);
CREATE TABLE IF NOT EXISTS projects (
    edition_date TEXT NOT NULL REFERENCES editions(date),
    idx INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT,
    description TEXT NOT NULL,
    PRIMARY KEY (edition_date, idx)
);
"""


def db_path():
    """Where the sqlite file lives (env DIGEST_DB, else ./data/digest.db)."""
    return os.environ.get(
        "DIGEST_DB",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "data", "digest.db"))


def connect(path=None):
    """Open the db, creating schema if needed."""
    path = path or db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def _str(v, field, required=True):
    if v is None:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(v, str):
        raise ValueError(f"{field} must be a string")
    return v


def _int_or_none(v, field):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{field} must be an integer or null")
    return v


def normalize_edition(payload):
    """Validate + allowlist one edition payload into a clean dict.

    Accepts the edition object itself or {"edition": {...}}. Only the
    known fields survive; anything else (tokens, internal flags) is
    dropped here and never stored. Raises ValueError with a reason.
    """
    if isinstance(payload, dict) and isinstance(payload.get("edition"), dict):
        payload = payload["edition"]
    if not isinstance(payload, dict):
        raise ValueError("edition must be a json object")
    date = _str(payload.get("date"), "date")
    if not DATE_RE.match(date):
        raise ValueError("date must be YYYY-MM-DD")
    stories_in = payload.get("stories")
    projects_in = payload.get("projects", [])
    if not isinstance(stories_in, list) or not stories_in:
        raise ValueError("stories must be a non-empty list")
    if not isinstance(projects_in, list):
        raise ValueError("projects must be a list")
    stories = []
    for i, s in enumerate(stories_in):
        if not isinstance(s, dict):
            raise ValueError(f"stories[{i}] must be an object")
        rank = s.get("rank", i + 1)
        if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
            raise ValueError(f"stories[{i}].rank must be a positive integer")
        stories.append({
            "rank": rank,
            "title": _str(s.get("title"), f"stories[{i}].title"),
            "url": _str(s.get("url"), f"stories[{i}].url"),
            "discussionUrl": _str(s.get("discussionUrl"),
                                  f"stories[{i}].discussionUrl", False),
            "source": _str(s.get("source"), f"stories[{i}].source"),
            "points": _int_or_none(s.get("points"), f"stories[{i}].points"),
            "comments": _int_or_none(s.get("comments"),
                                     f"stories[{i}].comments"),
            "category": _str(s.get("category"), f"stories[{i}].category"),
            "summary": _str(s.get("summary"), f"stories[{i}].summary"),
            "keyDetail": _str(s.get("keyDetail"),
                              f"stories[{i}].keyDetail", False),
        })
    if len({s["rank"] for s in stories}) != len(stories):
        raise ValueError("story ranks must be unique within an edition")
    stories.sort(key=lambda s: s["rank"])
    projects = []
    for i, p in enumerate(projects_in):
        if not isinstance(p, dict):
            raise ValueError(f"projects[{i}] must be an object")
        projects.append({
            "name": _str(p.get("name"), f"projects[{i}].name"),
            "url": _str(p.get("url"), f"projects[{i}].url", False),
            "description": _str(p.get("description"),
                                f"projects[{i}].description"),
        })
    return {
        "date": date,
        "overview": _str(payload.get("overview"), "overview"),
        "notes": _str(payload.get("notes"), "notes", False),
        "generatedAt": _str(payload.get("generatedAt"), "generatedAt"),
        "stories": stories,
        "projects": projects,
    }


def upsert_edition(conn, ed):
    """Insert or replace one edition (idempotent by date).

    Returns True when the date is new, False when it replaced one.
    """
    existed = conn.execute(
        "SELECT 1 FROM editions WHERE date=?", (ed["date"],)).fetchone()
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.execute("DELETE FROM stories WHERE edition_date=?", (ed["date"],))
        conn.execute("DELETE FROM projects WHERE edition_date=?", (ed["date"],))
        conn.execute(
            "INSERT INTO editions (date, overview, notes, generated_at,"
            " ingested_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(date) DO UPDATE SET overview=excluded.overview,"
            " notes=excluded.notes, generated_at=excluded.generated_at,"
            " ingested_at=excluded.ingested_at",
            (ed["date"], ed["overview"], ed["notes"], ed["generatedAt"], now))
        conn.executemany(
            "INSERT INTO stories (edition_date, rank, title, url,"
            " discussion_url, source, points, comments, category, summary,"
            " key_detail) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(ed["date"], s["rank"], s["title"], s["url"], s["discussionUrl"],
              s["source"], s["points"], s["comments"], s["category"],
              s["summary"], s["keyDetail"]) for s in ed["stories"]])
        conn.executemany(
            "INSERT INTO projects (edition_date, idx, name, url, description)"
            " VALUES (?,?,?,?,?)",
            [(ed["date"], i, p["name"], p["url"], p["description"])
             for i, p in enumerate(ed["projects"])])
    return existed is None


def load_edition(conn, date):
    """One edition in the space/dashboard shape, or None."""
    row = conn.execute(
        "SELECT * FROM editions WHERE date=?", (date,)).fetchone()
    if row is None:
        return None
    stories = [{
        "rank": r["rank"], "title": r["title"], "url": r["url"],
        "discussionUrl": r["discussion_url"], "source": r["source"],
        "points": r["points"], "comments": r["comments"],
        "category": r["category"], "summary": r["summary"],
        "keyDetail": r["key_detail"],
    } for r in conn.execute(
        "SELECT * FROM stories WHERE edition_date=? ORDER BY rank", (date,))]
    projects = [{
        "name": r["name"], "url": r["url"], "description": r["description"],
    } for r in conn.execute(
        "SELECT * FROM projects WHERE edition_date=? ORDER BY idx", (date,))]
    return {"date": row["date"], "overview": row["overview"],
            "notes": row["notes"], "generatedAt": row["generated_at"],
            "stories": stories, "projects": projects}


def archive(conn):
    """Archive list, newest first (dashboard archive shape + generatedAt)."""
    rows = conn.execute(
        "SELECT e.date, e.overview, e.generated_at,"
        " (SELECT COUNT(*) FROM stories s WHERE s.edition_date=e.date)"
        "   AS story_count,"
        " (SELECT COUNT(*) FROM projects p WHERE p.edition_date=e.date)"
        "   AS project_count"
        " FROM editions e ORDER BY e.date DESC").fetchall()
    return [{"date": r["date"], "overview": r["overview"],
             "generatedAt": r["generated_at"],
             "storyCount": r["story_count"],
             "projectCount": r["project_count"]} for r in rows]


def latest_payload(conn):
    """Dashboard digest shape: latest + previous edition + archive."""
    arch = archive(conn)
    if not arch:
        return {"edition": None, "previousEdition": None, "archive": []}
    edition = load_edition(conn, arch[0]["date"])
    previous = load_edition(conn, arch[1]["date"]) if len(arch) > 1 else None
    return {"edition": edition, "previousEdition": previous,
            "archive": arch}


MANIFEST = {
    "service": "digest-api",
    "description": "daily tech digest editions; public reads, "
                   "bearer-token ingest",
    "endpoints": {
        "GET /digest/health": "liveness + edition count/latest date",
        "GET /digest/latest.json": "dashboard shape {edition, "
                                   "previousEdition, archive}",
        "GET /digest/editions.json": "archive list, newest first",
        "GET /digest/editions/<YYYY-MM-DD>.json": "one edition",
        "POST /digest/editions": "ingest one edition (bearer token), "
                                 "upsert by date",
    },
}


def _authorized(handler):
    token = os.environ.get("DIGEST_WRITE_TOKEN", "")
    if not token:
        return False
    auth = handler.headers.get("Authorization", "")
    return hmac.compare_digest(auth, f"Bearer {token}")


class Handler(BaseHTTPRequestHandler):
    """HTTP routing for /digest*. Reads public, ingest authed."""

    server_version = "digest-api"

    def log_message(self, fmt, *args):  # keep journal quiet-ish
        pass

    def _send(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, indent=1) + "\n")

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        conn = connect()
        try:
            if path == BASE:
                if "text/html" in self.headers.get("Accept", ""):
                    items = "".join(
                        f"<li><code>{html.escape(k)}</code> — "
                        f"{html.escape(v)}</li>"
                        for k, v in MANIFEST["endpoints"].items())
                    return self._send(
                        200,
                        "<!doctype html><title>digest api</title>"
                        "<h1>digest api</h1><p>daily tech digest editions; "
                        f"public reads, bearer-token ingest.</p><ul>{items}"
                        "</ul>",
                        "text/html; charset=utf-8")
                return self._json(200, MANIFEST)
            if path == f"{BASE}/health":
                arch = archive(conn)
                return self._json(200, {
                    "ok": True, "service": "digest-api",
                    "editions": len(arch),
                    "latest": arch[0]["date"] if arch else None})
            if path == f"{BASE}/manifest.json":
                return self._json(200, MANIFEST)
            if path == f"{BASE}/latest.json":
                payload = latest_payload(conn)
                if payload["edition"] is None:
                    return self._json(404, {"ok": False,
                                            "error": "no editions yet"})
                return self._json(200, payload)
            if path == f"{BASE}/editions.json":
                return self._json(200, {"editions": archive(conn)})
            if path == f"{BASE}/.deploy-token":
                token_file = os.environ.get(
                    "DEPLOY_TOKEN_FILE",
                    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 ".deploy-token"))
                try:
                    with open(token_file, "rb") as f:
                        return self._send(200, f.read(),
                                          "text/plain; charset=utf-8")
                except OSError:
                    return self._json(404, {"ok": False,
                                            "error": "no deploy token"})
            m = re.match(rf"^{BASE}/editions/(\d{{4}}-\d{{2}}-\d{{2}})\.json$",
                         path)
            if m:
                ed = load_edition(conn, m.group(1))
                if ed is None:
                    return self._json(404, {"ok": False,
                                            "error": "no such edition"})
                return self._json(200, {"edition": ed})
            return self._json(404, {"ok": False, "error": "not found"})
        finally:
            conn.close()

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path != f"{BASE}/editions":
            return self._json(404, {"ok": False, "error": "not found"})
        if not _authorized(self):
            return self._json(401, {"ok": False, "error": "unauthorized"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"ok": False, "error": "bad body size"})
        try:
            payload = json.loads(self.rfile.read(length))
            ed = normalize_edition(payload)
        except (ValueError, json.JSONDecodeError) as e:
            return self._json(400, {"ok": False, "error": str(e)})
        conn = connect()
        try:
            created = upsert_edition(conn, ed)
        finally:
            conn.close()
        return self._json(201 if created else 200, {
            "ok": True, "date": ed["date"], "created": created,
            "storyCount": len(ed["stories"]),
            "projectCount": len(ed["projects"])})


def main():
    """Serve on DIGEST_PORT (default 8009), loopback only."""
    port = int(os.environ.get("DIGEST_PORT", "8009"))
    connect().close()  # create schema at boot, fail loud if db unwritable
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
