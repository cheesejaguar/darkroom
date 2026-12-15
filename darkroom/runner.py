"""Runs one attempt, detached from the worker that started it, so a worker restart never kills work.
Stdlib only and standalone: it can be copied to any machine with Python 3.9+.

  runner.py start  DIR     spawn `run` detached (DIR/job.json must exist); prints {"pid": n}
                           (as a function, start() returns the Popen so a caller can reap it)
  runner.py run    DIR     run the job; output -> DIR/log.txt, exit code -> DIR/exit_code
  runner.py status DIR     print {"alive", "exit_code", "log_bytes", "paused"}
  runner.py kill   DIR     stop the whole process tree (TERM, then KILL after a grace period)
  runner.py pause  DIR     freeze the process tree in place (SIGSTOP; POSIX only)
  runner.py resume DIR     let it carry on

job.json: {"argv": [..]} or {"shell": "..."}, plus "cwd", "env" (the complete environment),
"timeout" (seconds, paused time excluded), "limits" {"cpu_seconds", "memory_mb"} (POSIX rlimits)
and "output_mb" (stop when the log grows past it). Exit codes it sets itself: 124 timeout,
125 output limit, 127 could not start.
"""
import json
import os
import signal
import subprocess
import sys
import time

WINDOWS = os.name == "nt"
TIMEOUT_EXIT, OUTPUT_EXIT, START_EXIT = 124, 125, 127


def _p(d, name):
    return os.path.join(d, name)


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def start(d):
    for name in ("exit_code", "ended", "pid", "paused", "paused_total", "error"):
        try:
            os.unlink(_p(d, name))
        except OSError:
            pass
    py = sys.executable
    me = os.path.abspath(__file__)
    if os.path.isfile(me):
        argv, env = [py, me, "run", d], None
    else:                      # running from a zip (darkroom.pyz): import the runner from it
        root = os.path.dirname(os.path.dirname(me))
        argv, env = [py, "-m", "darkroom.runner", "run", d], {**os.environ, "PYTHONPATH": root}
    with open(os.devnull, "rb") as dn, open(_p(d, "runner.err"), "ab") as err:
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008} if WINDOWS else {"start_new_session": True}
        proc = subprocess.Popen(argv, stdin=dn, stdout=err, stderr=err, close_fds=True, env=env, **kw)
    _write(_p(d, "runner.pid"), str(proc.pid))
    return proc


def _limits(limits):
    def apply():
        import resource
        if limits.get("cpu_seconds"):
            s = int(limits["cpu_seconds"])
            resource.setrlimit(resource.RLIMIT_CPU, (s, s + 5))
        if limits.get("memory_mb"):
            b = int(limits["memory_mb"]) * 1024 * 1024
            try:
                resource.setrlimit(resource.RLIMIT_AS, (b, b))
            except (ValueError, OSError):
                pass        # macOS does not enforce RLIMIT_AS; documented in docs/SECURITY.md
    return apply


def paused_seconds(d, now=None):
    total = float(_read(_p(d, "paused_total"), "0") or 0)
    since = _read(_p(d, "paused"))
    if since:
        total += (now or time.time()) - float(since)
    return total


