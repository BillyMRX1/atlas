#!/usr/bin/env python3
"""Cleans test evidence so that it can be shared with reviewers: private paths are replaced according to rules
in a JSON file outside the repository, in the form [["regular expression", "replacement"], ...].

Cleaning happens on parsed values (XML text, JSON strings), so the library performs the escaping and the file can be
parsed again. Replacement is plain text: backslashes in it have no meaning. Every function takes the same `rules`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

STRUCTURED = {".xml": "xml", ".json": "json", ".jsonl": "jsonl"}


def _apply(text: str, rules) -> str:
    """Runs every rule in order; the replacement is plain text, so a function keeps its backslashes."""
    for pattern, replacement in rules:
        text = re.sub(pattern, lambda m, r=replacement: r, text)
    return text


def clean_text(text: str, rules) -> str:
    return _apply(text, rules)


def clean_xml(data: bytes, rules) -> bytes:
    """Parses, cleans text, tail and attribute values (never tags or attribute names), serializes again."""
    root = ET.fromstring(data)
    for element in root.iter():
        if element.text:
            element.text = _apply(element.text, rules)
        if element.tail:
            element.tail = _apply(element.tail, rules)
        for name, value in list(element.attrib.items()):
            element.attrib[name] = _apply(value, rules)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


class _Pairs:
    """One JSON object with its pairs kept in order, so that keys that become equal can be found later."""

    def __init__(self, pairs):
        self.pairs = pairs


def _clean_value(value, rules):
    if isinstance(value, _Pairs):
        out: dict = {}
        for key, item in value.pairs:
            cleaned = _apply(str(key), rules)
            if cleaned in out:
                raise ValueError("two keys of one object become equal after cleaning")
            out[cleaned] = _clean_value(item, rules)
        return out
    if isinstance(value, list):
        return [_clean_value(item, rules) for item in value]
    if isinstance(value, str):
        return _apply(value, rules)
    return value                                    # numbers, true, false, null stay


def _clean_document(data: bytes, rules, indent: int | None):
    document = json.loads(data.decode("utf-8"), object_pairs_hook=_Pairs)
    return json.dumps(_clean_value(document, rules), ensure_ascii=False, indent=indent)


def clean_json(data: bytes, rules) -> bytes:
    return _clean_document(data, rules, indent=1).encode("utf-8")


def clean_jsonl(data: bytes, rules) -> bytes:
    lines = []
    for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
        if not line.strip():
            continue
        try:
            lines.append(_clean_document(line.encode("utf-8"), rules, None))
        except json.JSONDecodeError:
            raise ValueError(f"line {number}: no JSON document") from None
    return ("".join(line + "\n" for line in lines)).encode("utf-8")


def _parse(kind: str, data: bytes) -> None:
    """Parses to prove the file is readable; the result is thrown away."""
    if kind == "xml":
        ET.fromstring(data)
    elif kind == "json":
        json.loads(data.decode("utf-8"), object_pairs_hook=_Pairs)
    else:
        for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
            if not line.strip():
                continue
            try:
                json.loads(line, object_pairs_hook=_Pairs)
            except json.JSONDecodeError:
                raise ValueError(f"line {number}: no JSON document") from None


def check_file(path: Path) -> None:
    """A ValueError naming the file when an .xml, .json or .jsonl file does not parse; other files pass."""
    kind = STRUCTURED.get(path.suffix.lower())
    if kind is None:
        return
    try:
        _parse(kind, path.read_bytes())
    except (ET.ParseError, ValueError, UnicodeDecodeError) as err:
        raise ValueError(f"{path.name}: {err}") from None


def clean_file(source: Path, target: Path, rules) -> None:
    kind = STRUCTURED.get(source.suffix.lower())
    if kind == "xml":
        data = clean_xml(source.read_bytes(), rules)
    elif kind == "json":
        data = clean_json(source.read_bytes(), rules)
    elif kind == "jsonl":
        data = clean_jsonl(source.read_bytes(), rules)
    else:
        data = _apply(source.read_text(encoding="utf-8", errors="replace"), rules).encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    check_file(target)


def summary(paths) -> dict:
    """Counts JUnit cases from the <testcase> elements themselves, never from the <testsuite> attributes.
    Each case counts once: errors, failed, skipped, passed, in that order."""
    totals = {"files": 0, "cases": 0, "passed": 0, "skipped": 0, "failed": 0, "errors": 0}
    for path in paths:
        root = ET.fromstring(Path(path).read_bytes())
        for suite in root.iter("testsuite"):
            claimed = suite.get("tests")
            if claimed is not None and int(claimed) != sum(1 for _ in suite.iter("testcase")):
                raise ValueError(f"{Path(path).name}: testsuite says {claimed} tests, but a different number of testcase elements stand below it")
        for case in root.iter("testcase"):
            totals["cases"] += 1
            if case.find("error") is not None:
                totals["errors"] += 1
            elif case.find("failure") is not None:
                totals["failed"] += 1
            elif case.find("skipped") is not None:
                totals["skipped"] += 1
            else:
                totals["passed"] += 1
        totals["files"] += 1
    return totals


def _all_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _all_strings(key)
            yield from _all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_strings(item)


def _strings(path: Path) -> list[str]:
    """The file's text, plus every decoded string of a structured file."""
    texts = [path.read_text(encoding="utf-8", errors="replace")]
    kind = STRUCTURED.get(path.suffix.lower())
    if kind is None:
        return texts
    try:
        if kind == "xml":
            root = ET.fromstring(texts[0].encode("utf-8"))
            texts += [s for element in root.iter() for s in (element.text, element.tail, *element.attrib.values()) if s]
        elif kind == "json":
            texts += list(_all_strings(json.loads(texts[0])))
        else:
            for line in texts[0].split("\n"):
                if line.strip():
                    texts += list(_all_strings(json.loads(line)))
    except (ET.ParseError, ValueError):
        pass
    return texts


def leftovers(path: Path, patterns) -> list[str]:
    """The patterns that still match in the file: in its text, and in the decoded strings of a structured file."""
    texts = _strings(path)
    return [p for p in patterns if any(re.search(p, t) for t in texts)]


def _clean_folder(source: Path, target: Path, rules) -> None:
    if not source.is_dir():
        raise ValueError(f"{source.name}: the source folder does not exist")
    if target.exists():
        raise ValueError(f"{target.name}: the target folder must not exist yet")
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        cleaned = Path(*[_apply(part, rules) for part in path.relative_to(source).parts])
        clean_file(path, target / cleaned, rules)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="evidence", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    clean = sub.add_parser("clean", help="clean every file below SOURCE into TARGET")
    clean.add_argument("rules", help="the JSON file with the rules")
    clean.add_argument("source")
    clean.add_argument("target")
    check = sub.add_parser("check", help="check that every file below FOLDER parses")
    check.add_argument("folder")
    count = sub.add_parser("count", help="print the JUnit summary of FILE... as JSON")
    count.add_argument("files", nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "clean":
            rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
            _clean_folder(Path(args.source), Path(args.target), rules)
        elif args.command == "check":
            for path in sorted(Path(args.folder).rglob("*")):
                if path.is_file():
                    check_file(path)
        else:
            print(json.dumps(summary([Path(f) for f in args.files]), indent=1))
    except (ValueError, ET.ParseError) as err:
        print(f"evidence: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
