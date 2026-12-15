"""The controller's state machine, driven directly with a fake clock and simulated nodes."""
import unittest

from helpers import Clock, TempHome

from darkroom import explain
from darkroom.controller import Conflict, Refused

CPU = {"os": "linux", "arch": "x86_64", "accel": "cpu", "class": "cpu-box", "cpu_count": 8, "labels": []}
GPU = {"os": "linux", "arch": "x86_64", "accel": "cuda", "class": "rtx", "cpu_count": 16, "labels": []}


class Base(TempHome):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.ctl = self.controller(clock=self.clock, controller={"lease_seconds": 30, "node_offline_seconds": 60})

    def node(self, name="n1", caps=CPU, capacity=None):
        nid, tok = self.ctl.register(None, name, caps, capacity or {"slots": 2, "cpu": 8}, local_admin=True)
        return self.ctl.node_by_token(tok)

    def run_task(self, node, exit_code=0, outputs=None):
        p = self.ctl.claim(node)
        self.assertIsNotNone(p, "expected a task to claim")
        self.ctl.started(node, p["attempt_id"])
        self.ctl.complete(node, p["attempt_id"], exit_code, outputs=outputs)
        return p

    def status(self, rid, name):
        return self.ctl.db.one("SELECT status FROM task WHERE run_id = ? AND name = ?", (rid, name))["status"]


