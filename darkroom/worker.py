"""The worker (node agent). It advertises what its machine can do, claims tasks under leases, runs
each attempt in its own folder through the detached runner, streams logs and records back, uploads
outputs, and carries on through disconnects:

* The runner is detached, so a worker restart never kills an attempt; on start the worker adopts
  every attempt in its state folder that has not been reported finished.
* Logs and records are sent by byte offset and the controller appends idempotently, so after a
  dropped connection the worker simply resends from where the controller says it stands.
* While the controller is unreachable, attempts keep running and output piles up locally. When the
  controller is back, the heartbeat renews the leases; an attempt whose lease lapsed meanwhile is
  handed back if nobody else took the task, and stopped (revoked) if someone did.
"""
import base64
import glob
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

from . import __version__, plugins, runner, util
from .client import ApiError, Client, Unreachable

LOG_CHUNK = 256 * 1024
KEEP_DONE = 30


def probe_capabilities(labels=None, extra_probes=()):
    caps = {
        "os": platform.system().lower(), "arch": platform.machine().lower(),
        "cpu_count": os.cpu_count() or 1, "python": platform.python_version(), "darkroom": __version__,
    }
    mem = _memory_gb()
    if mem:
        caps["memory_gb"] = mem
    gpus = _nvidia()
    if gpus:
        caps.update(accel="cuda", gpu_count=len(gpus), gpu_name=gpus[0]["name"], gpu_memory_gb=gpus[0]["memory_gb"],
                    **{"class": re.sub(r"[^a-z0-9]+", "-", gpus[0]["name"].lower()).strip("-")})
    elif caps["os"] == "darwin" and caps["arch"] in ("arm64", "aarch64"):
        caps.update(accel="metal", gpu_count=1, **{"class": "apple-silicon"})
    else:
        caps.update(accel="cpu", gpu_count=0, **{"class": f"{caps['os']}-{caps['arch']}"})
    engines = [e for e in ("docker", "podman") if shutil.which(e)]
    if engines:
        caps["container"] = engines[0]
    for p in extra_probes:
        try:
            caps.update(p() or {})
        except Exception as e:          # a probe must not stop the worker
            caps.setdefault("probe_errors", []).append(str(e))
    caps["labels"] = sorted(set(labels or []))
    return caps


