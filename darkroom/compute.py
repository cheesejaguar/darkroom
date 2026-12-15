"""Compute adapters: ways to bring up a worker somewhere.

    LocalProcess   a worker process on this machine (what `darkroom up` does in-process)
    SSHNode        copy Darkroom to another machine as one zip file and start a worker there
                   over SSH (experimental: it has unit tests for the commands it builds, not a
                   test against a real remote host)

A plugin can add adapters (a cloud VM, a Slurm job, a Kubernetes pod) with the same shape:
plan(join_token) -> list of argv lists, launch(join_token) -> a handle with stop().
"""
import os
import shlex
import subprocess
import sys
import zipapp

from .plugins import PKG_ROOT


class LocalProcess:
    name = "local"

    def __init__(self, controller, name="local-2", state=None, python=None):
        self.controller, self.node_name, self.state, self.python = controller, name, state, python or sys.executable

    def plan(self, join_token):
        argv = [self.python, "-m", "darkroom", "worker", "--controller", self.controller, "--join", join_token,
                "--name", self.node_name]
        if self.state:
            argv += ["--state", self.state]
        return [argv]

    def launch(self, join_token, log_path=os.devnull):
        env = {**os.environ, "PYTHONPATH": PKG_ROOT}
        out = open(log_path, "ab")
        proc = subprocess.Popen(self.plan(join_token)[0], stdout=out, stderr=out, stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)

        class Handle:
            pid = proc.pid

            def stop(self, timeout=10):
                proc.terminate()
                try:
                    proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return Handle()


def build_pyz(dest):
    """Darkroom as one runnable zip (stdlib only, so nothing else needs installing there)."""
    zipapp.create_archive(os.path.join(PKG_ROOT), dest, main="darkroom.cli:main",
                          filter=lambda p: p.parts[0] == "darkroom" and "__pycache__" not in p.parts)
    return dest


class SSHNode:
    name = "ssh"

    def __init__(self, host, controller, python="python3", name=None, remote_dir="~/.darkroom-worker",
                 ssh_options=()):
        self.host, self.controller, self.python = host, controller, python
        self.node_name = name or host.split("@")[-1].split(".")[0]
        self.remote_dir = remote_dir
        self.ssh = ["ssh", *ssh_options]
        self.scp = ["scp", "-q", *ssh_options]
        self.local_pyz = os.path.join(os.path.expanduser("~"), ".cache", "darkroom", "darkroom.pyz")

    def plan(self, join_token):
        rd = self.remote_dir
        start = (f"mkdir -p {rd} && cd {rd} && nohup {shlex.quote(self.python)} darkroom.pyz worker "
                 f"--controller {shlex.quote(self.controller)} --join {shlex.quote(join_token)} "
                 f"--name {shlex.quote(self.node_name)} --state {rd}/state > {rd}/worker.log 2>&1 < /dev/null &")
        return [
            [sys.executable, "-c", f"from darkroom.compute import build_pyz; build_pyz({self.local_pyz!r})"],
            [*self.ssh, self.host, f"mkdir -p {rd}"],
            [*self.scp, self.local_pyz, f"{self.host}:{rd}/darkroom.pyz"],
            [*self.ssh, self.host, start],
        ]

    def launch(self, join_token):
        os.makedirs(os.path.dirname(self.local_pyz), exist_ok=True)
        for step in self.plan(join_token):
            subprocess.run(step, check=True, timeout=300)
        return self
