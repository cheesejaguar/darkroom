"""The `darkroom` command line. Run `darkroom --help`, or `darkroom quickstart` for a first run."""
import argparse
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time

from . import __version__, config, util
from .client import ApiError, Client, Unreachable

TERMINAL = ("succeeded", "failed", "cancelled")
MARK = {"succeeded": "✓", "failed": "✗", "cancelled": "⊘", "skipped": "↷", "running": "▶", "queued": "…",
        "waiting": "·", "approval": "?"}


# connection -------------------------------------------------------------------------------------
def _home(args):
    return config.state_dir(getattr(args, "home", None))


def _conn_file(home):
    return pathlib.Path(home) / "run" / "controller.json"


def client(args, required=True):
    """A client for the controller: --controller/--token, $DARKROOM_URL/$DARKROOM_TOKEN, or the local one."""
    home = _home(args)
    url = getattr(args, "controller", None) or os.environ.get("DARKROOM_URL")
    tok = getattr(args, "token", None) or os.environ.get("DARKROOM_TOKEN")
    if not url:
        info = util.read_json(_conn_file(home), {})
        url = info.get("url")
    if not url:
        cfg = config.load(home)
        url = f"http://127.0.0.1:{cfg['controller']['port']}"
    if not tok and (pathlib.Path(home) / "admin.token").exists():
        tok = config.admin_token(home)
    c = Client(url, tok)
    if required:
        try:
            c.get("/healthz")
        except Unreachable:
            sys.exit(f"darkroom: no controller at {url}. Start one with `darkroom up` (or `darkroom quickstart`).")
    return c


def _die(e):
    sys.exit(f"darkroom: {e.message if isinstance(e, ApiError) else e}")


def _ago(t):
    if not t:
        return "-"
    return util.human_seconds(time.time() - t) + " ago"


def _dur(a, b):
    if not a:
        return "-"
    return util.human_seconds((b or time.time()) - a)


# controller ---------------------------------------------------------------------------------------
def cmd_init(args):
    home, created = config.init(_home(args))
    print(f"{'created' if created else 'using'} {home}")
    print(f"  settings: {home / 'darkroom.toml'}\n  admin token: {home / 'admin.token'} (keep it private)")


def cmd_up(args):
    home, _ = config.init(_home(args))
    cfg = config.load(home)
    host = args.host or cfg["controller"]["host"]
    port = args.port or cfg["controller"]["port"]
    if args.background:
        return _up_background(args, home, host, port)
    from .controller import Controller
    from .server import serve
    from .worker import Worker
    ctl = Controller(home, cfg)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    url_local = f"http://127.0.0.1:{port}"

    def ready(srv):
        util.write_atomic(_conn_file(home), json.dumps({"url": url_local, "pid": os.getpid(), "host": host,
                                                        "port": port, "started": time.time()}))
        print(f"darkroom {__version__} controller on {host}:{port}  (state: {home})", flush=True)
        print(f"  dashboard: {url_local}/", flush=True)
        if host not in ("127.0.0.1", "localhost", "::1"):
            print("  listening beyond this machine: plain HTTP, token-protected. Read docs/SECURITY.md.", flush=True)
        if not args.no_worker:
            w = Worker(url_local, str(home / "worker"), name=args.worker_name, admin_token=config.admin_token(home),
                       slots=args.slots, registry=ctl.reg)
            threading.Thread(target=w.run_forever, args=(stop,), daemon=True, name="darkroom-worker").start()
            print(f"  local worker: {w.name} ({w.caps.get('os')}/{w.caps.get('arch')}, {int(w.capacity['slots'])} slots)",
                  flush=True)
    try:
        serve(ctl, host=host, port=port, stop=stop, ready=ready, verbose=args.verbose)
    finally:
        try:
            _conn_file(home).unlink()
        except OSError:
            pass


def _up_background(args, home, host, port):
    url = f"http://127.0.0.1:{port}"
    try:
        Client(url).get("/healthz")
        print(f"a controller is already running at {url}")
        return
    except Unreachable:
        pass
    argv = [sys.executable, "-m", "darkroom", "--home", str(home), "up", "--host", host, "--port", str(port),
            "--worker-name", args.worker_name]
    if args.no_worker:
        argv.append("--no-worker")
    if args.slots:
        argv += ["--slots", str(args.slots)]
    out = open(home / "logs" / "controller.out", "ab")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, env=env)
    for _ in range(100):
        time.sleep(0.1)
        try:
            Client(url).get("/healthz")
            print(f"controller started in the background: {url}/  (log: {home / 'logs' / 'controller.out'})")
            return
        except Unreachable:
            continue
    sys.exit(f"darkroom: the controller did not start; see {home / 'logs' / 'controller.out'}")


