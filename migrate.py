"""Copy playlists, followed artists and podcasts from one Spotify account to another.

    python migrate.py export      sign in as the OLD account, save its library to data/
    python migrate.py import      sign in as the NEW account, recreate everything
    python migrate.py verify      sign in as the NEW account, compare it with the export

Needs only the Python standard library. See README.md for the one-time setup.
The old account is only ever read from.
"""
import argparse
import base64
import hashlib
import html
import http.client
import http.server
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"
REDIRECT_PORT = 8888
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"

EXPORT_SCOPES = [
    "playlist-read-private", "playlist-read-collaborative",
    "user-follow-read", "user-library-read",
]
IMPORT_SCOPES = EXPORT_SCOPES + [
    "playlist-modify-public", "playlist-modify-private",
    "user-follow-modify", "user-library-modify", "ugc-image-upload",
]

# Optional extras: name -> (endpoint, key of the object inside each saved item)
EXTRAS = {
    "liked": ("/me/tracks", "track"),
    "albums": ("/me/albums", "album"),
    "episodes": ("/me/episodes", "episode"),
}

LIBRARY_BATCH = 40      # documented maximum for /me/library
PLAYLIST_BATCH = 100    # documented maximum for /playlists/{id}/items
MAX_WAIT = 300          # longest Retry-After we sit through before stopping
MAX_COVER_BASE64 = 256 * 1024


class Stop(Exception):
    """A problem the user has to act on. Printed without a traceback."""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class Ambiguous(Exception):
    """A write whose outcome is unknown (timeout, dropped connection, 5xx)."""


# ---------------------------------------------------------------- files

def save_json(path, value):
    """Write atomically, so an interrupted run never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_json(path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- sign-in

def token_request(form):
    request = urllib.request.Request(
        f"{ACCOUNTS}/api/token", data=urllib.parse.urlencode(form).encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise Stop(f"Spotify refused the sign-in: {error.read().decode(errors='replace')}")


def sign_in(client_id, scopes, which):
    """Authorization Code with PKCE. Tokens stay in memory and are never saved."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = f"{ACCOUNTS}/authorize?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
        "scope": " ".join(scopes), "state": state, "show_dialog": "true",
        "code_challenge_method": "S256", "code_challenge": challenge,
    })
    answer = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = dict(urllib.parse.parse_qsl(parsed.query))
            if parsed.path != "/callback" or query.get("state") != state:
                self.send_error(404)
                return
            answer.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<p>Done. You can close this tab and go back to the terminal.</p>")

        def log_message(self, *args):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", REDIRECT_PORT), Callback)
    except OSError as error:
        raise Stop(f"Port {REDIRECT_PORT} is in use, so the sign-in can't finish: {error}")
    print(f"\nSign in as the {which} account. If the browser shows the wrong account, "
          "choose 'Not you?' on Spotify's page.")
    print(f"If no browser opens, or you want a private window, open this link:\n{url}\n")
    webbrowser.open(url)
    server.timeout = 5
    deadline = time.monotonic() + 600
    try:
        while not answer:
            if time.monotonic() > deadline:
                raise Stop("Nobody signed in within 10 minutes. Run the command again.")
            server.handle_request()
    finally:
        server.server_close()
    if "code" not in answer:
        raise Stop(f"The sign-in was not approved ({answer.get('error', 'no code returned')}).")
    token = token_request({
        "grant_type": "authorization_code", "code": answer["code"],
        "redirect_uri": REDIRECT_URI, "client_id": client_id, "code_verifier": verifier,
    })
    return Client(client_id, token)


# ---------------------------------------------------------------- API client

