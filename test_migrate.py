"""Runs the whole migration against a small fake Spotify on this computer.

    python -m unittest test_migrate -v
"""
import contextlib
import http.server
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import migrate


def track(n):
    return {"uri": f"spotify:track:{n}", "name": f"Song {n}", "artists": [{"name": "Band"}]}


class FakeSpotify:
    """Enforces the documented limits and can be told to misbehave."""

    def __init__(self):
        self.users = {"old": self.user(), "new": self.user()}
        self.playlists = {}
        self.faults = []        # (method, path regex, kind), each used once
        self.bad_uris = set()
        self.gone = set()       # kinds with a saved entry Spotify has removed
        self.next_id = 0
        self.writes_to_old = 0
        self.login = "old"
        self.expired = set()
        self.token_count = 0

    @staticmethod
    def user():
        return {"playlists": [], "library": []}

    def add_playlist(self, user, name, items, owner=None, **extra):
        self.next_id += 1
        pid = f"pl{self.next_id}"
        self.playlists[pid] = {
            "id": pid, "uri": f"spotify:playlist:{pid}", "name": name, "description": "",
            "public": False, "collaborative": False, "snapshot_id": "s1", "images": [],
            "owner": {"id": owner or user, "display_name": owner or user}, "entries": items, **extra}
        self.users[user]["playlists"].insert(0, pid)
        return pid

    def handle(self, method, path, query, body, user):
        if method != "GET" and user == "old":
            self.writes_to_old += 1
        me = self.users[user]
        limit, offset = int(query.get("limit", 20)), int(query.get("offset", 0))

        def page(values, maximum):
            assert limit <= maximum, "limit too high"
            following = None
            if offset + limit < len(values):
                following = f"{migrate.API}{path}?" + urllib.parse.urlencode(
                    {**query, "offset": offset + limit})
            return 200, {"items": values[offset:offset + limit], "total": len(values), "next": following}

        def saved(kind):
            return [u for u in me["library"] if u.startswith(f"spotify:{kind}:")]

        if path == "/me":
            return 200, {"id": user, "display_name": user.title(), "account_id": "acc-" + user}
        if path == "/me/following":
            assert query["type"] == "artist"
            return 200, {"artists": page([{"uri": u, "name": u} for u in saved("artist")], 50)[1]}
        for name, key in (("shows", "show"), ("tracks", "track"), ("albums", "album"),
                          ("episodes", "episode")):
            if path == f"/me/{name}":
                gone = [{key: {"uri": None, "name": None}}] * (key in self.gone and user == "old")
                return page([{key: {"uri": u, "name": u}} for u in saved(key)] + gone, 50)
        if path == "/me/playlists" and method == "GET":
            return page([{k: v for k, v in self.playlists[p].items() if k != "entries"}
                         for p in me["playlists"]], 50)
        if path == "/me/playlists":
            assert not (body["collaborative"] and body["public"])
            pid = self.add_playlist(user, body["name"], [], public=body["public"],
                                    collaborative=body["collaborative"],
                                    description=body.get("description", ""))
            return 201, {"id": pid}
        if path.startswith("/me/library"):
            uris = query["uris"].split(",")
            assert len(uris) <= 40, "too many uris"
            if path.endswith("contains"):
                return 200, [u in me["library"] for u in uris]
            if self.bad_uris & set(uris):
                return 400, {"error": {"status": 400, "message": "bad uri"}}
            for uri in uris:
                if uri not in me["library"]:
                    me["library"].insert(0, uri)
            return 200, None
        match = re.fullmatch(r"/playlists/(\w+)/(items|images)", path)
        playlist = self.playlists[match[1]]
        if match[2] == "images":
            playlist["cover"] = body
            return 202, None
        if method == "GET":
            return page(playlist["entries"], 100)
        assert len(body["uris"]) <= 100, "too many items"
        if self.bad_uris & set(body["uris"]):
            return 400, {"error": {"status": 400, "message": "bad uri"}}
        playlist["entries"] += [{"is_local": False, "item": {"uri": u, "name": u}} for u in body["uris"]]
        return 201, {"snapshot_id": "x"}


