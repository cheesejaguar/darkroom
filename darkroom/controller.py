"""The controller: runs, tasks, attempts, leases, retries, approvals, budgets and events.

Everything here is plain method calls on a Store; the HTTP server (server.py) and the CLI are thin
layers over it, and tests drive it directly with a fake clock.

Lifecycle
  run:     queued -> running -> succeeded | failed | cancelled
  task:    waiting (needs unmet) -> approval (a gate or grant waits for a person) -> queued
           -> running -> succeeded | failed | cancelled | skipped (an upstream task did not succeed)
  attempt: leased -> running -> succeeded | failed | cancelled | lost (its worker went silent)
           | revoked (the controller took it back)

A worker holds each attempt under a lease it renews with every heartbeat. When a lease lapses the
attempt is lost; the task is retried if its retry policy allows ("lost" is retryable by default).
A worker that comes back before anyone else picked the task up gets its attempt back.
"""
import fnmatch
import os
import pathlib
import time

from . import config, matching, plugins, policy, spec, storage, util

TERMINAL_TASK = ("succeeded", "failed", "cancelled", "skipped")
LIVE_ATTEMPT = ("leased", "running")
RECORD_KEYS_SKIP = {"t", "step", "_type"}
MAX_LOST = 3            # lost attempts (a worker vanished) that do not count against a task's retries


class Refused(ValueError):
    """A request that policy or state does not allow (HTTP 400/409)."""


class Conflict(Refused):
    """The request is about state that has moved on (a lost or revoked attempt): HTTP 409."""


class NotFound(LookupError):
    pass


