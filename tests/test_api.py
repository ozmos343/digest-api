"""digest-api contract tests: ingest auth, allowlist, dashboard shape.

temp dbs only; the http layer is exercised through a real loopback
server on an ephemeral port.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app  # noqa: E402
import publish  # noqa: E402


def edition(date="2026-12-12", **over):
    ed = {
        "date": date,
        "overview": "a day of systems",
        "notes": None,
        "generatedAt": "2026-12-12T12:28:31.000Z",
        "stories": [{
            "rank": 1, "title": "t", "url": "https://example.com/a",
            "discussionUrl": None, "source": "Hacker News",
            "points": 10, "comments": 2, "category": "code",
            "summary": "s", "keyDetail": None,
        }],
        "projects": [{"name": "p", "url": None, "description": "d"}],
    }
    ed.update(over)
    return ed


class NormalizeTest(unittest.TestCase):
    def test_allowlist_drops_secrets(self):
        ed = edition(token="nope", _internal=1)
        ed["stories"][0]["secret"] = "nope"
        clean = app.normalize_edition(ed)
        self.assertNotIn("token", clean)
        self.assertNotIn("_internal", clean)
        self.assertNotIn("secret", clean["stories"][0])

    def test_wrapped_edition(self):
        self.assertEqual(
            app.normalize_edition({"edition": edition()})["date"],
            "2026-12-12")

    def test_bad_date_and_empty_stories(self):
        with self.assertRaises(ValueError):
            app.normalize_edition(edition(date="12/12/2026"))
        with self.assertRaises(ValueError):
            app.normalize_edition(edition(stories=[]))

    def test_duplicate_ranks_rejected(self):
        ed = edition()
        ed["stories"].append(dict(ed["stories"][0]))
        with self.assertRaises(ValueError):
            app.normalize_edition(ed)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = app.connect(os.path.join(self.tmp.name, "d.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_latest_shape_and_upsert(self):
        self.assertTrue(app.upsert_edition(
            self.conn, app.normalize_edition(edition("2026-12-11"))))
        self.assertTrue(app.upsert_edition(
            self.conn, app.normalize_edition(edition("2026-12-12"))))
        # re-ingest same date replaces, does not duplicate
        self.assertFalse(app.upsert_edition(
            self.conn, app.normalize_edition(
                edition("2026-12-12", overview="rebuilt"))))
        payload = app.latest_payload(self.conn)
        self.assertEqual(payload["edition"]["date"], "2026-12-12")
        self.assertEqual(payload["edition"]["overview"], "rebuilt")
        self.assertEqual(payload["previousEdition"]["date"], "2026-12-11")
        self.assertEqual([a["date"] for a in payload["archive"]],
                         ["2026-12-12", "2026-12-11"])
        self.assertEqual(payload["archive"][0]["storyCount"], 1)
        self.assertEqual(payload["archive"][0]["projectCount"], 1)


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DIGEST_DB"] = os.path.join(self.tmp.name, "d.db")
        os.environ["DIGEST_WRITE_TOKEN"] = "test-token"
        app.connect().close()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def req(self, path, method="GET", body=None, token=None):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"}
                        if token else {})})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_ingest_requires_token_and_reads_are_public(self):
        status, _ = self.req("/digest/editions", "POST", edition())
        self.assertEqual(status, 401)
        status, _ = self.req("/digest/editions", "POST", edition(),
                             token="wrong")
        self.assertEqual(status, 401)
        status, body = self.req("/digest/editions", "POST", edition(),
                                token="test-token")
        self.assertEqual(status, 201)
        self.assertTrue(body["created"])
        status, body = self.req("/digest/latest.json")
        self.assertEqual(status, 200)
        self.assertEqual(body["edition"]["date"], "2026-12-12")
        self.assertNotIn("test-token", json.dumps(body))
        status, body = self.req("/digest/health")
        self.assertEqual((status, body["editions"], body["latest"]),
                         (200, 1, "2026-12-12"))
        status, _ = self.req("/digest/editions/2026-01-01.json")
        self.assertEqual(status, 404)


class PublishReadTest(unittest.TestCase):
    def test_reads_space_db_readonly(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "app.db")
            conn = sqlite3.connect(db)
            conn.executescript(
                "CREATE TABLE digests (id INTEGER PRIMARY KEY, date TEXT,"
                " overview TEXT, notes TEXT, generated_at INTEGER);"
                "CREATE TABLE stories (id INTEGER PRIMARY KEY,"
                " digest_id INTEGER, rank INTEGER, title TEXT, url TEXT,"
                " discussion_url TEXT, source TEXT, points INTEGER,"
                " comments INTEGER, category TEXT, summary TEXT,"
                " key_detail TEXT);"
                "CREATE TABLE projects (id INTEGER PRIMARY KEY,"
                " digest_id INTEGER, name TEXT, url TEXT,"
                " description TEXT);")
            conn.execute("INSERT INTO digests VALUES (1,'2026-12-12','o',"
                         "NULL,1765542511000)")
            conn.execute("INSERT INTO stories VALUES (1,1,1,'t',"
                         "'https://example.com',NULL,'Hacker News',1,2,"
                         "'code','s',NULL)")
            conn.commit()
            conn.close()
            eds = publish.read_editions(db, latest_only=True)
            self.assertEqual(len(eds), 1)
            self.assertEqual(eds[0]["date"], "2026-12-12")
            self.assertTrue(eds[0]["generatedAt"].endswith("Z"))
            self.assertEqual(eds[0]["stories"][0]["discussionUrl"], None)


if __name__ == "__main__":
    unittest.main()