def _memory_gb():
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return round(int(out.strip()) / 2 ** 30, 1)
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        return round(int(line.split()[1]) / 2 ** 20, 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _nvidia():
    if not shutil.which("nvidia-smi"):
        return []
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    gpus = []
    for line in out.strip().splitlines():
        name, _, mem = line.rpartition(",")
        try:
            gpus.append({"name": name.strip(), "memory_gb": round(float(mem) / 1024, 1)})
        except ValueError:
            continue
    return gpus


def default_capacity(caps, slots=None):
    cap = {"slots": float(slots or 2), "cpu": float(caps.get("cpu_count", 1))}
    if caps.get("memory_gb"):
        cap["memory_gb"] = float(caps["memory_gb"])
    if caps.get("gpu_count"):
        cap["gpu"] = float(caps["gpu_count"])
    return cap


class Worker:
    def __init__(self, controller, state_dir, name=None, join_token=None, admin_token=None, labels=None,
                 capacity=None, slots=None, poll=1.0, heartbeat=2.0, python=None, inherit_home=False,
                 registry=None, log=None):
        self.url = controller.rstrip("/")
        self.dir = os.path.abspath(state_dir)
        os.makedirs(os.path.join(self.dir, "attempts"), exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.name = name or socket.gethostname().split(".")[0].lower()
        self.join_token = join_token
        self.admin_token = admin_token
        self.reg = registry or plugins.load({"plugins": {"load": ["darkroom.ext.ml"]}})
        self.caps = probe_capabilities(labels, self.reg.probes)
        self.capacity = default_capacity(self.caps, slots)
        self.capacity.update(capacity or {})
        self.poll = poll
        self.hb_every = heartbeat
        self.python = python or sys.executable
        self.inherit_home = inherit_home
        self.client = None
        self.connected = False
        self.active = {}
        self.procs = {}          # runner processes this worker started (reaped as they end)
        self.last_hb = 0.0
        self.backoff = 1.0
        self.next_try = 0.0
        self.log = log or (lambda msg: print(f"[worker {self.name}] {msg}", file=sys.stderr, flush=True))
        self.lock = threading.Lock()

    # identity --------------------------------------------------------------------------------
    def _ident_path(self):
        return os.path.join(self.dir, "node.json")

    def connect(self):
        ident = util.read_json(self._ident_path(), {})
        if ident.get("controller") == self.url and ident.get("name") == self.name and ident.get("token"):
            self.client = Client(self.url, ident["token"])
            return
        self._register()

    def _register(self):
        body = {"name": self.name, "capabilities": self.caps, "capacity": self.capacity, "version": __version__}
        if self.admin_token:
            c = Client(self.url, self.admin_token)
        elif self.join_token:
            c = Client(self.url)
            body["join_token"] = self.join_token
        else:
            raise RuntimeError("this worker has no node token yet: pass --join TOKEN (from `darkroom token`)")
        r = c.post("/api/nodes/register", body)
        util.write_atomic(self._ident_path(), json.dumps({"controller": self.url, "name": self.name,
                                                          "node_id": r["node_id"], "token": r["token"]}), mode=0o600)
        self.client = Client(self.url, r["token"])
        self.log(f"registered with {self.url} as node {r['node_id']}")

    # adopting attempts after a restart ---------------------------------------------------------
    def adopt(self):
        for st in glob.glob(os.path.join(self.dir, "attempts", "*", "state.json")):
            s = util.read_json(st)
            if s and not s.get("done"):
                self.active[s["attempt_id"]] = s
                self.log(f"adopted attempt {s['attempt_id']} ({s['payload']['name']})")

    def _save(self, s):
        util.write_atomic(os.path.join(s["dir"], "state.json"), json.dumps(s), mode=0o600)

    # main loop ---------------------------------------------------------------------------------
    def run_forever(self, stop=None):
        stop = stop or threading.Event()
        self.adopt()
        while not stop.is_set():
            try:
                self.step()
            except Exception as e:      # keep the node alive; report and carry on
                self.log(f"error: {e!r}")
            stop.wait(self.poll)

    def step(self):
        now = time.time()
        if self.client is None:
            if now < self.next_try:
                return
            try:
                self.connect()
            except Unreachable as e:
                self._offline(e)
                return
        for s in list(self.active.values()):
            self._pump(s)
        if now - self.last_hb >= self.hb_every or not self.connected:
            if now < self.next_try:
                return
            self._heartbeat()
        if self.connected:
            self._claim_some()

    def _offline(self, e):
        if self.connected or self.backoff <= 1.0:
            self.log(f"controller unreachable ({e}); attempts keep running, retrying")
        self.connected = False
        self.next_try = time.time() + self.backoff
        self.backoff = min(self.backoff * 2, 30.0)

    def _heartbeat(self):
        report = [{"id": aid, "paused": runner.status(s["dir"])["paused"]} for aid, s in self.active.items()
                  if s.get("started_ok")]
        try:
            r = self.client.post("/api/nodes/heartbeat", {"attempts": report, "capabilities": self.caps,
                                                          "capacity": self.capacity})
        except Unreachable as e:
            self._offline(e)
            return
        except ApiError as e:
            if e.status in (401, 403):
                self.log("controller does not know this node's token; registering again")
                self.client = None
                try:
                    os.unlink(self._ident_path())
                except OSError:
                    pass
                if self.admin_token or self.join_token:
                    self._abandon_all("node re-registered")
                    self._register()
                return
            raise
        if not self.connected:
            self.log("connected")
        self.connected = True
        self.backoff = 1.0
        self.last_hb = time.time()
        for aid in r.get("revoke", []):
            s = self.active.get(aid)
            if s:
                self.log(f"attempt {aid} revoked by the controller; stopping it")
                runner.kill(s["dir"])
                s["done"] = True
                self._save(s)
                self.active.pop(aid, None)
        for aid in r.get("cancel", []):
            if aid in self.active and not self.active[aid].get("kill_sent"):
                runner.kill(self.active[aid]["dir"])
                self.active[aid]["kill_sent"] = True
                self._save(self.active[aid])
        for aid in r.get("pause", []):
            if aid in self.active:
                runner.pause(self.active[aid]["dir"])
        for aid in r.get("resume", []):
            if aid in self.active:
                runner.resume(self.active[aid]["dir"])
        for d in r.get("decisions", []):
            s = self.active.get(d["attempt"])
            if s:
                p = os.path.join(s["dir"], "approvals", re.sub(r"[^A-Za-z0-9_.-]", "_", d["ref"]) + ".json")
                if not os.path.exists(p):
                    util.write_atomic(p, json.dumps(d))

    def _abandon_all(self, why):
        for aid, s in list(self.active.items()):
            runner.kill(s["dir"])
            s["done"] = True
            self._save(s)
            self.active.pop(aid, None)
            self.log(f"attempt {aid} abandoned: {why}")

    def _claim_some(self):
        while sum(1 for s in self.active.values() if not s.get("finished")) < int(self.capacity.get("slots", 1)):
            try:
                p = self.client.post("/api/nodes/claim", {})
            except Unreachable as e:
                self._offline(e)
                return
            if not p or not p.get("attempt_id"):
                return
            self._start(p)

    # starting an attempt ---------------------------------------------------------------------
    def _start(self, p):
        aid = p["attempt_id"]
        d = os.path.join(self.dir, "attempts", str(aid))
        work = os.path.join(d, "work")
        for sub in ("work", "home", "tmp", "approvals"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        s = {"attempt_id": aid, "payload": p, "dir": d, "log_sent": 0, "rec_sent": 0, "done": False,
             "extra_outputs": [], "t": time.time()}
        self.active[aid] = s
        self._save(s)
        self.log(f"attempt {aid}: {p['name']} ({p['kind']})")
        try:
            self._fetch_inputs(p, work)
            env, present = self._env(p, d, work)
            p["secrets_present"] = present
            kind = self.reg.kinds.get(p["kind"])
            if kind is None:
                raise RuntimeError(f"this worker has no plugin for kind {p['kind']!r}")
            built = kind.build(p, d, self.python)
            for rel, text in (built.get("files") or {}).items():
                util.write_atomic(os.path.join(d, util.safe_relpath(rel)), text, mode=0o600)
            env.update(built.get("env") or {})
            b = p.get("budget") or {}
            job = {"cwd": work, "env": env, "scrub_env": True,
                   "timeout": (p.get("timeout_minutes") or b.get("wall_minutes") or 0) * 60 or None,
                   "limits": {k: b[k] for k in ("cpu_seconds", "memory_mb") if b.get(k)},
                   "output_mb": b.get("output_mb")}
            if built.get("argv"):
                job["argv"] = built["argv"]
            else:
                job["shell"] = built["shell"]
            util.write_atomic(os.path.join(d, "job.json"), json.dumps(job), mode=0o600)
            proc = runner.start(d)
            self.procs[aid] = proc
            self.client.post(f"/api/attempts/{aid}/started", {"pid": proc.pid})
            s["started_ok"] = True
            self._save(s)
        except (Unreachable, ApiError) as e:
            self.log(f"attempt {aid}: could not report start: {e}")
            s["started_ok"] = os.path.exists(os.path.join(d, "runner.pid"))
            self._save(s)
        except Exception as e:
            self.log(f"attempt {aid}: could not start: {e}")
            s.update(started_ok=True, finished={"exit_code": 127, "error": f"could not start: {e}"})
            self._save(s)

    def _fetch_inputs(self, p, work):
        for inp in p.get("inputs") or []:
            dest = os.path.join(work, util.safe_relpath(inp["to"]))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest + ".part", "wb") as f:
                self.client.download(f"/api/blobs/{inp['sha256']}", f)
            if util.sha256_file(dest + ".part") != inp["sha256"]:
                raise RuntimeError(f"input {inp['name']} did not match its hash")
            os.replace(dest + ".part", dest)

    def _secret_source(self):
        vals = {}
        p = os.path.join(self.dir, "secrets.env")
        if os.path.exists(p):
            with open(p) as f:
                for line in f:
                    k, eq, v = line.strip().partition("=")
                    if eq and not k.startswith("#"):
                        vals[k.strip()] = v.strip()
        return vals

    def _env(self, p, d, work):
        keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "SHELL", "SYSTEMROOT", "COMSPEC",
                "PATHEXT", "WINDIR", "TZ")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.update(TERM="dumb", TMPDIR=os.path.join(d, "tmp"), PYTHONUNBUFFERED="1")
        env["HOME"] = os.path.expanduser("~") if self.inherit_home else os.path.join(d, "home")
        env.update({str(k): str(v) for k, v in (p.get("env") or {}).items()})
        env.update({
            "DARKROOM_TASK_DIR": d, "DARKROOM_WORK": work, "DARKROOM_METRICS": os.path.join(d, "records.jsonl"),
            "DARKROOM_ATTEMPT": str(p["attempt_id"]), "DARKROOM_TASK": p["name"], "DARKROOM_RUN": str(p["run_id"]),
            "DARKROOM_GRANTS": json.dumps(p.get("grants") or []), "DARKROOM_BUDGET": json.dumps(p.get("budget") or {}),
            "DARKROOM_LIB": plugins.PKG_ROOT, "DARKROOM_PYTHON": self.python,
        })
        present = []
        source = {**os.environ, **self._secret_source()}
        missing = []
        for name in p.get("secrets") or []:
            if f"secret:{name}" not in (p.get("grants") or []):
                raise RuntimeError(f"secret {name} is not granted")
            if name in source:
                env[name] = source[name]
                present.append(name)
            else:
                missing.append(name)
        if missing:
            raise RuntimeError(f"secret(s) {', '.join(missing)} are not available on node {self.name} "
                               f"(set them in its environment or {os.path.join(self.dir, 'secrets.env')})")
        return env, present

    # streaming and finishing -------------------------------------------------------------------
    def _pump(self, s):
        aid, d = s["attempt_id"], s["dir"]
        proc = self.procs.get(aid)
        if proc is not None and proc.poll() is not None:
            self.procs.pop(aid, None)
        if not s.get("finished"):
            st = runner.status(d)
            if st["exit_code"] is not None:
                s["finished"] = {"exit_code": st["exit_code"], "error": st.get("error")}
                self._save(s)
            elif not st["alive"] and os.path.exists(os.path.join(d, "runner.pid")):
                time.sleep(0.2)
                st = runner.status(d)
                if st["exit_code"] is None and not st["alive"]:
                    s["finished"] = {"exit_code": 126, "error": "the runner stopped without an exit code"}
                    self._save(s)
        if not self.connected:
            return
        try:
            self._send_log(s)
            self._send_records(s)
            if s.get("finished"):
                self._finish(s)
        except Unreachable as e:
            self._offline(e)
        except ApiError as e:
            if e.status in (404, 409):
                self.log(f"attempt {aid}: controller no longer takes reports ({e.message}); dropping it")
                runner.kill(d)
                s["done"] = True
                self._save(s)
                self.active.pop(aid, None)
            else:
                raise

    def _send_log(self, s):
        path = os.path.join(s["dir"], "log.txt")
        if not os.path.exists(path):
            return
        size = os.path.getsize(path)
        while s["log_sent"] < size:
            with open(path, "rb") as f:
                f.seek(s["log_sent"])
                data = f.read(LOG_CHUNK)
            if not data:
                break
            r = self.client.post(f"/api/attempts/{s['attempt_id']}/log",
                                 {"offset": s["log_sent"], "data": base64.b64encode(data).decode()})
            held = int(r["size"])
            if held == s["log_sent"]:
                break                             # the controller's log cap is reached
            s["log_sent"] = held                  # also when the controller is behind: resend from there
            self._save(s)

    def _send_records(self, s):
        path = os.path.join(s["dir"], "records.jsonl")
        if not os.path.exists(path):
            return
        with open(path, "rb") as f:
            f.seek(s["rec_sent"])
            data = f.read(LOG_CHUNK)
        if not data:
            return
        end = data.rfind(b"\n")
        if end < 0:
            return
        recs = []
        for line in data[: end + 1].splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("_type") == "artifact" and rec.get("path"):
                s["extra_outputs"].append(rec)
            recs.append(rec)
        if recs:
            self.client.post(f"/api/attempts/{s['attempt_id']}/records", {"records": recs})
        s["rec_sent"] += end + 1
        self._save(s)

    def _collect_outputs(self, s):
        p = s["payload"]
        work = os.path.join(s["dir"], "work")
        found = {}
        for pat in p.get("outputs") or []:
            for path in sorted(glob.glob(os.path.join(work, util.safe_relpath(pat)), recursive=True)):
                if os.path.isfile(path) and util.inside(work, path):
                    found[os.path.relpath(path, work)] = {"kind": "file"}
        for rec in s.get("extra_outputs") or []:
            path = rec["path"] if os.path.isabs(rec["path"]) else os.path.join(work, rec["path"])
            if os.path.isfile(path) and util.inside(work, path):
                found[os.path.relpath(path, work)] = {"kind": rec.get("kind") or "file",
                                                      "meta": {k: v for k, v in rec.items() if k not in ("_type", "path", "t")}}
        return found

    def _finish(self, s):
        f = s["finished"]
        outs = []
        if f["exit_code"] == 0:
            for rel, info in self._collect_outputs(s).items():
                path = os.path.join(s["dir"], "work", rel)
                sha, size = util.sha256_file(path), os.path.getsize(path)
                if not self.client.has_blob(sha):
                    with open(path, "rb") as fh:
                        self.client.put_blob(sha, fh, size)
                outs.append({"name": rel.replace(os.sep, "/"), "sha256": sha, "size": size, **info})
        try:
            self.client.post(f"/api/attempts/{s['attempt_id']}/complete",
                             {"exit_code": f["exit_code"], "error": f.get("error"), "outputs": outs})
        except ApiError as e:
            if e.status not in (400, 404, 409):
                raise
            self.log(f"attempt {s['attempt_id']}: result not used: {e.message}")
        s["done"] = True
        self._save(s)
        self.active.pop(s["attempt_id"], None)
        self.log(f"attempt {s['attempt_id']} finished with exit code {f['exit_code']}")
        self._tidy()

    def _tidy(self):
        dirs = []
        for st in glob.glob(os.path.join(self.dir, "attempts", "*", "state.json")):
            s = util.read_json(st) or {}
            if s.get("done"):
                dirs.append((s.get("t", 0), os.path.dirname(st)))
        for _, d in sorted(dirs)[:-KEEP_DONE]:
            shutil.rmtree(d, ignore_errors=True)
