"""Durable LAN highlight inbox and GitHub archive publisher (Python stdlib only)."""
import argparse
from contextlib import contextmanager
import base64
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import threading
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from db import clean_cover_url, merge, preserve_creation_date, quote_key, validate_tombstones

from device_covers import MAX_IMAGE, book_key, decode_metadata, image_kind, store_image, stored_path

MAX_BODY = 1024 * 1024
LOG = logging.getLogger("collector")


def health_proof(token, challenge):
    return hmac.new(token.encode("utf-8"), ("reader-bridge-healthz:" + challenge).encode("utf-8"), hashlib.sha256).hexdigest()


def _validate_string(value, name, maximum, required=True):
    if not isinstance(value, str) or len(value.encode("utf-8")) > maximum or (required and not value.strip()):
        raise ValueError("invalid " + name)
    return value


def validate_envelope(payload):
    if not isinstance(payload, dict):
        raise ValueError("body must be an object")
    source = payload.get("source")
    if source not in ("koreader", "crosspoint"):
        raise ValueError("unsupported source")
    device = _validate_string(payload.get("device_id"), "device_id", 256)
    records = payload.get("highlights")
    if not isinstance(records, list) or not 1 <= len(records) <= 128:
        raise ValueError("highlights must contain 1 to 128 records")
    return source, device, records


def validate_item(item):
    if not isinstance(item, dict):
        raise ValueError("highlight must be an object")
    if "deleted" in item and not isinstance(item["deleted"], bool):
        raise ValueError("deleted must be a boolean")
    if item.get("deleted") is True:
        record = {"id": _validate_string(item.get("id"), "id", 256), "deleted": True}
        metadata = ("book_title", "author", "text")
        if any(key in item for key in metadata):
            if not all(key in item for key in metadata):
                raise ValueError("deletion metadata requires book_title, author and text")
            record.update({key: _validate_string(item[key], key, size, key != "author") for key, size in (("book_title", 4096), ("author", 4096), ("text", 65536))})
    else:
        record = {key: _validate_string(item.get(key, ""), key, size, key != "author")
                  for key, size in (("id", 256), ("book_title", 4096), ("author", 4096), ("text", 65536))}
        for key, size in (("note", 65536), ("created_at", 128), ("location", 4096)):
            if key in item:
                record[key] = _validate_string(item[key], key, size, False)
        if clean_cover_url(item.get("cover_url")) and not record.get("deleted"):
            record['cover_url'] = clean_cover_url(item['cover_url'])
    return record


def validate(payload):
    source, device, records = validate_envelope(payload)
    clean = []
    seen = set()
    for item in records:
        record = validate_item(item)
        if record["id"] in seen:
            raise ValueError("duplicate id within batch")
        seen.add(record["id"])
        clean.append(record)
    return source, device, clean


