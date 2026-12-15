"""Shared test helpers: a throwaway state folder, a fake clock, a live controller on a free port
and an in-thread worker. No network beyond 127.0.0.1, no GPU, nothing outside the temp folder."""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from darkroom import config, server, spec  # noqa: E402
from darkroom.controller import Controller  # noqa: E402
from darkroom.worker import Worker  # noqa: E402

TEMPLATES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "darkroom", "templates")


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def wf(text):
    return text.strip() + "\n"


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="darkroom-test-")
        self.home = os.path.join(self.tmp, "state")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def controller(self, clock=None, **cfg_over):
        config.init(self.home)
        cfg = config.load(self.home)
        for section, vals in cfg_over.items():
            cfg[section].update(vals)
        ctl = Controller(self.home, cfg, clock=clock or time.time)
        self.addCleanup(ctl.db.close)
        return ctl

    def submit(self, ctl, text, **vars_):
        return ctl.submit(ctl.parse(text=wf(text), overrides=vars_))


class Live(TempHome):
    """A real controller (HTTP on a free port) plus helpers to run workers in threads."""
    lease = 30

    def setUp(self):
        super().setUp()
        self.ctl = self.controller(controller={"lease_seconds": self.lease, "node_offline_seconds": 5,
                                               "tick_seconds": 0.1})
        self.stop = threading.Event()
        self.started = threading.Event()
        self.srv = None

        def ready(s):
            self.srv = s
            self.started.set()
        self.thread = threading.Thread(target=server.serve, kwargs=dict(ctl=self.ctl, host="127.0.0.1", port=0,
                                                                        stop=self.stop, ready=ready), daemon=True)
        self.thread.start()
        self.assertTrue(self.started.wait(10))
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.admin = config.admin_token(self.home)
        self.workers = []
        self.addCleanup(self._teardown)

    def _teardown(self):
        for stop, t, w in self.workers:
            stop.set()
            t.join(5)
            for s in list(w.active.values()):
                from darkroom import runner
                runner.kill(s["dir"])
        self.stop.set()
        self.thread.join(5)

    def worker(self, name="w1", **kw):
        kw.setdefault("admin_token", self.admin)
        w = Worker(self.url, os.path.join(self.tmp, f"worker-{name}"), name=name, poll=0.1, heartbeat=0.3,
                   registry=self.ctl.reg, log=lambda m: None, **kw)
        stop = threading.Event()
        t = threading.Thread(target=w.run_forever, args=(stop,), daemon=True)
        t.start()
        self.workers.append((stop, t, w))
        return w, stop, t

    def wait_for(self, fn, timeout=30, every=0.1, what="condition"):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(every)
        self.fail(f"timed out waiting for {what}")

    def run_status(self, rid):
        return self.ctl.get_run_row(rid)["status"]

    def wait_run(self, rid, statuses=("succeeded", "failed", "cancelled"), timeout=60):
        return self.wait_for(lambda: self.run_status(rid) if self.run_status(rid) in statuses else None,
                             timeout=timeout, what=f"run {rid} to reach {statuses}")

    def task(self, rid, name):
        return self.ctl.db.one("SELECT * FROM task WHERE run_id = ? AND name = ?", (rid, name))

    def pending(self, rid):
        return self.ctl.approvals("pending", run_id=rid)


__all__ = ["Clock", "TempHome", "Live", "wf", "spec", "TEMPLATES"]
