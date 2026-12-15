"""The agent loop (no worker), the detached runner, compute adapters, packaging helpers and the CLI parser."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import helpers  # noqa: F401  (puts the repo on sys.path)

from darkroom import cli, compute, runner
from darkroom.agent import loop, models, tools


class AgentLoop(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="darkroom-agent-")
        self.addCleanup(shutil.rmtree, self.work, True)
        with open(os.path.join(self.work, "a.txt"), "w") as f:
            f.write("alpha")
        self.records = []

    def agent(self, script, grants, budget=None, approve=None, decision="approved", tool_names=None):
        cfg = {"prompt": "do it", "script": script, "tools": tool_names or list(tools.SPECS)[:-1],
               "approve_tools": approve or []}
        self.asked = []

        def wait(tool, args):
            self.asked.append((tool, args))
            return {"status": decision, "comment": "nope" if decision != "approved" else ""}
        return loop.Agent(cfg, self.work, grants, budget or {}, self.records.append, wait, secret_names=["SECRET_X"])

    def calls(self):
        return [(r["tool"], r["ok"]) for r in self.records if r.get("_type") == "tool_call"]

    def test_grants_are_enforced_per_tool(self):
        a = self.agent([{"tool": "read_file", "input": {"path": "a.txt"}},
                        {"tool": "write_file", "input": {"path": "b.txt", "content": "x"}},
                        {"tool": "http_get", "input": {"url": "https://example.com/"}},
                        {"tool": "finish", "input": {"summary": "ok"}}], grants=["fs.read"])
        r = a.run()
        self.assertEqual(r["status"], "done")
        self.assertEqual(self.calls(), [("read_file", True), ("write_file", False), ("http_get", False), ("finish", True)])
        self.assertFalse(os.path.exists(os.path.join(self.work, "b.txt")))

    def test_paths_cannot_leave_the_work_folder(self):
        a = self.agent([{"tool": "read_file", "input": {"path": "../../etc/passwd"}},
                        {"tool": "write_file", "input": {"path": "/tmp/evil", "content": "x"}}], grants=["fs.read", "fs.write"])
        a.run()
        self.assertEqual(self.calls(), [("read_file", False), ("write_file", False)])
        os.symlink("/etc", os.path.join(self.work, "link"))
        ok, text = tools.call(a.ctx, "read_file", {"path": "link/hosts"})
        self.assertFalse(ok)
        self.assertIn("leaves", text)

    def test_approval_required_tools_wait_and_can_be_denied(self):
        a = self.agent([{"tool": "run_command", "input": {"argv": ["echo", "hi"]}},
                        {"tool": "finish", "input": {"summary": "s"}}], grants=["shell:echo"], approve=["run_command"],
                       decision="denied")
        a.run()
        self.assertEqual(self.asked, [("run_command", {"argv": ["echo", "hi"]})])
        rec = [r for r in self.records if r.get("tool") == "run_command"][0]
        self.assertFalse(rec["ok"])
        self.assertIn("denied", rec["result"])

    def test_commands_do_not_see_secrets(self):
        os.environ["SECRET_X"] = "hidden"
        self.addCleanup(os.environ.pop, "SECRET_X", None)
        a = self.agent([], grants=["shell:env"])
        ok, text = tools.call(a.ctx, "run_command", {"argv": ["env"]})
        self.assertTrue(ok)
        self.assertNotIn("hidden", text)

    def test_budgets_stop_the_loop(self):
        a = self.agent([{"tool": "list_dir", "input": {}}] * 10, grants=["fs.read"], budget={"tool_calls": 3})
        with self.assertRaises(loop.BudgetExhausted) as cm:
            a.run()
        self.assertIn("tool_calls", str(cm.exception))
        a = self.agent([{"tool": "list_dir", "input": {}}] * 10, grants=["fs.read"], budget={"tokens": 450})
        with self.assertRaises(loop.BudgetExhausted):
            a.run()
        usage = [r for r in self.records if r.get("_type") == "usage"]
        self.assertTrue(usage)

    def test_unknown_model_and_missing_sdk_are_clear(self):
        with self.assertRaisesRegex(RuntimeError, "unknown model"):
            models.make({"model": "nope:x"})
        try:
            import anthropic  # noqa: F401
        except ImportError:
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                models.make({"model": "anthropic:claude-opus-5-5"})

    def test_tool_definitions_are_strict_schemas(self):
        for d in tools.definitions(list(tools.SPECS)):
            self.assertEqual(d["input_schema"]["type"], "object")
            self.assertFalse(d["input_schema"]["additionalProperties"])


class Runner(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="darkroom-runner-")
        self.addCleanup(shutil.rmtree, self.d, True)

    def job(self, **kw):
        kw.setdefault("cwd", self.d)
        kw.setdefault("env", {"PATH": os.environ["PATH"]})
        with open(os.path.join(self.d, "job.json"), "w") as f:
            json.dump(kw, f)

    def wait(self, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            st = runner.status(self.d)
            if st["exit_code"] is not None:
                return st
            time.sleep(0.05)
        self.fail("runner did not finish")

    def test_exit_code_and_log(self):
        self.job(shell="echo out; echo err >&2; exit 3")
        runner.start(self.d).wait()
        st = self.wait()
        self.assertEqual(st["exit_code"], 3)
        with open(os.path.join(self.d, "log.txt")) as f:
            self.assertEqual(f.read().split(), ["out", "err"])

    def test_survives_its_parent(self):
        """The runner is in its own session: it outlives the process that started it."""
        self.job(shell="sleep 1; echo survived")
        code = (f"import sys; sys.path.insert(0, {os.path.dirname(os.path.dirname(runner.__file__))!r}); "
                f"from darkroom import runner; runner.start({self.d!r})")
        subprocess.run([sys.executable, "-c", code], check=True)
        st = self.wait()
        self.assertEqual(st["exit_code"], 0)

    def test_kill_stops_the_whole_tree(self):
        self.job(shell="sleep 30 & sleep 30; echo never")
        p = runner.start(self.d)
        time.sleep(0.5)
        runner.kill(self.d)
        p.wait(10)
        st = self.wait()
        self.assertNotEqual(st["exit_code"], 0)

    def test_paused_time_does_not_count_toward_the_timeout(self):
        # 0.6 s of work (six short sleeps) paused for 1.2 s: 1.8 s of wall time, within a 1 s budget of work
        self.job(shell="for i in 1 2 3 4 5 6; do sleep 0.1; done; echo ok", timeout=1.0)
        p = runner.start(self.d)
        time.sleep(0.2)
        runner.pause(self.d)
        self.assertTrue(runner.status(self.d)["paused"])
        time.sleep(1.2)
        runner.resume(self.d)
        p.wait(20)
        self.assertEqual(self.wait()["exit_code"], 0, "paused time is not work")
        self.assertGreater(float(open(os.path.join(self.d, "paused_total")).read()), 1.0)


class Compute(unittest.TestCase):
    def test_ssh_plan_quotes_its_arguments(self):
        plan = compute.SSHNode("user@host", controller="http://ctl:8790", name="n1").plan("tok; rm -rf ~")
        start = plan[-1][-1]
        self.assertIn("'tok; rm -rf ~'", start)
        self.assertEqual(plan[1][:2], ["ssh", "user@host"])

    def test_pyz_runs(self):
        d = tempfile.mkdtemp(prefix="darkroom-pyz-")
        self.addCleanup(shutil.rmtree, d, True)
        pyz = compute.build_pyz(os.path.join(d, "darkroom.pyz"))
        out = subprocess.run([sys.executable, pyz, "--version"], capture_output=True, text=True, timeout=30)
        self.assertIn("darkroom", out.stdout)
        import zipfile
        names = zipfile.ZipFile(pyz).namelist()
        self.assertTrue(any(n.startswith("darkroom/ui/") for n in names))
        self.assertFalse(any(n.startswith("tests/") for n in names))


class Cli(unittest.TestCase):
    def test_parser_knows_every_command(self):
        p = cli.build_parser()
        for argv in (["quickstart"], ["up", "--background"], ["worker", "--controller", "http://x"], ["token"],
                     ["submit", "hello", "--set", "who=me", "--wait"], ["approve", "3", "-m", "ok"], ["deny", "3"],
                     ["logs", "4", "-f"], ["trace", "1"], ["get", "2"], ["node-ssh", "u@h", "--controller", "http://x"]):
            with self.subTest(argv=argv):
                p.parse_args(argv)


if __name__ == "__main__":
    unittest.main()


class HttpGrants(unittest.TestCase):
    def test_redirect_to_an_ungranted_host_is_not_followed(self):
        import http.server
        import threading
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append((self.headers.get("Host"), self.path))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{srv.server_address[1]}/target")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"secret page")
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        ctx = tools.Context(tempfile.mkdtemp(), ["net:127.0.0.1"])
        ok, text = tools.call(ctx, "http_get", {"url": f"http://127.0.0.1:{srv.server_address[1]}/start"})
        self.assertFalse(ok)
        self.assertIn("not granted", text)
        self.assertEqual([p for _, p in hits], ["/start"], "the redirect target was never requested")
        ok, text = tools.call(ctx, "http_get", {"url": f"http://localhost:{srv.server_address[1]}/target"})
        self.assertFalse(ok)
        self.assertIn("not granted: net:localhost", text)