class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS inbox (source TEXT, device TEXT, id TEXT, payload TEXT NOT NULL, revision TEXT NOT NULL, published TEXT, PRIMARY KEY(source,device,id))")
            con.execute("CREATE TABLE IF NOT EXISTS quote_history (source TEXT, device TEXT, id TEXT, quote_key TEXT, PRIMARY KEY(source,device,id,quote_key))")
            con.execute("CREATE TABLE IF NOT EXISTS book_covers (book_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL, extension TEXT NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS tombstones (quote_key TEXT PRIMARY KEY, published INTEGER NOT NULL DEFAULT 0)")
            # Existing inboxes acquire key history without losing or requeuing quotes.
            for source, device, ident, payload in con.execute("SELECT source,device,id,payload FROM inbox"):
                item = json.loads(payload)
                if not item.get("deleted"):
                    con.execute("INSERT OR IGNORE INTO quote_history VALUES(?,?,?,?)", (source, device, ident, item_key(item)))

        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA synchronous=FULL")
            con.execute("PRAGMA secure_delete=ON")
            with con:
                yield con
        finally:
            con.close()

    def _store_records(self, source, device, records):
        with self.connect() as con:
            # Serialize acceptance against other clients so a delete always dominates
            # an upsert, regardless of which request acquired the write lock first.
            con.execute("BEGIN IMMEDIATE")
            for record in records:
                identity = (source, device, record["id"])
                previous = con.execute("SELECT payload FROM inbox WHERE source=? AND device=? AND id=?", identity).fetchone()
                was_deleted = bool(previous and json.loads(previous[0]).get("deleted"))
                key = item_key(record) if "text" in record else None
                if key:
                    con.execute("INSERT OR IGNORE INTO quote_history VALUES(?,?,?,?)", identity + (key,))
                globally_deleted = key and con.execute("SELECT 1 FROM tombstones WHERE quote_key=?", (key,)).fetchone()
                if globally_deleted and not record.get("deleted") and previous and not was_deleted:
                    previous_item = json.loads(previous[0])
                    if item_key(previous_item) != key:
                        # A stale replay of an old deleted version must not replace
                        # a newer, different live excerpt on this annotation ID.
                        continue
                if record.get("deleted") or was_deleted or globally_deleted:
                    keys = ([row[0] for row in con.execute("SELECT quote_key FROM quote_history WHERE source=? AND device=? AND id=?", identity)]
                            if record.get("deleted") else ([key] if key else []))
                    con.executemany("INSERT OR IGNORE INTO tombstones(quote_key) VALUES(?)", [(k,) for k in keys])
                    record = {"id": record["id"], "deleted": True}
                elif previous and not was_deleted:
                    # Older clients may replay an undated copy after enrichment.
                    old = json.loads(previous[0])
                    preserve_creation_date(record, old)
                    if not record.get('cover_url') and clean_cover_url(old.get('cover_url')) and item_key(record) == item_key(old):
                        record['cover_url'] = old['cover_url']
                data = json.dumps(record, ensure_ascii=False, sort_keys=True)
                revision = hashlib.sha256(data.encode()).hexdigest()
                con.execute("INSERT INTO inbox(source,device,id,payload,revision) VALUES(?,?,?,?,?) ON CONFLICT(source,device,id) DO UPDATE SET payload=excluded.payload,revision=excluded.revision", identity + (data, revision))
            self._scrub_deleted(con)
        return [record["id"] for record in records]

    def accept(self, payload):
        source, device, records = validate(payload)
        return self._store_records(source, device, records)

    def accept_batch(self, payload):
        source, device, records = validate_envelope(payload)
        valid = []
        rejected = []
        seen = set()
        for item in records:
            item_id = item.get("id") if isinstance(item, dict) else None
            valid_id = item_id if isinstance(item_id, str) and item_id.strip() and len(item_id.encode("utf-8")) <= 256 else None
            try:
                record = validate_item(item)
            except ValueError as exc:
                rejected.append({"id": valid_id, "error": str(exc)})
                continue
            if record["id"] in seen:
                rejected.append({"id": None, "error": "duplicate id within batch"})
                continue
            seen.add(record["id"])
            valid.append(record)
        accepted = self._store_records(source, device, valid) if valid else []
        return accepted, rejected

    def accept_cover(self, title, author, data, content_type):
        extension = image_kind(data)
        if content_type != {'jpg': 'image/jpeg', 'png': 'image/png'}[extension]:
            raise ValueError('Cover content type does not match image')
        key = book_key(title, author)
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            existing = con.execute('SELECT sha256,extension FROM book_covers WHERE book_key=?', (key,)).fetchone()
            # Keep the first usable automatic cover. A delayed retry from another
            # reader must not replace it; users can always choose a manual cover.
            if existing and stored_path(Path(self.path).parent, *existing):
                return existing[0]
            digest, extension = store_image(Path(self.path).parent, data)
            con.execute('INSERT INTO book_covers VALUES(?,?,?) ON CONFLICT(book_key) DO UPDATE SET sha256=excluded.sha256,extension=excluded.extension',
                        (key, digest, extension))
        return digest

    def pending(self):
        with self.connect() as con:
            return con.execute("SELECT source,device,id,payload,revision FROM inbox WHERE published IS NULL OR published != revision ORDER BY source,device,id").fetchall()

    def acknowledge(self, rows):
        with self.connect() as con:
            con.executemany("UPDATE inbox SET published=? WHERE source=? AND device=? AND id=? AND revision=?", [(r[4], r[0], r[1], r[2], r[4]) for r in rows])


    @staticmethod
    def _scrub_deleted(con):
        # Only erase a row when its current quote is deleted. A historical key
        # must not erase a newer, different excerpt on another reader.
        candidates = con.execute("SELECT DISTINCT i.source,i.device,i.id,i.payload FROM inbox i JOIN quote_history h ON i.source=h.source AND i.device=h.device AND i.id=h.id JOIN tombstones t ON h.quote_key=t.quote_key").fetchall()
        deleted = {row[0] for row in con.execute("SELECT quote_key FROM tombstones")}
        for source, device, ident, payload in candidates:
            item = json.loads(payload)
            if not item.get("deleted") and item_key(item) in deleted:
                data = json.dumps({"id": ident, "deleted": True}, ensure_ascii=False, sort_keys=True)
                revision = hashlib.sha256(data.encode()).hexdigest()
                con.execute("UPDATE inbox SET payload=?,revision=? WHERE source=? AND device=? AND id=?", (data, revision, source, device, ident))

    def tombstones(self, pending=False):
        with self.connect() as con:
            query = "SELECT quote_key FROM tombstones" + (" WHERE published=0" if pending else "")
            return {row[0] for row in con.execute(query)}

    def remember_tombstones(self, keys):
        with self.connect() as con:
            con.executemany("INSERT OR IGNORE INTO tombstones(quote_key,published) VALUES(?,1)", [(k,) for k in keys])
            self._scrub_deleted(con)

    def import_tombstones(self, keys):
        keys = validate_tombstones(keys)
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.executemany("INSERT OR IGNORE INTO tombstones(quote_key,published) VALUES(?,0)", [(key,) for key in keys])
            self._scrub_deleted(con)
        return sorted(keys)

    def acknowledge_tombstones(self, keys):
        with self.connect() as con:
            con.executemany("UPDATE tombstones SET published=1 WHERE quote_key=?", [(k,) for k in keys])


