"""A small JSON-over-HTTP client for the controller API (used by the CLI and by workers)."""
import json
import urllib.error
import urllib.parse
import urllib.request


class ApiError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


class Unreachable(ConnectionError):
    pass


class Client:
    def __init__(self, base, token=None, timeout=30):
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _req(self, method, path, body=None, raw=None, headers=None, stream=False):
        url = self.base + path
        data = None
        h = {"Accept": "application/json", **(headers or {})}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if raw is not None:
            data = raw
            h.setdefault("Content-Type", "application/octet-stream")
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error") or e.reason
            except ValueError:
                msg = e.reason
            finally:
                e.close()
            raise ApiError(e.code, msg) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise Unreachable(f"cannot reach {self.base}: {getattr(e, 'reason', e)}") from None
        if stream:
            return resp
        with resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
        if ctype.startswith("application/json"):
            return json.loads(payload or b"null")
        return payload

    def get(self, path, **params):
        q = {k: v for k, v in params.items() if v is not None}
        return self._req("GET", path + (("?" + urllib.parse.urlencode(q)) if q else ""))

    def post(self, path, body=None):
        return self._req("POST", path, body=body or {})

    def put_blob(self, sha, fileobj, size):
        return self._req("PUT", f"/api/blobs/{sha}", raw=fileobj, headers={"Content-Length": str(size)})

    def has_blob(self, sha):
        try:
            self._req("HEAD", f"/api/blobs/{sha}")
            return True
        except ApiError as e:
            if e.status == 404:
                return False
            raise

    def download(self, path, dest_fileobj, chunk=1 << 20):
        resp = self._req("GET", path, stream=True)
        n = 0
        with resp:
            for b in iter(lambda: resp.read(chunk), b""):
                dest_fileobj.write(b)
                n += len(b)
        return n
