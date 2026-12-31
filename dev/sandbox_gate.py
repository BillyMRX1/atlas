#!/usr/bin/env python3
"""Reads a JUnit file of pytest and says whether the required sandbox tests really passed.

python dev/sandbox_gate.py RESULTS.xml SYSTEM [--list FILE.toml] [--json OUT.json]
Exit: 0 no problem, 1 a problem, 2 the XML or the list cannot be read.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree

ORDER = ("passed", "skipped", "unsupported", "blocked", "failed")
RANK = {s: i for i, s in enumerate(ORDER)}          # bigger is worse


def identity(testcase: ElementTree.Element) -> str:
    """The id of a testcase: classname with dots turned into slashes, .py, :: and the name before the first [."""
    name = testcase.get("name", "")
    base = name.partition("[")[0]
    cls = testcase.get("classname", "")
    return f"{cls.replace('.', '/')}.py::{base}" if cls else base


def one_state(testcase: ElementTree.Element) -> str:
    """The state of one testcase: a failure or error wins over any skip."""
    if testcase.find("failure") is not None or testcase.find("error") is not None:
        return "failed"
    skip = testcase.find("skipped")
    if skip is None:
        return "passed"
    text = skip.get("message") or ""
    for word in ("blocked", "unsupported"):
        if text.startswith(word + ":"):
            return word
    return "skipped"


def states(root: ElementTree.Element) -> dict[str, str]:
    """Identity -> state for every testcase, the worst state when one identity stands several times."""
    found: dict[str, str] = {}
    for case in root.iter("testcase"):
        ident, state = identity(case), one_state(case)
        if ident not in found or RANK[state] > RANK[found[ident]]:
            found[ident] = state
    return found


def verdict(found: dict[str, str], wanted: dict) -> list[str]:
    """The problems of one system's table against what the XML shows, one line each, sorted; empty when all is well."""
    required = list(dict.fromkeys(wanted.get("required") or []))
    may_skip = dict(wanted.get("may_skip") or {})
    problems = []
    for ident in required:
        if ident in may_skip:
            problems.append(f"both required and allowed to be skipped: {ident}")
            continue
        state = found.get(ident)
        if state is None:
            problems.append(f"missing: {ident}")
        elif state != "passed":
            problems.append(f"{state}: {ident}")
    for ident, state in found.items():
        if ident in required:
            continue
        if state == "failed":
            problems.append(f"failed: {ident}")
        elif state != "passed" and ident not in may_skip:
            problems.append(f"{state}, and not on the list: {ident}")
    if not required and not problems:
        problems.append("the list names no required test")
    return sorted(set(problems))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Says whether the required sandbox tests really passed.")
    ap.add_argument("results")
    ap.add_argument("system", choices=("linux", "windows"))
    ap.add_argument("--list", default=str(Path(__file__).resolve().parent / "sandbox-tests.toml"))
    ap.add_argument("--json", metavar="OUT.json")
    a = ap.parse_args(argv)
    try:
        root = ElementTree.parse(a.results).getroot()
        with open(a.list, "rb") as f:
            tables = tomllib.load(f)
    except (OSError, ValueError, ElementTree.ParseError) as e:
        print(f"sandbox gate: {e}", file=sys.stderr)
        return 2
    if a.system not in tables:
        print(f"sandbox gate: {a.list} has no table for {a.system}", file=sys.stderr)
        return 2
    found = states(root)
    problems = verdict(found, tables[a.system])
    required = list(dict.fromkeys(tables[a.system].get("required") or []))
    missing = [x for x in required if x not in found]
    shown = not problems and bool(required)
    for name in (*ORDER, "missing"):
        n = len(missing) if name == "missing" else sum(1 for s in found.values() if s == name)
        print(f"{name:<13}{n}")
    for p in problems:
        print(f"  {p}")
    print(f"sandbox: {'shown by' if shown else 'NOT shown'}" + (f" {len(required)} required tests" if shown else ""))
    if a.json:
        out = {"system": a.system, "states": found, "problems": problems, "shown": shown}
        try:
            Path(a.json).write_text(json.dumps(out, indent=1, sort_keys=True), encoding="utf-8")
        except OSError as e:
            print(f"sandbox gate: {e}", file=sys.stderr)
            return 2
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
