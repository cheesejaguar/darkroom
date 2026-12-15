"""Agent tools, each behind an explicit grant.

    tool          grant it needs               what it does
    read_file     fs.read                      read a text file inside the task's work folder
    list_dir      fs.read                      list a folder inside the work folder
    write_file    fs.write                     write a text file inside the work folder
    run_command   shell:<program>              run one program (no shell), in the work folder, 60 s max
    http_get      net:<host>                   GET a URL on a granted host (http/https), 256 KB max
    finish        -                            end the task with a summary

Every call is checked against the grants first; a refused call returns an error to the model
instead of running. Tools named in the step's `approve_tools` also wait for a person's approval.
Commands run with the secrets removed from their environment, and paths cannot leave the folder.
"""
import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from .. import policy, util

MAX_READ = 100 * 1024
MAX_HTTP = 256 * 1024


class ToolError(Exception):
    pass


def _path(ctx, rel):
    try:
        rel = util.safe_relpath(rel or ".") if rel not in (".", "", None) else "."
    except ValueError as e:
        raise ToolError(str(e)) from None
    p = os.path.join(ctx.work, rel)
    if not util.inside(ctx.work, p):
        raise ToolError("path leaves the work folder")
    return p


def read_file(ctx, path):
    p = _path(ctx, path)
    if not os.path.isfile(p):
        raise ToolError(f"no such file: {path}")
    with open(p, "rb") as f:
        data = f.read(MAX_READ + 1)
    text = data[:MAX_READ].decode("utf-8", "replace")
    return text + ("\n[truncated]" if len(data) > MAX_READ else "")


def list_dir(ctx, path="."):
    p = _path(ctx, path)
    if not os.path.isdir(p):
        raise ToolError(f"no such folder: {path}")
    out = []
    for name in sorted(os.listdir(p))[:500]:
        full = os.path.join(p, name)
        out.append(name + ("/" if os.path.isdir(full) else f"  ({os.path.getsize(full)} bytes)"))
    return "\n".join(out) or "(empty)"


def write_file(ctx, path, content):
    p = _path(ctx, path)
    if len(content.encode()) > 10 * 1024 * 1024:
        raise ToolError("content over 10 MB")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    util.write_atomic(p, content)
    return f"wrote {len(content.encode())} bytes to {path}"


def run_command(ctx, argv):
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ToolError("argv is a non-empty list of strings")
    env = {k: v for k, v in os.environ.items() if k not in ctx.secret_names}
    try:
        r = subprocess.run(argv, cwd=ctx.work, env=env, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise ToolError(f"program not found: {argv[0]}") from None
    except subprocess.TimeoutExpired:
        raise ToolError("timed out after 60 s") from None
    out = (r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr else ""))[-MAX_READ:]
    return f"exit code {r.returncode}\n{out}"


def http_get(ctx, url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ToolError("only http and https URLs")

    class Guarded(urllib.request.HTTPRedirectHandler):
        """Check every redirect against the grants before following it, so no request reaches an
        ungranted host."""
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            nu = urllib.parse.urlparse(newurl)
            if nu.scheme not in ("http", "https") or not policy.allows(ctx.grants, "net", nu.hostname or ""):
                raise ToolError(f"redirected to {nu.hostname}, which is not granted")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(Guarded)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "darkroom-agent"}), timeout=20) as r:
            data = r.read(MAX_HTTP + 1)
    except urllib.error.HTTPError as e:
        raise ToolError(f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise ToolError(f"cannot fetch: {e.reason}") from None
    return data[:MAX_HTTP].decode("utf-8", "replace") + ("\n[truncated]" if len(data) > MAX_HTTP else "")


SPECS = {
    "read_file": {"fn": read_file, "grant": ("fs.read", None),
                  "description": "Read a UTF-8 text file in the task's work folder.",
                  "schema": {"path": {"type": "string", "description": "path relative to the work folder"}}},
    "list_dir": {"fn": list_dir, "grant": ("fs.read", None),
                 "description": "List the files in a folder of the work folder.",
                 "schema": {"path": {"type": "string", "description": "folder relative to the work folder"}},
                 "optional": ["path"]},
    "write_file": {"fn": write_file, "grant": ("fs.write", None),
                   "description": "Create or replace a text file in the work folder.",
                   "schema": {"path": {"type": "string"}, "content": {"type": "string"}}},
    "run_command": {"fn": run_command, "grant": ("shell", "argv0"),
                    "description": "Run one program with arguments (no shell) in the work folder; 60 second limit.",
                    "schema": {"argv": {"type": "array", "items": {"type": "string"}}}},
    "http_get": {"fn": http_get, "grant": ("net", "host"),
                 "description": "Fetch a URL with GET and return the start of the body.",
                 "schema": {"url": {"type": "string"}}},
    "finish": {"fn": None, "grant": None,
               "description": "Call when the task is complete, with a short summary of what you did.",
               "schema": {"summary": {"type": "string"}}},
}


def definitions(names):
    """Tool definitions in the shape the Messages API expects (name, description, input_schema)."""
    out = []
    for n in names:
        s = SPECS[n]
        req = [k for k in s["schema"] if k not in s.get("optional", [])]
        out.append({"name": n, "description": s["description"],
                    "input_schema": {"type": "object", "properties": s["schema"], "required": req,
                                     "additionalProperties": False}})
    return out


class Context:
    def __init__(self, work, grants, secret_names=()):
        self.work = os.path.realpath(work)
        self.grants = list(grants)
        self.secret_names = set(secret_names)


def check_grant(ctx, name, args):
    """None when the call is allowed by the grants, else why not."""
    g = SPECS[name]["grant"]
    if g is None:
        return None
    scope, arg_kind = g
    if arg_kind is None:
        return None if policy.allows(ctx.grants, scope) else f"not granted: {scope}"
    if arg_kind == "argv0":
        argv = args.get("argv") or [""]
        prog = os.path.basename(str(argv[0]))
        return None if policy.allows(ctx.grants, "shell", prog) else f"not granted: shell:{prog}"
    if arg_kind == "host":
        host = urllib.parse.urlparse(str(args.get("url", ""))).hostname or ""
        return None if policy.allows(ctx.grants, "net", host) else f"not granted: net:{host}"
    return "unknown grant"


def call(ctx, name, args):
    """Run a tool; returns (ok, text)."""
    if name not in SPECS or name == "finish":
        return False, f"unknown tool {name}"
    why = check_grant(ctx, name, args)
    if why:
        return False, f"refused: {why}. Ask for this grant in the workflow if the task needs it."
    try:
        return True, SPECS[name]["fn"](ctx, **args)
    except ToolError as e:
        return False, f"error: {e}"
    except TypeError as e:
        return False, f"bad arguments: {e}"
    except OSError as e:
        return False, f"error: {e}"


def preview(value, n=300):
    s = value if isinstance(value, str) else json.dumps(value, default=str)
    return s if len(s) <= n else s[:n] + "…"