class Lifecycle(Base):
    def test_dag_runs_in_order_and_run_succeeds(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "a"
run = "true"
[[step]]
name = "b"
needs = ["a"]
run = "true"
''')
        n = self.node()
        self.assertEqual(self.status(rid, "b"), "waiting")
        p = self.run_task(n)
        self.assertEqual(p["name"], "a")
        self.assertEqual(self.status(rid, "b"), "queued")
        self.run_task(n)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "succeeded")
        types = [e["type"] for e in self.ctl.events(run_id=rid)]
        for t in ("run.submitted", "attempt.leased", "attempt.started", "attempt.finished", "run.status"):
            self.assertIn(t, types)

    def test_retry_with_backoff_then_fail_and_skip_downstream(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "flaky"
run = "exit 75"
retries = 1
backoff_seconds = 10
[[step]]
name = "after"
needs = ["flaky"]
run = "true"
''')
        n = self.node()
        self.run_task(n, exit_code=75)
        t = self.ctl.db.one("SELECT * FROM task WHERE run_id = ? AND name = 'flaky'", (rid,))
        self.assertEqual(t["status"], "queued")
        self.assertIsNone(self.ctl.claim(n), "backoff should hold the retry")
        self.clock.advance(11)
        self.run_task(n, exit_code=75)
        self.assertEqual(self.status(rid, "flaky"), "failed")
        self.assertEqual(self.status(rid, "after"), "skipped")
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "failed")
        # a person retries it: the task and what it blocked run again
        self.ctl.retry_task(t["id"])
        self.assertEqual(self.status(rid, "flaky"), "queued")
        self.run_task(n)
        self.run_task(n)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "succeeded")

    def test_non_retryable_exit_code_fails_at_once(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\nretries=3')
        self.run_task(self.node(), exit_code=1)
        self.assertEqual(self.status(rid, "a"), "failed")


class Leases(Base):
    def test_lost_lease_is_retried_and_the_late_node_is_revoked(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="sleep 100"')
        n1, n2 = self.node("n1"), self.node("n2")
        p = self.ctl.claim(n1)
        self.ctl.started(n1, p["attempt_id"])
        self.clock.advance(31)
        self.ctl.heartbeat(n2, [])        # n2 stays fresh
        self.ctl.tick()
        a = self.ctl.db.one("SELECT * FROM attempt WHERE id = ?", (p["attempt_id"],))
        self.assertEqual(a["status"], "lost")
        self.assertEqual(self.status(rid, "a"), "queued")          # "lost" is retryable by default
        p2 = self.ctl.claim(n2)
        self.assertEqual(p2["n"], 2)
        # n1 comes back and reports its old attempt: it is told to stop, and its result is refused
        r = self.ctl.heartbeat(n1, [{"id": p["attempt_id"]}])
        self.assertIn(p["attempt_id"], r["revoke"])
        with self.assertRaises(Conflict):
            self.ctl.complete(n1, p["attempt_id"], 0)
        self.ctl.started(n2, p2["attempt_id"])
        self.ctl.complete(n2, p2["attempt_id"], 0)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "succeeded")

    def test_reconnecting_node_gets_its_attempt_back_if_nobody_took_it(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="sleep 100"')
        n1 = self.node("n1")
        p = self.ctl.claim(n1)
        self.ctl.started(n1, p["attempt_id"])
        self.clock.advance(31)
        self.ctl.tick()
        self.assertEqual(self.status(rid, "a"), "queued")
        r = self.ctl.heartbeat(n1, [{"id": p["attempt_id"]}])
        self.assertEqual(r["revoke"], [])
        self.assertEqual(self.status(rid, "a"), "running")
        self.ctl.complete(n1, p["attempt_id"], 0)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "succeeded")
        self.assertIn("attempt.recovered", [e["type"] for e in self.ctl.events(run_id=rid)])

    def test_heartbeat_renews_the_lease(self):
        self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="sleep 100"')
        n1 = self.node("n1")
        p = self.ctl.claim(n1)
        for _ in range(5):
            self.clock.advance(20)
            self.ctl.heartbeat(n1, [{"id": p["attempt_id"]}])
            self.ctl.tick()
        self.assertEqual(self.ctl.db.one("SELECT status FROM attempt WHERE id = ?", (p["attempt_id"],))["status"], "leased")

    def test_log_append_is_idempotent(self):
        self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"')
        n = self.node()
        p = self.ctl.claim(n)
        aid = p["attempt_id"]
        self.assertEqual(self.ctl.append_log(n, aid, 0, b"hello "), 6)
        self.assertEqual(self.ctl.append_log(n, aid, 0, b"hello world"), 11)   # resend with overlap
        self.assertEqual(self.ctl.append_log(n, aid, 20, b"gap"), 11)          # a gap: tells where it stands
        self.assertEqual(self.ctl.read_log(aid)[0], b"hello world")


class Matching(Base):
    def test_requirements_capacity_and_why(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "g"
run = "x"
requires = { accel = "cuda" }
resources = { gpu = 1 }
''')
        cpu = self.node("cpu", CPU)
        self.assertIsNone(self.ctl.claim(cpu))
        t = self.ctl.db.one("SELECT * FROM task WHERE run_id = ?", (rid,))
        why = explain.why_waiting(self.ctl, t)
        self.assertIn("accel", why)
        gpu = self.node("gpu", GPU, {"slots": 4, "gpu": 1})
        p = self.ctl.claim(gpu)
        self.assertEqual(p["resources"], {"gpu": 1, "slots": 1})
        self.submit(self.ctl, '[workflow]\nname="w2"\n[[step]]\nname="g2"\nrun="x"\nrequires={accel="cuda"}\nresources={gpu=1}')
        self.assertIsNone(self.ctl.claim(gpu), "the GPU is held")

    def test_affinity_keeps_arms_on_one_class(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "arm-{{x}}"
matrix = { x = [1, 2] }
affinity = "arms"
run = "x"
''')
        cpu = self.node("cpu", CPU, {"slots": 1})
        gpu = self.node("gpu", GPU, {"slots": 4})
        self.ctl.claim(cpu)                              # the first arm decides the class
        self.assertIsNone(self.ctl.claim(gpu), "the second arm must wait for the cpu class")
        self.assertEqual(self.ctl.get_run_row(rid)["affinity"], {"arms": "cpu-box"})

    def test_draining_node_gets_nothing(self):
        self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"')
        n = self.node()
        self.ctl.drain("n1")
        self.assertIsNone(self.ctl.claim(n))
        self.ctl.drain("n1", on=False)
        self.assertIsNotNone(self.ctl.claim(n))


class Approvals(Base):
    def test_gate_step(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "a"
run = "x"
[[step]]
name = "gate"
needs = ["a"]
prompt = "ship it?"
[[step]]
name = "ship"
needs = ["gate"]
run = "x"
''')
        n = self.node()
        self.run_task(n)
        self.assertEqual(self.status(rid, "gate"), "approval")
        (ap,) = self.ctl.approvals("pending", run_id=rid)
        self.assertEqual(ap["subject"], "ship it?")
        self.assertIsNone(self.ctl.claim(n))
        self.ctl.decide(ap["id"], True, by="tester", comment="looks good")
        self.assertEqual(self.status(rid, "gate"), "succeeded")
        self.run_task(n)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "succeeded")
        with self.assertRaises(Refused):
            self.ctl.decide(ap["id"], False)

    def test_denied_gate_fails_the_run(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="gate"\nprompt="ok?"\n[[step]]\nname="b"\nneeds=["gate"]\nrun="x"')
        (ap,) = self.ctl.approvals("pending", run_id=rid)
        self.ctl.decide(ap["id"], False, comment="no")
        self.assertEqual(self.status(rid, "gate"), "failed")
        self.assertEqual(self.status(rid, "b"), "skipped")
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "failed")

    def test_sensitive_grants_wait_for_approval(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
[[step]]
name = "a"
run = "x"
secrets = ["API_KEY"]
grants = ["secret:API_KEY"]
''')
        self.assertEqual(self.status(rid, "a"), "approval")
        n = self.node()
        self.assertIsNone(self.ctl.claim(n))
        (ap,) = self.ctl.approvals("pending", run_id=rid)
        self.assertEqual(ap["kind"], "grants")
        self.ctl.decide(ap["id"], True)
        self.assertEqual(self.ctl.claim(n)["secrets"], ["API_KEY"])

    def test_grants_over_the_ceiling_are_refused(self):
        self.ctl.cfg["policy"]["allow"] = ["fs.read"]
        with self.assertRaisesRegex(Refused, "exceed"):
            self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\ngrants=["shell:rm"]')
        self.assertIn("policy.refused", [e["type"] for e in self.ctl.events()])

    def test_tool_approval_round_trip(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"')
        n = self.node()
        p = self.ctl.claim(n)
        aid = p["attempt_id"]
        self.ctl.started(n, aid)
        req = {"_type": "approval_request", "ref": "run_command-1", "subject": "run wc?", "detail": {"tool": "run_command"}}
        self.ctl.records(n, aid, [req, req])                      # a resend does not ask twice
        (ap,) = self.ctl.approvals("pending", run_id=rid)
        self.assertEqual(self.ctl.heartbeat(n, [{"id": aid}])["decisions"], [])
        self.ctl.decide(ap["id"], False, comment="not now")
        d = self.ctl.heartbeat(n, [{"id": aid}])["decisions"]
        self.assertEqual(d, [{"attempt": aid, "ref": "run_command-1", "status": "denied", "comment": "not now"}])


class Budgets(Base):
    def test_task_budget_cancels_the_attempt_and_fails_the_task(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\nbudget={tokens=100}')
        n = self.node()
        p = self.ctl.claim(n)
        self.ctl.started(n, p["attempt_id"])
        self.ctl.records(n, p["attempt_id"], [{"_type": "usage", "tokens": 60}])
        self.assertEqual(self.ctl.heartbeat(n, [{"id": p["attempt_id"]}])["cancel"], [])
        self.ctl.records(n, p["attempt_id"], [{"_type": "usage", "tokens": 60}])
        self.assertEqual(self.ctl.heartbeat(n, [{"id": p["attempt_id"]}])["cancel"], [p["attempt_id"]])
        self.ctl.complete(n, p["attempt_id"], 143)
        t = self.ctl.db.one("SELECT * FROM task WHERE run_id = ?", (rid,))
        self.assertEqual(t["status"], "failed")
        self.assertIn("budget", t["reason"])

    def test_run_budget_stops_the_run(self):
        rid = self.submit(self.ctl, '''
[workflow]
name = "w"
budget = { usd = 1.0 }
[[step]]
name = "a"
run = "x"
[[step]]
name = "b"
run = "x"
''')
        n = self.node()
        p = self.ctl.claim(n)
        self.ctl.records(n, p["attempt_id"], [{"_type": "usage", "usd": 1.5}])
        self.assertTrue(self.ctl.get_run_row(rid)["cancel_requested"])
        self.assertIsNone(self.ctl.claim(n))
        self.ctl.complete(n, p["attempt_id"], 0)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "cancelled")

    def test_attempts_budget_limits_retries(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\nbudget={attempts=2}\n[[step]]\nname="a"\nrun="x"\nretries=5\nretry_on=["*"]\nbackoff_seconds=0')
        n = self.node()
        self.run_task(n, exit_code=1)
        self.run_task(n, exit_code=1)
        self.assertEqual(self.status(rid, "a"), "failed")

    def test_wall_budget(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\nbudget={wall_minutes=1}\n[[step]]\nname="a"\nrun="x"')
        n = self.node()
        p = self.ctl.claim(n)
        self.clock.advance(61)
        self.ctl.heartbeat(n, [{"id": p["attempt_id"]}])
        self.ctl.tick()
        self.assertTrue(self.ctl.get_run_row(rid)["cancel_requested"])


class Cancel(Base):
    def test_cancel_run_reaches_the_node(self):
        rid = self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\n[[step]]\nname="b"\nneeds=["a"]\nrun="x"')
        n = self.node()
        p = self.ctl.claim(n)
        self.ctl.cancel_run(rid)
        self.assertEqual(self.ctl.heartbeat(n, [{"id": p["attempt_id"]}])["cancel"], [p["attempt_id"]])
        self.ctl.complete(n, p["attempt_id"], 143)
        self.assertEqual(self.ctl.get_run_row(rid)["status"], "cancelled")


class MLPlugin(Base):
    def test_data_guard(self):
        self.ctl.cfg["plugins"]["ml"] = {"blind": ["data/blind/**"], "eval_only": ["data/heldout/**"]}
        with self.assertRaisesRegex(Refused, "blind"):
            self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="t"\nkind="ml.eval"\nrun="x"\nparams={data=["data/blind/x"]}')
        with self.assertRaisesRegex(Refused, "evaluation-only"):
            self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="t"\nkind="ml.train"\nrequires={os="linux"}\nrun="x"\nparams={data=["data/heldout/x"]}')
        self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="t"\nkind="ml.eval"\nrun="x"\nparams={data=["data/heldout/x"]}')

    def test_read_once_second_read_needs_approval(self):
        text = '[workflow]\nname="w"\n[[step]]\nname="read"\nkind="ml.eval"\nrun="x"\nparams={read_once="q1"}'
        r1 = self.submit(self.ctl, text)
        self.assertEqual(self.status(r1, "read"), "queued")
        r2 = self.submit(self.ctl, text)
        self.assertEqual(self.status(r2, "read"), "approval")
        (ap,) = self.ctl.approvals("pending", run_id=r2)
        self.assertIn("already read by run", ap["subject"])

    def test_model_record_registers_a_candidate(self):
        self.submit(self.ctl, '[workflow]\nname="w"\n[[step]]\nname="e"\nkind="ml.eval"\nrun="x"')
        n = self.node()
        p = self.ctl.claim(n)
        self.ctl.records(n, p["attempt_id"], [{"_type": "model", "name": "m", "metrics": {"acc": 0.9}}])
        models = self.ctl.reg.api["ml/models"](self.ctl, {})
        self.assertEqual((models[0]["name"], models[0]["version"], models[0]["metrics"]), ("m", 1, {"acc": 0.9}))


if __name__ == "__main__":
    unittest.main()
