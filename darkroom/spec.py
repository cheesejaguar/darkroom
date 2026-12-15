"""Workflow specs: TOML (or a dict) -> a validated, expanded list of tasks.

A workflow file has a [workflow] table, optional [vars], [defaults] and [workflow.budget], and
[[step]] entries. A step with `matrix` expands into one task per combination; `{{name}}` in any
string is replaced by a var or matrix value. `needs` names steps (all of their tasks) or tasks.

    [workflow]
    name = "hello"

    [[step]]
    name = "greet"
    run = "echo hello > out.txt"
    outputs = ["out.txt"]

See docs/WORKFLOWS.md for every field.
"""
import itertools
import os
import re
import tomllib

from . import util

STEP_FIELDS = {
    "name", "kind", "run", "description", "needs", "matrix", "env", "secrets", "requires", "resources", "on",
    "affinity", "grants", "approve", "prompt", "outputs", "inputs", "retries", "retry_on", "backoff_seconds",
    "timeout_minutes", "budget", "priority", "agent", "params", "labels", "workdir",
}
PLACEMENT_FIELDS = {"match", "run", "env", "resources", "params", "timeout_minutes"}
TASK_BUDGET_KEYS = {"cpu_seconds", "memory_mb", "output_mb", "wall_minutes", "usd", "tokens", "tool_calls", "steps"}
RUN_BUDGET_KEYS = {"usd", "tokens", "attempts", "tasks", "wall_minutes", "tool_calls"}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+=-]{0,127}$")


class SpecError(ValueError):
    pass


def load_file(path, overrides=None, kinds=None):
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    with open(path) as f:
        source = f.read()
    return expand(raw, overrides=overrides, kinds=kinds, source=source, base_dir=os.path.dirname(os.path.abspath(path)))


def load_text(text, overrides=None, kinds=None):
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SpecError(f"not valid TOML: {e}") from e
    return expand(raw, overrides=overrides, kinds=kinds, source=text)


def _budget(b, allowed, where):
    if b is None:
        return {}
    if not isinstance(b, dict):
        raise SpecError(f"{where}: budget must be a table")
    unknown = set(b) - allowed
    if unknown:
        raise SpecError(f"{where}: unknown budget key(s) {', '.join(sorted(unknown))}; allowed: {', '.join(sorted(allowed))}")
    for k, v in b.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
            raise SpecError(f"{where}: budget.{k} must be a non-negative number")
    return dict(b)


def _paths(items, where):
    out = []
    for it in items or []:
        if not isinstance(it, str):
            raise SpecError(f"{where}: outputs are relative paths or globs, got {it!r}")
        try:
            util.safe_relpath(it)
        except ValueError as e:
            raise SpecError(f"{where}: {e}") from e
        out.append(it)
    return out


def _inputs(items, where):
    out = []
    for it in items or []:
        if isinstance(it, str):                 # "step" or "step:glob"
            frm, _, pat = it.partition(":")
            it = {"from": frm, "path": pat or "*"}
        if not isinstance(it, dict) or not it.get("from"):
            raise SpecError(f"{where}: each input needs `from` (an upstream step or task)")
        d = {"from": it["from"], "path": it.get("path", "*"), "to": it.get("to", "")}
        try:
            if d["to"]:
                util.safe_relpath(d["to"])
        except ValueError as e:
            raise SpecError(f"{where}: input {e}") from e
        out.append(d)
    return out


def _resources(r, where):
    r = dict(r or {})
    for k, v in r.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
            raise SpecError(f"{where}: resources.{k} must be a non-negative number")
    return r


def _grants(g, where):
    if g is None:
        return []
    if not isinstance(g, list) or not all(isinstance(x, str) and x for x in g):
        raise SpecError(f"{where}: grants must be a list of strings like \"fs.write\" or \"net:api.example.com\"")
    return list(g)


