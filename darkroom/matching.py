"""Resource matching: does a node's advertised capabilities satisfy a task's `requires`, and does
the task's `resources` fit in what the node has free?

Capabilities are a flat dict a worker reports (os, arch, cpu_count, memory_gb, accel, class,
gpu_count, python, labels, ...). A `requires` constraint is one of:

    os = "linux"                 equal (strings compare case-insensitively)
    accel = ["cuda", "metal"]    any of
    memory_gb = ">=16"           numeric comparison: >= <= > < == !=
    gpu = "*"                    the capability exists and is truthy
    labels = ["fast-disk"]       for list capabilities: every listed item is present
"""
import re

_CMP = re.compile(r"^\s*(>=|<=|==|!=|>|<)\s*(-?\d+(?:\.\d+)?)\s*$")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def check_one(key, want, caps):
    """None when satisfied, else a short reason."""
    have = caps.get(key)
    if isinstance(have, list):
        items = {str(x).lower() for x in have}
        wants = want if isinstance(want, list) else [want]
        missing = [w for w in wants if str(w).lower() not in items]
        return f"{key} lacks {', '.join(map(str, missing))}" if missing else None
    if want == "*":
        return None if have not in (None, False, 0, "") else f"no {key}"
    if isinstance(want, bool):
        return None if bool(have) == want else f"{key} is {have!r}, needs {want}"
    if isinstance(want, (int, float)):
        h = _num(have)
        return None if h is not None and h == float(want) else f"{key} is {have!r}, needs {want}"
    if isinstance(want, list):
        return None if any(_eq(have, w) for w in want) else f"{key} is {have!r}, needs one of {want}"
    if isinstance(want, str):
        m = _CMP.match(want)
        if m:
            h = _num(have)
            if h is None:
                return f"no numeric {key}"
            op, v = m.group(1), float(m.group(2))
            ok = {">=": h >= v, "<=": h <= v, ">": h > v, "<": h < v, "==": h == v, "!=": h != v}[op]
            return None if ok else f"{key} is {have:g}, needs {op}{v:g}" if isinstance(have, (int, float)) else f"{key} needs {want}"
        return None if _eq(have, want) else f"{key} is {have!r}, needs {want!r}"
    return f"cannot compare {key}"


def _eq(have, want):
    if have is None:
        return False
    if isinstance(have, str) or isinstance(want, str):
        return str(have).lower() == str(want).lower()
    return have == want


def unmet(requires, caps):
    """List of reasons the node does not satisfy `requires` (empty when it does)."""
    return [r for k, w in (requires or {}).items() if (r := check_one(k, w, caps))]


def fits(resources, free):
    """List of reasons the resources do not fit in `free` (empty when they do)."""
    out = []
    for k, amount in (resources or {}).items():
        if amount <= 0:
            continue
        have = free.get(k)
        if have is None:
            out.append(f"has no {k}")
        elif have + 1e-9 < amount:
            out.append(f"{k}: needs {amount:g}, {have:g} free")
    return out


def free_capacity(capacity, holdings):
    """capacity minus the resources of every active lease on the node."""
    free = {k: float(v) for k, v in (capacity or {}).items()}
    for res in holdings:
        for k, v in (res or {}).items():
            if k in free:
                free[k] -= float(v)
    return free


def placements(task):
    """The ways a task may run: its `on` list, or one placement made of the task itself."""
    base = {"match": {}, "run": None, "env": {}, "resources": {}, "params": {}, "timeout_minutes": None}
    return task.get("on") or [base]


def resolve(task, placement):
    """The concrete command, env, resources and params for one placement."""
    res = dict(task.get("resources") or {})
    res.update(placement.get("resources") or {})
    res.setdefault("slots", 1)
    return {
        "run": placement.get("run") or task.get("run"),
        "env": {**(task.get("env") or {}), **(placement.get("env") or {})},
        "resources": res,
        "params": {**(task.get("params") or {}), **(placement.get("params") or {})},
        "timeout_minutes": placement.get("timeout_minutes") or task.get("timeout_minutes"),
        "requires": {**(task.get("requires") or {}), **(placement.get("match") or {})},
    }


def choose(task, caps, free, affinity_class=None):
    """First placement that this node satisfies and has room for: (index, resolved) or (None, reasons)."""
    reasons = []
    if affinity_class is not None and caps.get("class", caps.get("node")) != affinity_class:
        return None, [f"affinity: its group runs on class {affinity_class!r}"]
    for i, p in enumerate(placements(task)):
        r = resolve(task, p)
        why = unmet(r["requires"], caps) + fits(r["resources"], free)
        if not why:
            return i, r
        label = f"on[{i}]: " if task.get("on") else ""
        reasons.append(label + "; ".join(why))
    return None, reasons
