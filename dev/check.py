#!/usr/bin/env python3
"""Checks the structure of the repository. Standard library only: `python3 dev/check.py` (add --advice for hints, --json for programs).

The rules are data in architecture.toml, the promised interface in interface.json. Errors end with exit code 1; advice never does.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT = "(package)"
BRANCHES = (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp, ast.comprehension, ast.Assert)


class Tree:
    """The modules of core/atlas_core under short names (`runner`, `sched.host`), and what each imports."""

    def __init__(self, repo: Path):
        self.repo, self.core = repo, repo / "core" / "atlas_core"
        self.files: dict[str, Path] = {}
        for f in sorted(self.core.rglob("*.py")):
            parts = f.relative_to(self.core).with_suffix("").parts
            self.files[".".join(p for p in parts if p != "__init__") or ROOT] = f
        self.source = {m: f.read_text(encoding="utf-8") for m, f in self.files.items()}
        self.tree = {m: ast.parse(s) for m, s in self.source.items()}
        self.edges: dict[str, dict[str, tuple[int, bool]]] = {}     # module -> imported module -> (line, only inside functions)
        self.packages: dict[str, dict[str, int]] = {}
        for m in self.files:
            self._imports(m)

    def _imports(self, m: str) -> None:
        here = [] if m == ROOT else m.split(".")
        package = here if self.files[m].name == "__init__.py" else here[:-1]
        inside = {id(n) for f in ast.walk(self.tree[m]) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(f)}
        never = {id(n) for i in ast.walk(self.tree[m]) if isinstance(i, ast.If) and ast.unparse(i.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING") for b in i.body for n in ast.walk(b)}
        edges, packages = self.edges.setdefault(m, {}), self.packages.setdefault(m, {})
        for n in ast.walk(self.tree[m]):
            if id(n) in never:              # read by type checkers only, never executed
                continue
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.level:
                base = package[:len(package) - n.level + 1] + (n.module.split(".") if n.module else [])
                names = [".".join(["atlas_core", *base, a.name]) for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                names = [f"{n.module}.{a.name}" for a in n.names]
            else:
                continue
            for name in names:
                top, _, rest = name.partition(".")
                if top != "atlas_core":
                    if top not in sys.stdlib_module_names:
                        packages.setdefault(top, n.lineno)
                    continue
                target = rest if rest in self.files else rest.rpartition(".")[0] or ROOT
                if target != m and target in self.files:
                    line, lazy = edges.get(target, (n.lineno, True))
                    edges[target] = (line, lazy and id(n) in inside)

    def where(self, m: str, line: int = 1) -> str:
        return f"{self.files[m].relative_to(self.repo).as_posix()}:{line}"


def code_only(source: str) -> str:
    """The source with comments and docstrings blanked, lines kept, so that a rule judges code and not prose about it."""
    import io
    import tokenize
    lines, out, start = source.splitlines(keepends=True), list(source), True
    offset = [0]
    for text in lines:
        offset.append(offset[-1] + len(text))
    for t in tokenize.generate_tokens(io.StringIO(source).readline):
        if t.type == tokenize.COMMENT or (t.type == tokenize.STRING and start):
            for i in range(offset[t.start[0] - 1] + t.start[1], offset[t.end[0] - 1] + t.end[1]):
                if out[i] != "\n":
                    out[i] = " "
        if t.type not in (tokenize.COMMENT, tokenize.NL):
            start = t.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING)
    return "".join(out)


def cycles(edges: dict[str, dict]) -> list[list[str]]:
    """Groups of modules that reach each other, imports inside functions included."""
    reach: dict[str, set[str]] = {}
    for m in edges:
        seen, todo = set(), [m]
        while todo:
            for n in edges.get(todo.pop(), ()):
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        reach[m] = seen
    found = {tuple(sorted(n for n in reach[m] if m in reach[n])) for m in edges if m in reach[m]}
    return [list(c) for c in sorted(found)]


def check_structure(t: Tree, rules: dict) -> list[str]:
    bad = []
    groups = rules["groups"]
    home: dict[str, str] = {}
    named = {m for spec in groups.values() for m in spec["modules"]}
    for g, spec in groups.items():
        for m in [x for p in spec["modules"] for x in (sorted(f for f in t.files if f.startswith(p[:-1]) and f not in named) if p.endswith(".*") else [p])]:
            if m in home:
                bad.append(f"dev/architecture.toml: {m} stands in {home[m]} and in {g}")
            if m not in t.files:
                bad.append(f"dev/architecture.toml: {g} names {m}, which does not exist")
            home[m] = g
        bad += [f"dev/architecture.toml: {g} may import {x}, which is no group" for x in spec["may_import"] if x not in groups]
    for m in t.files:
        if m not in home:
            bad.append(f"{t.where(m)}: a new module needs a group in dev/architecture.toml. First see docs/development/where-to-change.md: does it need to be a module?")
    allowed = {(e["from"], e["to"]): e for e in rules.get("exception", [])}
    used = set()
    for m, targets in t.edges.items():
        for n, (line, lazy) in targets.items():
            a, b = home.get(m), home.get(n)
            if not a or not b or a == b or b in groups[a]["may_import"]:
                continue
            e = allowed.get((m, n))
            if e:
                used.add((m, n))
                if e.get("lazy") and not lazy:
                    bad.append(f"{t.where(m, line)}: {m} may import {n} only inside a function: {e['why']}")
                continue
            bad.append(f"{t.where(m, line)}: {m} ({a}) must not import {n} ({b}). {a} may import: {', '.join(groups[a]['may_import']) or 'nothing of Atlas'}")
    bad += [f"dev/architecture.toml: the exception {a} -> {b} is not used any more; remove it" for a, b in allowed if (a, b) not in used]
    bad += [f"core/atlas_core: import cycle between {', '.join(c)}" for c in cycles(t.edges)]
    return bad


def check_private(t: Tree) -> list[str]:
    """A name with an underscore belongs to its module. Make it public there if another module needs it."""
    bad = []
    for m, tree in t.tree.items():
        modules: dict[str, str] = {}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and (n.level or (n.module or "").startswith("atlas_core")):
                for a in n.names:
                    if a.name.startswith("_") and not a.name.startswith("__"):
                        bad.append(f"{t.where(m, n.lineno)}: imports the private name {a.name}")
                    modules[a.asname or a.name] = a.name
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name.startswith("atlas_core."):
                        modules[a.asname or a.name] = a.name.rpartition(".")[2]
        for n in ast.walk(tree):
            if (isinstance(n, ast.Attribute) and n.attr.startswith("_") and not n.attr.startswith("__") and isinstance(n.value, (ast.Name, ast.Attribute))
                    and modules.get(ast.unparse(n.value)) in {x.rpartition(".")[2] for x in t.edges[m]}):
                bad.append(f"{t.where(m, n.lineno)}: uses the private name {ast.unparse(n.value)}.{n.attr}")
    return bad


def check_optional(t: Tree, rules: dict) -> list[str]:
    """What is optional is loaded when it is used: never by importing the command line or the operations."""
    optional = {m for spec in rules["groups"].values() if spec.get("optional") for m in spec["modules"]} | {"gateway", "gui_server"}
    bad = []
    for start in ("cli", "api"):
        came: dict[str, str] = {start: ""}
        todo = [start]
        while todo:
            m = todo.pop()
            for n, (_, lazy) in t.edges.get(m, {}).items():
                if not lazy and n not in came:
                    came[n] = m
                    todo.append(n)
        for m in sorted(optional & set(came)):
            if came[m] not in optional:
                bad.append(f"{t.where(came[m], t.edges[came[m]][m][0])}: loads the optional {m} whenever {start} is loaded; import it inside the function that uses it")
    return bad


def check_packages(t: Tree, rules: dict) -> list[str]:
    bad = []
    for m, found in t.packages.items():
        for package, line in found.items():
            users = rules["packages"].get(package)
            if users is None:
                bad.append(f"{t.where(m, line)}: {package} is no known dependency; a new one is a decision (docs/development/reuse-and-extension.md)")
            elif users != ["*"] and m not in users:
                bad.append(f"{t.where(m, line)}: {package} is used only by {', '.join(users)}; call that module")
    used = {p for found in t.packages.values() for p in found}
    bad += [f"dev/architecture.toml: package {p} is not imported any more; remove it here and in pyproject.toml" for p in rules["packages"] if p not in used]
    project = tomllib.loads((t.repo / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if (n := len(project["dependencies"])) != (limit := rules["limits"]["direct_dependencies"]):
        bad.append(f"pyproject.toml: {n} direct dependencies, dev/architecture.toml says {limit}; change both, and say why in the changelog")
    return bad


def check_owners(t: Tree, rules: dict) -> list[str]:
    bad = []
    code = {m: code_only(s) for m, s in t.source.items()}
    for r in rules["rule"]:
        pattern, also = re.compile(r["pattern"]), r.get("also", {})
        scope = [m for g in r["only_in"] for m in rules["groups"][g]["modules"]] if "only_in" in r else list(t.files)
        for m in scope:
            if m in (r["owner"], *also) or m not in code:
                continue
            for hit in pattern.finditer(code[m]):
                bad.append(f"{t.where(m, code[m].count(chr(10), 0, hit.start()) + 1)}: \"{r['name']}\" belongs to {r['owner']}; use it instead of `{hit[0].strip()}`")
        for m in (r["owner"], *also):
            if m not in code or not pattern.search(code[m]):
                bad.append(f"dev/architecture.toml: the rule \"{r['name']}\" finds nothing in {m}; it no longer protects anything")
    return bad


# ---------------------------------------------------------------- the promised interface

def commands(tree: ast.Module) -> set[str]:
    """`agents show` and the like, read from the lines that declare them: `add("x")`, `y.add_parser("x")`, and loops over names."""
    found, path = set(), {}         # path: variable -> the command it stands for

    def names(arg, loop: dict) -> list[str]:
        return [arg.value] if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else loop.get(getattr(arg, "id", None), [])

    def look(call, loop: dict) -> str | None:
        """Records the command that this call declares and gives its path back."""
        last = None
        for c in (n for n in ast.walk(call) if isinstance(n, ast.Call)):
            on = c.func.value.id if isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name) else None
            kind = c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
            if kind == "add_subparsers":
                last = path.get(on, "")
            elif (kind == "add_parser" or (kind == "add" and on is None)) and c.args:
                for name in names(c.args[0], loop):
                    last = f"{path.get(on, '')} {name}".strip()
                    found.add(last)
        return last

    def body(statements, loop: dict) -> None:
        for n in statements:
            if isinstance(n, ast.For):
                rows = [e.elts if isinstance(e, ast.Tuple) else [e] for e in getattr(n.iter, "elts", [])]
                targets = n.target.elts if isinstance(n.target, ast.Tuple) else [n.target]
                here = {x.id: [r[i].value for r in rows if i < len(r) and isinstance(r[i], ast.Constant)] for i, x in enumerate(targets) if isinstance(x, ast.Name)}
                body(n.body, loop | here)
            elif isinstance(n, (ast.Assign, ast.Expr)):
                command = look(n.value, loop)
                if command is not None and isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
                    path[n.targets[0].id] = command
            elif isinstance(n, ast.If):
                body([*n.body, *n.orelse], loop)
    for f in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("build", "register")):
        path.clear()
        body(f.body, {})
    return found


def interface(t: Tree) -> dict:
    """What people, programs and other modules call: operations with their parameters, MCP tools, commands."""
    operations = {}
    for n in t.tree["api"].body:
        if isinstance(n, ast.FunctionDef) and not n.name.startswith("_") and any("operation" in ast.unparse(d) for d in n.decorator_list):
            a = n.args
            required = len(a.posonlyargs + a.args) - len(a.defaults)
            operations[n.name] = {"required": [x.arg for x in (a.posonlyargs + a.args)[:required]] + [x.arg for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is None],
                                  "optional": {x.arg: ast.unparse(d) for x, d in [*zip((a.posonlyargs + a.args)[required:], a.defaults), *zip(a.kwonlyargs, a.kw_defaults)] if d is not None}}
    tools = sorted({n.name for n in ast.walk(t.tree["gateway"]) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("atlas_")})
    return {"operations": operations, "mcp_tools": tools, "commands": sorted(commands(t.tree["cli"]) | commands(t.tree["cli_schedule"]))}


def check_interface(t: Tree) -> list[str]:
    file = t.repo / "dev" / "interface.json"
    old, new = json.loads(file.read_text(encoding="utf-8")), interface(t)
    how = "If that is meant, say in CHANGELOG.md what to do instead and run `python3 dev/check.py --write-interface`"
    bad = []
    for kind in ("mcp_tools", "commands", "operations"):
        bad += [f"dev/interface.json: {kind} lost {x}. {how}" for x in sorted(set(old[kind]) - set(new[kind]))]
        bad += [f"dev/interface.json: {kind} gained {x}; run `python3 dev/check.py --write-interface`" for x in sorted(set(new[kind]) - set(old[kind]))]
    for name in set(old["operations"]) & set(new["operations"]):
        a, b = old["operations"][name], new["operations"][name]
        gone = {*a["required"], *a["optional"]} - {*b["required"], *b["optional"]}
        moved = [f"{x}={b['optional'][x]}, was {a['optional'][x]}" for x in a["optional"] if b["optional"].get(x, a["optional"][x]) != a["optional"][x]]
        if gone or set(b["required"]) - set(a["required"]):
            bad.append(f"core/atlas_core/api.py: {name} no longer accepts what it did ({', '.join(sorted(gone | set(b['required']) - set(a['required'])))}). {how}")
        elif moved:
            bad.append(f"core/atlas_core/api.py: {name} does something else without this parameter ({', '.join(moved)}). {how}")
        elif a != b:
            bad.append(f"dev/interface.json: {name} has other parameters; run `python3 dev/check.py --write-interface`")
    return bad


# ---------------------------------------------------------------- documents

LINK = re.compile(r"\[[^\]]*\]\(([^)#\s]+)(?:#[^)]*)?\)")
SOURCE = re.compile(r"`((?:core|docs|tests|dev|schemas|defaults|integrations|examples|gui|sandbox|manual|templates|starter)/[\w./-]+)`")
SYMBOL = re.compile(r"`([a-z_]+(?:\.[a-z_]+)?)\.([A-Za-z_]\w*)(?:\(\))?`")


def symbols(t: Tree) -> dict[str, set[str]]:
    out = {}
    for m, tree in t.tree.items():
        names = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        names |= {x.id for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) for x in ast.walk(n) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
        names |= {a.asname or a.name for n in tree.body if isinstance(n, ast.ImportFrom) for a in n.names}
        out[m] = names
    return out


def check_documents(t: Tree) -> list[str]:
    bad, known = [], symbols(t)
    files = [f for f in (*t.repo.glob("*.md"), *(t.repo / "docs").rglob("*.md"), *(t.repo / "dev").rglob("*.md")) if f.is_file()]
    for f in files:
        name, text = f.relative_to(t.repo).as_posix(), f.read_text(encoding="utf-8")
        inside = "development" in f.parts or f.name in ("AGENTS.md", "maintaining.md", "architecture.md", "CONTRIBUTING.md")
        history = f.name == "CHANGELOG.md" or "decisions" in f.parts      # they may name what no longer exists
        for i, line in enumerate(text.splitlines(), 1):
            for target in LINK.findall(line):
                if "://" not in target and not target.startswith("mailto:") and not (f.parent / target).exists():
                    bad.append(f"{name}:{i}: broken link to {target}")
            if history:
                continue
            for target in SOURCE.findall(line):
                if "<" not in target and not (t.repo / target).exists():
                    bad.append(f"{name}:{i}: names {target}, which does not exist")
            if inside:
                for module, symbol in SYMBOL.findall(line):
                    if module in known and symbol != "py" and symbol not in known[module] and f"{module}.{symbol}" not in known:
                        bad.append(f"{name}:{i}: {module} has no {symbol}")
    return bad


# ---------------------------------------------------------------- advice

def advice(t: Tree, rules: dict) -> list[str]:
    a, out = rules["advice"], []
    for m, tree in t.tree.items():
        if (n := t.source[m].count("\n")) > a["module_lines"]:
            out.append(f"{t.where(m)}: {n} lines. Does it still do one thing?")
        for f in ast.walk(tree):
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                size = f.end_lineno - f.lineno + 1
                paths = 1 + sum(isinstance(n, BRANCHES) or (len(n.values) - 1 if isinstance(n, ast.BoolOp) else 0) for n in ast.walk(f))
                if size > a["function_lines"] or paths > a["complexity"]:
                    out.append(f"{t.where(m, f.lineno)}: {f.name} has {size} lines and {paths} paths")
    return out


def run(repo: Path = REPO) -> dict[str, list[str]]:
    t = Tree(repo)
    rules = tomllib.loads((repo / "dev" / "architecture.toml").read_text(encoding="utf-8"))
    return {"structure": check_structure(t, rules), "private names": check_private(t), "optional parts": check_optional(t, rules),
            "packages": check_packages(t, rules), "one owner for each rule": check_owners(t, rules), "interface": check_interface(t),
            "documents": check_documents(t)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--advice", action="store_true", help="also show what is large or complicated; never an error")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write-interface", action="store_true", help="record the present operations, tools and commands as the promised ones")
    a = ap.parse_args(argv)
    if a.write_interface:
        (REPO / "dev" / "interface.json").write_text(json.dumps(interface(Tree(REPO)), indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    found = run()
    hints = advice(Tree(REPO), tomllib.loads((REPO / "dev" / "architecture.toml").read_text(encoding="utf-8"))) if a.advice else []
    if a.json:
        print(json.dumps({"errors": found, "advice": hints}, indent=1))
    else:
        for name, bad in found.items():
            print(f"{'ok     ' if not bad else 'PROBLEM'} {name}")
            for b in bad:
                print(f"        {b}")
        for h in hints:
            print(f"advice  {h}")
    return 1 if any(found.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