def cmd_down(args):
    info = util.read_json(_conn_file(_home(args)), {})
    if not info.get("pid"):
        print("no local controller is running")
        return
    try:
        os.kill(int(info["pid"]), signal.SIGTERM)
        print(f"stopped the controller (pid {info['pid']}); running attempts carry on and are picked up on `up`")
    except ProcessLookupError:
        _conn_file(_home(args)).unlink(missing_ok=True)
        print("the controller was not running")


def cmd_worker(args):
    from .worker import Worker
    labels = [x for x in (args.label or [])]
    cap = {}
    for kv in args.capacity or []:
        k, _, v = kv.partition("=")
        cap[k] = float(v)
    state = args.state or str(config.state_dir(args.home) / f"worker-{args.name or 'node'}")
    w = Worker(args.controller, state, name=args.name, join_token=args.join, labels=labels, capacity=cap,
               slots=args.slots, inherit_home=args.inherit_home)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    print(f"darkroom worker {w.name} -> {args.controller}  (state: {state})", flush=True)
    print(f"  capabilities: {json.dumps({k: v for k, v in w.caps.items() if k != 'labels'})}", flush=True)
    print(f"  capacity: {json.dumps(w.capacity)}", flush=True)
    w.run_forever(stop)


def cmd_token(args):
    c = client(args)
    try:
        r = c.post("/api/join-tokens", {"label": args.label or "", "ttl_hours": args.ttl, "uses": args.uses})
    except ApiError as e:
        _die(e)
    if args.quiet:
        print(r["token"])
        return
    print(r["token"])
    print(f"\nOn the new machine (with Darkroom installed), run:\n  darkroom worker --controller {c.base} "
          f"--join {r['token']}\n(single use, expires in {args.ttl:g} h; the controller must listen beyond "
          "127.0.0.1, see docs/SECURITY.md)", file=sys.stderr)


def cmd_nodes(args):
    c = client(args)
    rows = c.get("/api/nodes")
    if not rows:
        print("no nodes yet: `darkroom up` starts a local one; `darkroom token` lets another machine join")
        return
    for n in rows:
        caps = n["capabilities"]
        free = ", ".join(f"{k} {v:g}/{n['capacity'].get(k, 0):g}" for k, v in n["free"].items())
        print(f"{n['name']:<16} {n['status']:<8}{' draining' if n['draining'] else ''} seen {_ago(n['last_seen'])}")
        print(f"   {caps.get('os')}/{caps.get('arch')} accel={caps.get('accel')} class={caps.get('class')} "
              f"mem={caps.get('memory_gb')}GB labels={caps.get('labels')}")
        print(f"   free: {free}   active attempts: {n['active']}")


# workflows ----------------------------------------------------------------------------------------
def cmd_templates(args):
    c = client(args)
    for t in c.get("/api/templates"):
        print(f"{t['name']:<16} {t['description']}")
    print("\nrun one: darkroom submit TEMPLATE      copy one to edit: darkroom new TEMPLATE [FILE]")


def cmd_new(args):
    from . import plugins
    reg = plugins.load(config.load(_home(args)))
    if args.template not in reg.templates:
        sys.exit(f"darkroom: unknown template {args.template}; known: {', '.join(sorted(reg.templates))}")
    dest = args.dest or f"{args.template}.toml"
    if os.path.exists(dest) and not args.force:
        sys.exit(f"darkroom: {dest} exists (use --force to replace it)")
    shutil.copyfile(reg.templates[args.template], dest)
    print(f"wrote {dest}; edit it, then: darkroom submit {dest}")


def _vars(sets):
    out = {}
    for kv in sets or []:
        k, eq, v = kv.partition("=")
        if not eq:
            sys.exit(f"darkroom: --set wants name=value, got {kv!r}")
        out[k] = v
    return out