def run(d):
    with open(_p(d, "job.json")) as f:
        job = json.load(f)
    if job.get("scrub_env"):            # the environment may hold secrets: keep it only in memory
        _write(_p(d, "job.json"), json.dumps({k: v for k, v in job.items() if k != "env"}))
    _write(_p(d, "started"), str(time.time()))
    log_path = _p(d, "log.txt")
    log = open(log_path, "ab", buffering=0)
    env = job.get("env") or dict(os.environ)
    cwd = job.get("cwd") or d
    t0 = time.time()
    rc = None
    try:
        if WINDOWS:
            kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            cmd = job["argv"] if job.get("argv") else job["shell"]
            proc = subprocess.Popen(cmd, shell=not job.get("argv"), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, **kw)
        else:
            cmd = job["argv"] if job.get("argv") else ["/bin/bash", "-c", job["shell"]]
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    preexec_fn=_limits(job.get("limits") or {}) if job.get("limits") else None)
    except OSError as e:
        log.write(f"\n[darkroom] could not start: {e}\n".encode())
        _write(_p(d, "error"), f"could not start: {e}")
        rc = START_EXIT
    if rc is None:
        _write(_p(d, "pid"), str(proc.pid))
        timeout = job.get("timeout")
        out_cap = (job.get("output_mb") or 0) * 1024 * 1024
        while True:
            try:
                rc = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if timeout and now - t0 - paused_seconds(d, now) > timeout:
                log.write(f"\n[darkroom] timed out after {timeout:g}s; stopping\n".encode())
                _write(_p(d, "error"), f"timed out after {timeout:g}s")
                _kill_tree(proc.pid)
                proc.wait()
                rc = TIMEOUT_EXIT
                break
            if out_cap and os.path.getsize(log_path) > out_cap:
                log.write(f"\n[darkroom] output passed {job['output_mb']} MB; stopping\n".encode())
                _write(_p(d, "error"), f"output passed {job['output_mb']} MB")
                _kill_tree(proc.pid)
                proc.wait()
                rc = OUTPUT_EXIT
                break
        if rc is not None and rc < 0:            # killed by a signal: report like a shell does
            rc = 128 - rc
        if rc == 0 and out_cap and os.path.getsize(log_path) > out_cap:
            # finished before the next check: the output still broke its budget
            log.write(f"\n[darkroom] output passed {job['output_mb']} MB\n".encode())
            _write(_p(d, "error"), f"output passed {job['output_mb']} MB")
            rc = OUTPUT_EXIT
    log.close()
    _write(_p(d, "ended"), str(time.time()))
    _write(_p(d, "exit_code"), str(rc))


def _alive(pid):
    if not pid:
        return False
    if WINDOWS:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in out.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                        # a zombie (our own child, not reaped yet) is not alive
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return not r.stdout.strip().startswith("Z")
    except (OSError, subprocess.TimeoutExpired):
        return True


def status(d):
    rc = _read(_p(d, "exit_code"))
    rpid = _read(_p(d, "runner.pid"))
    log = _p(d, "log.txt")
    return {"alive": rc is None and _alive(int(rpid)) if rpid else False,
            "exit_code": int(rc) if rc not in (None, "", "None") else None,
            "log_bytes": os.path.getsize(log) if os.path.exists(log) else 0,
            "paused": bool(_read(_p(d, "paused"))), "error": _read(_p(d, "error"))}


def _kill_tree(pid, grace=5):
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    try:
        os.killpg(pid, signal.SIGCONT)
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    end = time.time() + grace
    while time.time() < end:
        try:
            os.killpg(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill(d):
    pid = _read(_p(d, "pid"))
    if pid:
        _kill_tree(int(pid))
    _clear_pause(d)


def pause(d):
    if WINDOWS:
        raise SystemExit("pause is not supported on Windows yet")
    pid = _read(_p(d, "pid"))
    if not pid or _read(_p(d, "paused")):
        return
    os.killpg(int(pid), signal.SIGSTOP)
    _write(_p(d, "paused"), str(time.time()))


def _clear_pause(d):
    since = _read(_p(d, "paused"))
    if since:
        total = float(_read(_p(d, "paused_total"), "0") or 0) + time.time() - float(since)
        _write(_p(d, "paused_total"), str(total))
        os.unlink(_p(d, "paused"))


def resume(d):
    pid = _read(_p(d, "pid"))
    if pid and not WINDOWS:
        try:
            os.killpg(int(pid), signal.SIGCONT)
        except ProcessLookupError:
            pass
    _clear_pause(d)


def main(argv):
    cmd, d = argv[1], os.path.abspath(argv[2])
    if cmd == "start":
        print(json.dumps({"pid": start(d).pid}))
    elif cmd == "run":
        run(d)
    elif cmd == "status":
        print(json.dumps(status(d)))
    elif cmd == "kill":
        kill(d)
    elif cmd == "pause":
        pause(d)
    elif cmd == "resume":
        resume(d)
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main(sys.argv)
