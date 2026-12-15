"""Plain-language answers to "why is this waiting?" and "what should I do next?".

Every waiting task gets a reason, and every run gets a short list of next actions, each with the
CLI command that does it. The dashboard shows the same list.
"""
from . import matching


def why_waiting(ctl, task, nodes=None):
    """Why a queued task has not started: per node, what it lacks."""
    st = task["status"]
    if st == "waiting":
        needs = ctl.db.q("SELECT t.name, t.status FROM dep d JOIN task t ON t.id = d.needs_id WHERE d.task_id = ?",
                         (task["id"],))
        open_ = [f"{n['name']} ({n['status']})" for n in needs if n["status"] != "succeeded"]
        return "waiting for " + ", ".join(open_) if open_ else "about to be queued"
    if st == "approval":
        return task.get("reason") or "waiting for approval"
    if st != "queued":
        return task.get("reason") or st
    if task.get("not_before") and task["not_before"] > ctl.clock():
        return task.get("reason") or "waiting to retry"
    nodes = nodes if nodes is not None else ctl.nodes()
    online = [n for n in nodes if n["status"] == "online"]
    if not online:
        return "no worker is connected"
    run = ctl.get_run_row(task["run_id"])
    aff = task["spec"].get("affinity")
    want = (run["affinity"] or {}).get(aff) if aff else None
    parts = []
    for n in online:
        caps = {**n["capabilities"], "node": n["name"]}
        idx, why = matching.choose(task["spec"], caps, n["free"], want)
        if idx is not None:
            return f"can start on {n['name']} at its next poll"
        if n.get("draining"):
            why = ["draining"]
        parts.append(f"{n['name']}: {'; '.join(why)}")
    return "no connected node fits — " + " | ".join(parts)


def next_actions(ctl, run, tasks, attempts):
    out = []
    rid = run["id"]
    pend = ctl.approvals("pending", run_id=rid)
    for a in pend:
        out.append({"kind": "approve", "text": f"Approval #{a['id']} waits for you: {a['subject']}",
                    "command": f"darkroom approve {a['id']}   (or: darkroom deny {a['id']} -m \"why\")",
                    "approval_id": a["id"]})
    nodes = ctl.nodes()
    for t in tasks:
        if t["status"] == "queued":
            why = why_waiting(ctl, t, nodes)
            if why == "no worker is connected":
                out.append({"kind": "node", "text": f"{t['name']} is queued but no worker is connected.",
                            "command": "darkroom worker --controller URL --join $(darkroom token)  "
                                       "(or `darkroom up` for a local one)"})
                break
            if why.startswith("no connected node fits"):
                out.append({"kind": "node", "text": f"{t['name']}: {why}",
                            "command": "connect a node that matches its `requires`, or change the step"})
    failed = [t for t in tasks if t["status"] == "failed"]
    for t in failed[:3]:
        out.append({"kind": "failed", "text": f"{t['name']} failed: {t.get('reason') or 'see its log'}",
                    "command": f"darkroom logs {t['id']}   then   darkroom retry {t['id']}", "task_id": t["id"]})
    if run["status"] in ("queued", "running") and not out:
        running = [t["name"] for t in tasks if t["status"] == "running"]
        out.append({"kind": "watch", "text": ("Running: " + ", ".join(running)) if running else "Working…",
                    "command": f"darkroom watch {rid}"})
    if run["status"] == "succeeded":
        n = ctl.db.one("SELECT COUNT(*) AS n FROM artifact WHERE run_id = ?", (rid,))["n"]
        out.append({"kind": "done", "text": f"Finished. {n} output file(s) stored.",
                    "command": f"darkroom outputs {rid}   (download: darkroom get ARTIFACT_ID)"})
    if run["status"] in ("failed", "cancelled") and not failed:
        out.append({"kind": "done", "text": f"Run {run['status']}: {run.get('reason') or ''}".strip(),
                    "command": f"darkroom trace {rid}"})
    return out
