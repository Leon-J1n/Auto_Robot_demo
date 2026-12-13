"""Local integration receiver. Only publishes previews to authenticated readers."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import secrets
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit

from .developer_protocol import validate_event
from .planner import preview, validate_brain


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)


class Conflict(ValueError):
    pass


class Sessions:
    """Join immutable brain messages with the latest event for each task."""
    def __init__(self, path, profile=None):
        self.profile = profile
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                task TEXT, kind TEXT, obs INTEGER, result INTEGER, event_id TEXT UNIQUE,
                body TEXT NOT NULL, PRIMARY KEY(task,kind,obs,result));
            CREATE TABLE IF NOT EXISTS latest (
                task TEXT PRIMARY KEY, obs INTEGER, result INTEGER, report TEXT);
        """)
        self.wake = threading.Event()
        self.wake.set()  # Resume jobs that had been accepted before a restart.

    def accept(self, kind, obj):
        if kind == "event":
            validate_event(obj, "atomic_action")
        else:
            validate_brain(obj)
        key, obs = obj["task_key"], obj["observation_revision"]
        result = obj["result_revision"] if kind == "event" else -1
        body = encode(obj)
        with self.lock, self.db:
            old = self.db.execute("SELECT body FROM messages WHERE task=? AND kind=? AND obs=? AND result=?",
                                  (key, kind, obs, result)).fetchone()
            if old:
                if old[0] != body:
                    raise Conflict("conflicting duplicate")
                return
            row = self.db.execute("SELECT obs,result FROM latest WHERE task=?", (key,)).fetchone()
            if row and (obs < row[0] or (kind == "event" and result < row[1])):
                raise Conflict("stale revision")
            if kind == "event" and row:
                previous = self.db.execute(
                    "SELECT body FROM messages WHERE task=? AND kind='event' AND obs=? AND result=?",
                    (key, *row)).fetchone()
                before = json.loads(previous[0])["data"]
                if (before["device_config"] != obj["data"]["device_config"]
                        or (obs == row[0] and before["observation"] != obj["data"]["observation"])
                        or (result == row[1] and before["result"] != obj["data"]["result"])):
                    raise Conflict("device or revision content changed")
            try:
                self.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)",
                                (key, kind, obs, result, obj.get("event_id"), body))
            except sqlite3.IntegrityError as exc:
                raise Conflict("event_id already used") from exc
            if kind == "event":
                self.db.execute("INSERT OR REPLACE INTO latest VALUES (?,?,?,NULL)", (key, obs, result))
            else:
                self.db.execute("UPDATE latest SET report=NULL WHERE task=? AND obs=?", (key, obs))
        self.wake.set()

    def process_one(self):
        with self.lock:
            row = self.db.execute("""
                SELECT l.task,l.obs,l.result,e.body,b.body,EXISTS(
                    SELECT 1 FROM messages prev WHERE prev.task=l.task AND prev.kind='event'
                    AND prev.obs=l.obs AND prev.result<l.result
                    AND json_extract(prev.body,'$.can_publish_plan')=1
                ) FROM latest l
                JOIN messages e ON e.task=l.task AND e.kind='event' AND e.obs=l.obs AND e.result=l.result
                LEFT JOIN messages b ON b.task=l.task AND b.kind='brain' AND b.obs=l.obs
                WHERE l.report IS NULL LIMIT 1
            """).fetchone()
        if row is None:
            return False
        key, obs, result, event, brain, reused = row
        try:
            current = json.loads(event)
            if reused and current["can_publish_plan"]:
                report = dict(status="waiting_for_fresh_observation", submitted=False,
                              task_key=key, observation_revision=obs, result_revision=result)
            else:
                report = preview(current, json.loads(brain) if brain else None, self.profile)
            payload = encode(report)
        except Exception:
            logging.exception("Preview failed for %s", key)
            payload = encode(dict(status="internal_error", submitted=False))
        with self.lock, self.db:
            # Do not publish a stale computation if either input changed during IK.
            if not brain and self.db.execute(
                    "SELECT 1 FROM messages WHERE task=? AND kind='brain' AND obs=?", (key, obs)).fetchone():
                return True
            self.db.execute("UPDATE latest SET report=? WHERE task=? AND obs=? AND result=?",
                            (payload, key, obs, result))
        return True

    def run(self, stop):
        while not stop.is_set():
            self.wake.wait()
            self.wake.clear()
            while not stop.is_set() and self.process_one():
                pass

    def report(self, key):
        with self.lock:
            row = self.db.execute("SELECT report FROM latest WHERE task=?", (key,)).fetchone()
            if row:
                return json.loads(row[0]) if row[0] else {"status": "processing"}
            if self.db.execute("SELECT 1 FROM messages WHERE task=?", (key,)).fetchone():
                return {"status": "waiting_for_event"}
        return None


def create_server(address, sessions, platform_key, brain_key):
    if not platform_key or not brain_key or platform_key == brain_key or min(len(platform_key), len(brain_key)) < 24:
        raise ValueError("set distinct ROBOTS_DEVELOPER_KEY and ROBOTS_BRAIN_KEY (24+ characters)")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, data=None):
            raw = encode(data or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authorized(self, key):
            headers = self.headers.get_all("Authorization", [])
            return len(headers) == 1 and secrets.compare_digest(headers[0].encode(), ("Bearer " + key).encode())

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != "/preview":
                return self.reply(404)
            if not self.authorized(brain_key):
                return self.reply(401)
            key = parse_qs(url.query).get("task_key", [""])[0]
            data = sessions.report(key)
            self.reply(200 if data else 404, data)

        def do_POST(self):
            if self.path not in ("/events", "/brain"):
                return self.reply(404)
            event = self.path == "/events"
            if not self.authorized(platform_key if event else brain_key):
                return self.reply(401)
            if self.headers.get_content_type() != "application/json":
                return self.reply(415)
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= 32 * 1024 * 1024:
                    return self.reply(413)
                self.connection.settimeout(10)
                raw = self.rfile.read(size)
                if len(raw) != size:
                    return self.reply(400)
                obj = json.loads(raw)
                if event and self.headers.get_all("X-Robots-Event-ID", []) != [obj["event_id"]]:
                    return self.reply(422)
                sessions.accept("event" if event else "brain", obj)
            except Conflict as exc:
                return self.reply(409, {"error": str(exc)})
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                return self.reply(422, {"error": "invalid payload"})
            self.reply(202, {"accepted": True})

    return ThreadingHTTPServer(address, Handler)