def cmd_submit(args):
    c = client(args)
    body = {"vars": _vars(args.set), "by": os.environ.get("USER", "cli")}
    if os.path.exists(args.spec):
        with open(args.spec) as f:
            body["source"] = f.read()
    else:
        body["template"] = args.spec
    if args.name:
        body["name"] = args.name
    try:
        if args.dry_run:
            r = c.post("/api/validate", body)
            print("valid. tasks:")
            for t in r["tasks"]:
                print(f"  {t['name']:<24} {t['kind']:<10} needs {', '.join(t['needs']) or '-'}")
            return
        r = c.post("/api/runs", body)
    except ApiError as e:
        _die(e)
    rid = r["run_id"]
    print(f"run {rid} submitted.  dashboard: {c.base}/#/runs/{rid}")
    if args.wait:
        return cmd_watch(argparse.Namespace(**{**vars(args), "run": rid}))
    print(f"follow it: darkroom watch {rid}")


def cmd_runs(args):
    c = client(args)
    for r in c.get("/api/runs", limit=args.limit):
        counts = " ".join(f"{MARK.get(k, k)}{v}" for k, v in sorted(r["counts"].items()))
        ap = f"  ?{r['pending_approvals']} approval(s)" if r["pending_approvals"] else ""
        print(f"{r['id']:>4}  {r['name']:<20} {r['status']:<10} {counts:<20} {_ago(r['created']):>10}{ap}")


def _print_run(d, c):
    r = d["run"]
    print(f"run {r['id']}  {r['name']}  [{r['status']}]  {r.get('reason') or ''}")
    if r.get("budget"):
        print(f"  budget {json.dumps(r['budget'])}   used {json.dumps(r.get('usage') or {})}")
    for t in d["tasks"]:
        line = f"  {MARK.get(t['status'], ' ')} {t['id']:>4} {t['name']:<22} {t['kind']:<9} {t['status']:<9}"
        extra = t.get("why") or t.get("reason") or ""
        if t.get("progress") and t["status"] == "running":
            p = t["progress"]
            extra = f"{p.get('done')}/{p.get('total') or '?'} {p.get('unit') or ''}  " + extra
        print(line + " " + extra)
    if d["artifacts"]:
        print("  outputs:")
        for a in d["artifacts"]:
            print(f"    #{a['id']:<4} {a['name']:<28} {a['size'] or 0:>9} B  sha256 {a['sha256'][:12]}…")
    print("  next:")
    for n in d["next"]:
        print(f"    - {n['text']}\n      {n['command']}")


def cmd_show(args):
    c = client(args)
    try:
        _print_run(c.get(f"/api/runs/{args.run}"), c)
    except ApiError as e:
        _die(e)


def _fmt_event(e):
    d = e["data"] or {}
    t = time.strftime("%H:%M:%S", time.localtime(e["t"]))
    bits = []
    for k in ("name", "status", "node", "n", "reason", "why", "subject", "tool", "ok", "result", "by", "exit_code", "error",
              "keys", "message", "stop", "summary"):
        if k in d and d[k] not in (None, "", []):
            bits.append(f"{k}={d[k]}")
    who = f"task {e['task_id']}" if e.get("task_id") else ""
    if e.get("attempt_id"):
        who += f" attempt {e['attempt_id']}"
    return f"{t}  {e['type']:<26} {who:<22} {' '.join(bits)}"[:240]


def cmd_trace(args):
    c = client(args)
    try:
        for e in c.get(f"/api/runs/{args.run}/events", limit=5000):
            print(_fmt_event(e))
    except ApiError as e:
        _die(e)


def cmd_watch(args):
    c = client(args)
    last = 0
    while True:
        try:
            evs = c.get(f"/api/runs/{args.run}/events", after=last, limit=1000)
            for e in evs:
                print(_fmt_event(e), flush=True)
                last = e["id"]
            d = c.get(f"/api/runs/{args.run}")
        except ApiError as e:
            _die(e)
        except Unreachable as e:
            print(f"(controller unreachable: {e}; retrying)", file=sys.stderr)
            time.sleep(2)
            continue
        if d["run"]["status"] in TERMINAL:
            print()
            _print_run(d, c)
            return 0 if d["run"]["status"] == "succeeded" else 1
        if any(n["kind"] == "approve" for n in d["next"]) and not args.through_approvals:
            print()
            _print_run(d, c)
            print("\nthe run waits for you (watch again after deciding, or pass --through-approvals)")
            return 0
        time.sleep(1)


