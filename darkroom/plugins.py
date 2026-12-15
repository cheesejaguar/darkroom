"""The plugin interface.

A plugin is a module (or object) with a `plugin` attribute, or a `register(registry)` function.
It may contribute any of:

    kinds          {name: Kind}             new step kinds (how a task becomes a command)
    check_submit   fn(spec, cfg) -> [str]   refuse a workflow at submit (a policy, a data guard)
    on_submit      fn(ctl, spec, run_id)    adjust tasks at submit with access to state (add approvals)
    on_record      fn(ctl, attempt, rec)    handle a custom record a task reports (return True if handled)
    schema         str                      SQL run once at controller start (its own tables)
    probes         [fn() -> dict]           extra worker capabilities
    templates      {name: path}             workflow templates for `darkroom new`
    api            {name: fn(ctl, query)}   read-only GET /api/x/<plugin>/<name> views
    storage        {name: factory(home)}    artifact storage backends

Plugins are found in [plugins] load = ["module", ...] and in the `darkroom.plugins` entry-point
group of installed packages. The core imports none of them.
"""
import importlib
import importlib.metadata
import os
import shlex
import sys

PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Kind:
    """How a step of one kind is checked, adjusted at submit and run on a worker."""
    name = "?"
    executes = True          # False: the controller completes it (approval gates)
    description = ""

    def validate(self, task):
        """Raise ValueError when the step is not valid for this kind."""

    def defaults(self, task):
        """Adjust a task at submit (default requires, resources, grants). Returns the task."""
        return task

    def build(self, payload, task_dir, python):
        """What the runner executes: {"shell": str} or {"argv": [..]}, plus optional "env" and "files"
        ({relative path: text} written into the task folder before start)."""
        raise NotImplementedError


class Shell(Kind):
    name = "shell"
    description = "a shell command (bash on POSIX, cmd on Windows)"

    def build(self, payload, task_dir, python):
        return {"shell": payload["run"]}


class Python(Kind):
    name = "python"
    description = "a Python script or inline code, run in isolated mode (-I)"

    def validate(self, task):
        if not task.get("run") and not task["params"].get("code"):
            raise ValueError("a python step needs `run` (a script and its arguments) or params.code")

    def build(self, payload, task_dir, python):
        code = payload["params"].get("code")
        if code:
            return {"argv": [python, "-I", "-c", code]}
        return {"argv": [python, "-I", *shlex.split(payload["run"])]}


class Approval(Kind):
    name = "approval"
    executes = False
    description = "a human approval gate: the run waits until a person approves or denies it"

    def validate(self, task):
        if not task.get("prompt"):
            raise ValueError("an approval step needs a `prompt` saying what is being approved")


class Agent(Kind):
    name = "agent"
    description = "an LLM agent loop with explicitly granted tools (see docs/AGENTS.md)"

    def validate(self, task):
        a = task.get("agent") or {}
        if not a.get("prompt"):
            raise ValueError("an agent step needs agent.prompt")
        model = a.get("model", "scripted")
        if model == "scripted" and not a.get("script"):
            raise ValueError("the scripted model needs agent.script (a list of turns); "
                             "or set agent.model = \"anthropic:claude-opus-5-5\"")
        if str(model).startswith("anthropic:") and "secret:ANTHROPIC_API_KEY" not in task["grants"]:
            raise ValueError("an Anthropic-backed agent needs the API key: add secrets = [\"ANTHROPIC_API_KEY\"] "
                             "and grants = [\"secret:ANTHROPIC_API_KEY\", ...]")

    def build(self, payload, task_dir, python):
        import json
        # -I keeps the user's site-packages and PYTHONPATH out; Darkroom's own folder is added explicitly
        boot = f"import sys; sys.path.insert(0, {PKG_ROOT!r}); from darkroom.agent.run import main; main({task_dir!r})"
        return {"argv": [python, "-I", "-c", boot],
                "files": {"agent.json": json.dumps({"agent": payload.get("agent") or {}, "grants": payload["grants"],
                                                     "budget": payload.get("budget") or {}}, indent=1)}}


class Container(Kind):
    name = "container"
    description = "a command in a container (docker or podman), network off unless net:* is granted"

    def validate(self, task):
        if not task["params"].get("image"):
            raise ValueError("a container step needs params.image")
        if not task.get("run"):
            raise ValueError("a container step needs `run`")

    def defaults(self, task):
        task["requires"].setdefault("container", "*")
        return task

    def build(self, payload, task_dir, python):
        p = payload["params"]
        engine = p.get("engine", "docker")
        net = "bridge" if any(g.startswith("net:") for g in payload["grants"]) else "none"
        work = os.path.join(task_dir, "work")
        argv = [engine, "run", "--rm", "--network", net, "-v", f"{work}:/work", "-w", "/work"]
        for k in payload.get("secrets_present") or []:
            argv += ["-e", k]
        b = payload.get("budget") or {}
        if b.get("memory_mb"):
            argv += ["--memory", f"{int(b['memory_mb'])}m"]
        argv += [p["image"], "sh", "-c", payload["run"]]
        return {"argv": argv}


class Registry:
    def __init__(self):
        self.kinds = {}
        self.check_submit = []
        self.on_submit = []
        self.on_record = []
        self.schema = []
        self.probes = []
        self.templates = {}
        self.api = {}
        self.storage = {}
        self.loaded = []
        for k in (Shell(), Python(), Approval(), Agent(), Container()):
            self.kinds[k.name] = k
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
        for f in sorted(os.listdir(here)) if os.path.isdir(here) else []:
            if f.endswith(".toml"):
                self.templates[f[:-5]] = os.path.join(here, f)

    def add(self, plugin, name=None):
        name = name or getattr(plugin, "name", None) or getattr(plugin, "__name__", "plugin")
        if hasattr(plugin, "register"):
            plugin.register(self)
        else:
            for k in getattr(plugin, "kinds", {}).values() if isinstance(getattr(plugin, "kinds", None), dict) else []:
                self.kinds[k.name] = k
            if getattr(plugin, "check_submit", None):
                self.check_submit.append(plugin.check_submit)
            if getattr(plugin, "on_submit", None):
                self.on_submit.append(plugin.on_submit)
            if getattr(plugin, "on_record", None):
                self.on_record.append(plugin.on_record)
            if getattr(plugin, "schema", None):
                self.schema.append(plugin.schema)
            self.probes.extend(getattr(plugin, "probes", []) or [])
            self.templates.update(getattr(plugin, "templates", {}) or {})
            for k, fn in (getattr(plugin, "api", {}) or {}).items():
                self.api[f"{name}/{k}"] = fn
            self.storage.update(getattr(plugin, "storage", {}) or {})
        self.loaded.append(name)

    def load_module(self, modname):
        mod = importlib.import_module(modname)
        self.add(getattr(mod, "plugin", mod), name=getattr(getattr(mod, "plugin", mod), "name", modname))


def load(cfg=None, entry_points=True):
    reg = Registry()
    names = list(((cfg or {}).get("plugins") or {}).get("load") or [])
    for n in names:
        reg.load_module(n)
    if entry_points:
        try:
            eps = importlib.metadata.entry_points(group="darkroom.plugins")
        except TypeError:          # pragma: no cover - Python < 3.10 shape
            eps = []
        for ep in eps:
            if ep.value.split(":")[0] in names:
                continue
            try:
                obj = ep.load()
            except Exception as e:  # a broken third-party plugin must not stop the controller
                print(f"darkroom: plugin {ep.name} failed to load: {e}", file=sys.stderr)
                continue
            reg.add(obj, name=ep.name)
    return reg