class Client:
    def __init__(self, client_id, token):
        self.client_id = client_id
        self.token = token

    def refresh(self):
        fresh = token_request({
            "grant_type": "refresh_token", "refresh_token": self.token["refresh_token"],
            "client_id": self.client_id,
        })
        self.token = {**self.token, **fresh}

    def call(self, method, path, query=None, body=None, raw=None, content_type=None,
             repeatable=True):
        """Make one API call.

        repeatable=False is for writes that would duplicate something if sent twice:
        an unclear outcome raises Ambiguous instead of being retried.
        """
        url = path if path.startswith("http") else API + path
        if not url.startswith(API + "/"):
            raise Stop(f"Refusing to send the sign-in token to {url}")
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = raw
        if body is not None:
            data, content_type = json.dumps(body).encode(), "application/json"
        refreshed, failures = False, 0
        while True:
            request = urllib.request.Request(url, data=data, method=method)
            request.add_header("Authorization", "Bearer " + self.token["access_token"])
            if content_type:
                request.add_header("Content-Type", content_type)
            elif method == "PUT":
                request.add_header("Content-Length", "0")
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    text = response.read()
                    return json.loads(text) if text.strip() else None
            except urllib.error.HTTPError as error:
                message, reason = self._explain(error)
                if error.code == 401 and not refreshed:
                    self.refresh()
                    refreshed = True
                    continue
                if error.code == 401:
                    raise Stop("Spotify no longer accepts the sign-in. Run the command again.")
                if error.code == 429:
                    self._wait_or_stop(error, reason)
                    continue
                if error.code < 500:
                    raise ApiError(error.code, message)
                problem = f"HTTP {error.code}: {message}"
            except (urllib.error.URLError, http.client.HTTPException,
                    TimeoutError, ConnectionError) as error:
                problem = str(error)
            if not repeatable:
                raise Ambiguous(problem)
            failures += 1
            if failures > 5:
                raise Stop(f"Spotify is not responding ({problem}). "
                           "Run the same command later; it continues where it stopped.")
            time.sleep(2 ** failures)

    @staticmethod
    def _explain(error):
        text = error.read().decode(errors="replace")
        try:
            detail = json.loads(text)["error"]
            return detail.get("message", ""), detail.get("reason")
        except (ValueError, KeyError, TypeError, AttributeError):
            return text[:200], None

    @staticmethod
    def _wait_or_stop(error, reason):
        if reason == "QUOTA_EXCEEDED":
            raise Stop("Spotify's request quota for this app is used up for now. "
                       "Run the same command later; it continues where it stopped.")
        try:
            wait = int(error.headers.get("Retry-After", "5"))
        except ValueError:
            wait = 5
        if wait > MAX_WAIT:
            raise Stop(f"Spotify asks us to wait {wait // 60} minutes. "
                       "Run the same command after that; it continues where it stopped.")
        print(f"  Spotify asks us to slow down, waiting {wait}s...")
        time.sleep(wait + 1)

    def pages(self, path, query):
        page = self.call("GET", path, query={"limit": 50, **query})
        while True:
            page = page.get("artists", page)    # /me/following wraps its page
            yield from page["items"]
            if not page.get("next"):
                return
            page = self.call("GET", page["next"])


def who_am_i(client, which, assume_yes):
    try:
        me = client.call("GET", "/me")
    except ApiError as error:
        if error.status == 403:
            raise Stop("Spotify blocked this account. Add it under User Management for the app "
                       "in the Spotify dashboard, and check that the app owner has Premium.\n"
                       f"Spotify said: {error}")
        raise
    name = me.get("display_name") or me["id"]
    print(f"Signed in as {name} ({me['id']}).")
    if not assume_yes and input(f"Is this the {which} account? [y/N] ").strip().lower() != "y":
        raise Stop("Stopped. Nothing was changed.")
    return {"id": me["id"], "account_id": me.get("account_id"), "name": name}


def same_account(a, b):
    return a["id"] == b["id"] or bool(a["account_id"] and a["account_id"] == b["account_id"])


# ---------------------------------------------------------------- export

def read_playlist_items(client, playlist_id):
    items = []
    for entry in client.pages(f"/playlists/{playlist_id}/items",
                              {"limit": 100, "additional_types": "track,episode"}):
        item = entry.get("item") or entry.get("track") or {}
        items.append({
            "uri": item.get("uri"),
            "name": item.get("name") or "(no longer on Spotify)",
            "artists": ", ".join(a.get("name") or "" for a in item.get("artists") or []),
            "local": bool(entry.get("is_local")),
        })
    return items


