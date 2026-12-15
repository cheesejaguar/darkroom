"""End to end: a real controller over HTTP, real workers in threads, real detached runners."""
import json
import os
import threading
import time
import unittest
import urllib.request

from helpers import TEMPLATES, Live

from darkroom import server
from darkroom.client import Client
from darkroom.worker import Worker


class Samples(Live):
    def test_hello_template_passes_files_between_steps(self):
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(template="hello", overrides={"who": "tests"}))
        self.assertEqual(self.wait_run(rid), "succeeded")
        arts = {a["name"]: a for a in self.ctl.run_detail(rid)["artifacts"]}
        with self.ctl.blobs.open(arts["shout.txt"]["sha256"]) as f:
            self.assertEqual(f.read().strip(), b"HELLO, TESTS")
        log = self.ctl.read_log(self.ctl.db.one("SELECT id FROM attempt WHERE run_id = ? ORDER BY id DESC", (rid,))["id"])[0]
        self.assertIn(b"HELLO, TESTS", log)

    def test_ml_sweep_darkroom_style(self):
        self.worker(slots=3)
        rid = self.ctl.submit(self.ctl.parse(template="ml-sweep", overrides={"steps": "30"}))
        self.wait_for(lambda: self.pending(rid), timeout=90, what="the promotion gate")
        tr = self.task(rid, "train-0.2")
        self.assertGreater(len(self.ctl.metrics(tr["id"])["loss"]), 1)
        self.assertEqual(self.ctl.get_run_row(rid)["affinity"], {"arms": self.workers[0][2].caps["class"]})
        models = self.ctl.reg.api["ml/models"](self.ctl, {})
        self.assertEqual(models[0]["name"], "sweep-best")
        (gate,) = self.pending(rid)
        self.ctl.decide(gate["id"], True, by="test")
        self.assertEqual(self.wait_run(rid), "succeeded")
        names = [a["name"] for a in self.ctl.run_detail(rid)["artifacts"]]
        self.assertIn("promoted.json", names)

    def test_agent_review_with_tool_approval_and_gate(self):
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(template="agent-review"))
        (ap,) = self.wait_for(lambda: self.pending(rid), what="the tool approval")
        self.assertEqual(ap["kind"], "tool")
        self.assertEqual(ap["detail"]["input"], {"argv": ["wc", "-l", "data.csv"]})
        self.ctl.decide(ap["id"], True, by="test")
        (gate,) = self.wait_for(lambda: [a for a in self.pending(rid) if a["kind"] == "gate"], what="the publish gate")
        tool_events = [e["data"] for e in self.ctl.events(run_id=rid) if e["type"] == "task.tool_call"]
        by_tool = [(e["tool"], e["ok"]) for e in tool_events]
        self.assertIn(("run_command", True), by_tool)                   # wc, after approval
        refused = [e for e in tool_events if e["tool"] == "run_command" and not e["ok"]]
        self.assertIn("not granted: shell:curl", refused[0]["result"])  # curl is not granted
        self.ctl.decide(gate["id"], True, by="test")
        self.assertEqual(self.wait_run(rid), "succeeded")
        usage = self.ctl.get_run_row(rid)["usage"]
        self.assertEqual(usage["steps"], 6)
        self.assertEqual(usage["tool_calls"], 5)

    def test_agent_budget_stops_the_agent(self):
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='''
[workflow]
name = "agent-budget"
[[step]]
name = "a"
kind = "agent"
grants = ["fs.read"]
budget = { steps = 2 }
[step.agent]
prompt = "look around"
tools = ["list_dir"]
script = [{ tool = "list_dir" }, { tool = "list_dir" }, { tool = "list_dir" }, { tool = "list_dir" }]
'''))
        self.assertEqual(self.wait_run(rid), "failed")
        t = self.task(rid, "a")
        self.assertEqual(t["exit_code"], 3)
        log = self.ctl.read_log(self.ctl.db.one("SELECT id FROM attempt WHERE task_id = ?", (t["id"],))["id"])[0]
        self.assertIn(b"budget exhausted: steps", log)


