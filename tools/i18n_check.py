#!/usr/bin/env python3
"""사용자에게 보일 수 있는 번역되지 않은 한글 문자열을 찾는다."""

from __future__ import annotations

import ast
import re
import sys
import tokenize
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {"abtest.py", "appicon.py", "selftest.py", "transcribe_worker_fw.py"}
HANGUL = re.compile(r"[가-힣]")


def _is_docstring(node: ast.AST, parent: dict[ast.AST, ast.AST]) -> bool:
    p = parent.get(node)
    if not isinstance(p, ast.Expr):
        return False
    owner = parent.get(p)
    return isinstance(owner, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and owner.body[0] is p


def _inside_exempt_call(node: ast.AST, parent: dict[ast.AST, ast.AST]) -> bool:
    child = node
    cur = parent.get(child)
    while cur is not None:
        if isinstance(cur, ast.Call):
            func = cur.func
            is_t = isinstance(func, ast.Name) and func.id == "t"
            is_i18n_t = (
                isinstance(func, ast.Attribute) and func.attr == "t"
                and isinstance(func.value, ast.Name) and func.value.id == "i18n"
            )
            if (is_t or is_i18n_t) and cur.args and (child is cur.args[0] or _contains(cur.args[0], node)):
                return True
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id in ("log", "logging"):
                return True
        child, cur = cur, parent.get(cur)
    return False


def _contains(root: ast.AST, wanted: ast.AST) -> bool:
    return any(n is wanted for n in ast.walk(root))


def check_source(source: str, filename: str = "<string>") -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=filename)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    keep_lines = {
        tok.start[0] for tok in tokenize.generate_tokens(StringIO(source).readline)
        if tok.type == tokenize.COMMENT and tok.string.strip() == "# i18n: keep"
    }
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or not HANGUL.search(node.value):
            continue
        if node.lineno in keep_lines or _is_docstring(node, parent) or _inside_exempt_call(node, parent):
            continue
        found.append((node.lineno, node.value.replace("\n", "\\n")))
    return sorted(found)


def default_files() -> list[Path]:
    files = [ROOT / "app.py"]
    files.extend(
        p for p in sorted((ROOT / "meetrec").glob("*.py"))
        if p.name not in EXCLUDED and not p.name.startswith("win")
    )
    return files


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    files = [Path(p) for p in args] if args else default_files()
    any_found = False
    for path in files:
        source = path.read_text(encoding="utf-8")
        for line, text in check_source(source, str(path)):
            try:
                shown = path.relative_to(ROOT)
            except ValueError:
                shown = path
            print(f"{shown}:{line}: {text}")
            any_found = True
    return int(any_found)


if __name__ == "__main__":
    raise SystemExit(main())
