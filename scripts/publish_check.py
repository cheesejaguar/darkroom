#!/usr/bin/env python3
"""Check what would be published before pushing this repository anywhere public.

    python3 scripts/publish_check.py                       # files git would publish (tracked + staged)
    python3 scripts/publish_check.py --all                 # every file in the tree, ignored ones excluded
    python3 scripts/publish_check.py --deny PRIVATE/denylist.txt   # also flag your own private terms

It looks for secrets (API keys, private keys, tokens), e-mail addresses, home-folder paths,
private network addresses and .local host names, state files that must never be committed, large
or binary files, and any term in a private deny list (one per line; keep that list out of git).
A line can opt out with the marker `publish-check: ok` and a reason. Exits 1 when anything is found.
"""
import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_BYTES = 512 * 1024
ALLOW_MARK = "publish-check: ok"

PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Anthropic key", re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9]{32,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("AWS key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("assigned secret", re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|token)\b\s*[:=]\s*['\"][A-Za-z0-9_\-/+=]{16,}['\"]")),
    ("e-mail address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("home folder path", re.compile(r"(/Users/|/home/)(?!runner\b|OWNER\b|you\b|me\b)[A-Za-z0-9._-]+/")),
    ("Windows user path", re.compile(r"(?i)[A-Z]:\\Users\\[A-Za-z0-9._-]+")),
    ("private IPv4", re.compile(r"\b(10\.\d{1,3}|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    (".local host name", re.compile(r"\b[A-Za-z0-9-]+\.local\b(?!host)")),
]
SAFE_EMAILS = re.compile(r"(?i)@(example\.(com|org|net)|users\.noreply\.github\.com|anthropic\.com)$|^noreply@")
FORBIDDEN_FILES = re.compile(r"(^|/)(darkroom\.db.*|admin\.token|node\.json|secrets\.env|\.env(\..*)?|.*\.pem|id_rsa.*|"
                             r"PRIVATE/.*)$")


def files(all_files):
    if all_files:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
    else:
        out = subprocess.run(["git", "ls-files", "--cached"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return sorted(set(x for x in out.splitlines() if x))


def scan(paths, deny):
    findings = []
    for rel in paths:
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        if FORBIDDEN_FILES.search(rel):
            findings.append((rel, 0, "state or secret file", rel))
        size = os.path.getsize(full)
        if size > MAX_BYTES:
            findings.append((rel, 0, "large file", f"{size} bytes"))
        with open(full, "rb") as f:
            data = f.read()
        if b"\0" in data[:8192]:
            findings.append((rel, 0, "binary file", "contains NUL bytes"))
            continue
        text = data.decode("utf-8", "replace")
        for n, line in enumerate(text.splitlines(), 1):
            if ALLOW_MARK in line:
                continue
            for label, rx in PATTERNS:
                for m in rx.finditer(line):
                    hit = m.group(0)
                    if label == "e-mail address" and SAFE_EMAILS.search(hit):
                        continue
                    findings.append((rel, n, label, hit))
            low = line.lower()
            for term in deny:
                if term in low:
                    findings.append((rel, n, "private term", term))
    return findings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="scan untracked (but not ignored) files too")
    ap.add_argument("--deny", help="a file of private terms, one per line (keep it out of git)")
    args = ap.parse_args()
    deny = []
    if args.deny:
        with open(args.deny) as f:
            deny = [t.strip().lower() for t in f if t.strip() and not t.startswith("#")]
    paths = files(args.all)
    found = scan(paths, deny)
    for rel, n, label, hit in found:
        shown = hit if label != "private term" else hit[:2] + "…"
        print(f"{rel}:{n}: {label}: {shown}")
    print(f"\nscanned {len(paths)} file(s): {len(found)} finding(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