class Isolation(Live):
    def test_env_is_scrubbed_and_secrets_only_when_granted(self):
        os.environ["DARKROOM_TEST_SECRET"] = "s3cret"
        os.environ["DARKROOM_TEST_OTHER"] = "leak"
        self.addCleanup(os.environ.pop, "DARKROOM_TEST_SECRET", None)
        self.addCleanup(os.environ.pop, "DARKROOM_TEST_OTHER", None)
        self.ctl.cfg["policy"]["approve"] = []
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='''
[workflow]
name = "env"
[[step]]
name = "a"
run = 'echo "secret=$DARKROOM_TEST_SECRET other=$DARKROOM_TEST_OTHER home=$HOME" > env.txt; pwd >> env.txt'
secrets = ["DARKROOM_TEST_SECRET"]
grants = ["secret:DARKROOM_TEST_SECRET"]
outputs = ["env.txt"]
'''))
        self.assertEqual(self.wait_run(rid), "succeeded")
        (art,) = self.ctl.run_detail(rid)["artifacts"]
        with self.ctl.blobs.open(art["sha256"]) as f:
            text = f.read().decode()
        self.assertIn("secret=s3cret", text)
        self.assertIn("other= ", text)                       # the worker's other variables do not leak
        self.assertNotIn(os.path.expanduser("~") + " ", text.split("home=")[1].split()[0] + " ")
        self.assertIn("/work", text)

    def test_missing_secret_fails_clearly(self):
        self.ctl.cfg["policy"]["approve"] = []
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="s"\n[[step]]\nname="a"\nrun="true"\n'
                                             'secrets=["DARKROOM_NOT_SET_ANYWHERE"]\ngrants=["secret:DARKROOM_NOT_SET_ANYWHERE"]'))
        self.assertEqual(self.wait_run(rid), "failed")
        self.assertIn("not available on node", self.task(rid, "a")["reason"])

    def test_timeout_and_output_cap(self):
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='''
[workflow]
name = "limits"
[[step]]
name = "slow"
run = "sleep 30"
timeout_minutes = 0.02
[[step]]
name = "loud"
run = "for i in $(seq 1 60); do printf '%060000d\\n' 0; sleep 0.05; done"
budget = { output_mb = 1 }
'''))
        self.assertEqual(self.wait_run(rid, timeout=60), "failed")
        self.assertEqual(self.task(rid, "slow")["exit_code"], 124)
        self.assertEqual(self.task(rid, "loud")["exit_code"], 125)


class Recovery(Live):
    lease = 3

    def test_worker_keeps_running_through_a_controller_restart(self):
        w, stop, t = self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='''
[workflow]
name = "long"
[[step]]
name = "a"
run = 'for i in 1 2 3 4 5 6; do echo tick $i; sleep 0.5; done; echo done > out.txt'
outputs = ["out.txt"]
'''))
        self.wait_for(lambda: self.task(rid, "a")["status"] == "running", what="start")
        # take the HTTP server away for longer than the lease, then bring it back on the same port
        self.stop.set()
        self.thread.join(5)
        time.sleep(4)
        self.stop = threading.Event()
        self.started.clear()
        self.thread = threading.Thread(target=server.serve, kwargs=dict(ctl=self.ctl, host="127.0.0.1", port=self.port,
                                                                        stop=self.stop, ready=lambda s: self.started.set()),
                                       daemon=True)
        self.thread.start()
        self.assertTrue(self.started.wait(10))
        self.assertEqual(self.wait_run(rid, timeout=40), "succeeded")
        a = self.ctl.db.q("SELECT * FROM attempt WHERE run_id = ?", (rid,))
        self.assertEqual(len(a), 1, "the same attempt finished: nothing ran twice")
        log = self.ctl.read_log(a[0]["id"])[0].decode()
        self.assertEqual([f"tick {i}" for i in range(1, 7)], [l for l in log.splitlines() if l.startswith("tick")])
        self.assertIn("attempt.recovered", [e["type"] for e in self.ctl.events(run_id=rid)])

    def test_a_restarted_worker_adopts_its_running_attempt(self):
        w, stop, t = self.worker("adopt")
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="adopt"\n[[step]]\nname="a"\nrun="sleep 2; echo ok > o.txt"\noutputs=["o.txt"]'))
        self.wait_for(lambda: self.task(rid, "a")["status"] == "running", what="start")
        stop.set()
        t.join(5)
        self.workers.pop()
        w2, _, _ = self.worker("adopt")         # same name, same state folder: a restart
        self.assertEqual(self.wait_run(rid, timeout=30), "succeeded")
        self.assertEqual(len(self.ctl.db.q("SELECT * FROM attempt WHERE run_id = ?", (rid,))), 1)

    def test_a_vanished_worker_loses_its_attempt_to_another(self):
        w, stop, t = self.worker("gone")
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="v"\n[[step]]\nname="a"\nrun="sleep 1; echo ok"'))
        self.wait_for(lambda: self.task(rid, "a")["status"] == "running", what="start")
        stop.set()
        t.join(5)
        self.workers.pop()
        from darkroom import runner
        for s in w.active.values():
            runner.kill(s["dir"])
        self.worker("other")
        self.assertEqual(self.wait_run(rid, timeout=40), "succeeded")
        rows = self.ctl.db.q("SELECT a.status, n.name FROM attempt a JOIN node n ON n.id = a.node_id WHERE a.run_id = ? ORDER BY a.id", (rid,))
        self.assertEqual([(r["status"], r["name"]) for r in rows], [("lost", "gone"), ("succeeded", "other")])