def item_key(item):
    return quote_key({"book_title": item["book_title"], "author": item["author"], "highlight": item["text"]})


def archive_rows(rows):
    quotes = []
    for source, device, ident, payload, revision in rows:
        item = json.loads(payload)
        if item.get("deleted"):
            continue
        quote = {"highlight": item["text"], "book_title": item["book_title"], "author": item["author"], "cover_url": clean_cover_url(item.get("cover_url"))}
        preserve_creation_date(quote, item)
        quotes.append(quote)
    return quotes


class GitHub:
    def __init__(self, repo, branch=None, executable="gh"):
        self.repo, self.branch, self.executable = repo, branch, executable

    def api(self, endpoint, method="GET", data=None):
        command = [self.executable, "api", endpoint, "--method", method]
        if data is not None:
            command += ["--input", "-"]
        result = subprocess.run(command, input=json.dumps(data) if data is not None else None, capture_output=True, text=True, timeout=45)
        if result.returncode:
            # Do not print gh response bodies, credentials, or highlight text into logs.
            raise RuntimeError("GitHub API request failed (exit %d)" % result.returncode)
        return json.loads(result.stdout)

    def read(self):
        from urllib.parse import quote
        if self.branch is None:
            self.branch = self.api("repos/" + self.repo)["default_branch"]
        head = self.api("repos/%s/git/ref/heads/%s" % (self.repo, quote(self.branch, safe="/")))["object"]["sha"]
        commit = self.api("repos/%s/git/commits/%s" % (self.repo, head))
        tree_sha = commit["tree"]["sha"]
        tree = self.api("repos/%s/git/trees/%s" % (self.repo, tree_sha))
        if tree.get("truncated"):
            raise ValueError("remote tree truncated")
        files = {entry["path"]: entry for entry in tree["tree"]}
        def read_json(name, default=None):
            if name not in files:
                if default is not None:
                    return default
                raise ValueError("missing archive")
            entry = files[name]
            if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
                raise ValueError("unexpected archive file type")
            blob = self.api("repos/%s/git/blobs/%s" % (self.repo, entry["sha"]))
            if blob.get("encoding") != "base64":
                raise ValueError("unexpected blob encoding")
            return json.loads(base64.b64decode(blob["content"]))
        quotes = read_json("highlights.json")
        if not isinstance(quotes, list) or any(not isinstance(q, dict) or not all(isinstance(q.get(k), str) for k in ("highlight", "book_title", "author")) for q in quotes):
            raise ValueError("remote archive has unexpected schema")
        tombstones = validate_tombstones(read_json("highlight-tombstones.json", []))
        return quotes, tombstones, {"head": head, "tree": tree_sha}

    def write(self, quotes, tombstones, snapshot):
        from urllib.parse import quote
        entries = [{"path": path, "mode": "100644", "type": "blob", "content": json.dumps(content, ensure_ascii=False, indent=2) + "\n"}
                   for path, content in (("highlights.json", quotes), ("highlight-tombstones.json", sorted(tombstones)))]
        tree = self.api("repos/%s/git/trees" % self.repo, "POST", {"base_tree": snapshot["tree"], "tree": entries})
        commit = self.api("repos/%s/git/commits" % self.repo, "POST", {"message": "Sync reader highlights and deletions", "tree": tree["sha"], "parents": [snapshot["head"]]})
        # A concurrent descendant of snapshot.head makes this sibling commit
        # non-fast-forward; GitHub rejects it and publish_once rereads both files.
        self.api("repos/%s/git/refs/heads/%s" % (self.repo, quote(self.branch, safe="/")), "PATCH", {"sha": commit["sha"], "force": False})