def custom_cover(playlist):
    """URL of an uploaded cover, or None for covers Spotify generates by itself.

    Uploaded covers have image ids starting ab67706c. That is an observed pattern,
    not a documented one; if it changes, covers are skipped and nothing else breaks.
    """
    for image in playlist.get("images") or []:
        if "/ab67706c" in (image.get("url") or ""):
            return image["url"]
    return None


def download_cover(url, path):
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read()
    except (OSError, http.client.HTTPException):
        return False
    if not data.startswith(b"\xff\xd8"):    # Spotify only accepts JPEG back
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def run_export(client, args):
    me = who_am_i(client, "OLD", args.yes)
    export_path = args.data / "export.json"
    previous = load_json(export_path)
    if previous and not same_account(previous["account"], me):
        raise Stop(f"{export_path} belongs to {previous['account']['name']}. "
                   "Move that folder away, or pass a different --data folder.")
    known = {p["id"]: p for p in previous["playlists"]} if previous else {}
    export = {"account": me, "complete": False, "playlists": [], "artists": [], "shows": [],
              "extras": {}}

    print("Reading followed artists...")
    export["artists"] = [{"uri": a.get("uri"), "name": a.get("name")}
                         for a in client.pages("/me/following", {"type": "artist"})]
    print("Reading podcasts...")
    export["shows"] = [{"uri": s["show"].get("uri"), "name": s["show"].get("name")}
                       for s in client.pages("/me/shows", {}) if s.get("show")]
    for extra in args.include:
        path, key = EXTRAS[extra]
        print(f"Reading {extra}...")
        export["extras"][extra] = [{"uri": s[key].get("uri"), "name": s[key].get("name")}
                                   for s in client.pages(path, {}) if s.get(key)]

    print("Reading the playlist list...")
    listing = [p for p in client.pages("/me/playlists", {}) if p]
    unreadable = []
    for number, playlist in enumerate(listing, 1):
        owner = playlist.get("owner") or {}
        record = {
            "id": playlist["id"], "uri": playlist["uri"], "name": playlist["name"],
            "owned": owner.get("id") == me["id"],
            "owner": owner.get("display_name") or owner.get("id"),
            "description": html.unescape(playlist.get("description") or ""),
            "public": playlist.get("public") is True,
            "collaborative": bool(playlist.get("collaborative")),
            "snapshot_id": playlist.get("snapshot_id"),
        }
        print(f"  [{number}/{len(listing)}] {record['name']}")
        if record["owned"]:
            old = known.get(record["id"])
            if old and "items" in old and old["snapshot_id"] == record["snapshot_id"]:
                record["items"] = old["items"]      # unchanged since the last export
            else:
                try:
                    record["items"] = read_playlist_items(client, record["id"])
                except ApiError as error:
                    unreadable.append(f"{record['name']}: {error}")
                    continue
            cover = custom_cover(playlist)
            if cover:
                file = f"covers/{record['id']}.jpg"
                if download_cover(cover, args.data / file):
                    record["cover"] = file
        export["playlists"].append(record)
        # Keep finished playlists from an earlier export until this one catches up.
        done = {p["id"] for p in export["playlists"]}
        rest = [p for p in known.values() if p["id"] not in done]
        save_json(export_path, {**export, "playlists": export["playlists"] + rest})

    export["complete"] = not unreadable
    export["unreadable"] = unreadable
    save_json(export_path, export)
    owned = [p for p in export["playlists"] if p["owned"]]
    print(f"\nSaved to {export_path}:")
    print(f"  {len(owned)} own playlists with {sum(len(p['items']) for p in owned)} items")
    print(f"  {len(export['playlists']) - len(owned)} playlists followed from other people")
    print(f"  {len(export['artists'])} artists, {len(export['shows'])} podcasts")
    for extra, items in export["extras"].items():
        print(f"  {len(items)} {extra}")
    print_gone(export)
    lost = [(p["name"], i) for p in owned for i in p["items"] if not can_add(i)]
    if lost:
        print(f"  {len(lost)} playlist items can't be copied (local files or removed tracks):")
        for name, item in lost:
            print(f"    {name}: {item['name']} {item['artists']}".rstrip())
    if unreadable:
        raise Stop("Some playlists could not be read:\n  " + "\n  ".join(unreadable) +
                   "\nRun export again, or run import with --allow-incomplete to go on without them.")


