"""HTTP API for the streaming RLE trimap service (stdlib only).

Endpoints
=========
POST   /sessions                       {"width": W, "height": H} -> {"session_id"}
POST   /sessions/<sid>/blocks          raw bytes of the (chunked) JSON array
POST   /sessions/<sid>/finish          flush; detects truncation / bad UTF-8
POST   /sessions/<sid>/trimaps         {"foreground":[[x,y]...],
                                        "background":[[x,y]...]} -> {"image_no"}
GET    /sessions/<sid>/images/<n>?x=&y=&width=&height=
                                     -> {"x","y","width","height","trimap":[...]}
GET    /healthz

Errors always carry JSON bodies ``{"error": "..."}``.
"""

import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import session as session_mod

MAX_DIMENSION = 1_000_000
BODY_CHUNK = 1 << 16          # 64 KiB per read: bounded per-request memory
MAX_JSON_BODY = 1 << 20       # small control requests: 1 MiB

_SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                     r"[0-9a-f]{4}-[0-9a-f]{12}$")
_IMG_RE = re.compile(r"^/sessions/([^/]+)/images/(\d+)$")


class Service:
    def __init__(self, data_root, max_markers=session_mod.DEFAULT_MAX_MARKERS,
                 max_region=session_mod.DEFAULT_MAX_REGION):
        os.makedirs(data_root, exist_ok=True)
        self.data_root = data_root
        self.max_markers = max_markers
        self.max_region = max_region
        self.sessions = {}
        self.registry_lock = threading.Lock()

    def create_session(self, width, height):
        sid = str(uuid.uuid4())
        sess = session_mod.Session(sid, self.data_root, height, width,
                                   max_markers=self.max_markers,
                                   max_region=self.max_region)
        with self.registry_lock:
            self.sessions[sid] = sess
        return sid

    def get(self, sid):
        with self.registry_lock:
            return self.sessions.get(sid)

    def shutdown(self):
        with self.registry_lock:
            for sess in self.sessions.values():
                sess.close()
            self.sessions.clear()


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class Handler(BaseHTTPRequestHandler):
    server_version = "RLETrimap/1.0"
    protocol_version = "HTTP/1.1"

    # silence default noisy logging; keep one concise line instead
    def log_message(self, fmt, *args):  # noqa: D401
        pass

    # -- helpers ----------------------------------------------------------
    def _send_json(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status, message):
        self._send_json(status, {"error": message})

    def _read_body_bounded(self, limit):
        length = self.headers.get("Content-Length")
        if length is None:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                self._error(411, "chunked transfer encoding is not supported; "
                                 "send Content-Length")
            else:
                self._error(411, "Content-Length required")
            return None
        try:
            length = int(length)
        except ValueError:
            self._error(400, "invalid Content-Length")
            return None
        if length < 0 or length > limit:
            self._error(413, "request body too large")
            return None
        chunks = []
        remaining = length
        while remaining:
            chunk = self.rfile.read(min(BODY_CHUNK, remaining))
            if not chunk:
                self._error(400, "request body shorter than Content-Length")
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_json(self):
        raw = self._read_body_bounded(MAX_JSON_BODY)
        if raw is None:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._error(400, "invalid JSON body: %s" % exc)
            return None

    def _session_or_404(self, sid):
        if not _SID_RE.match(sid):
            self._error(404, "session not found")
            return None
        sess = self.server.service.get(sid)
        if sess is None:
            self._error(404, "session not found")
            return None
        return sess

    # -- routing ----------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        m = _IMG_RE.match(path)
        if m:
            self._handle_read_region(m.group(1), int(m.group(2)),
                                     parse_qs(parsed.query))
            return
        self._error(404, "not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/sessions":
            self._handle_create()
            return
        m = re.fullmatch(r"/sessions/([^/]+)/(blocks|finish|trimaps)", path)
        if not m:
            self._error(404, "not found")
            return
        sid, action = m.group(1), m.group(2)
        sess = self._session_or_404(sid)
        if sess is None:
            return
        if action == "blocks":
            self._handle_blocks(sess)
        elif action == "finish":
            self._handle_finish(sess)
        else:
            self._handle_trimap(sess)

    # -- endpoint handlers ------------------------------------------------
    def _handle_create(self):
        payload = self._read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._error(400, "body must be a JSON object")
            return
        width, height = payload.get("width"), payload.get("height")
        if not _is_int(width) or not _is_int(height):
            self._error(400, "width and height must be integers")
            return
        if width <= 0 or height <= 0:
            self._error(400, "width and height must be positive")
            return
        if width > MAX_DIMENSION or height > MAX_DIMENSION:
            self._error(400, "dimensions exceed limit %d" % MAX_DIMENSION)
            return
        sid = self.server.service.create_session(width, height)
        self._send_json(201, {"session_id": sid,
                              "width": width, "height": height})

    def _handle_blocks(self, sess):
        # Blocks can be large; the effective cap for the *whole* stream is
        # enforced through disk-backed parsing, not memory.  A generous
        # per-request cap guards against absurd single requests.
        length = self.headers.get("Content-Length")
        if length is None:
            self._error(411, "Content-Length required")
            return
        try:
            length = int(length)
        except ValueError:
            self._error(400, "invalid Content-Length")
            return
        if length < 0:
            self._error(400, "invalid Content-Length")
            return
        # One HTTP request is one transaction: if the body ends early,
        # undo everything it fed so a re-sent block behaves exactly as if
        # the aborted request had never happened.
        checkpoint = sess.begin_request()
        if checkpoint is None:
            # Session already failed or closed: reject without touching it.
            try:
                sess.ingest(b"")
            except session_mod.SessionError as exc:
                self._error(exc.status, str(exc))
            return
        remaining = length
        try:
            while remaining:
                # read1 returns as soon as *some* bytes are available, so a
                # paused upload still makes its already-received masks
                # visible to concurrent trimap requests, and the buffer
                # never grows past one chunk.
                chunk = self.rfile.read1(min(BODY_CHUNK, remaining))
                if not chunk:
                    sess.rollback_request(checkpoint)
                    self._error(400, "request body shorter than Content-Length")
                    return
                sess.ingest(chunk)
                remaining -= len(chunk)
        except session_mod.SessionError as exc:
            # Parser/semantic failure: the session is already marked
            # failed and keeps the masks committed before this request.
            self._error(exc.status, str(exc))
            return
        except Exception:
            # Never leave the session half-mutated by an unexpected error.
            sess.rollback_request(checkpoint)
            self._error(500, "internal error while ingesting block")
            return
        sess.commit_request(checkpoint)
        self._send_json(202, {"accepted_bytes": length,
                              "mask_count": sess.mask_count})

    def _handle_finish(self, sess):
        # Drain an optional empty body.
        raw = self._read_body_bounded(MAX_JSON_BODY)
        if raw is None:
            return
        if raw:
            self._error(400, "finish takes no body")
            return
        try:
            sess.finish()
        except session_mod.SessionError as exc:
            self._error(exc.status, str(exc))
            return
        self._send_json(200, {"status": "closed",
                              "mask_count": sess.mask_count})

    def _handle_trimap(self, sess):
        payload = self._read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self._error(400, "body must be a JSON object")
            return
        fg = payload.get("foreground", [])
        bg = payload.get("background", [])
        try:
            image_no = sess.create_image(fg, bg)
        except session_mod.NoMatch as exc:
            self._error(exc.status, str(exc))
            return
        except session_mod.SessionError as exc:
            self._error(exc.status, str(exc))
            return
        self._send_json(201, {"image_no": image_no})

    def _handle_read_region(self, sid, image_no, query):
        sess = self._session_or_404(sid)
        if sess is None:
            return

        def qint(name, default):
            if name not in query:
                return default, True
            raw = query[name][0]
            try:
                v = int(raw)
            except ValueError:
                return None, False
            return v, True

        x, ok1 = qint("x", 0)
        y, ok2 = qint("y", 0)
        width, ok3 = qint("width", sess.width)
        height, ok4 = qint("height", sess.height)
        if not all((ok1, ok2, ok3, ok4)):
            self._error(400, "x, y, width, height must be integers")
            return
        try:
            trimap = sess.read_region(image_no, x, y, width, height)
        except session_mod.SessionError as exc:
            self._error(exc.status, str(exc))
            return
        self._send_json(200, {"image_no": image_no, "x": x, "y": y,
                              "width": width, "height": height,
                              "trimap": list(trimap)})


def make_server(host, port, data_root, **kwargs):
    service = Service(data_root, **kwargs)
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.service = service
    return httpd
