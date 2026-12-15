"""The ML plugin: the experiment-specific behaviour of the original Darkroom ML lab scheduler,
kept out of the core.

Kinds
  ml.train   a training command. Must say where it may run (`requires` or `on`), because models
             trained on different hardware are not directly comparable. Use `affinity` to keep
             the arms of one comparison on one class of machine.
  ml.eval    an evaluation command; may read evaluation-only data, never trains on it.

Data guard ([plugins.ml] in darkroom.toml)
  blind     = ["data/blind/**"]     paths no step may declare in params.data, ever
  eval_only = ["data/heldout/**"]   paths only ml.eval steps may declare

Read-once protocols
  A step with params.read_once = "name" is the registered read of a question. The first run that
  asks for it goes ahead (the read is reserved at submit); any later run gets an approval gate
  saying the read was already spent.

Model registry
  A task reports {"_type": "model", "name": .., "path": .., "metrics": {..}} (track.emit) and the
  plugin records a candidate model with its lineage. GET /api/x/ml/models lists them.
"""
import fnmatch
import json

from .. import plugins
from ..plugins import Shell

SCHEMA = """
CREATE TABLE IF NOT EXISTS ml_model (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL, stage TEXT NOT NULL,
  run_id INTEGER, task_id INTEGER, attempt_id INTEGER, path TEXT, metrics TEXT, parent TEXT, created REAL,
  UNIQUE (name, version)
);
CREATE TABLE IF NOT EXISTS ml_read (protocol TEXT NOT NULL, run_id INTEGER NOT NULL, task TEXT, t REAL);
"""


class Train(Shell):
    name = "ml.train"
    description = "an ML training command (must say where it may run; see the ML plugin)"

    def validate(self, task):
        if not task.get("run") and not any(p.get("run") for p in task.get("on") or []):
            raise ValueError("an ml.train step needs `run`")
        if not task.get("requires") and not task.get("on"):
            raise ValueError("an ml.train step must say where it may run (`requires` or `on`): "
                             "models trained on different hardware are not directly comparable")


class Eval(Shell):
    name = "ml.eval"
    description = "an ML evaluation command"

    def validate(self, task):
        if not task.get("run") and not any(p.get("run") for p in task.get("on") or []):
            raise ValueError("an ml.eval step needs `run`")


def _match(path, patterns):
    return [p for p in patterns if fnmatch.fnmatchcase(path, p)]


def check_submit(parsed, cfg):
    mcfg = (cfg.get("plugins") or {}).get("ml") or {}
    blind, eval_only = mcfg.get("blind") or [], mcfg.get("eval_only") or []
    problems = []
    for t in parsed["tasks"]:
        for path in t["params"].get("data") or []:
            if _match(path, blind):
                problems.append(f"{t['name']}: {path} is blind data; no step may use it")
            elif _match(path, eval_only) and t["kind"] != "ml.eval":
                problems.append(f"{t['name']}: {path} is evaluation-only data; only ml.eval steps may use it")
    return problems


def on_submit(ctl, parsed, run_id):
    for t in parsed["tasks"]:
        proto = t["params"].get("read_once")
        if not proto:
            continue
        prev = ctl.db.one("SELECT run_id FROM ml_read WHERE protocol = ? ORDER BY t LIMIT 1", (proto,))
        if prev:
            t["approve"] = True
            t["approve_reason"] = (f"Protocol {proto!r} was already read by run {prev['run_id']}. "
                                   f"A second read spends it again. Run {t['name']} anyway?")
        ctl.db.insert("ml_read", protocol=proto, run_id=run_id, task=t["name"], t=ctl.clock())


def on_record(ctl, attempt, rec):
    if rec.get("_type") != "model":
        return False
    name = str(rec.get("name") or "model")
    v = ctl.db.one("SELECT MAX(version) AS v FROM ml_model WHERE name = ?", (name,))["v"] or 0
    ctl.db.insert("ml_model", name=name, version=v + 1, stage="candidate", run_id=attempt["run_id"],
                  task_id=attempt["task_id"], attempt_id=attempt["id"], path=rec.get("path"),
                  metrics=json.dumps(rec.get("metrics") or {}), parent=rec.get("parent"), created=ctl.clock())
    ctl.event("ml.model_registered", run_id=attempt["run_id"], task_id=attempt["task_id"], attempt_id=attempt["id"],
              name=name, version=v + 1, metrics=rec.get("metrics") or {})
    return True


def api_models(ctl, qs):
    rows = ctl.db.q("SELECT * FROM ml_model ORDER BY id DESC LIMIT 200")
    for r in rows:
        r["metrics"] = json.loads(r["metrics"] or "{}")
    return rows


class _Plugin:
    name = "ml"
    kinds = {"ml.train": Train(), "ml.eval": Eval()}
    schema = SCHEMA
    check_submit = staticmethod(check_submit)
    on_submit = staticmethod(on_submit)
    on_record = staticmethod(on_record)
    api = {"models": api_models}
    probes = []
    templates = {}


plugin = _Plugin()
_ = plugins  # the interface this module implements