class Controller:
    def __init__(self, home, cfg=None, registry=None, clock=time.time):
        self.home = pathlib.Path(home)
        config.init(self.home)
        self.cfg = cfg or config.load(self.home)
        self.reg = registry or plugins.load(self.cfg)
        from .store import Store
        self.db = Store(str(self.home / "darkroom.db"))
        for sql in self.reg.schema:
            with self.db.lock:
                self.db.conn.executescript(sql)
        self.blobs = storage.open_store(self.cfg, self.home, self.reg)
        self.logs = self.home / "logs"
        self.logs.mkdir(exist_ok=True)
        self.clock = clock
        c = self.cfg["controller"]
        self.lease_seconds = float(c["lease_seconds"])
        self.offline_after = float(c["node_offline_seconds"])
        self.max_log = int(c["max_log_mb"]) * 1024 * 1024

    # events -----------------------------------------------------------------------------------
    def event(self, type_, run_id=None, task_id=None, attempt_id=None, node_id=None, **data):
        self.db.insert("event", t=self.clock(), run_id=run_id, task_id=task_id, attempt_id=attempt_id,
                       node_id=node_id, type=type_, data=data)

    def events(self, run_id=None, after=0, limit=500, task_id=None):
        where, args = ["id > ?"], [after]
        if run_id is not None:
            where.append("run_id = ?")
            args.append(run_id)
        if task_id is not None:
            where.append("task_id = ?")
            args.append(task_id)
        return self.db.q(f"SELECT * FROM event WHERE {' AND '.join(where)} ORDER BY id LIMIT ?", (*args, limit))

    # submit -----------------------------------------------------------------------------------
    def parse(self, text=None, path=None, template=None, overrides=None):
        if template:
            if template not in self.reg.templates:
                raise Refused(f"unknown template {template!r}; known: {', '.join(sorted(self.reg.templates))}")
            path = self.reg.templates[template]
        try:
            if path:
                return spec.load_file(path, overrides=overrides, kinds=self.reg.kinds)
            return spec.load_text(text, overrides=overrides, kinds=self.reg.kinds)
        except (spec.SpecError, OSError) as e:
            raise Refused(str(e)) from e

    def submit(self, parsed, submitted_by="cli", name=None):
        """Check policy, then create a run with its tasks, dependencies and approval gates."""
        pol = self.cfg["policy"]
        problems = []
        for t in parsed["tasks"]:
            self.reg.kinds[t["kind"]].defaults(t)
            over = policy.over_ceiling(t["grants"], pol.get("allow", []))
            if over:
                problems.append(f"{t['name']}: grant(s) {', '.join(over)} exceed this controller's policy.allow")
        for check in self.reg.check_submit:
            problems.extend(check(parsed, self.cfg) or [])
        if problems:
            self.event("policy.refused", workflow=parsed["workflow"]["name"], problems=problems)
            raise Refused("refused by policy:\n  " + "\n  ".join(problems))
        now = self.clock()
        wf = parsed["workflow"]
        with self.db.tx():
            run_id = self.db.insert("run", name=name or wf["name"], workflow=wf["name"], status="queued",
                                    spec={k: v for k, v in parsed.items() if k != "base_dir"}, vars=parsed["vars"],
                                    budget=parsed["budget"], created=now, submitted_by=submitted_by)
            for hook in self.reg.on_submit:
                hook(self, parsed, run_id)
            ids = {}
            for t in parsed["tasks"]:
                ids[t["name"]] = self.db.insert(
                    "task", run_id=run_id, name=t["name"], step=t["step"], kind=t["kind"], spec=t,
                    status="waiting", priority=t["priority"], max_attempts=1 + t["retries"], created=now)
            for t in parsed["tasks"]:
                for n in t["needs"]:
                    self.db.run("INSERT INTO dep (task_id, needs_id) VALUES (?, ?)", (ids[t["name"]], ids[n]))
            self.event("run.submitted", run_id=run_id, workflow=wf["name"], tasks=len(ids), by=submitted_by)
            for t in parsed["tasks"]:
                tid = ids[t["name"]]
                wanting = policy.needs_approval(t["grants"], pol.get("approve", []))
                if wanting:
                    self._ask(run_id, tid, None, "grants", f"Allow {t['name']} to use {', '.join(wanting)}?",
                              {"grants": wanting, "step": t["name"]})
                if t["approve"]:
                    self._ask(run_id, tid, None, "step", t.get("approve_reason") or f"Start {t['name']}?",
                              {"step": t["name"], "run": t.get("run"), "kind": t["kind"]})
        self.tick()
        return run_id

    def _ask(self, run_id, task_id, attempt_id, kind, subject, detail, ref=None):
        aid = self.db.insert("approval", run_id=run_id, task_id=task_id, attempt_id=attempt_id, kind=kind,
                             subject=subject, detail=detail, status="pending", requested=self.clock(), ref=ref)
        self.event("approval.requested", run_id=run_id, task_id=task_id, attempt_id=attempt_id,
                   approval_id=aid, kind=kind, subject=subject)
        return aid

    # approvals --------------------------------------------------------------------------------
    def decide(self, approval_id, approve, by="admin", comment=""):
        with self.db.tx():
            a = self.db.one("SELECT * FROM approval WHERE id = ?", (approval_id,))
            if not a:
                raise NotFound(f"no approval {approval_id}")
            if a["status"] != "pending":
                raise Refused(f"approval {approval_id} was already {a['status']}")
            status = "approved" if approve else "denied"
            self.db.update("approval", approval_id, status=status, decided=self.clock(), decided_by=by, comment=comment)
            self.event("approval.decided", run_id=a["run_id"], task_id=a["task_id"], attempt_id=a["attempt_id"],
                       approval_id=approval_id, status=status, by=by, comment=comment)
            if not approve and a["kind"] in ("step", "grants", "gate"):
                t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
                if t and t["status"] not in TERMINAL_TASK:
                    self._set_task(t, "failed" if a["kind"] == "gate" else "cancelled", f"denied by {by}" +
                                   (f": {comment}" if comment else ""))
        self.tick()
        return status

    def approvals(self, status="pending", run_id=None):
        sql, args = "SELECT * FROM approval WHERE 1=1", []
        if status:
            sql += " AND status = ?"
            args.append(status)
        if run_id is not None:
            sql += " AND run_id = ?"
            args.append(run_id)
        return self.db.q(sql + " ORDER BY id", args)

    # nodes ------------------------------------------------------------------------------------
    def join_token(self, label="", ttl_hours=24, uses=1):
        tok = "join-" + util.token()
        self.db.insert("join_token", hash=util.hash_token(tok), label=label, created=self.clock(),
                       expires=self.clock() + ttl_hours * 3600, uses_left=uses)
        self.event("node.join_token", label=label, ttl_hours=ttl_hours, uses=uses)
        return tok

    def register(self, join_token, name, capabilities, capacity, version="", local_admin=False):
        """A worker joins with a single-use join token (or the admin token, for the local worker)."""
        with self.db.tx():
            if not local_admin:
                jt = self.db.one("SELECT * FROM join_token WHERE hash = ?", (util.hash_token(join_token or ""),))
                if not jt or jt["expires"] < self.clock() or jt["uses_left"] <= 0:
                    raise Refused("join token is unknown, used up or expired; make one with `darkroom token`")
                self.db.run("UPDATE join_token SET uses_left = uses_left - 1 WHERE hash = ?", (jt["hash"],))
            if not name or not spec.NAME.match(name):
                raise Refused("node name: letters, digits and _.:+=- only")
            tok = "node-" + util.token()
            existing = self.db.one("SELECT * FROM node WHERE name = ?", (name,))
            fields = dict(token_hash=util.hash_token(tok), capabilities=capabilities, capacity=capacity,
                          status="online", last_seen=self.clock(), version=version)
            if existing:
                self.db.update("node", existing["id"], **fields)
                nid = existing["id"]
                # a re-registered node starts clean: anything it held is lost
                for a in self.db.q("SELECT * FROM attempt WHERE node_id = ? AND status IN ('leased','running')", (nid,)):
                    self._lose(a, "its node re-registered")
            else:
                nid = self.db.insert("node", name=name, created=self.clock(), **fields)
            self.event("node.registered", node_id=nid, name=name, capabilities=capabilities, capacity=capacity)
        return nid, tok

    def node_by_token(self, tok):
        n = self.db.one("SELECT * FROM node WHERE token_hash = ?", (util.hash_token(tok or ""),))
        if not n:
            raise Refused("unknown node token")
        return n

    def nodes(self):
        out = []
        for n in self.db.q("SELECT * FROM node ORDER BY name"):
            n.pop("token_hash", None)
            held = self.db.q("SELECT resources FROM attempt WHERE node_id = ? AND status IN ('leased','running')", (n["id"],))
            n["free"] = matching.free_capacity(n["capacity"], [h["resources"] for h in held])
            n["active"] = len(held)
            out.append(n)
        return out

    def heartbeat(self, node, report=None, capabilities=None, capacity=None):
        """Renew the leases of the attempts the node says it is running; say what to stop, pause or resume,
        and hand back decisions on approvals its attempts asked for."""
        now = self.clock()
        out = {"revoke": [], "cancel": [], "pause": [], "resume": [], "decisions": []}
        with self.db.tx():
            fields = {"last_seen": now, "status": "online"}
            if capabilities is not None:
                fields["capabilities"] = capabilities
            if capacity is not None:
                fields["capacity"] = capacity
            if node["status"] != "online":
                self.event("node.online", node_id=node["id"], name=node["name"])
            self.db.update("node", node["id"], **fields)
            for item in report or []:
                aid = int(item["id"])
                a = self.db.one("SELECT * FROM attempt WHERE id = ?", (aid,))
                if not a or a["node_id"] != node["id"]:
                    out["revoke"].append(aid)
                    continue
                if a["status"] == "lost" and self._recoverable(a):
                    self._recover(a, node)
                    a = self.db.one("SELECT * FROM attempt WHERE id = ?", (aid,))
                if a["status"] not in LIVE_ATTEMPT:
                    out["revoke"].append(aid)
                    continue
                self.db.update("attempt", aid, lease_expires=now + self.lease_seconds)
                if a["cancel_requested"]:
                    out["cancel"].append(aid)
                if a["pause_requested"] == 1 and not a["paused"]:
                    out["pause"].append(aid)
                if a["pause_requested"] == -1 and a["paused"]:
                    out["resume"].append(aid)
                if item.get("paused") is not None and bool(item["paused"]) != bool(a["paused"]):
                    self.db.update("attempt", aid, paused=1 if item["paused"] else 0)
                    self.event("attempt.paused" if item["paused"] else "attempt.resumed", run_id=a["run_id"],
                               task_id=a["task_id"], attempt_id=aid, node_id=node["id"])
                for ap in self.db.q("SELECT * FROM approval WHERE attempt_id = ? AND status != 'pending' AND ref IS NOT NULL",
                                    (aid,)):
                    out["decisions"].append({"attempt": aid, "ref": ap["ref"], "status": ap["status"],
                                             "comment": ap["comment"] or ""})
        return out

    def _recoverable(self, a):
        t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
        newest = self.db.one("SELECT MAX(id) AS m FROM attempt WHERE task_id = ?", (a["task_id"],))["m"]
        return t and t["status"] == "queued" and newest == a["id"] and not a["cancel_requested"]

    def _recover(self, a, node):
        t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
        self.db.update("attempt", a["id"], status="running", error=None, ended=None,
                       lease_expires=self.clock() + self.lease_seconds)
        self.db.update("task", t["id"], status="running", reason=f"on {node['name']} (reconnected)")
        self.event("attempt.recovered", run_id=a["run_id"], task_id=a["task_id"], attempt_id=a["id"],
                   node_id=node["id"], node=node["name"])

    # claiming ---------------------------------------------------------------------------------
    def claim(self, node):
        """Give the node the most urgent queued task it can run, under a new lease. None if nothing fits."""
        now = self.clock()
        with self.db.tx():
            node = self.db.one("SELECT * FROM node WHERE id = ?", (node["id"],))
            if node["draining"]:
                return None
            held = self.db.q("SELECT resources FROM attempt WHERE node_id = ? AND status IN ('leased','running')",
                             (node["id"],))
            free = matching.free_capacity(node["capacity"], [h["resources"] for h in held])
            caps = {**node["capabilities"], "node": node["name"]}
            for t in self.db.q("SELECT * FROM task WHERE status = 'queued' AND not_before <= ? "
                               "ORDER BY priority DESC, id ASC", (now,)):
                run = self.db.one("SELECT * FROM run WHERE id = ?", (t["run_id"],))
                aff = t["spec"].get("affinity")
                want_class = (run["affinity"] or {}).get(aff) if aff else None
                idx, resolved = matching.choose(t["spec"], caps, free, want_class)
                if idx is None:
                    continue
                if self._run_over_budget(run, extra_attempt=True):
                    continue
                return self._lease(t, run, node, idx, resolved, now)
        return None

    def _lease(self, t, run, node, idx, r, now):
        n = t["attempts"] + 1
        payload = {
            "task_id": t["id"], "run_id": t["run_id"], "n": n, "name": t["name"], "kind": t["kind"],
            "run": r["run"], "env": r["env"], "params": r["params"], "resources": r["resources"],
            "timeout_minutes": r["timeout_minutes"], "secrets": t["spec"]["secrets"], "grants": t["spec"]["grants"],
            "budget": t["spec"]["budget"], "outputs": t["spec"]["outputs"], "agent": t["spec"].get("agent") or {},
            "inputs": self._inputs_for(t), "workflow": run["workflow"], "lease_seconds": self.lease_seconds,
        }
        aid = self.db.insert("attempt", task_id=t["id"], run_id=t["run_id"], n=n, node_id=node["id"], placement=idx,
                             payload=payload, resources=r["resources"], status="leased",
                             lease_expires=now + self.lease_seconds, created=now)
        payload["attempt_id"] = aid
        self.db.update("attempt", aid, payload=payload)
        self.db.update("task", t["id"], status="running", attempts=n, started=t["started"] or now,
                       reason=f"on {node['name']}")
        aff = t["spec"].get("affinity")
        if aff:
            a = dict(run["affinity"] or {})
            if aff not in a:
                a[aff] = node["capabilities"].get("class", node["name"])
                self.db.update("run", run["id"], affinity=a)
        if run["status"] == "queued":
            self.db.update("run", run["id"], status="running", started=now)
            self.event("run.status", run_id=run["id"], status="running")
        self.event("attempt.leased", run_id=t["run_id"], task_id=t["id"], attempt_id=aid, node_id=node["id"],
                   node=node["name"], n=n, placement=idx, resources=r["resources"])
        return payload

    def _inputs_for(self, t):
        out = []
        for inp in t["spec"].get("inputs") or []:
            srcs = self.db.q("SELECT * FROM task WHERE run_id = ? AND (step = ? OR name = ?)",
                             (t["run_id"], inp["from"], inp["from"]))
            for s in srcs:
                for art in self._latest_artifacts(s["id"]):
                    if fnmatch.fnmatchcase(art["name"], inp["path"]):
                        to = os.path.join(inp["to"], art["name"]) if inp["to"] else os.path.join("inputs", s["name"], art["name"])
                        out.append({"name": art["name"], "sha256": art["sha256"], "size": art["size"], "to": to,
                                    "from_task": s["name"]})
        return out

    def _latest_artifacts(self, task_id):
        a = self.db.one("SELECT id FROM attempt WHERE task_id = ? AND status = 'succeeded' ORDER BY id DESC LIMIT 1",
                        (task_id,))
        return self.db.q("SELECT * FROM artifact WHERE attempt_id = ? ORDER BY name", (a["id"],)) if a else []

    # attempt reports --------------------------------------------------------------------------
    def _attempt_for(self, node, attempt_id):
        a = self.db.one("SELECT * FROM attempt WHERE id = ?", (attempt_id,))
        if not a or a["node_id"] != node["id"]:
            raise NotFound(f"attempt {attempt_id} is not held by this node")
        return a

    def started(self, node, attempt_id, pid=None):
        with self.db.tx():
            a = self._attempt_for(node, attempt_id)
            if a["status"] != "leased":
                raise Conflict(f"attempt {attempt_id} is {a['status']}")
            self.db.update("attempt", attempt_id, status="running", started=self.clock(),
                           lease_expires=self.clock() + self.lease_seconds)
            self.event("attempt.started", run_id=a["run_id"], task_id=a["task_id"], attempt_id=attempt_id,
                       node_id=node["id"], pid=pid)

    def log_path(self, attempt_id):
        return self.logs / f"{int(attempt_id)}.log"

    def append_log(self, node, attempt_id, offset, data):
        """Append bytes at `offset`. Idempotent: bytes the controller already has are skipped, so a
        worker can resend after a dropped connection. Returns the size held."""
        a = self._attempt_for(node, attempt_id)
        p = self.log_path(attempt_id)
        size = p.stat().st_size if p.exists() else 0
        if offset > size:
            return size                     # a gap: the worker resends from `size`
        skip = size - offset
        chunk = data[skip:] if skip < len(data) else b""
        if chunk and size < self.max_log:
            with open(p, "ab") as f:
                f.write(chunk[: self.max_log - size])
            size = p.stat().st_size
        self.db.update("attempt", attempt_id, log_bytes=size)
        if a["status"] == "lost" and self._recoverable(a):
            self._recover(a, node)
        return size

    def read_log(self, attempt_id, offset=0, limit=1 << 20):
        p = self.log_path(attempt_id)
        if not p.exists():
            return b"", 0
        with open(p, "rb") as f:
            f.seek(offset)
            data = f.read(limit)
        return data, p.stat().st_size

    def records(self, node, attempt_id, recs):
        """Metrics, progress, summaries, usage, notes, tool calls and approval requests from a task."""
        with self.db.tx():
            a = self._attempt_for(node, attempt_id)
            t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
            run = self.db.one("SELECT * FROM run WHERE id = ?", (a["run_id"],))
            ev = dict(run_id=a["run_id"], task_id=a["task_id"], attempt_id=attempt_id, node_id=node["id"])
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                typ = rec.get("_type")
                if any(fn(self, a, rec) for fn in self.reg.on_record):
                    continue
                if typ is None:
                    step = rec.get("step")
                    for k, v in rec.items():
                        if k not in RECORD_KEYS_SKIP and isinstance(v, (int, float)) and not isinstance(v, bool):
                            self.db.insert("metric", attempt_id=attempt_id, task_id=a["task_id"], key=k, step=step,
                                           value=float(v), t=rec.get("t", self.clock()))
                elif typ == "progress":
                    self.db.update("task", t["id"], progress={k: rec.get(k) for k in ("done", "total", "unit")})
                elif typ == "summary":
                    s = dict(a["summary"] or {})
                    s.update({k: v for k, v in rec.items() if k not in RECORD_KEYS_SKIP})
                    self.db.update("attempt", attempt_id, summary=s)
                    a["summary"] = s
                elif typ == "usage":
                    delta = {k: v for k, v in rec.items() if k not in RECORD_KEYS_SKIP}
                    a["usage"] = policy.add_usage(a["usage"], delta)
                    t["usage"] = policy.add_usage(t["usage"], delta)
                    run["usage"] = policy.add_usage(run["usage"], delta)
                    self.db.update("attempt", attempt_id, usage=a["usage"])
                    self.db.update("task", t["id"], usage=t["usage"])
                    self.db.update("run", run["id"], usage=run["usage"])
                elif typ == "approval_request":
                    ref = str(rec.get("ref") or "")
                    if not ref or self.db.one("SELECT id FROM approval WHERE attempt_id = ? AND ref = ?", (attempt_id, ref)):
                        continue
                    self._ask(a["run_id"], a["task_id"], attempt_id, rec.get("kind", "tool"),
                              str(rec.get("subject") or "approve?")[:500], rec.get("detail") or {}, ref=ref)
                elif typ in ("note", "tool_call", "model_call", "artifact_note", "warning"):
                    self.event("task." + typ, **ev, **{k: v for k, v in rec.items() if k not in ("_type",)})
                else:
                    self.event("task.record", **ev, record=rec)
            self._enforce_budgets(t, run, a)

    def _enforce_budgets(self, t, run, a):
        over_t = policy.budget_exceeded(t["spec"].get("budget"), t["usage"])
        over_r = policy.budget_exceeded({k: v for k, v in (run["budget"] or {}).items() if k in ("usd", "tokens", "tool_calls")},
                                        run["usage"])
        if over_t and a["status"] in LIVE_ATTEMPT and not a["cancel_requested"]:
            self.db.update("attempt", a["id"], cancel_requested=1, error=f"budget exceeded: {', '.join(over_t)}")
            self.event("budget.exceeded", run_id=run["id"], task_id=t["id"], attempt_id=a["id"], scope="task",
                       keys=over_t, usage=t["usage"], budget=t["spec"].get("budget"))
        if over_r and not run["cancel_requested"]:
            self.event("budget.exceeded", run_id=run["id"], scope="run", keys=over_r, usage=run["usage"],
                       budget=run["budget"])
            self._cancel_run(run, f"run budget exceeded: {', '.join(over_r)}")

    def complete(self, node, attempt_id, exit_code, error=None, outputs=None):
        """The attempt ended. `outputs` are blobs the worker already uploaded: [{name, sha256, size, kind}]."""
        with self.db.tx():
            a = self._attempt_for(node, attempt_id)
            if a["status"] not in LIVE_ATTEMPT:
                if a["status"] == "lost" and self._recoverable(a):
                    self._recover(a, node)
                    a = self._attempt_for(node, attempt_id)
                else:
                    raise Conflict(f"attempt {attempt_id} is {a['status']}; its result is not used")
            t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
            now = self.clock()
            ok = exit_code == 0 and not a["cancel_requested"]
            stored = []
            for o in outputs or []:
                try:
                    o["name"] = util.safe_relpath(str(o["name"])).replace(os.sep, "/")
                except ValueError as e:
                    raise Refused(f"output name: {e}") from None
                if not self.blobs.exists(o["sha256"]):
                    ok, error = False, f"output {o['name']} was not uploaded"
                    break
                aid = self.db.insert("artifact", run_id=a["run_id"], task_id=a["task_id"], attempt_id=attempt_id,
                                     name=o["name"], sha256=o["sha256"], size=o.get("size"), kind=o.get("kind", "file"),
                                     created=now, meta=o.get("meta") or {})
                stored.append(o["name"])
                self.event("artifact.stored", run_id=a["run_id"], task_id=a["task_id"], attempt_id=attempt_id,
                           artifact_id=aid, name=o["name"], sha256=o["sha256"], size=o.get("size"))
            if a["cancel_requested"]:
                status = "cancelled"
            else:
                status = "succeeded" if ok else "failed"
            self.db.update("attempt", attempt_id, status=status, exit_code=exit_code, ended=now,
                           error=error or (a["error"] if status != "succeeded" else None))
            self.event("attempt.finished", run_id=a["run_id"], task_id=a["task_id"], attempt_id=attempt_id,
                       node_id=node["id"], status=status, exit_code=exit_code, error=error, outputs=stored)
            if status == "succeeded":
                self._set_task(t, "succeeded", None, exit_code=0)
            elif status == "cancelled":
                reason = a["error"] or "cancelled"
                self._after_failure(t, a, "cancelled", reason, exit_code)
            else:
                self._after_failure(t, a, exit_code, error or f"exit code {exit_code}", exit_code)
        self.tick()
        return status

    def _after_failure(self, t, a, why, reason, exit_code=None):
        """Retry when the policy allows; otherwise fail (or cancel) the task."""
        t = self.db.one("SELECT * FROM task WHERE id = ?", (t["id"],))
        if t["status"] in TERMINAL_TASK:
            return
        if why == "cancelled":
            budget = str(reason).startswith("budget")
            return self._set_task(t, "failed" if budget else "cancelled", reason, exit_code=exit_code)
        retry_on = t["spec"].get("retry_on") or []
        retryable = "*" in retry_on or why in retry_on or (isinstance(why, int) and str(why) in map(str, retry_on))
        run = self.db.one("SELECT * FROM run WHERE id = ?", (t["run_id"],))
        if why == "lost" and retryable:
            # a vanished worker is not the task's fault: up to MAX_LOST lost attempts do not use up its retries
            lost = self.db.one("SELECT COUNT(*) AS n FROM attempt WHERE task_id = ? AND status = 'lost'", (t["id"],))["n"]
            if lost <= MAX_LOST:
                t["max_attempts"] += 1
                self.db.update("task", t["id"], max_attempts=t["max_attempts"])
        if retryable and t["attempts"] < t["max_attempts"] and not run["cancel_requested"] \
                and not self._run_over_budget(run, extra_attempt=True):
            delay = 0.0 if why == "lost" else float(t["spec"].get("backoff_seconds", 5)) * (2 ** max(0, t["attempts"] - 1))
            self.db.update("task", t["id"], status="queued", not_before=self.clock() + delay,
                           reason=f"retry {t['attempts'] + 1}/{t['max_attempts']} in {delay:g}s after: {reason}")
            self.event("task.retry", run_id=t["run_id"], task_id=t["id"], attempt_id=a["id"], after=reason,
                       delay=delay, next_attempt=t["attempts"] + 1)
        else:
            self._set_task(t, "failed", reason, exit_code=exit_code)

    def _lose(self, a, why):
        self.db.update("attempt", a["id"], status="lost", ended=self.clock(), error=why)
        self.event("attempt.lost", run_id=a["run_id"], task_id=a["task_id"], attempt_id=a["id"],
                   node_id=a["node_id"], why=why)
        t = self.db.one("SELECT * FROM task WHERE id = ?", (a["task_id"],))
        if a["cancel_requested"]:
            self._set_task(t, "cancelled", a["error"] or "cancelled")
        else:
            self._after_failure(t, a, "lost", f"lost: {why}")

    def _set_task(self, t, status, reason, exit_code=None):
        fields = {"status": status, "reason": reason}
        if status in TERMINAL_TASK:
            fields["ended"] = self.clock()
            if exit_code is not None:
                fields["exit_code"] = exit_code
        self.db.update("task", t["id"], **fields)
        self.event("task.status", run_id=t["run_id"], task_id=t["id"], status=status, reason=reason, name=t["name"])

    # user actions -----------------------------------------------------------------------------
    def cancel_run(self, run_id, reason="cancelled by admin"):
        with self.db.tx():
            run = self.get_run_row(run_id)
            self._cancel_run(run, reason)
        self.tick()

    def _cancel_run(self, run, reason):
        self.db.update("run", run["id"], cancel_requested=1, reason=reason)
        for t in self.db.q("SELECT * FROM task WHERE run_id = ? AND status NOT IN ('succeeded','failed','cancelled','skipped')",
                           (run["id"],)):
            self._cancel_task_row(t, reason)
        for ap in self.db.q("SELECT * FROM approval WHERE run_id = ? AND status = 'pending'", (run["id"],)):
            self.db.update("approval", ap["id"], status="expired", decided=self.clock(), comment=reason)

    def cancel_task(self, task_id, reason="cancelled by admin"):
        with self.db.tx():
            t = self.db.one("SELECT * FROM task WHERE id = ?", (task_id,))
            if not t:
                raise NotFound(f"no task {task_id}")
            self._cancel_task_row(t, reason)
        self.tick()

    def _cancel_task_row(self, t, reason):
        live = self.db.q("SELECT * FROM attempt WHERE task_id = ? AND status IN ('leased','running')", (t["id"],))
        for a in live:
            self.db.update("attempt", a["id"], cancel_requested=1, error=reason)
            self.event("attempt.cancel_requested", run_id=t["run_id"], task_id=t["id"], attempt_id=a["id"], reason=reason)
        if not live and t["status"] not in TERMINAL_TASK:
            self._set_task(t, "cancelled", reason)

    def retry_task(self, task_id, by="admin"):
        """Run a failed, cancelled or skipped task again (and let what it blocked run too)."""
        with self.db.tx():
            t = self.db.one("SELECT * FROM task WHERE id = ?", (task_id,))
            if not t:
                raise NotFound(f"no task {task_id}")
            if t["status"] not in ("failed", "cancelled", "skipped"):
                raise Refused(f"task {task_id} is {t['status']}; only failed, cancelled or skipped tasks are retried")
            run = self.get_run_row(t["run_id"])
            todo = [t] + self._downstream(t["id"])
            for x in todo:
                if x["status"] in ("failed", "cancelled", "skipped"):
                    self.db.update("task", x["id"], status="waiting", reason=f"retried by {by}", ended=None,
                                   max_attempts=x["attempts"] + 1 + int(x["spec"].get("retries", 0)), not_before=0)
            self.db.update("run", run["id"], status="running", ended=None, cancel_requested=0, reason=None)
            self.event("task.retry_requested", run_id=t["run_id"], task_id=task_id, by=by)
        self.tick()

    def _downstream(self, task_id):
        out, frontier, seen = [], [task_id], {task_id}
        while frontier:
            nxt = []
            for tid in frontier:
                for r in self.db.q("SELECT t.* FROM dep d JOIN task t ON t.id = d.task_id WHERE d.needs_id = ?", (tid,)):
                    if r["id"] not in seen:
                        seen.add(r["id"])
                        out.append(r)
                        nxt.append(r["id"])
            frontier = nxt
        return out

    def pause_task(self, task_id, pause=True):
        with self.db.tx():
            a = self.db.one("SELECT * FROM attempt WHERE task_id = ? AND status IN ('leased','running') ORDER BY id DESC",
                            (task_id,))
            if not a:
                raise Refused(f"task {task_id} has no running attempt")
            self.db.update("attempt", a["id"], pause_requested=1 if pause else -1)
            self.event("attempt.pause_requested" if pause else "attempt.resume_requested", run_id=a["run_id"],
                       task_id=task_id, attempt_id=a["id"])

    def drain(self, node_name, on=True):
        n = self.db.one("SELECT * FROM node WHERE name = ?", (node_name,))
        if not n:
            raise NotFound(f"no node {node_name}")
        self.db.update("node", n["id"], draining=1 if on else 0)
        self.event("node.drain" if on else "node.undrain", node_id=n["id"], name=node_name)

    # the scheduler tick -------------------------------------------------------------------------
    def tick(self):
        """Expire leases, mark nodes offline, unblock tasks whose needs are met, complete gates,
        and roll task states up into run states. Safe to call any time; idempotent."""
        now = self.clock()
        with self.db.tx():
            for a in self.db.q("SELECT * FROM attempt WHERE status IN ('leased','running') AND lease_expires < ?", (now,)):
                self._lose(a, "lease expired: its worker stopped reporting")
            for n in self.db.q("SELECT * FROM node WHERE status = 'online' AND last_seen < ?", (now - self.offline_after,)):
                self.db.update("node", n["id"], status="offline")
                self.event("node.offline", node_id=n["id"], name=n["name"])
            changed = True
            while changed:
                changed = False
                for t in self.db.q("SELECT * FROM task WHERE status IN ('waiting','approval')"):
                    changed |= self._advance(t)
            for run in self.db.q("SELECT * FROM run WHERE status IN ('queued','running')"):
                wall = (run["budget"] or {}).get("wall_minutes")
                if wall and run["started"] and not run["cancel_requested"] and now - run["started"] > wall * 60:
                    self.event("budget.exceeded", run_id=run["id"], scope="run", keys=["wall_minutes"])
                    self._cancel_run(run, f"run budget exceeded: wall_minutes {wall:g}")
                self._rollup(self.db.one("SELECT * FROM run WHERE id = ?", (run["id"],)))

    def _advance(self, t):
        needs = self.db.q("SELECT t.status, t.name FROM dep d JOIN task t ON t.id = d.needs_id WHERE d.task_id = ?", (t["id"],))
        bad = [n for n in needs if n["status"] in ("failed", "cancelled", "skipped")]
        if bad:
            self._set_task(t, "skipped", f"upstream {bad[0]['name']} {bad[0]['status']}")
            return True
        if any(n["status"] != "succeeded" for n in needs):
            return False
        aps = self.db.q("SELECT * FROM approval WHERE task_id = ? AND attempt_id IS NULL", (t["id"],))
        kind = self.reg.kinds.get(t["kind"])
        if kind is not None and not kind.executes:
            gate = [a for a in aps if a["kind"] == "gate"]
            if not gate:
                self._ask(t["run_id"], t["id"], None, "gate", t["spec"].get("prompt") or f"Approve {t['name']}?",
                          {"step": t["name"], "description": t["spec"].get("description", "")})
                self._set_task(t, "approval", "waiting for a person to approve")
                return True
            g = gate[-1]
            if g["status"] == "approved":
                self._set_task(t, "succeeded", f"approved by {g['decided_by']}")
                return True
            if g["status"] in ("denied", "expired"):
                self._set_task(t, "failed", f"{g['status']} by {g['decided_by'] or 'controller'}")
                return True
            if t["status"] != "approval":
                self._set_task(t, "approval", "waiting for a person to approve")
                return True
            return False
        pending = [a for a in aps if a["status"] == "pending"]
        if pending:
            if t["status"] != "approval":
                self._set_task(t, "approval", f"waiting for approval #{pending[0]['id']}")
                return True
            return False
        self.db.update("task", t["id"], status="queued", reason="ready")
        self.event("task.status", run_id=t["run_id"], task_id=t["id"], status="queued", reason="ready", name=t["name"])
        return True

    def _rollup(self, run):
        rows = self.db.q("SELECT status, COUNT(*) AS n FROM task WHERE run_id = ? GROUP BY status", (run["id"],))
        c = {r["status"]: r["n"] for r in rows}
        total = sum(c.values())
        done = sum(c.get(s, 0) for s in TERMINAL_TASK)
        if done < total:
            return
        if c.get("succeeded", 0) == total:
            status = "succeeded"
        elif run["cancel_requested"] and not c.get("failed"):
            status = "cancelled"
        else:
            status = "failed"
        self.db.update("run", run["id"], status=status, ended=self.clock())
        self.event("run.status", run_id=run["id"], status=status, counts=c)

    def _run_over_budget(self, run, extra_attempt=False):
        b = run["budget"] or {}
        if "attempts" in b:
            n = self.db.one("SELECT COUNT(*) AS n FROM attempt WHERE run_id = ?", (run["id"],))["n"]
            if n + (1 if extra_attempt else 0) > b["attempts"]:
                return True
        if "wall_minutes" in b and run["started"] and self.clock() - run["started"] > b["wall_minutes"] * 60:
            return True
        return bool(policy.budget_exceeded({k: v for k, v in b.items() if k in ("usd", "tokens", "tool_calls")},
                                           run["usage"] or {}))

    # reading ----------------------------------------------------------------------------------
    def get_run_row(self, run_id):
        r = self.db.one("SELECT * FROM run WHERE id = ?", (run_id,))
        if not r:
            raise NotFound(f"no run {run_id}")
        return r

    def runs(self, limit=50, status=None):
        sql, args = "SELECT id, name, workflow, status, reason, created, started, ended, usage, budget, submitted_by FROM run", []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        rows = self.db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        for r in rows:
            c = self.db.q("SELECT status, COUNT(*) AS n FROM task WHERE run_id = ? GROUP BY status", (r["id"],))
            r["counts"] = {x["status"]: x["n"] for x in c}
            r["pending_approvals"] = self.db.one(
                "SELECT COUNT(*) AS n FROM approval WHERE run_id = ? AND status = 'pending'", (r["id"],))["n"]
        return rows

    def run_detail(self, run_id):
        from . import explain
        run = self.get_run_row(run_id)
        tasks = self.db.q("SELECT * FROM task WHERE run_id = ? ORDER BY id", (run_id,))
        deps = self.db.q("SELECT d.* FROM dep d JOIN task t ON t.id = d.task_id WHERE t.run_id = ?", (run_id,))
        attempts = self.db.q("SELECT a.*, n.name AS node FROM attempt a LEFT JOIN node n ON n.id = a.node_id "
                             "WHERE a.run_id = ? ORDER BY a.id", (run_id,))
        for a in attempts:
            a.pop("payload", None)
        arts = self.db.q("SELECT * FROM artifact WHERE run_id = ? ORDER BY id", (run_id,))
        by_id = {t["id"]: t["name"] for t in tasks}
        for t in tasks:
            t["needs"] = [by_id[d["needs_id"]] for d in deps if d["task_id"] == t["id"]]
        return {"run": run, "tasks": tasks, "attempts": attempts, "artifacts": arts,
                "approvals": self.approvals(status=None, run_id=run_id),
                "next": explain.next_actions(self, run, tasks, attempts)}

    def task_detail(self, task_id):
        t = self.db.one("SELECT * FROM task WHERE id = ?", (task_id,))
        if not t:
            raise NotFound(f"no task {task_id}")
        t["attempts_list"] = self.db.q("SELECT a.*, n.name AS node FROM attempt a LEFT JOIN node n ON n.id = a.node_id "
                                       "WHERE a.task_id = ? ORDER BY a.id", (task_id,))
        t["artifacts"] = self.db.q("SELECT * FROM artifact WHERE task_id = ? ORDER BY id", (task_id,))
        keys = self.db.q("SELECT DISTINCT key FROM metric WHERE task_id = ?", (task_id,))
        t["metric_keys"] = [k["key"] for k in keys]
        return t

    def metrics(self, task_id, limit=2000):
        rows = self.db.q("SELECT attempt_id, key, step, value, t FROM metric WHERE task_id = ? ORDER BY rowid LIMIT ?",
                         (task_id, limit))
        out = {}
        for r in rows:
            out.setdefault(r["key"], []).append([r["step"], r["value"]])
        return out

    def artifact(self, artifact_id):
        a = self.db.one("SELECT * FROM artifact WHERE id = ?", (artifact_id,))
        if not a:
            raise NotFound(f"no artifact {artifact_id}")
        return a

    def overview(self):
        counts = {r["status"]: r["n"] for r in self.db.q("SELECT status, COUNT(*) AS n FROM run GROUP BY status")}
        tc = {r["status"]: r["n"] for r in self.db.q("SELECT status, COUNT(*) AS n FROM task GROUP BY status")}
        return {"runs": counts, "tasks": tc, "nodes": self.nodes(), "recent": self.runs(limit=15),
                "approvals": self.approvals("pending"), "plugins": self.reg.loaded,
                "kinds": {k: v.description for k, v in self.reg.kinds.items()},
                "templates": sorted(self.reg.templates), "version": _version()}


def _version():
    from . import __version__
    return __version__
