#!/usr/bin/env python3
"""Verify a pytest JUnit report for the acceptance run (task 10.2, Req 26.3-26.6, 27.1, 27.27, 27.28).

Usage:
  check_acceptance_results.py suite  REPORT.xml   # the full run
  check_acceptance_results.py group  REPORT.xml   # the tenant-isolation group

A test carries its identifier as a standalone token in its name (`test_T11_...`).

suite: every automated identifier T01..T24 (T22 is the manual Android dictation
       test, recorded under Requirement 28) has at least one passed test, and no
       acceptance test failed, errored or was skipped. A skip counts as a failure
       because a missing database must not produce a green run (Req 27.27).
group: the T11 tests and the Property 3 tests ran, and every one passed (Req 26.4).
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET

MANUAL = {"T22"}
IDENTIFIERS = [f"T{n:02d}" for n in range(1, 25) if f"T{n:02d}" not in MANUAL]
ID_RE = re.compile(r"(?<![A-Za-z0-9])(T\d{2})(?![0-9])")
PROPERTY3_RE = re.compile(r"property[_ ]?3(?![0-9])", re.IGNORECASE)


def load(path: str) -> list[dict]:
    cases = []
    for case in ET.parse(path).getroot().iter("testcase"):
        if case.find("failure") is not None:
            status = "failed"
        elif case.find("error") is not None:
            status = "error"
        elif case.find("skipped") is not None:
            status = "skipped"
        else:
            status = "passed"
        cases.append({"name": case.get("name", ""), "file": case.get("classname", ""),
                      "status": status})
    return cases


def in_acceptance(case: dict) -> bool:
    return "acceptance" in case["file"]


def check_suite(cases: list[dict]) -> list[str]:
    problems = []
    passed: dict[str, int] = {}
    for case in cases:
        if not in_acceptance(case):
            continue
        ident = ID_RE.search(case["name"])
        label = f"{ident.group(1)} " if ident else ""
        if case["status"] != "passed":
            problems.append(f"{label}{case['status']}: {case['file']}::{case['name']}")
        elif ident:
            passed[ident.group(1)] = passed.get(ident.group(1), 0) + 1
    for ident in IDENTIFIERS:
        if ident not in passed:
            problems.append(f"{ident}: no passing test carries this identifier")
    for ident in sorted(passed):
        print(f"  {ident}: {passed[ident]} passed")
    return problems


def check_group(cases: list[dict]) -> list[str]:
    members = [c for c in cases
               if (m := ID_RE.search(c["name"])) and m.group(1) == "T11" or PROPERTY3_RE.search(c["name"])]
    problems = []
    if not any(ID_RE.search(c["name"]) and ID_RE.search(c["name"]).group(1) == "T11" for c in members):
        problems.append("no T11 test was collected")
    for case in members:
        print(f"  {case['status']:7} {case['name']}")
        if case["status"] != "passed":
            problems.append(f"{case['status']}: {case['file']}::{case['name']}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("suite", "group"):
        print(__doc__)
        return 2
    cases = load(argv[2])
    problems = (check_suite if argv[1] == "suite" else check_group)(cases)
    if problems:
        print(f"acceptance: {argv[1]} FAILED")
        for line in problems:
            print(f"  - {line}")
        return 1
    print(f"acceptance: {argv[1]} OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
