"""Small helpers shared by the controller, the worker and the CLI. Stdlib only."""
import fnmatch
import hashlib
import json
import os
import re
import secrets
import tempfile
import time

TEMPLATE = re.compile(r"\{\{\s*([A-Za-z_][\w.-]*)\s*\}\}")


def now():
    return time.time()


def dumps(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def loads(text, default=None):
    if text is None or text == "":
        return default
    return json.loads(text)


def token(nbytes=24):
    return secrets.token_urlsafe(nbytes)


def hash_token(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def write_atomic(path, data, mode=0o644):
    """Write bytes or text to path via a temp file and rename, so readers never see half a file."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def render(value, vars_, where="spec"):
    """Replace {{name}} in every string of a nested value. Unknown names are an error."""
    if isinstance(value, str):
        def sub(m):
            k = m.group(1)
            if k not in vars_:
                raise ValueError(f"{where}: unknown template variable {{{{{k}}}}}")
            return str(vars_[k])
        return TEMPLATE.sub(sub, value)
    if isinstance(value, list):
        return [render(v, vars_, where) for v in value]
    if isinstance(value, dict):
        return {k: render(v, vars_, where) for k, v in value.items()}
    return value


def safe_relpath(rel):
    """A relative path that cannot leave its base folder; raises ValueError otherwise."""
    if not isinstance(rel, str) or not rel or os.path.isabs(rel) or re.match(r"^[A-Za-z]:", rel):
        raise ValueError(f"path must be relative: {rel!r}")
    norm = os.path.normpath(rel)
    if norm == ".." or norm.startswith(".." + os.sep) or norm.startswith("../"):
        raise ValueError(f"path leaves its folder: {rel!r}")
    return norm


def inside(base, path):
    """True when path (after resolving links) is inside base."""
    b = os.path.realpath(base)
    p = os.path.realpath(path)
    return p == b or p.startswith(b.rstrip(os.sep) + os.sep)


def glob_match(pattern, name):
    return fnmatch.fnmatchcase(name, pattern)


def human_seconds(s):
    if s is None:
        return "-"
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"