def cmd_logs(args):
    c = client(args)
    try:
        t = c.get(f"/api/tasks/{args.task}")
    except ApiError as e:
        _die(e)
    atts = t["attempts_list"]
    if not atts:
        print(f"task {args.task} has not started ({t['status']}: {t.get('reason') or ''})")
        return
    a = atts[-1] if args.attempt is None else next(x for x in atts if x["n"] == args.attempt)
    off = 0
    print(f"# task {t['id']} {t['name']}, attempt {a['n']} on {a.get('node')}: {a['status']}", file=sys.stderr)
    while True:
        r = c.get(f"/api/attempts/{a['id']}/log", offset=off)
        sys.stdout.write(r["data"])
        sys.stdout.flush()
        off = r["next"]
        if not args.follow:
            return
        cur = c.get(f"/api/tasks/{args.task}")["attempts_list"]
        cur = next(x for x in cur if x["id"] == a["id"])
        if cur["status"] not in ("leased", "running") and off >= r["size"]:
            return
        time.sleep(1)


def cmd_outputs(args):
    c = client(args)
    d = c.get(f"/api/runs/{args.run}")
    names = {t["id"]: t["name"] for t in d["tasks"]}
    if not d["artifacts"]:
        print("no outputs yet")
    for a in d["artifacts"]:
        print(f"#{a['id']:<4} {names.get(a['task_id'], '?'):<20} {a['name']:<30} {a['size'] or 0:>9} B  {a['sha256'][:16]}")


def cmd_get(args):
    c = client(args)
    try:
        meta = c.get(f"/api/artifacts/{args.artifact}")
        dest = args.dest or os.path.basename(meta["name"])
        if os.path.isdir(dest):
            dest = os.path.join(dest, os.path.basename(meta["name"]))
        with open(dest + ".part", "wb") as f:
            n = c.download(f"/api/artifacts/{args.artifact}/download", f)
        if util.sha256_file(dest + ".part") != meta["sha256"]:
            os.unlink(dest + ".part")
            sys.exit("darkroom: the download did not match its sha256; nothing written")
        os.replace(dest + ".part", dest)
    except ApiError as e:
        _die(e)
    print(f"wrote {dest} ({n} bytes, sha256 verified)")


def cmd_approvals(args):
    c = client(args)
    rows = c.get("/api/approvals", status="" if args.all else "pending")
    if not rows:
        print("nothing waits for approval")
    for a in rows:
        print(f"#{a['id']:<4} run {a['run_id']:<4} {a['kind']:<7} {a['status']:<9} {a['subject']}")
        if a["kind"] == "tool":
            print(f"      {json.dumps(a['detail'])[:300]}")


def _decide(args, approve):
    c = client(args)
    try:
        r = c.post(f"/api/approvals/{args.id}/{'approve' if approve else 'deny'}",
                   {"comment": args.message or "", "by": os.environ.get("USER", "admin")})
    except ApiError as e:
        _die(e)
    print(f"approval {args.id}: {r['status']}")


def cmd_cancel(args):
    c = client(args)
    try:
        if args.task:
            c.post(f"/api/tasks/{args.target}/cancel", {"reason": args.message or "cancelled by admin"})
        else:
            c.post(f"/api/runs/{args.target}/cancel", {"reason": args.message or "cancelled by admin"})
    except ApiError as e:
        _die(e)
    print("cancel requested")


def _task_action(args, what):
    c = client(args)
    try:
        c.post(f"/api/tasks/{args.task}/{what}", {"by": os.environ.get("USER", "admin")})
    except ApiError as e:
        _die(e)
    print(f"{what} requested for task {args.task}")


def cmd_drain(args):
    c = client(args)
    try:
        c.post(f"/api/nodes-admin/{args.node}/{'undrain' if args.off else 'drain'}", {})
    except ApiError as e:
        _die(e)
    print(f"node {args.node}: {'accepting work' if args.off else 'draining (no new attempts)'}")


def cmd_plugins(args):
    c = client(args)
    r = c.get("/api/plugins")
    print("plugins: " + (", ".join(r["loaded"]) or "none"))
    for k, d in sorted(r["kinds"].items()):
        print(f"  {k:<12} {d}")


