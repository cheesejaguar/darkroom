"""A minimal third-party Darkroom plugin: one step kind, one submit policy, one record type.

Load it with  [plugins] load = ["darkroom_hello_plugin"]  (with this folder on PYTHONPATH), or
package it with an entry point in the `darkroom.plugins` group.
"""
from darkroom.plugins import Shell


class Greet(Shell):
    """`kind = "greet"`: prints a greeting; `params.who` says to whom."""
    name = "greet"
    description = "print a greeting (example plugin)"

    def validate(self, task):
        if not task["params"].get("who"):
            raise ValueError("a greet step needs params.who")

    def build(self, payload, task_dir, python):
        who = payload["params"]["who"].replace("'", "")
        return {"shell": f"echo 'hello, {who}' | tee greeting.txt"}


def no_friday_deploys(parsed, cfg):
    """Refuse workflows whose name starts with deploy- when the controller says it's frozen."""
    if (cfg.get("plugins") or {}).get("hello", {}).get("frozen") and parsed["workflow"]["name"].startswith("deploy-"):
        return ["deploys are frozen (plugins.hello.frozen = true)"]
    return []


def on_record(ctl, attempt, rec):
    if rec.get("_type") != "hello":
        return False
    ctl.event("hello.said", run_id=attempt["run_id"], task_id=attempt["task_id"], message=rec.get("message"))
    return True


class _Plugin:
    name = "hello"
    kinds = {"greet": Greet()}
    check_submit = staticmethod(no_friday_deploys)
    on_record = staticmethod(on_record)


plugin = _Plugin()