class MultiNode(Live):
    def test_join_token_and_capability_routing(self):
        tok = self.ctl.join_token("test")
        w_cpu, _, _ = self.worker("cpu-node", admin_token=None, join_token=tok, labels=["plain"])
        self.wait_for(lambda: any(n["name"] == "cpu-node" for n in self.ctl.nodes()), what="join")
        with self.assertRaisesRegex(Exception, "used up|unknown"):
            self.ctl.register(tok, "again", {}, {})
        tok2 = self.ctl.join_token("test2")
        self.worker("special", admin_token=None, join_token=tok2, labels=["special"])
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="route"\n[[step]]\nname="a"\nrun="true"\nrequires={labels=["special"]}'))
        self.assertEqual(self.wait_run(rid), "succeeded")
        row = self.ctl.db.one("SELECT n.name FROM attempt a JOIN node n ON n.id = a.node_id WHERE a.run_id = ?", (rid,))
        self.assertEqual(row["name"], "special")

    def test_pause_and_resume_a_task(self):
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="p"\n[[step]]\nname="a"\nrun="for i in $(seq 1 40); do echo $i; sleep 0.1; done"'))
        t = self.wait_for(lambda: (x := self.task(rid, "a"))["status"] == "running" and x, what="start")
        time.sleep(0.5)
        self.ctl.pause_task(t["id"])
        self.wait_for(lambda: self.ctl.db.one("SELECT paused FROM attempt WHERE task_id = ?", (t["id"],))["paused"],
                      what="pause")
        self.ctl.pause_task(t["id"], pause=False)
        self.assertEqual(self.wait_run(rid, timeout=40), "succeeded")
        types = [e["type"] for e in self.ctl.events(run_id=rid)]
        self.assertIn("attempt.paused", types)
        self.assertIn("attempt.resumed", types)