def cmd_doctor(args):
    home = _home(args)
    ok = True
    print(f"python {sys.version.split()[0]}  {'ok' if sys.version_info >= (3, 11) else 'too old: needs 3.11+'}")
    ok &= sys.version_info >= (3, 11)
    print(f"state folder {home}: {'exists' if home.exists() else 'missing (darkroom init)'}")
    if home.exists():
        mode = oct(home.stat().st_mode & 0o777)
        print(f"  permissions {mode} {'ok' if mode == '0o700' else '(expected 0o700)'}")
    c = client(args, required=False)
    try:
        ov = c.get("/api/overview")
        print(f"controller {c.base}: up, version {ov['version']}, plugins {ov['plugins']}")
        online = [n for n in ov["nodes"] if n["status"] == "online"]
        print(f"nodes online: {len(online)} ({', '.join(n['name'] for n in online) or 'none: darkroom up'})")
    except (Unreachable, ApiError) as e:
        ok = False
        print(f"controller {c.base}: not reachable ({e})")
    try:
        import anthropic  # noqa: F401
        print("anthropic SDK: installed (agent.model = \"anthropic:...\" available)")
    except ImportError:
        print("anthropic SDK: not installed (only needed for Claude-backed agents)")
    return 0 if ok else 1


def cmd_quickstart(args):
    home, created = config.init(_home(args))
    print(f"1. state folder: {home}{' (created)' if created else ''}")
    cfg = config.load(home)
    url = f"http://127.0.0.1:{cfg['controller']['port']}"
    try:
        Client(url).get("/healthz")
        print(f"2. controller already running at {url}")
    except Unreachable:
        print("2. starting the controller and a local worker in the background…")
        _up_background(argparse.Namespace(no_worker=False, slots=None, worker_name="local"), home,
                       cfg["controller"]["host"], cfg["controller"]["port"])
    c = client(args)
    for _ in range(50):
        if any(n["status"] == "online" for n in c.get("/api/nodes")):
            break
        time.sleep(0.2)
    names = [n["name"] for n in c.get("/api/nodes") if n["status"] == "online"]
    print(f"3. nodes online: {', '.join(names) or 'none yet'}")
    print("4. submitting the `hello` template…")
    rid = c.post("/api/runs", {"template": "hello", "by": "quickstart"})["run_id"]
    for _ in range(300):
        d = c.get(f"/api/runs/{rid}")
        if d["run"]["status"] in TERMINAL:
            break
        time.sleep(0.2)
    print("5. the run:\n")
    _print_run(d, c)
    print("\n6. its trace (every decision the controller made):\n")
    for e in c.get(f"/api/runs/{rid}/events", limit=200):
        print("   " + _fmt_event(e))
    print(f"\nDone. Open the dashboard at {url}/ and try next:\n"
          "   darkroom submit agent-review --wait   # an agent with granted tools and approval gates\n"
          "   darkroom submit ml-sweep --wait       # a train/eval sweep with a promotion gate\n"
          "   darkroom templates                    # everything you can start from")
    return 0 if d["run"]["status"] == "succeeded" else 1


def cmd_node_ssh(args):
    from . import compute
    plan = compute.SSHNode(args.host, controller=args.controller, python=args.python, name=args.name).plan(
        join_token=args.join or "JOIN_TOKEN")
    for step in plan:
        print("  " + " ".join(step))
    if not args.execute:
        print("\n(dry run: nothing was copied or started. Pass --execute to run these commands.)")
        return
    for step in plan:
        subprocess.run(step, check=True)


