"""Artifact storage adapters. The controller keeps artifacts as content-addressed blobs (SHA-256).

An adapter implements:  exists(sha) -> bool, put_file(path) -> (sha, size), put_stream(sha, stream,
size) -> size (verifying the hash), open(sha) -> binary file, size(sha) -> int.
The built-in `local` adapter keeps blobs under <state>/blobs/ab/cdef...; plugins can register more
(S3, GCS, a NAS) through `storage = {"name": factory(home, cfg)}`.
"""
import hashlib
import os
import re
import tempfile

SHA = re.compile(r"^[0-9a-f]{64}$")


class HashMismatch(ValueError):
    pass


class LocalBlobs:
    name = "local"

    def __init__(self, root):
        self.root = str(root)
        os.makedirs(self.root, exist_ok=True)

    def path(self, sha):
        if not SHA.match(sha or ""):
            raise ValueError(f"not a sha256: {sha!r}")
        return os.path.join(self.root, sha[:2], sha[2:])

    def exists(self, sha):
        try:
            return os.path.exists(self.path(sha))
        except ValueError:
            return False

    def size(self, sha):
        return os.path.getsize(self.path(sha))

    def open(self, sha):
        return open(self.path(sha), "rb")

    def put_stream(self, sha, stream, size, chunk=1 << 20):
        dest = self.path(sha)
        if os.path.exists(dest):
            # drain the body so the connection stays usable
            left = size
            while left > 0:
                b = stream.read(min(chunk, left))
                if not b:
                    break
                left -= len(b)
            return os.path.getsize(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        h = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".up-")
        n = 0
        try:
            with os.fdopen(fd, "wb") as f:
                left = size
                while left > 0:
                    b = stream.read(min(chunk, left))
                    if not b:
                        break
                    h.update(b)
                    f.write(b)
                    n += len(b)
                    left -= len(b)
            if n != size or h.hexdigest() != sha:
                raise HashMismatch(f"upload does not match {sha[:12]}… ({n} of {size} bytes)")
            os.replace(tmp, dest)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return n

    def put_file(self, path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        sha = h.hexdigest()
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            self.put_stream(sha, f, size)
        return sha, size


def open_store(cfg, home, registry=None):
    backend = (cfg.get("storage") or {}).get("backend", "local")
    if backend == "local":
        return LocalBlobs(os.path.join(str(home), "blobs"))
    factories = getattr(registry, "storage", {}) if registry else {}
    if backend not in factories:
        raise ValueError(f"unknown storage backend {backend!r}; plugins provide: {', '.join(factories) or 'none'}")
    return factories[backend](home, cfg)
