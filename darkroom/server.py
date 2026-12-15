"""The controller's HTTP API and dashboard (stdlib http.server, one port).

Access rules (see docs/SECURITY.md):
* Every request must carry a Host header that is an IP literal, localhost or this machine's name,
  which blocks DNS-rebinding pages. A POST with an Origin header must come from the same host.
* Admin actions and reads from other machines need `Authorization: Bearer <admin token>`.
  Reads from this machine (loopback) are allowed without it, and the dashboard served to a
  loopback browser carries the token in the page, like a local desktop app.
* Workers authenticate with their own node token, which only reaches the node endpoints.
* There is no TLS: across machines, put the controller behind a VPN, SSH tunnel or TLS proxy.
"""
import base64
import gzip
import hmac
import ipaddress
import json
import re
import socket
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlparse

from . import config, explain
from .controller import Conflict, NotFound, Refused
from .storage import SHA, HashMismatch

MAX_JSON = 16 * 1024 * 1024
MAX_BLOB = 4 * 1024 * 1024 * 1024
UI_FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
            "/style.css": ("style.css", "text/css")}


def _ui(name):
    return resources.files("darkroom.ui").joinpath(name).read_bytes()


class Handler(BaseHTTPRequestHandler):
    server_version = "darkroom"
    protocol_version = "HTTP/1.1"

    @property
    def ctl(self):
        return self.server.ctl

    def log_message(self, fmt, *args):
        if self.server.verbose:
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    # checks ------------------------------------------------------------------------------------
    def _loopback(self):
        try:
            a = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return a.is_loopback or (getattr(a, "ipv4_mapped", None) is not None and a.ipv4_mapped.is_loopback)

    def _host_ok(self):
        h = (self.headers.get("Host") or "").strip().lower()
        if h.startswith("["):
            h = h[1:].split("]")[0]
        elif h.count(":") == 1:
            h = h.rsplit(":", 1)[0]
        if h in ("localhost", socket.gethostname().lower(), socket.gethostname().split(".")[0].lower()) \
                or h.endswith(".local") or h in self.server.allowed_hosts:
            return True
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            return False

    def _origin_ok(self):
        o = self.headers.get("Origin")
        if o is None:
            return True
        return urlparse(o).netloc.lower() == (self.headers.get("Host") or "").lower()

    def _bearer(self):
        a = self.headers.get("Authorization") or ""
        return a[7:].strip() if a.startswith("Bearer ") else ""

    def _is_admin(self):
        return hmac.compare_digest(self._bearer().encode(), self.server.admin_token.encode())

    def _node(self):
        try:
            return self.ctl.node_by_token(self._bearer())
        except Refused:
            return None

    # responses ---------------------------------------------------------------------------------
    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str, separators=(",", ":")).encode()
        packed = len(data) > 4096 and "gzip" in (self.headers.get("Accept-Encoding") or "") and not ctype.startswith("application/octet")
        if packed:
            data = gzip.compress(data, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype == "application/json" else ""))
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _err(self, code, msg):
        return self._send(code, {"ok": False, "error": msg})

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_JSON:
            raise Refused("request body too large")
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError as e:
            raise Refused(f"body is not JSON: {e}") from None

    def _guard(self, fn):
        try:
            return fn()
        except NotFound as e:
            return self._err(404, str(e))
        except Conflict as e:
            return self._err(409, str(e))
        except Refused as e:
            return self._err(400, str(e))
        except (ValueError, TypeError, KeyError) as e:
            return self._err(400, f"bad request: {e}")
        except BrokenPipeError:
            return None
        except Exception as e:      # never leak a traceback to the client; log it here
            traceback.print_exc()
            return self._err(500, f"internal error: {type(e).__name__}")

    # GET ---------------------------------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._host_ok():
            return self._err(403, "unexpected Host header")
        u = urlparse(self.path)
        qs = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if u.path in UI_FILES:
            name, ctype = UI_FILES[u.path]
            data = _ui(name)
            if name == "index.html" and self._loopback() and self.server.trust_loopback:
                data = data.replace(b"<!--TOKEN-->", f'<meta name="darkroom-token" content="{self.server.admin_token}">'.encode())
            csp = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                   "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            return self._send(200, data, ctype, {"Content-Security-Policy": csp})
        if u.path == "/healthz":
            return self._send(200, {"ok": True})
        if not u.path.startswith("/api/"):
            return self._err(404, "not found")
        node = None
        if not ((self._loopback() and self.server.trust_loopback) or self._is_admin()):
            node = self._node()
            if not (node and (u.path.startswith("/api/blobs/"))):
                return self._err(401, "an admin token is required from other machines")
        return self._guard(lambda: self._get_api(u.path, qs))

    def _get_api(self, p, qs):
        c = self.ctl
        m = re.fullmatch(r"/api/blobs/([0-9a-f]{64})", p)
        if m:
            sha = m.group(1)
            if not c.blobs.exists(sha):
                raise NotFound("no such blob")
            return self._send_file(c.blobs.open(sha), c.blobs.size(sha))
        if p == "/api/overview":
            return self._send(200, c.overview())
        if p == "/api/runs":
            return self._send(200, c.runs(limit=int(qs.get("limit", 50)), status=qs.get("status")))
        m = re.fullmatch(r"/api/runs/(\d+)", p)
        if m:
            d = c.run_detail(int(m.group(1)))
            nodes = c.nodes()
            for t in d["tasks"]:
                t["why"] = explain.why_waiting(c, t, nodes) if t["status"] in ("waiting", "queued", "approval") else None
            return self._send(200, d)
        m = re.fullmatch(r"/api/runs/(\d+)/events", p)
        if m:
            return self._send(200, c.events(run_id=int(m.group(1)), after=int(qs.get("after", 0)),
                                            limit=min(int(qs.get("limit", 500)), 5000)))
        m = re.fullmatch(r"/api/tasks/(\d+)", p)
        if m:
            return self._send(200, c.task_detail(int(m.group(1))))
        m = re.fullmatch(r"/api/tasks/(\d+)/metrics", p)
        if m:
            return self._send(200, c.metrics(int(m.group(1))))
        m = re.fullmatch(r"/api/attempts/(\d+)/log", p)
        if m:
            data, size = c.read_log(int(m.group(1)), int(qs.get("offset", 0)), min(int(qs.get("limit", 1 << 20)), 8 << 20))
            return self._send(200, {"data": data.decode("utf-8", "replace"), "size": size,
                                    "next": int(qs.get("offset", 0)) + len(data)})
        m = re.fullmatch(r"/api/artifacts/(\d+)", p)
        if m:
            return self._send(200, c.artifact(int(m.group(1))))
        m = re.fullmatch(r"/api/artifacts/(\d+)/download", p)
        if m:
            a = c.artifact(int(m.group(1)))
            name = re.sub(r"[^A-Za-z0-9._-]", "_", a["name"].split("/")[-1])
            return self._send_file(c.blobs.open(a["sha256"]), a["size"] or c.blobs.size(a["sha256"]),
                                   {"Content-Disposition": f'attachment; filename="{name}"'})
        if p == "/api/nodes":
            return self._send(200, c.nodes())
        if p == "/api/approvals":
            return self._send(200, c.approvals(status=qs.get("status", "pending") or None))
        if p == "/api/templates":
            out = []
            for name, path in sorted(c.reg.templates.items()):
                with open(path) as f:
                    text = f.read()
                desc = re.search(r'^description\s*=\s*"(.*)"', text, re.M)
                out.append({"name": name, "description": desc.group(1) if desc else "", "source": text})
            return self._send(200, out)
        if p == "/api/plugins":
            return self._send(200, {"loaded": c.reg.loaded, "kinds": {k: v.description for k, v in c.reg.kinds.items()}})
        m = re.fullmatch(r"/api/x/([\w.-]+/[\w.-]+)", p)
        if m and m.group(1) in c.reg.api:
            return self._send(200, c.reg.api[m.group(1)](c, qs))
        raise NotFound("not found")

    def _send_file(self, fh, size, extra=None):
        with fh:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command == "HEAD":
                return
            for b in iter(lambda: fh.read(1 << 20), b""):
                self.wfile.write(b)

    # POST / PUT -----------------------------------------------------------------------------------
    def do_PUT(self):
        if not self._host_ok() or not self._origin_ok():
            return self._err(403, "unexpected Host or Origin")
        m = re.fullmatch(r"/api/blobs/([0-9a-f]{64})", urlparse(self.path).path)
        if not m:
            return self._err(404, "not found")
        if not (self._node() or self._is_admin()):
            return self._err(401, "a node or admin token is required")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BLOB:
            return self._err(413, "blob too large")

        def go():
            try:
                size = self.ctl.blobs.put_stream(m.group(1), self.rfile, n)
            except HashMismatch as e:
                raise Refused(str(e)) from None
            return self._send(200, {"ok": True, "size": size})
        return self._guard(go)

    def do_POST(self):
        if not self._host_ok():
            return self._err(403, "unexpected Host header")
        if not self._origin_ok():
            return self._err(403, "cross-origin requests are refused")
        p = urlparse(self.path).path
        if p.startswith("/api/nodes/") or p.startswith("/api/attempts/"):
            return self._guard(lambda: self._node_api(p))
        if not self._is_admin():
            return self._err(401, "the admin token is required (Authorization: Bearer …)")
        return self._guard(lambda: self._admin_api(p))

    def _node_api(self, p):
        c = self.ctl
        body = self._json_body()
        if p == "/api/nodes/register":
            nid, tok = c.register(body.get("join_token"), body.get("name"), body.get("capabilities") or {},
                                  body.get("capacity") or {}, body.get("version", ""), local_admin=self._is_admin())
            return self._send(200, {"ok": True, "node_id": nid, "token": tok})
        node = self._node()
        if not node:
            return self._err(401, "unknown node token")
        if p == "/api/nodes/heartbeat":
            return self._send(200, c.heartbeat(node, body.get("attempts"), body.get("capabilities"), body.get("capacity")))
        if p == "/api/nodes/claim":
            return self._send(200, c.claim(node) or {})
        m = re.fullmatch(r"/api/attempts/(\d+)/(started|log|records|complete)", p)
        if not m:
            raise NotFound("not found")
        aid, what = int(m.group(1)), m.group(2)
        if what == "started":
            c.started(node, aid, body.get("pid"))
            return self._send(200, {"ok": True})
        if what == "log":
            size = c.append_log(node, aid, int(body["offset"]), base64.b64decode(body.get("data") or ""))
            return self._send(200, {"ok": True, "size": size})
        if what == "records":
            c.records(node, aid, body.get("records") or [])
            return self._send(200, {"ok": True})
        status = c.complete(node, aid, int(body["exit_code"]), body.get("error"), body.get("outputs") or [])
        return self._send(200, {"ok": True, "status": status})

    def _admin_api(self, p):
        c = self.ctl
        body = self._json_body()
        if p == "/api/runs":
            parsed = c.parse(text=body.get("source"), template=body.get("template"), overrides=body.get("vars") or {})
            rid = c.submit(parsed, submitted_by=body.get("by", "api"), name=body.get("name"))
            return self._send(200, {"ok": True, "run_id": rid})
        if p == "/api/validate":
            parsed = c.parse(text=body.get("source"), template=body.get("template"), overrides=body.get("vars") or {})
            return self._send(200, {"ok": True, "tasks": [{"name": t["name"], "kind": t["kind"], "needs": t["needs"]}
                                                          for t in parsed["tasks"]]})
        if p == "/api/join-tokens":
            tok = c.join_token(body.get("label", ""), float(body.get("ttl_hours", 24)), int(body.get("uses", 1)))
            return self._send(200, {"ok": True, "token": tok})
        m = re.fullmatch(r"/api/runs/(\d+)/cancel", p)
        if m:
            c.cancel_run(int(m.group(1)), body.get("reason") or "cancelled by admin")
            return self._send(200, {"ok": True})
        m = re.fullmatch(r"/api/tasks/(\d+)/(cancel|retry|pause|resume)", p)
        if m:
            tid, what = int(m.group(1)), m.group(2)
            if what == "cancel":
                c.cancel_task(tid, body.get("reason") or "cancelled by admin")
            elif what == "retry":
                c.retry_task(tid, by=body.get("by", "admin"))
            else:
                c.pause_task(tid, pause=what == "pause")
            return self._send(200, {"ok": True})
        m = re.fullmatch(r"/api/approvals/(\d+)/(approve|deny)", p)
        if m:
            st = c.decide(int(m.group(1)), m.group(2) == "approve", by=body.get("by", "admin"), comment=body.get("comment", ""))
            return self._send(200, {"ok": True, "status": st})
        m = re.fullmatch(r"/api/nodes-admin/([\w.:+=-]+)/(drain|undrain)", p)
        if m:
            c.drain(m.group(1), on=m.group(2) == "drain")
            return self._send(200, {"ok": True})
        raise NotFound("not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, ctl, host, port, verbose=False, allowed_hosts=()):
        self.ctl = ctl
        self.admin_token = config.admin_token(ctl.home)
        self.verbose = verbose
        self.trust_loopback = bool(ctl.cfg["controller"].get("trust_loopback", True))
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        fam = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.address_family = fam
        super().__init__((host, port), Handler)


def serve(ctl, host=None, port=None, stop=None, verbose=False, ready=None):
    """Run the API and the scheduler loop until `stop` is set."""
    c = ctl.cfg["controller"]
    host = host or c["host"]
    port = c["port"] if port is None else port
    srv = Server(ctl, host, port, verbose=verbose, allowed_hosts=c.get("allowed_hosts", []))
    stop = stop or threading.Event()

    def ticker():
        while not stop.is_set():
            try:
                ctl.tick()
            except Exception:
                traceback.print_exc()
            stop.wait(float(c["tick_seconds"]))

    threading.Thread(target=ticker, daemon=True, name="darkroom-tick").start()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True, name="darkroom-http")
    t.start()
    if ready:
        ready(srv)
    try:
        stop.wait()
    finally:
        srv.shutdown()
        srv.server_close()
    return srv