def make_handler(fake):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, value, headers=()):
            data = b"" if value is None else json.dumps(value).encode()
            self.send_response(status)
            for name, text in headers:
                self.send_header(name, text)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do(self):
            url = urllib.parse.urlparse(self.path)
            query = dict(urllib.parse.parse_qsl(url.query))
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if url.path == "/authorize":
                back = query["redirect_uri"] + "?" + urllib.parse.urlencode(
                    {"code": "c", "state": query["state"]})
                return self.reply(302, None, [("Location", back)])
            if url.path == "/api/token":
                fake.token_count += 1
                return self.reply(200, {"access_token": f"{fake.login}-{fake.token_count}",
                                        "refresh_token": "r", "expires_in": 3600})
            token = self.headers["Authorization"].removeprefix("Bearer ")
            if token in fake.expired:
                return self.reply(401, {"error": {"status": 401, "message": "expired"}})
            path = url.path.removeprefix("/v1")
            fault = next((f for f in fake.faults if f[0] == self.command and re.search(f[1], path)), None)
            if fault:
                fake.faults.remove(fault)
                if fault[2] == "quota":
                    return self.reply(429, {"error": {"status": 429, "message": "Too many requests",
                                                      "reason": "QUOTA_EXCEEDED"}})
                if fault[2] == "slow":
                    return self.reply(429, {"error": {"status": 429, "message": "slow down"}},
                                      [("Retry-After", "1")])
                if fault[2] == "expire":
                    fake.expired.add(token)
                    return self.reply(401, {"error": {"status": 401, "message": "expired"}})
                if fault[2] == "lost":      # nothing happened, 502
                    return self.reply(502, None)
            is_json = "json" in (self.headers.get("Content-Type") or "")
            result = fake.handle(self.command, path, query, json.loads(raw) if is_json else raw,
                                 token.split("-")[0])
            if fault and fault[2] == "done-but-502":
                return self.reply(502, None)
            self.reply(*result)

        do_GET = do_PUT = do_POST = do

    return Handler


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSpotify()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.fake))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / "data"
        base = f"http://127.0.0.1:{server.server_port}"

        def browser(url):
            threading.Thread(target=lambda: urllib.request.urlopen(url).read(), daemon=True).start()

        for target, name, value in (
                (migrate, "API", base + "/v1"), (migrate, "ACCOUNTS", base),
                (migrate, "HERE", Path(folder.name)), (migrate.webbrowser, "open", browser),
                (migrate.time, "sleep", lambda seconds: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        old = self.fake.users["old"]
        old["library"] = ([f"spotify:artist:{n}" for n in range(95)] +
                          [f"spotify:show:{n}" for n in range(7)] +
                          [f"spotify:track:{n}" for n in range(60)])
        entries = [{"is_local": False, "item": track(n)} for n in range(250)]
        entries.insert(3, {"is_local": True, "item": {"uri": "spotify:local:x", "name": "My mp3"}})
        entries.insert(9, {"is_local": False, "item": None})
        entries.append(dict(entries[0]))        # the same song twice is allowed
        entries.append({"is_local": False, "item": {"uri": "spotify:episode:1", "name": "Ep"}})
        self.fake.add_playlist("old", "Big", entries, public=True, description="a &amp; b")
        self.fake.add_playlist("old", "Shared", [entries[0]], collaborative=True)
        self.fake.add_playlist("old", "Empty", [])
        self.fake.add_playlist("old", "Friend's mix", [], owner="friend")

    def run_tool(self, command, *extra, login=None, code=0):
        self.fake.login = login or ("old" if command == "export" else "new")
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = migrate.main([command, "--yes", "--client-id", "test",
                                   "--data", str(self.data), *extra])
        out.seek(0)
        text = out.read()
        self.assertEqual(result, code, text)
        return text

    def new_playlists(self):
        new = self.fake.users["new"]["playlists"]
        return [self.fake.playlists[p] for p in new]

    def big(self):
        return [e["item"]["uri"] for p in self.new_playlists() if p["name"] == "Big" for e in p["entries"]]

    EXPECTED_BIG = [f"spotify:track:{n}" for n in range(250)] + ["spotify:track:0", "spotify:episode:1"]

    def test_full_migration(self):
        self.assertIn("2 playlist items can't be copied", self.run_tool("export"))
        self.run_tool("import")
        self.assertEqual([p["name"] for p in self.new_playlists()], ["Empty", "Shared", "Big"])
        self.assertEqual(self.big(), self.EXPECTED_BIG)
        empty, shared, big = self.new_playlists()
        self.assertTrue(big["public"])
        self.assertEqual(big["description"], "a & b")
        self.assertTrue(shared["collaborative"])
        library = self.fake.users["new"]["library"]
        self.assertEqual([u for u in library if ":artist:" in u],
                         [f"spotify:artist:{n}" for n in range(95)])
        self.assertIn("spotify:playlist:pl4", library)
        self.assertFalse([u for u in library if ":track:" in u])    # liked songs are opt-in
        self.assertEqual(self.fake.writes_to_old, 0)
        self.assertIn("Everything in the export", self.run_tool("verify"))

    def test_second_import_adds_nothing(self):
        self.run_tool("export")
        self.run_tool("import")
        self.run_tool("import")
        self.assertEqual(len(self.new_playlists()), 3)
        self.assertEqual(self.big(), self.EXPECTED_BIG)

    def test_liked_songs_opt_in(self):
        self.run_tool("export", "--include", "liked")
        self.run_tool("import")
        self.assertEqual(len([u for u in self.fake.users["new"]["library"] if ":track:" in u]), 60)

    def test_saved_things_removed_from_spotify_are_skipped(self):
        self.fake.users["old"]["library"] += [f"spotify:episode:{n}" for n in range(49)]
        self.fake.gone = {"episode", "show"}
        self.assertIn("1 of the episodes can't be copied",
                      self.run_tool("export", "--include", "liked", "episodes"))
        self.run_tool("import")
        library = self.fake.users["new"]["library"]
        self.assertEqual(len([u for u in library if ":episode:" in u]), 49)
        self.run_tool("verify")

    def test_unclear_failures_do_not_duplicate(self):
        self.run_tool("export")
        self.fake.faults = [("POST", "/me/playlists", "done-but-502"),
                            ("POST", "/items", "done-but-502"), ("POST", "/items", "lost"),
                            ("PUT", "/me/library", "done-but-502"), ("GET", "/items", "slow"),
                            ("PUT", "/me/library", "expire")]
        self.run_tool("import")
        self.assertEqual(self.fake.faults, [])
        self.assertEqual(len(self.new_playlists()), 3)
        self.assertEqual(self.big(), self.EXPECTED_BIG)

    def test_quota_stop_then_resume(self):
        self.run_tool("export")
        real, calls = migrate.save_json, []

        def crash_after_second_batch(path, value):
            batches = [p for p in value.get("playlists", {}).values()] if "library" in value else []
            if batches and batches[0]["added"] == 200 and not calls:
                calls.append(1)
                raise KeyboardInterrupt     # Spotify has the batch, our file does not
            real(path, value)

        with mock.patch.object(migrate, "save_json", crash_after_second_batch):
            self.run_tool("import", code=1)
        self.fake.faults = [("POST", "/items", "quota")]
        self.assertIn("quota", self.run_tool("import", code=1))
        self.run_tool("import")
        self.assertEqual(self.big(), self.EXPECTED_BIG)
        self.run_tool("verify")

    def test_rejected_items_are_reported_and_the_rest_copied(self):
        self.run_tool("export")
        self.fake.bad_uris = {"spotify:track:120", "spotify:artist:50"}
        text = self.run_tool("import")
        self.assertIn("Spotify did not accept 2 things", text)
        self.assertEqual(self.big(), [u for u in self.EXPECTED_BIG if u != "spotify:track:120"])
        self.assertIn("2 differences", self.run_tool("verify", code=1))

    def test_refuses_to_import_into_the_old_account(self):
        self.run_tool("export")
        self.assertIn("OLD account", self.run_tool("import", login="old", code=1))
        self.assertEqual(self.fake.writes_to_old, 0)

    def test_interrupted_export_is_not_imported(self):
        self.fake.faults = [("GET", "/playlists/pl1/items", "quota")]
        self.run_tool("export", code=1)
        self.assertIn("did not finish", self.run_tool("import", code=1))
        self.run_tool("export")
        self.run_tool("import")
        self.assertEqual(self.big(), self.EXPECTED_BIG)

    def test_custom_cover_is_copied(self):
        self.run_tool("export")
        cover = self.data / "covers" / "pl1.jpg"
        cover.parent.mkdir()
        cover.write_bytes(b"\xff\xd8picture")
        export = migrate.load_json(self.data / "export.json")
        next(p for p in export["playlists"] if p["id"] == "pl1")["cover"] = "covers/pl1.jpg"
        migrate.save_json(self.data / "export.json", export)
        self.run_tool("import")
        big = next(p for p in self.new_playlists() if p["name"] == "Big")
        self.assertEqual(migrate.base64.b64decode(big["cover"]), b"\xff\xd8picture")


if __name__ == "__main__":
    unittest.main()
