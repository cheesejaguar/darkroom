"""A tiny in-tree PEP 517 build backend (stdlib only), so `pip install .` and `pip wheel .` need no
build dependencies and no network. It reads [project] from pyproject.toml and packs the `darkroom`
package (Python files, the dashboard and the templates) into a pure-Python wheel or an sdist.

If you prefer a standard backend, replace [build-system] with hatchling or setuptools; nothing in
the package depends on this file.
"""
import base64
import hashlib
import io
import os
import tarfile
import tomllib
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = "darkroom"
SDIST_EXTRA = ["pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md", "_build/backend.py"]
SDIST_DIRS = ["docs", "tests", "examples"]


def _project():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)["project"]


def _dist_name(p):
    return p["name"].replace("-", "_")


def _package_files():
    out = []
    for base, dirs, files in os.walk(os.path.join(ROOT, PKG)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for f in sorted(files):
            if f.endswith((".pyc", ".pyo")) or f.startswith("."):
                continue
            full = os.path.join(base, f)
            out.append((full, os.path.relpath(full, ROOT).replace(os.sep, "/")))
    return out


def _metadata(p):
    lines = ["Metadata-Version: 2.1", f"Name: {p['name']}", f"Version: {p['version']}",
             f"Summary: {p.get('description', '')}", f"Requires-Python: {p.get('requires-python', '')}"]
    lic = p.get("license")
    if isinstance(lic, str):
        lines.append(f"License-Expression: {lic}")
    for a in p.get("authors", []):
        if a.get("name"):
            lines.append(f"Author: {a['name']}")
    for k, v in (p.get("urls") or {}).items():
        lines.append(f"Project-URL: {k}, {v}")
    for c in p.get("classifiers", []):
        lines.append(f"Classifier: {c}")
    for d in p.get("dependencies", []):
        lines.append(f"Requires-Dist: {d}")
    for extra, deps in (p.get("optional-dependencies") or {}).items():
        lines.append(f"Provides-Extra: {extra}")
        for d in deps:
            lines.append(f"Requires-Dist: {d}; extra == \"{extra}\"")
    readme = p.get("readme")
    body = ""
    if readme:
        lines.append("Description-Content-Type: text/markdown")
        with open(os.path.join(ROOT, readme), encoding="utf-8") as f:
            body = f.read()
    return "\n".join(lines) + "\n\n" + body


def _entry_points(p):
    out = []
    if p.get("scripts"):
        out.append("[console_scripts]")
        out += [f"{k} = {v}" for k, v in p["scripts"].items()]
    for group, eps in (p.get("entry-points") or {}).items():
        out.append(f"[{group}]")
        out += [f"{k} = {v}" for k, v in eps.items()]
    return "\n".join(out) + "\n"


def _record_line(path, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{path},sha256={digest},{len(data)}"


def _write_wheel(wheel_directory, files):
    p = _project()
    name, ver = _dist_name(p), p["version"]
    dist_info = f"{name}-{ver}.dist-info"
    fname = f"{name}-{ver}-py3-none-any.whl"
    records = []
    path = os.path.join(wheel_directory, fname)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        def add(arc, data):
            zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, data)
            records.append(_record_line(arc, data))
        for arc, data in files:
            add(arc, data)
        add(f"{dist_info}/METADATA", _metadata(p).encode())
        add(f"{dist_info}/WHEEL", b"Wheel-Version: 1.0\nGenerator: darkroom-backend\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        add(f"{dist_info}/entry_points.txt", _entry_points(p).encode())
        lic = os.path.join(ROOT, "LICENSE")
        if os.path.exists(lic):
            with open(lic, "rb") as f:
                add(f"{dist_info}/licenses/LICENSE", f.read())
        rec = f"{dist_info}/RECORD"
        z.writestr(zipfile.ZipInfo(rec, date_time=(2026, 1, 1, 0, 0, 0)), "\n".join(records + [f"{rec},,"]) + "\n")
    return fname


# PEP 517 hooks ------------------------------------------------------------------------------------
def get_requires_for_build_wheel(config_settings=None):
    return []


def get_requires_for_build_sdist(config_settings=None):
    return []


def get_requires_for_build_editable(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    files = []
    for full, arc in _package_files():
        with open(full, "rb") as f:
            files.append((arc, f.read()))
    return _write_wheel(wheel_directory, files)


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    return _write_wheel(wheel_directory, [(f"__editable__.{PKG}.pth", (ROOT + "\n").encode())])


def build_sdist(sdist_directory, config_settings=None):
    p = _project()
    base = f"{_dist_name(p)}-{p['version']}"
    fname = f"{base}.tar.gz"
    paths = [arc for _, arc in _package_files()] + [x for x in SDIST_EXTRA if os.path.exists(os.path.join(ROOT, x))]
    for d in SDIST_DIRS:
        for b, dirs, files in os.walk(os.path.join(ROOT, d)):
            dirs[:] = sorted(x for x in dirs if x != "__pycache__")
            paths += [os.path.relpath(os.path.join(b, f), ROOT).replace(os.sep, "/") for f in sorted(files)
                      if not f.endswith(".pyc")]
    with tarfile.open(os.path.join(sdist_directory, fname), "w:gz", format=tarfile.PAX_FORMAT) as t:
        for rel in paths:
            ti = t.gettarinfo(os.path.join(ROOT, rel), arcname=f"{base}/{rel}")
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            ti.mtime = 1767225600
            with open(os.path.join(ROOT, rel), "rb") as f:
                t.addfile(ti, f)
        pkg_info = _metadata(p).encode()
        ti = tarfile.TarInfo(f"{base}/PKG-INFO")
        ti.size = len(pkg_info)
        ti.mtime = 1767225600
        t.addfile(ti, io.BytesIO(pkg_info))
    return fname
