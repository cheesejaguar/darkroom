"""The agent loop: ask the model, check each tool call against the grants, hold calls that need a
person, run the rest, and stop at `finish`, at the end of the model's turn, or at a budget.

Budgets (from the step's `budget`): steps (model calls), tool_calls, tokens, usd, wall_minutes.
Every model call and tool call is reported as a record, so the run's trace shows each one, and
usage is reported as it accrues so the controller can stop the run at the run-level budget too.
"""
import json
import os
import time

from .. import policy
from . import models, tools

SYSTEM = ("You are an agent running inside Darkroom, a workflow harness. You work only in your task's "
          "folder, using the tools you are given. Some tools need a person's approval; if a call is refused "
          "or denied, adapt instead of retrying it unchanged. When the task is complete, call `finish` with "
          "a short summary.")


class BudgetExhausted(Exception):
    pass


class Agent:
    def __init__(self, cfg, work, grants, budget, emit, wait_for_approval, secret_names=(), transcript=None, clock=time.time):
        self.cfg = cfg
        self.ctx = tools.Context(work, grants, secret_names)
        self.budget = dict(budget or {})
        self.emit = emit
        self.wait = wait_for_approval
        self.approve_tools = set(cfg.get("approve_tools") or [])
        names = list(cfg.get("tools") or ["read_file", "list_dir", "write_file"])
        unknown = [n for n in names if n not in tools.SPECS]
        if unknown:
            raise ValueError(f"unknown tool(s): {', '.join(unknown)}")
        if "finish" not in names:
            names.append("finish")
        self.tool_names = names
        self.usage = {"steps": 0, "tool_calls": 0, "tokens": 0, "usd": 0.0}
        self.transcript = transcript
        self.clock = clock
        self.t0 = clock()

    def _log(self, rec):
        if self.transcript:
            with open(self.transcript, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")

    def _check_budget(self):
        u = dict(self.usage)
        u["wall_minutes"] = (self.clock() - self.t0) / 60
        over = policy.budget_exceeded(self.budget, u)
        if over:
            raise BudgetExhausted(", ".join(over))

    def run(self, model=None):
        model = model or models.make(self.cfg)
        prompt = self.cfg["prompt"]
        model.start(self.cfg.get("system") or SYSTEM, prompt, tools.definitions(self.tool_names))
        self._log({"role": "user", "prompt": prompt, "model": model.name, "tools": self.tool_names})
        results = []
        while True:
            self._check_budget()
            r = model.next(results)
            delta = {"steps": 1, "tokens": r.input_tokens + r.output_tokens, "usd": round(r.usd, 6)}
            self.usage = policy.add_usage(self.usage, delta)
            self.emit({"_type": "usage", **delta})
            self.emit({"_type": "model_call", "model": model.name, "stop": r.stop, "input_tokens": r.input_tokens,
                       "output_tokens": r.output_tokens, "text": tools.preview(r.text, 400),
                       "tool_calls": [c.name for c in r.tool_calls]})
            self._log({"role": "assistant", "text": r.text, "stop": r.stop,
                       "tool_calls": [{"id": c.id, "name": c.name, "input": c.input} for c in r.tool_calls]})
            if r.stop == "refusal":
                return {"status": "refused", "summary": r.text or "the model declined", "usage": self.usage}
            if not r.tool_calls:
                return {"status": "done", "summary": r.text, "usage": self.usage}
            results = []
            for c in r.tool_calls:
                if c.name == "finish":
                    summary = str(c.input.get("summary", ""))
                    self.emit({"_type": "tool_call", "tool": "finish", "ok": True, "input": tools.preview(c.input)})
                    return {"status": "done", "summary": summary, "usage": self.usage}
                self._check_budget()
                ok, text = self._call(c)
                self.usage = policy.add_usage(self.usage, {"tool_calls": 1})
                self.emit({"_type": "usage", "tool_calls": 1})
                results.append({"id": c.id, "content": text, "is_error": not ok})
                self._log({"role": "tool", "id": c.id, "name": c.name, "ok": ok, "result": tools.preview(text, 2000)})

    def _call(self, c):
        if c.name not in self.tool_names:
            ok, text = False, f"tool {c.name} is not available to this task"
        else:
            why = tools.check_grant(self.ctx, c.name, c.input) if c.name in tools.SPECS else "unknown tool"
            if why:
                ok, text = False, f"refused: {why}"
            elif c.name in self.approve_tools:
                decision = self.wait(c.name, c.input)
                if decision["status"] != "approved":
                    ok, text = False, f"a person denied this call{': ' + decision['comment'] if decision.get('comment') else ''}"
                else:
                    ok, text = tools.call(self.ctx, c.name, c.input)
            else:
                ok, text = tools.call(self.ctx, c.name, c.input)
        self.emit({"_type": "tool_call", "tool": c.name, "ok": ok, "input": tools.preview(c.input),
                   "result": tools.preview(text)})
        return ok, text


def file_approvals(task_dir, emit, poll=0.5, timeout=3600):
    """Approval through files: write a request record, then wait for approvals/<ref>.json, which the
    worker writes when the controller hands back the decision."""
    counter = {"n": 0}

    def wait(tool, args):
        counter["n"] += 1
        ref = f"{tool}-{counter['n']}"
        emit({"_type": "approval_request", "ref": ref, "kind": "tool",
              "subject": f"Allow the agent to call {tool}({tools.preview(args, 200)})?",
              "detail": {"tool": tool, "input": args}})
        path = os.path.join(task_dir, "approvals", ref + ".json")
        end = time.time() + timeout
        while time.time() < end:
            if os.path.exists(path):
                with open(path) as f:
                    return json.load(f)
            time.sleep(poll)
        return {"status": "denied", "comment": "no decision in time"}
    return wait
