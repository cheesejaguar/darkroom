"""Report from inside a task. Stdlib only; a no-op outside Darkroom, so scripts run unchanged.

    import os, sys; sys.path.insert(0, os.environ.get("DARKROOM_LIB", ""))   # needed under `python -I`
    from darkroom import track
    track.log(step=100, loss=0.13)              # a point on each curve
    track.progress(100, 4000, "steps")
    track.summary(accuracy=0.94)                # final numbers
    track.artifact("model.json", kind="model")  # upload this file as an output
    track.usage(tokens=1200, usd=0.004)         # counts against the step's and the run's budget
    track.note("switched to the fallback data set")

From a shell: echo '{"step": 1, "loss": 0.2}' >> "$DARKROOM_METRICS"
The file format matches the earlier Darkroom ML scheduler's, so its jobs report here unchanged.
"""
import json
import os
import time


def _path():
    return os.environ.get("DARKROOM_METRICS")


def emit(rec):
    p = _path()
    if not p:
        return
    rec = dict(rec)
    rec.setdefault("t", time.time())
    with open(p, "a") as f:
        f.write(json.dumps(rec, default=float) + "\n")


def log(step=None, **metrics):
    rec = dict(metrics)
    if step is not None:
        rec["step"] = step
    emit(rec)


def progress(done, total=None, unit="items"):
    emit({"_type": "progress", "done": done, "total": total, "unit": unit})


def summary(**values):
    emit({"_type": "summary", **values})


def artifact(path, kind="file", **meta):
    emit({"_type": "artifact", "path": path, "kind": kind, **meta})


def usage(**counts):
    emit({"_type": "usage", **counts})


def note(message, **extra):
    emit({"_type": "note", "message": message, **extra})