# ---------------------------------------------------------------- import

def can_add(item):
    return (not item["local"] and
            (item["uri"] or "").startswith(("spotify:track:", "spotify:episode:")))


def library_groups(export):
    """(label, entries) for everything saved with /me/library, except playlists.

    Spotify still lists saved things it has since removed, but without a URI.
    Those can't be saved again, so they are left out here.
    """
    groups = [("artists", export["artists"]), ("podcasts", export["shows"]),
              *export["extras"].items()]
    return [(label, [e for e in entries if e["uri"]]) for label, entries in groups]


def print_gone(export):
    everything = [export["artists"], export["shows"], *export["extras"].values()]
    for (label, usable), entries in zip(library_groups(export), everything, strict=True):
        if len(usable) < len(entries):
            print(f"  {len(entries) - len(usable)} of the {label} can't be copied: "
                  "no longer on Spotify")


def chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def save_to_library(client, entries, skipped, on_saved):
    """PUT /me/library. Saving something twice is harmless, so retries are safe."""
    if not entries:
        return
    try:
        client.call("PUT", "/me/library", query={"uris": ",".join(e["uri"] for e in entries)})
    except ApiError as error:
        if error.status not in (400, 403, 404):
            raise
        if len(entries) == 1:
            skipped.append(f"{entries[0]['name']} ({entries[0]['uri']}): {error}")
            return
        middle = len(entries) // 2      # find the one entry Spotify rejects
        save_to_library(client, entries[:middle], skipped, on_saved)
        save_to_library(client, entries[middle:], skipped, on_saved)
        return
    on_saved([e["uri"] for e in entries])


def playlist_total(client, playlist_id):
    return client.call("GET", f"/playlists/{playlist_id}/items", query={"limit": 1})["total"]


def add_batch(client, playlist_id, batch, progress, save):
    """Add one batch in order, without ever adding it twice."""
    for attempt in range(6):
        try:
            client.call("POST", f"/playlists/{playlist_id}/items",
                        body={"uris": [i["uri"] for i in batch]}, repeatable=False)
        except Ambiguous as error:
            time.sleep(2 ** (attempt + 1))
            if playlist_total(client, playlist_id) < progress["added"] + len(batch):
                print(f"    Spotify hiccup ({error}), trying again...")
                continue
        except ApiError as error:
            if error.status != 400:
                raise
            if len(batch) == 1:
                progress["next"] += 1
                progress["skipped"].append(f"{batch[0]['name']} {batch[0]['artists']}: {error}")
                save()
                return
            middle = len(batch) // 2
            add_batch(client, playlist_id, batch[:middle], progress, save)
            add_batch(client, playlist_id, batch[middle:], progress, save)
            return
        progress["next"] += len(batch)
        progress["added"] += len(batch)
        save()
        return
    raise Stop("Spotify keeps failing. Run import again later; it continues where it stopped.")