def expand(raw, overrides=None, kinds=None, source=None, base_dir=None):
    """Validate a parsed spec and expand matrices. Returns {workflow, budget, tasks, source}."""
    if not isinstance(raw, dict):
        raise SpecError("a workflow spec is a table")
    wf = dict(raw.get("workflow") or {})
    if not wf.get("name"):
        raise SpecError("[workflow] needs a name")
    if not NAME.match(wf["name"]):
        raise SpecError(f"workflow name {wf['name']!r}: letters, digits and _.:+=- only")
    unknown_top = set(raw) - {"workflow", "vars", "defaults", "step"}
    if unknown_top:
        raise SpecError(f"unknown top-level table(s): {', '.join(sorted(unknown_top))}")
    run_budget = _budget(wf.pop("budget", None), RUN_BUDGET_KEYS, "workflow")
    vars_ = dict(raw.get("vars") or {})
    vars_.update(overrides or {})
    defaults = dict(raw.get("defaults") or {})
    bad = set(defaults) - STEP_FIELDS
    if bad:
        raise SpecError(f"[defaults]: unknown field(s) {', '.join(sorted(bad))}")
    steps = raw.get("step") or []
    if not steps:
        raise SpecError("a workflow needs at least one [[step]]")

    tasks, by_step = [], {}
    for i, st in enumerate(steps):
        st = {**defaults, **st}
        where = f"step {st.get('name') or i + 1}"
        unknown = set(st) - STEP_FIELDS
        if unknown:
            raise SpecError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
        if not st.get("name"):
            raise SpecError(f"{where}: name is required")
        step_name = st["name"].split("{{")[0].rstrip("-_") or st["name"]
        matrix = st.get("matrix") or {}
        if not isinstance(matrix, dict) or any(not isinstance(v, list) or not v for v in matrix.values()):
            raise SpecError(f"{where}: matrix maps names to non-empty lists")
        keys = sorted(matrix)
        combos = [dict(zip(keys, c)) for c in itertools.product(*(matrix[k] for k in keys))] if keys else [{}]
        for combo in combos:
            vs = {**vars_, **combo}
            body = {k: v for k, v in st.items() if k != "matrix"}
            try:
                body = util.render(body, vs, where)
            except ValueError as e:
                raise SpecError(str(e)) from None
            name = body["name"]
            if combo and not any("{{" + k in st["name"].replace(" ", "") for k in combo):
                name = name + "-" + "-".join(str(combo[k]) for k in keys)
            if not NAME.match(name):
                raise SpecError(f"{where}: task name {name!r}: letters, digits and _.:+=- only")
            t = _task(body, name, step_name, combo, where, kinds)
            tasks.append(t)
            by_step.setdefault(step_name, []).append(name)

    names = [t["name"] for t in tasks]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise SpecError(f"duplicate task name(s): {', '.join(sorted(dup))}")
    known = set(names)
    for t in tasks:
        needs = []
        for n in t["needs"]:
            if n in by_step:
                needs.extend(by_step[n])
            elif n in known:
                needs.append(n)
            else:
                raise SpecError(f"{t['name']}: needs unknown step or task {n!r}")
        t["needs"] = sorted(set(needs) - {t["name"]})
        for inp in t["inputs"]:
            if inp["from"] not in by_step and inp["from"] not in known:
                raise SpecError(f"{t['name']}: input from unknown step or task {inp['from']!r}")
            srcs = by_step.get(inp["from"], [inp["from"]])
            if not set(srcs) <= set(t["needs"]):
                t["needs"] = sorted(set(t["needs"]) | set(srcs))
    _check_acyclic(tasks)
    return {"workflow": wf, "budget": run_budget, "tasks": tasks, "source": source, "vars": vars_,
            "base_dir": base_dir}


def _task(b, name, step_name, combo, where, kinds):
    kind = b.get("kind") or ("approval" if b.get("prompt") and not b.get("run") else "shell")
    if kinds is not None and kind not in kinds:
        raise SpecError(f"{where}: unknown kind {kind!r}; known kinds: {', '.join(sorted(kinds))}")
    retries = b.get("retries", 0)
    if not isinstance(retries, int) or retries < 0 or retries > 100:
        raise SpecError(f"{where}: retries must be an integer from 0 to 100")
    on = []
    for j, p in enumerate(b.get("on") or []):
        if not isinstance(p, dict):
            raise SpecError(f"{where}: each `on` entry is a table")
        bad = set(p) - PLACEMENT_FIELDS
        if bad:
            raise SpecError(f"{where}: on[{j}] has unknown field(s) {', '.join(sorted(bad))}")
        on.append({"match": dict(p.get("match") or {}), "run": p.get("run"), "env": dict(p.get("env") or {}),
                   "resources": _resources(p.get("resources"), where), "params": dict(p.get("params") or {}),
                   "timeout_minutes": p.get("timeout_minutes")})
    approve = b.get("approve", False)
    if approve not in (True, False, "before"):
        raise SpecError(f"{where}: approve is true, false or \"before\"")
    t = {
        "name": name, "step": step_name, "kind": kind, "matrix": combo,
        "run": b.get("run"), "description": b.get("description", ""),
        "needs": list(b.get("needs") or []), "env": {str(k): str(v) for k, v in (b.get("env") or {}).items()},
        "secrets": list(b.get("secrets") or []), "requires": dict(b.get("requires") or {}),
        "resources": _resources(b.get("resources"), where), "on": on, "affinity": b.get("affinity"),
        "grants": _grants(b.get("grants"), where), "approve": bool(approve), "prompt": b.get("prompt", ""),
        "outputs": _paths(b.get("outputs"), where), "inputs": _inputs(b.get("inputs"), where),
        "retries": retries, "retry_on": list(b.get("retry_on") or ["lost", 75]),
        "backoff_seconds": float(b.get("backoff_seconds", 5)), "timeout_minutes": b.get("timeout_minutes"),
        "budget": _budget(b.get("budget"), TASK_BUDGET_KEYS, where), "priority": int(b.get("priority", 0)),
        "agent": dict(b.get("agent") or {}), "params": dict(b.get("params") or {}),
        "labels": list(b.get("labels") or []),
    }
    for s in t["secrets"]:
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", s):
            raise SpecError(f"{where}: secret names are environment variable names, got {s!r}")
        if f"secret:{s}" not in t["grants"]:
            raise SpecError(f"{where}: secret {s} is used but not granted; add \"secret:{s}\" to grants")
    if kind == "shell" and not t["run"] and not any(p.get("run") for p in on):
        raise SpecError(f"{where}: a shell step needs `run` (or `run` in each `on` entry)")
    if kinds is not None and hasattr(kinds.get(kind), "validate"):
        try:
            kinds[kind].validate(t)
        except ValueError as e:
            raise SpecError(f"{where}: {e}") from e
    return t


def _check_acyclic(tasks):
    deps = {t["name"]: set(t["needs"]) for t in tasks}
    seen, stack = set(), set()

    def visit(n, path):
        if n in stack:
            raise SpecError("dependency cycle: " + " -> ".join(path + [n]))
        if n in seen:
            return
        stack.add(n)
        for m in deps[n]:
            visit(m, path + [n])
        stack.discard(n)
        seen.add(n)

    for n in deps:
        visit(n, [])