# parser -------------------------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(prog="darkroom", description="Darkroom: a local-first harness for agentic and compute workflows.")
    p.add_argument("--version", action="version", version=f"darkroom {__version__}")
    p.add_argument("--home", help="state folder (default $DARKROOM_STATE or ~/.local/share/darkroom)")
    p.add_argument("--controller", help="controller URL (default: the local one)")
    p.add_argument("--token", help="admin token for a remote controller (default: the local admin.token)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        return sp

    add("quickstart", cmd_quickstart, "set up, start a controller and local worker, run a sample, show the trace")
    add("init", cmd_init, "create the state folder, settings and admin token")
    sp = add("up", cmd_up, "run the controller (and a local worker) in the foreground")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.add_argument("--no-worker", action="store_true", help="controller only")
    sp.add_argument("--worker-name", default="local")
    sp.add_argument("--slots", type=int, help="tasks the local worker runs at once (default 2)")
    sp.add_argument("--background", action="store_true", help="start detached and return")
    sp.add_argument("--verbose", action="store_true", help="log every HTTP request")
    add("down", cmd_down, "stop the local background controller")
    sp = add("worker", cmd_worker, "run a worker that connects to a controller")
    sp.add_argument("--controller", required=True)
    sp.add_argument("--join", help="join token from `darkroom token` (first connection only)")
    sp.add_argument("--name", help="node name (default: this machine's short host name)")
    sp.add_argument("--label", action="append", help="a label jobs can require (repeatable)")
    sp.add_argument("--capacity", action="append", help="override capacity, e.g. gpu=1 or slots=4 (repeatable)")
    sp.add_argument("--slots", type=int)
    sp.add_argument("--state", help="worker state folder")
    sp.add_argument("--inherit-home", action="store_true", help="let tasks see the real HOME instead of a private one")
    sp = add("token", cmd_token, "make a single-use join token for a new node")
    sp.add_argument("--label")
    sp.add_argument("--ttl", type=float, default=24, help="hours (default 24)")
    sp.add_argument("--uses", type=int, default=1)
    sp.add_argument("-q", "--quiet", action="store_true", help="print only the token")
    add("nodes", cmd_nodes, "list nodes, their capabilities and free capacity")
    sp = add("drain", cmd_drain, "stop giving a node new work (or --off to resume)")
    sp.add_argument("node")
    sp.add_argument("--off", action="store_true")
    add("templates", cmd_templates, "list workflow templates")
    sp = add("new", cmd_new, "copy a template to a file to edit")
    sp.add_argument("template")
    sp.add_argument("dest", nargs="?")
    sp.add_argument("--force", action="store_true")
    sp = add("submit", cmd_submit, "submit a workflow file or template")
    sp.add_argument("spec", help="a .toml file or a template name")
    sp.add_argument("--set", action="append", metavar="NAME=VALUE", help="set a workflow variable")
    sp.add_argument("--name", help="name for the run")
    sp.add_argument("--dry-run", action="store_true", help="validate and list the tasks; submit nothing")
    sp.add_argument("--wait", action="store_true", help="follow the run until it ends or waits for you")
    sp.add_argument("--through-approvals", action="store_true", help="with --wait: keep following while it waits for you")
    sp = add("runs", cmd_runs, "list recent runs")
    sp.add_argument("--limit", type=int, default=20)
    sp = add("show", cmd_show, "a run's tasks, outputs and next actions")
    sp.add_argument("run", type=int)
    sp = add("trace", cmd_trace, "every event of a run, in order")
    sp.add_argument("run", type=int)
    sp = add("watch", cmd_watch, "follow a run's events until it ends or waits for you")
    sp.add_argument("run", type=int)
    sp.add_argument("--through-approvals", action="store_true")
    sp = add("logs", cmd_logs, "a task's log (latest attempt)")
    sp.add_argument("task", type=int)
    sp.add_argument("-n", "--attempt", type=int)
    sp.add_argument("-f", "--follow", action="store_true")
    sp = add("outputs", cmd_outputs, "a run's stored output files")
    sp.add_argument("run", type=int)
    sp = add("get", cmd_get, "download an output file")
    sp.add_argument("artifact", type=int)
    sp.add_argument("dest", nargs="?")
    sp = add("approvals", cmd_approvals, "what waits for a person")
    sp.add_argument("--all", action="store_true", help="include decided ones")
    for name, approve in (("approve", True), ("deny", False)):
        sp = add(name, (lambda a, ap=approve: _decide(a, ap)), f"{name} a pending approval")
        sp.add_argument("id", type=int)
        sp.add_argument("-m", "--message", help="a comment, recorded in the trace")
    sp = add("cancel", cmd_cancel, "cancel a run (or a task with --task)")
    sp.add_argument("target", type=int)
    sp.add_argument("--task", action="store_true")
    sp.add_argument("-m", "--message")
    for name in ("retry", "pause", "resume"):
        sp = add(name, (lambda a, w=name: _task_action(a, w)), f"{name} a task")
        sp.add_argument("task", type=int)
    add("plugins", cmd_plugins, "loaded plugins and step kinds")
    add("doctor", cmd_doctor, "check the setup")
    sp = add("node-ssh", cmd_node_ssh, "(experimental) start a worker on another machine over SSH")
    sp.add_argument("host", help="user@host")
    sp.add_argument("--controller", required=True, help="controller URL as that machine sees it")
    sp.add_argument("--join", help="join token (default: a placeholder in the dry run)")
    sp.add_argument("--python", default="python3")
    sp.add_argument("--name")
    sp.add_argument("--execute", action="store_true", help="run the commands (default: print them)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        rc = args.fn(args)
    except KeyboardInterrupt:
        return 130
    except Unreachable as e:
        sys.exit(f"darkroom: {e}")
    return rc or 0
