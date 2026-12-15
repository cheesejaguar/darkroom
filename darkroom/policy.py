"""Tool grants, approval rules and budgets.

A grant is "scope" or "scope:argument". The built-in scopes are:

    fs.read                 read files in the task's own folder (agents)
    fs.write                write files in the task's own folder (agents)
    shell:git,ls            run these programs (agents); shell:* for any
    net:api.example.com     reach this host (agents); net:* for any
    secret:NAME             receive the worker's environment variable NAME

Plugins may define more scopes. A controller-wide ceiling (`[policy] allow`) lists the grant
patterns any workflow may ask for; a step that asks for more is refused at submit. Grants that
match `[policy] approve` are allowed only after a person approves them for that run.

Honest limits: grants are enforced by Darkroom's own agent tools and by the worker (secrets are
passed only when granted). A `shell` step runs arbitrary code with the worker's OS permissions;
its grants document intent but cannot sandbox it. Use a container executor for that.
"""
import fnmatch

DEFAULT_POLICY = {
    "allow": ["fs.read", "fs.write", "shell:*", "net:*", "secret:*"],
    "approve": ["secret:*", "net:*"],
}


def split(grant):
    scope, _, arg = grant.partition(":")
    return scope, arg


def grant_matches(pattern, grant):
    """Does a policy pattern (with * wildcards) cover a requested grant?"""
    ps, pa = split(pattern)
    gs, ga = split(grant)
    if not fnmatch.fnmatchcase(gs, ps):
        return False
    if not pa:
        return not ga or ps.endswith("*")
    if not ga:
        return pa == "*"
    if pa == "*":
        return True
    wanted = [a.strip() for a in ga.split(",") if a.strip()]
    allowed = [a.strip() for a in pa.split(",") if a.strip()]
    return all(any(fnmatch.fnmatchcase(w, a) for a in allowed) for w in wanted)


def over_ceiling(grants, allow):
    return [g for g in grants if not any(grant_matches(p, g) for p in allow)]


def needs_approval(grants, approve):
    return [g for g in grants if any(grant_matches(p, g) for p in approve)]


def allows(grants, scope, arg=None):
    """Does a task's grant list allow `scope` (with `arg`, e.g. a program name or host)?"""
    for g in grants or []:
        gs, ga = split(g)
        if gs != scope:
            continue
        if arg is None or ga in ("", "*"):
            return arg is None or ga == "*"
        if any(fnmatch.fnmatchcase(arg, a.strip()) for a in ga.split(",") if a.strip()):
            return True
    return False


def budget_exceeded(budget, usage):
    """Keys of `budget` that `usage` has reached or passed."""
    out = []
    for k, limit in (budget or {}).items():
        used = usage.get(k)
        if used is not None and limit is not None and used >= limit and not (limit == 0 and used == 0):
            out.append(k)
    return out


def add_usage(total, delta):
    out = dict(total or {})
    for k, v in (delta or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = round(out.get(k, 0) + v, 6)
    return out
