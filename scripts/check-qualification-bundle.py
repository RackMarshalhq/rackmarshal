#!/usr/bin/env python3
"""Check a folder of release-qualification evidence before it is uploaded for Release Build.

    python3 scripts/check-qualification-bundle.py FOLDER

The folder holds release.json and the receipt files it names (see docs/architecture/RELEASE_GATE.md).
This check is about the upload itself: only plain JSON files, nothing linked or hidden, a sane size,
every PASS gate's receipt present with the right SHA-256, and no private names or secrets (the same
patterns as scripts/release-privacy-gate.py). Whether the evidence is good enough for a release is
decided later by scripts/release-candidate-gate.py inside Release Build. It reads only; it changes nothing.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

MAX_FILES = 50
MAX_TOTAL_BYTES = 20 * 1024 * 1024
PRIVACY_GATE = Path(__file__).resolve().parent / "release-privacy-gate.py"


def problems_in(folder):
    """Return a list of problems in plain words; an empty list means the folder can be uploaded."""
    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        return ["%s is not a folder" % folder]
    problems, files, total = [], [], 0
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            problems.append("%s is a link; copy the real file instead" % name)
        elif path.is_dir():
            problems.append("%s is a subfolder; keep every file directly in the folder" % name)
        elif not path.is_file():
            problems.append("%s is not a regular file" % name)
        elif name.startswith(".") or not name.endswith(".json"):
            problems.append("%s is not a .json file" % name)
        else:
            files.append(path)
            total += path.stat().st_size
    if len(files) > MAX_FILES:
        problems.append("too many files (%d, at most %d)" % (len(files), MAX_FILES))
    if total > MAX_TOTAL_BYTES:
        problems.append("files are too large together (%d bytes, at most %d)" % (total, MAX_TOTAL_BYTES))
    parsed = {}
    for path in files:
        try:
            parsed[path.name] = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError):
            problems.append("%s is not valid JSON" % path.name)
    record = parsed.get("release.json")
    if record is None:
        if "release.json" not in {p.name for p in files}:
            problems.append("release.json is missing")
        return problems
    if not isinstance(record, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(record.get("source_commit", ""))):
        problems.append("release.json needs source_commit: the full 40-character commit id")
    gates = record.get("gates") if isinstance(record, dict) else None
    if not isinstance(gates, dict):
        problems.append("release.json needs a gates object")
        return problems
    referenced = {"release.json"}
    for gate, entry in sorted(gates.items()):
        if not isinstance(entry, dict) or entry.get("status") != "PASS":
            continue
        receipt = entry.get("receipt")
        if not isinstance(receipt, str) or "/" in receipt or receipt not in {p.name for p in files}:
            problems.append("gate %s: receipt %r is not a file in this folder" % (gate, receipt))
            continue
        referenced.add(receipt)
        digest = hashlib.sha256((folder / receipt).read_bytes()).hexdigest()
        if digest != entry.get("sha256"):
            problems.append("gate %s: %s does not match the sha256 in release.json" % (gate, receipt))
    for path in files:
        if path.name not in referenced:
            problems.append("%s is not named by any PASS gate in release.json; remove it" % path.name)
    return problems


def privacy_problems(folder):
    files = sorted(str(p) for p in Path(folder).glob("*.json"))
    done = subprocess.run([sys.executable, str(PRIVACY_GATE), *files], capture_output=True, text=True, timeout=120)
    if done.returncode == 0:
        return []
    return [line for line in done.stdout.splitlines() if line.startswith("FAIL")] or ["privacy scan failed"]


def main(argv):
    if len(argv) != 1:
        print(__doc__.strip())
        return 2
    folder = Path(argv[0]).resolve()
    if not folder.is_relative_to(Path.cwd().resolve()):
        problems = ["%s is outside the current folder (the repository checkout)" % argv[0]]
    else:
        problems = problems_in(argv[0])
    if not problems:
        problems = privacy_problems(argv[0])
    for problem in problems:
        print("FAIL " + problem)
    print("QUALIFICATION_BUNDLE " + ("FAIL" if problems else "OK"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