def create_playlist(client, playlist, state):
    body = {"name": playlist["name"], "public": playlist["public"] and not playlist["collaborative"],
            "collaborative": playlist["collaborative"]}
    if playlist["description"]:
        body["description"] = playlist["description"]
    try:
        return client.call("POST", "/me/playlists", body=body, repeatable=False)["id"]
    except Ambiguous:
        pass
    # It may or may not exist now. Adopt an empty one with this name that isn't ours yet.
    time.sleep(3)
    taken = {p["new_id"] for p in state["playlists"].values()}
    for candidate in client.pages("/me/playlists", {}):
        if (candidate and candidate["name"] == playlist["name"] and candidate["id"] not in taken
                and (candidate.get("owner") or {}).get("id") == state["account"]["id"]
                and playlist_total(client, candidate["id"]) == 0):
            return candidate["id"]
    raise Stop("Spotify failed while creating a playlist. Run import again; "
               "it continues where it stopped.")


def import_playlist(client, playlist, state, save, data):
    items = [i for i in playlist["items"] if can_add(i)]
    progress = state["playlists"].get(playlist["id"])
    if not progress:
        new_id = create_playlist(client, playlist, state)
        progress = {"new_id": new_id, "next": 0, "added": 0, "skipped": [], "cover": False,
                    "uris": [i["uri"] for i in items]}
        state["playlists"][playlist["id"]] = progress
        save()
    elif progress["uris"] != [i["uri"] for i in items]:
        print("    Changed in the old account since it was copied. Keeping the first copy.")
        return
    if progress["next"] < len(items):
        batch = items[progress["next"]:progress["next"] + PLAYLIST_BATCH]
        # A crash between Spotify's answer and our save would leave the batch already added.
        if playlist_total(client, progress["new_id"]) == progress["added"] + len(batch):
            progress["next"] += len(batch)
            progress["added"] += len(batch)
            save()
    while progress["next"] < len(items):
        batch = items[progress["next"]:progress["next"] + PLAYLIST_BATCH]
        add_batch(client, progress["new_id"], batch, progress, save)
    if playlist.get("cover") and not progress["cover"]:
        encoded = base64.b64encode((data / playlist["cover"]).read_bytes())
        try:
            if len(encoded) > MAX_COVER_BASE64:
                raise ApiError(413, "the picture is larger than Spotify accepts")
            client.call("PUT", f"/playlists/{progress['new_id']}/images",
                        raw=encoded, content_type="image/jpeg")
        except ApiError as error:
            print(f"    Cover not copied: {error}")
        progress["cover"] = True
        save()


def load_export(args):
    export = load_json(args.data / "export.json")
    if not export:
        raise Stop("There is no export yet. Run 'python migrate.py export' first.")
    if not export["complete"] and not args.allow_incomplete:
        raise Stop("The export did not finish. Run 'python migrate.py export' again.")
    return export


def open_new_account(client, args, export):
    me = who_am_i(client, "NEW", args.yes)
    if same_account(me, export["account"]):
        raise Stop("This is the OLD account, the one the export came from. Nothing was changed. "
                   "Sign out at spotify.com or use a private window, then run this again.")
    return me


def run_import(client, args):
    export = load_export(args)
    me = open_new_account(client, args, export)
    state_path = args.data / f"import-{me['id']}.json"
    state = load_json(state_path) or {"account": me, "playlists": {}, "library": []}
    in_library = set(state["library"])

    def save():
        state["library"] = sorted(in_library)
        save_json(state_path, state)

    def on_saved(uris):
        in_library.update(uris)
        save()

    skipped = []
    print_gone(export)
    for label, entries in library_groups(export):
        # Oldest first, so "recently added" ends up in roughly the same order.
        todo = [e for e in reversed(entries) if e["uri"] not in in_library]
        print(f"Adding {len(todo)} {label}...")
        for batch in chunks(todo, LIBRARY_BATCH):
            save_to_library(client, batch, skipped, on_saved)

    playlists = export["playlists"]
    print(f"Adding {len(playlists)} playlists...")
    # Bottom of the list first, so the top playlist is created last and lands on top.
    for number, playlist in enumerate(reversed(playlists), 1):
        print(f"  [{number}/{len(playlists)}] {playlist['name']}")
        if playlist["owned"]:
            import_playlist(client, playlist, state, save, args.data)
        elif playlist["uri"] not in in_library:
            save_to_library(client, [playlist], skipped, on_saved)

    for playlist in playlists:
        progress = state["playlists"].get(playlist["id"], {})
        skipped += [f"{playlist['name']}: {s}" for s in progress.get("skipped", [])]
    print("\nImport finished.")
    if skipped:
        print(f"Spotify did not accept {len(skipped)} things:")
        for line in skipped:
            print("  " + line)
    print("Run 'python migrate.py verify' to compare the new account with the export.")