def publish_once(store, github, attempts=3):
    rows = store.pending()
    local_tombstones = store.tombstones()
    if not rows and not store.tombstones(pending=True):
        return 0
    additions = archive_rows(rows)
    for attempt in range(attempts):
        try:
            current, remote_tombstones, snapshot = github.read()
            store.remember_tombstones(remote_tombstones)
            deleted = remote_tombstones | local_tombstones
            updated = merge(current, additions, deleted)
            if current != updated or deleted != remote_tombstones:
                github.write(updated, deleted, snapshot)
            store.acknowledge(rows)
            store.acknowledge_tombstones(local_tombstones)
            return len(rows)
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired):
            if attempt + 1 == attempts:
                raise
    return 0


def server(store, token, host, port):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, format, *args):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _is_local_client(self):
            peer = self.client_address[0]
            local = self.connection.getsockname()[0]
            return peer in ("127.0.0.1", "::1") or peer == local

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != "/healthz":
                return self.reply(404, {"error": "not found"})
            payload = {"status": "ok", "service": "reader-bridge"}
            if parsed.query:
                params = parse_qs(parsed.query, strict_parsing=False)
                values = params.get("challenge", [])
                challenge = values[0] if len(values) == 1 else None
                if (isinstance(challenge, str) and 32 <= len(challenge) <= 64
                        and all(c in "0123456789abcdefABCDEF" for c in challenge)
                        and self._is_local_client()):
                    payload["proof"] = health_proof(token, challenge)
            self.reply(200, payload)

        def do_POST(self):
            if self.path not in ("/v1/highlights", "/v1/tombstones", "/v1/covers"):
                return self.reply(404, {"error": "not found"})
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
                return self.reply(401, {"error": "unauthorized"})
            rejected = []
            try:
                if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                    raise ValueError("Content-Length required")
                length = int(self.headers["Content-Length"])
                if not 0 < length <= (MAX_IMAGE if self.path == '/v1/covers' else MAX_BODY):
                    return self.reply(413, {"error": "body exceeds limit"})
                if self.path == '/v1/covers':
                    if self.headers.get_content_type() not in ('image/jpeg', 'image/png'):
                        return self.reply(415, {'error': 'JPEG or PNG required'})
                    if len(self.headers.get_all('X-Book-Title', [])) != 1 or len(self.headers.get_all('X-Book-Author', [])) != 1:
                        raise ValueError('Cover metadata headers required')
                    title = decode_metadata(self.headers['X-Book-Title'], required=True)
                    author = decode_metadata(self.headers['X-Book-Author'])
                    data = self.rfile.read(length)
                    if len(data) != length:
                        raise ValueError('Incomplete cover')
                    digest = store.accept_cover(title, author, data, self.headers.get_content_type())
                    return self.reply(200, {'status': 'stored', 'sha256': digest})
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {"error": "application/json required"})
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("incomplete request")
                payload = json.loads(body)
                if self.path == '/v1/tombstones':
                    if not isinstance(payload, dict) or set(payload) != {'tombstones'}:
                        raise ValueError('invalid tombstone batch')
                    accepted = store.import_tombstones(payload['tombstones'])
                else:
                    accepted, rejected = store.accept_batch(payload)
            except (ValueError, UnicodeError):
                return self.reply(400, {"error": "invalid highlight batch"})
            except (sqlite3.Error, OSError):
                LOG.exception("Local storage failure")
                return self.reply(503, {"error": "storage unavailable; retry"})
            if self.path == "/v1/highlights":
                rejected_ids = [item["id"] for item in rejected if item["id"] is not None]
                if not accepted:
                    error_payload = {"error": "invalid highlight batch"}
                    if rejected_ids:
                        error_payload["rejected"] = rejected_ids
                    return self.reply(400, error_payload)
                if rejected:
                    LOG.warning("Rejected %d invalid highlight(s) in batch; stored %d", len(rejected), len(accepted))
                    return self.reply(200, {"accepted": accepted, "rejected": rejected_ids, "status": "partial"})
            self.reply(200, {"accepted": accepted, "status": "stored"})
    return ThreadingHTTPServer((host, port), Handler)