class HttpSecurity(Live):
    def req(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        r = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                                   method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_admin_token_needed_for_actions(self):
        code, _ = self.req("POST", "/api/runs", {"template": "hello"})
        self.assertEqual(code, 401)
        code, _ = self.req("POST", "/api/runs", {"template": "hello"}, {"Authorization": "Bearer wrong"})
        self.assertEqual(code, 401)
        code, _ = self.req("POST", "/api/runs", {"template": "hello"}, {"Authorization": f"Bearer {self.admin}"})
        self.assertEqual(code, 200)

    def test_dns_rebinding_and_cross_origin_refused(self):
        code, _ = self.req("GET", "/api/overview", headers={"Host": "attacker.example"})
        self.assertEqual(code, 403)
        code, _ = self.req("POST", "/api/runs", {"template": "hello"},
                           {"Authorization": f"Bearer {self.admin}", "Origin": "http://attacker.example"})
        self.assertEqual(code, 403)

    def test_node_token_cannot_act_as_admin_and_nodes_cannot_read_other_attempts(self):
        nid, tok = self.ctl.register(None, "n", {}, {"slots": 1}, local_admin=True)
        code, _ = self.req("POST", "/api/runs", {"template": "hello"}, {"Authorization": f"Bearer {tok}"})
        self.assertEqual(code, 401)
        nid2, tok2 = self.ctl.register(None, "n2", {}, {"slots": 1}, local_admin=True)
        rid = self.ctl.submit(self.ctl.parse(template="hello"))
        p = Client(self.url, tok).post("/api/nodes/claim")
        code, _ = self.req("POST", f"/api/attempts/{p['attempt_id']}/complete", {"exit_code": 0},
                           {"Authorization": f"Bearer {tok2}"})
        self.assertEqual(code, 404)
        self.assertNotEqual(self.run_status(rid), "succeeded")

    def test_blob_upload_is_verified(self):
        code, body = self.req("PUT", "/api/blobs/" + "0" * 64, None, {"Authorization": f"Bearer {self.admin}"})
        self.assertIn(code, (200, 400))
        data = b"payload"
        r = urllib.request.Request(self.url + "/api/blobs/" + "a" * 64, data=data, method="PUT",
                                   headers={"Authorization": f"Bearer {self.admin}", "Content-Length": str(len(data))})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=10)
        self.assertEqual(cm.exception.code, 400)

    def test_dashboard_gets_the_token_only_on_loopback_and_has_a_csp(self):
        with urllib.request.urlopen(self.url + "/", timeout=10) as r:
            html = r.read().decode()
            csp = r.headers["Content-Security-Policy"]
        self.assertIn('name="darkroom-token"', html)
        self.assertIn("script-src 'self'", csp)
        with urllib.request.urlopen(self.url + "/app.js", timeout=10) as r:
            self.assertNotIn("innerHTML", r.read().decode())

    def test_api_reports_spec_errors_as_400(self):
        code, body = self.req("POST", "/api/runs", {"source": "[workflow]\nname='x'\n"},
                              {"Authorization": f"Bearer {self.admin}"})
        self.assertEqual(code, 400)
        self.assertIn("at least one", json.loads(body)["error"])


if __name__ == "__main__":
    unittest.main()


class SharedMachine(Live):
    """trust_loopback = false: nothing is readable, and the page carries no token, without the admin token."""

    def test_reads_need_the_token(self):
        self.srv.trust_loopback = False
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.url + "/api/overview", timeout=10)
        self.assertEqual(cm.exception.code, 401)
        cm.exception.close()
        with urllib.request.urlopen(self.url + "/", timeout=10) as r:
            self.assertNotIn('name="darkroom-token"', r.read().decode())
        r = urllib.request.Request(self.url + "/api/overview", headers={"Authorization": f"Bearer {self.admin}"})
        with urllib.request.urlopen(r, timeout=10) as resp:
            self.assertEqual(resp.status, 200)


class SecretsAtRest(Live):
    def test_job_file_loses_its_environment_once_read(self):
        os.environ["DARKROOM_TEST_KEY"] = "do-not-keep"
        self.addCleanup(os.environ.pop, "DARKROOM_TEST_KEY", None)
        self.ctl.cfg["policy"]["approve"] = []
        w, _, _ = self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='[workflow]\nname="k"\n[[step]]\nname="a"\nrun="sleep 1"\n'
                                             'secrets=["DARKROOM_TEST_KEY"]\ngrants=["secret:DARKROOM_TEST_KEY"]'))
        self.assertEqual(self.wait_run(rid), "succeeded")
        aid = self.ctl.db.one("SELECT id FROM attempt WHERE run_id = ?", (rid,))["id"]
        d = os.path.join(w.dir, "attempts", str(aid))
        for root, _, files in os.walk(d):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    self.assertNotIn(b"do-not-keep", fh.read(), f"secret left in {f}")