# ---------------------------------------------------------------- verify

def run_verify(client, args):
    export = load_export(args)
    me = open_new_account(client, args, export)
    state = load_json(args.data / f"import-{me['id']}.json")
    if not state:
        raise Stop("Nothing has been imported into this account yet.")
    problems = []
    followed = [p for p in export["playlists"] if not p["owned"]]
    print_gone(export)
    for label, entries in library_groups(export) + [("followed playlists", followed)]:
        missing = []
        for batch in chunks(entries, LIBRARY_BATCH):
            found = client.call("GET", "/me/library/contains",
                                query={"uris": ",".join(e["uri"] for e in batch)})
            missing += [e["name"] for e, ok in zip(batch, found, strict=True) if not ok]
        print(f"{label}: {len(entries) - len(missing)} of {len(entries)} present")
        problems += [f"{label}: {name} is missing" for name in missing]

    owned = [p for p in export["playlists"] if p["owned"]]
    good = 0
    for playlist in owned:
        progress = state["playlists"].get(playlist["id"])
        if not progress:
            problems.append(f"playlist {playlist['name']} was not created")
            continue
        try:
            actual = [i["uri"] for i in read_playlist_items(client, progress["new_id"])]
        except ApiError as error:
            problems.append(f"playlist {playlist['name']} could not be read: {error}")
            continue
        expected = [i["uri"] for i in playlist["items"] if can_add(i)]
        if actual == expected:
            good += 1
        elif len(actual) == len(expected):
            problems.append(f"playlist {playlist['name']}: right length, but some items differ")
        else:
            problems.append(f"playlist {playlist['name']}: {len(actual)} items, "
                            f"expected {len(expected)}")
    print(f"own playlists: {good} of {len(owned)} match exactly")
    if problems:
        print("\nDifferences:")
        for line in problems:
            print("  " + line)
        raise Stop(f"{len(problems)} differences found.")
    print("\nEverything in the export that can be copied is in the new account.")


# ---------------------------------------------------------------- command line

def client_id_from(args):
    config_path = HERE / "config.json"
    config = load_json(config_path, {})
    client_id = args.client_id or config.get("client_id")
    if not client_id:
        client_id = input("Client ID of your Spotify app (see README.md): ").strip()
    if not client_id:
        raise Stop("A Client ID is needed. README.md explains how to get one.")
    if client_id != config.get("client_id"):
        save_json(config_path, {"client_id": client_id})
    return client_id


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["export", "import", "verify"])
    parser.add_argument("--include", nargs="+", choices=list(EXTRAS), default=[],
                        help="with export: also copy liked songs, saved albums, saved episodes")
    parser.add_argument("--data", type=Path, default=HERE / "data", help="folder for the export")
    parser.add_argument("--client-id", help="remembered in config.json after the first run")
    parser.add_argument("--allow-incomplete", action="store_true",
                        help="import or verify even though some playlists could not be exported")
    parser.add_argument("--yes", action="store_true", help="skip the 'is this the right account' question")
    args = parser.parse_args(argv)
    if args.include and args.command != "export":
        parser.error("--include belongs to export; import copies whatever was exported")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        if args.command != "export":
            load_export(args)       # fail before the sign-in, not after
        which = "OLD" if args.command == "export" else "NEW"
        scopes = EXPORT_SCOPES if args.command == "export" else IMPORT_SCOPES
        client = sign_in(client_id_from(args), scopes, which)
        {"export": run_export, "import": run_import, "verify": run_verify}[args.command](client, args)
    except (Stop, ApiError) as error:
        print(f"\n{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
