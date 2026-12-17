#!/usr/bin/env python3
"""Fail if numeric temperature limits appear in the MCP code path (Requirement 9.11).

Scans remote_mcp/, services/, tool descriptions (inside remote_mcp/) and
docs/chatgpt-instructions.md (skipped if absent).

A line is allowed when it, or the line directly above it, contains the marker
``dictation-example`` (e.g. ``# dictation-example`` or ``<!-- dictation-example -->``).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = [ROOT / "src/backend/remote_mcp", ROOT / "src/backend/services"]
SCAN_FILES = [ROOT / "docs/chatgpt-instructions.md"]
EXTENSIONS = {".py", ".md", ".json", ".txt", ".yaml", ".yml"}
MARKER = "dictation-example"

NUM = r"-?\d+(?:[.,]\d+)?"
PATTERNS = [
    # 4 °C, -18°C, 63 degrees, 4 deg C
    re.compile(rf"(?<![\w.]){NUM}\s*(?:°|º|˚)\s*[CcFf]?(?![A-Za-z])"),
    re.compile(rf"(?<![\w.]){NUM}\s*(?:degrees?|degrés?)\b", re.I),
    # ranges like "between 0 and 4", "from -25 to -18"
    re.compile(rf"\b(?:between|from|entre|de)\s+{NUM}\s*(?:°\s*[CF]?\s*)?(?:and|to|et|à|a)\s+{NUM}\b", re.I),
    # assignments / comparisons on limit-like names
    re.compile(
        rf"\b\w*(?:threshold|limit|temp(?:erature)?)_?(?:min|max)\w*\s*(?:=|:|==|<=|>=|<|>)\s*{NUM}\b", re.I
    ),
    re.compile(
        rf"\b(?:min|max)_?(?:temp(?:erature)?|threshold|limit)\w*\s*(?:=|:|==|<=|>=|<|>)\s*{NUM}\b", re.I
    ),
    re.compile(rf"\b(?:refrigerat|frozen|ambient|freezer|fridge)\w*[^\n]{{0,40}}?(?:=|:|<=|>=|<|>)\s*{NUM}\b", re.I),
]


def iter_files():
    for d in SCAN_DIRS:
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and p.suffix in EXTENSIONS and "__pycache__" not in p.parts:
                    yield p
    for f in SCAN_FILES:
        if f.is_file():
            yield f
        else:
            print(f"skip: {f.relative_to(ROOT)} not found")


def scan(path: Path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return
    for i, line in enumerate(lines):
        if MARKER in line or (i > 0 and MARKER in lines[i - 1]):
            continue
        for pat in PATTERNS:
            m = pat.search(line)
            if m:
                yield i + 1, m.group(0).strip(), line.strip()
                break


def main() -> int:
    bad = 0
    for path in iter_files():
        for lineno, match, text in scan(path):
            bad += 1
            print(f"{path.relative_to(ROOT)}:{lineno}: numeric limit '{match}': {text}")
    if bad:
        print(
            f"FAIL: {bad} numeric limit pattern(s) found (Requirement 9.11). "
            f"Remove them or mark genuine dictation examples with '{MARKER}'.",
            file=sys.stderr,
        )
        return 1
    print("OK: no numeric limits found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
