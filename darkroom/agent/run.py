"""Entry point for an `agent` step on a worker: python -I -c "...main(TASK_DIR)".

Exit codes: 0 done, 2 error, 3 budget exhausted, 4 the model refused.
"""
import json
import os
import sys
import traceback

from .. import track
from . import loop


def main(task_dir):
    with open(os.path.join(task_dir, "agent.json")) as f:
        cfg = json.load(f)
    work = os.path.join(task_dir, "work")
    grants = cfg.get("grants") or []
    secret_names = [g.split(":", 1)[1] for g in grants if g.startswith("secret:")]
    agent = loop.Agent(cfg["agent"], work, grants, cfg.get("budget") or {}, track.emit,
                       loop.file_approvals(task_dir, track.emit,
                                           timeout=float(cfg["agent"].get("approval_timeout_minutes", 60)) * 60),
                       secret_names=secret_names, transcript=os.path.join(task_dir, "transcript.jsonl"))
    try:
        result = agent.run()
    except loop.BudgetExhausted as e:
        print(f"[agent] budget exhausted: {e}", flush=True)
        track.summary(agent_status="budget", agent_usage=agent.usage)
        sys.exit(3)
    except Exception as e:
        traceback.print_exc()
        print(f"[agent] error: {e}", flush=True)
        track.summary(agent_status="error", agent_error=str(e)[:500])
        sys.exit(2)
    print(f"[agent] {result['status']}: {result['summary']}", flush=True)
    with open(os.path.join(work, "agent_result.json"), "w") as f:
        json.dump(result, f, indent=1, default=str)
    track.summary(agent_status=result["status"], agent_summary=result["summary"][:1000], agent_usage=result["usage"])
    track.artifact("agent_result.json", kind="agent_result")
    sys.exit(0 if result["status"] == "done" else 4)


if __name__ == "__main__":
    main(sys.argv[1])