def initialize(directory):
    directory = Path(directory).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    token_path = directory / "token"
    try:
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as output:
            output.write(secrets.token_urlsafe(32) + "\n")
    os.chmod(token_path, 0o600)
    token = token_path.read_text().strip()
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("token file must contain a random ASCII token of at least 32 characters")
    return directory, token


def publication_status(directory, state, error=None):
    """Best-effort diagnostic state; failure must never stop durable inbox retries."""
    from datetime import datetime, timezone
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".publication-status-", delete=False) as output:
            temporary = Path(output.name)
            json.dump({"status": state, "attempted_at": datetime.now(timezone.utc).isoformat(), "error_type": error}, output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(Path(directory) / "publication-status.json")
    except OSError as exc:
        LOG.warning("Could not update publication status (%s)", type(exc).__name__)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def publisher_loop(store, github, directory, stop, interval):
    while not stop.is_set():
        try:
            count = publish_once(store, github)
        except Exception as exc:
            publication_status(directory, "pending", type(exc).__name__)
            LOG.warning("Publication pending; will retry (%s)", type(exc).__name__)
        else:
            publication_status(directory, "synced")
            if count:
                LOG.info("Published %d annotations", count)
        stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "serve", "publish", "status"))
    parser.add_argument("--state-dir", default="~/Library/Application Support/Reader Bridge/collector/data")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8084)
    parser.add_argument("--repo", help="Your explicitly selected personal GitHub archive OWNER/REPO")
    parser.add_argument("--branch")
    parser.add_argument("--gh", default="gh", help="absolute gh executable path for launchd")
    parser.add_argument("--publish-interval", type=int, default=60)
    parser.add_argument("--no-publish", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.publish_interval < 10:
        parser.error("publish interval must be at least 10 seconds")
    if args.command in ("serve", "publish") and not args.repo and not args.no_publish:
        parser.error("--repo OWNER/REPO is required; Reader Bridge never chooses someone else's archive")
    directory, token = initialize(args.state_dir)
    store = Store(directory / "inbox.sqlite3")
    if args.command == "init":
        print("Initialized collector; pairing token is in " + str(directory / "token"))
        return
    status_path = directory / "publication-status.json"
    if args.command == "status":
        status = json.loads(status_path.read_text()) if status_path.exists() else {"status": "not_attempted"}
        status["pending"] = len(store.pending())
        status["pending_deletions"] = len(store.tombstones(pending=True))
        print(json.dumps(status))
        return
    github = GitHub(args.repo, args.branch, args.gh)
    if args.command == "publish":
        try:
            count = publish_once(store, github)
        except Exception as exc:
            publication_status(directory, "pending", type(exc).__name__)
            raise
        publication_status(directory, "synced")
        print("Published %d pending annotations" % count)
        return
    stop = threading.Event()
    httpd = server(store, token, args.host, args.port)
    if not args.no_publish:
        threading.Thread(target=publisher_loop, args=(store, github, directory, stop, args.publish_interval), daemon=True).start()
    LOG.info("Collector listening on %s:%d", args.host, args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
