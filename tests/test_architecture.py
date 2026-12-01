"""AST-based architecture guards enforcing CLAUDE.md boundaries (PROTECTED)."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "app/__init__.py",
        "app/domain.py",
        "app/application.py",
        "app/cli.py",
        "app/mcp_server.py",
        "app/web.py",
        "app/telegram_bot.py",
        "app/static/index.html",
        "app/static/app.js",
        "app/static/sw.js",
        "app/static/manifest.webmanifest",
        "app/static/icon.svg",
        "app/adapters/__init__.py",
        "app/adapters/schema.sql",
        "app/adapters/seed.sql",
        "app/adapters/sqlite_repo.py",
        "app/adapters/llm_client.py",
        "app/agent/__init__.py",
        "app/agent/tools.py",
        "app/agent/orchestrator.py",
        "app/agent/prompts.py",
        "app/agent/assistant.py",
        "app/adapters/mcp_client.py",
        "evals/__init__.py",
        "evals/cases.json",
        "evals/run_evals.py",
    }
)

INIT_FILES: frozenset[str] = frozenset(
    {
        "app/__init__.py",
        "app/adapters/__init__.py",
        "app/agent/__init__.py",
        "evals/__init__.py",
    }
)

MAX_NON_EMPTY_PRODUCTION_FILES = 22

DOMAIN_ALLOWED_STDLIB: frozenset[str] = frozenset(
    {"__future__", "dataclasses", "enum", "typing", "datetime"}
)

SQL_START_PATTERN = re.compile(
    r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|PRAGMA)\b",
    re.IGNORECASE,
)


def _iter_tree_files() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for root_name in ("app", "evals"):
        root_dir = REPO_ROOT / root_name
        if not root_dir.exists():
            continue
        for path in sorted(root_dir.rglob("*")):
            if "__pycache__" in path.parts:
                continue
            if path.is_file():
                found.append((path.relative_to(REPO_ROOT).as_posix(), path))
    return found


def _iter_python_files() -> list[tuple[str, Path]]:
    return [(rel, p) for rel, p in _iter_tree_files() if p.suffix == ".py"]


def _module_name_from_rel(rel: str) -> str:
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_imports(file_module: str, is_init: bool, tree: ast.AST) -> list[str]:
    pkg_parts = file_module.split(".") if is_init else file_module.split(".")[:-1]
    imported: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            else:
                up = node.level - 1
                if up > len(pkg_parts):
                    imported.append(f"<invalid-relative:{node.module or ''}>")
                    continue
                prefix = pkg_parts[: len(pkg_parts) - up]
                suffix = node.module.split(".") if node.module else []
                base = ".".join([*prefix, *suffix])

            if base:
                imported.append(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if not base:
                    imported.append(alias.name)
                elif base == "app" or base.startswith("app.") or node.module is None:
                    imported.append(f"{base}.{alias.name}")
    return imported


def _check_module_import_allowed(file_module: str, target: str) -> bool:
    top = target.split(".")[0]
    stdlib_no_sqlite = sys.stdlib_module_names - {"sqlite3"}

    if file_module == "app.domain":
        return top in DOMAIN_ALLOWED_STDLIB

    if file_module == "app.application":
        if target == "app.domain" or target.startswith("app.domain."):
            return True
        return top in stdlib_no_sqlite

    if file_module == "app.agent" or file_module.startswith("app.agent."):
        if target in {"app.agent", "app.application", "app.domain"} or target.startswith(
            ("app.agent.", "app.application.", "app.domain.")
        ):
            return True
        if top == "pydantic":
            return True
        return top in stdlib_no_sqlite

    if file_module == "app.adapters" or file_module.startswith("app.adapters."):
        if target == "app.cli" or target.startswith("app.cli."):
            return False
        if target == "app" or target.startswith("app."):
            return True
        if file_module == "app.adapters.mcp_client" and top == "mcp":
            return True
        if top in {"pydantic", "anthropic"}:
            return True
        return top in sys.stdlib_module_names

    if file_module == "app.mcp_server":
        return True

    if file_module in {"app.cli", "app.web", "app.telegram_bot", "evals"} or file_module.startswith(
        "evals."
    ):
        return top != "mcp"

    return False


def _is_sql_literal_resource_read(node: ast.AST) -> bool:
    """Match importlib.resources style reads of a literal *.sql file."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False

    if node.func.attr == "read_text":
        # importlib.resources.read_text(pkg, "schema.sql")
        if len(node.args) >= 2:
            second = node.args[1]
            if (
                isinstance(second, ast.Constant)
                and isinstance(second.value, str)
                and second.value.endswith(".sql")
            ):
                return True
        # files(...).joinpath("schema.sql").read_text(...)
        receiver = node.func.value
        if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Attribute):
            if receiver.func.attr == "joinpath" and len(receiver.args) == 1:
                arg = receiver.args[0]
                if (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.endswith(".sql")
                ):
                    return True
        # (files(...) / "schema.sql").read_text(...)
        if isinstance(receiver, ast.BinOp) and isinstance(receiver.op, ast.Div):
            right = receiver.right
            if (
                isinstance(right, ast.Constant)
                and isinstance(right.value, str)
                and right.value.endswith(".sql")
            ):
                return True
    return False


def _collect_safe_sql_names(tree: ast.Module) -> set[str]:
    safe_names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name) and (
                (isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
                or _is_sql_literal_resource_read(stmt.value)
            ):
                safe_names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value is not None and (
                (isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
                or _is_sql_literal_resource_read(stmt.value)
            ):
                safe_names.add(stmt.target.id)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and _is_sql_literal_resource_read(node.value):
                safe_names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None and _is_sql_literal_resource_read(node.value):
                safe_names.add(node.target.id)
    return safe_names


@pytest.mark.safety
def test_import_matrix() -> None:
    violations: list[str] = []
    for rel, path in _iter_python_files():
        file_module = _module_name_from_rel(rel)
        is_init = path.name == "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for imp in _resolve_imports(file_module, is_init, tree):
            if not _check_module_import_allowed(file_module, imp):
                violations.append(f"{rel} ({file_module}) -> disallowed import '{imp}'")
    assert not violations, "Import matrix violations:\n" + "\n".join(violations)


@pytest.mark.safety
def test_closed_file_tree() -> None:
    files = _iter_tree_files()
    unexpected = [rel for rel, _ in files if rel not in ALLOWED_FILES]
    assert not unexpected, f"Unexpected files in closed tree: {unexpected}"

    non_empty_inits = [rel for rel, p in files if rel in INIT_FILES and p.read_bytes() != b""]
    assert not non_empty_inits, f"__init__.py files must be empty: {non_empty_inits}"

    non_empty_prod = [rel for rel, p in files if rel not in INIT_FILES and p.stat().st_size > 0]
    assert len(non_empty_prod) <= MAX_NON_EMPTY_PRODUCTION_FILES, (
        f"Too many non-empty production files ({len(non_empty_prod)} > "
        f"{MAX_NON_EMPTY_PRODUCTION_FILES}): {non_empty_prod}"
    )


@pytest.mark.safety
def test_sql_is_parameterized() -> None:
    repo_file = REPO_ROOT / "app/adapters/sqlite_repo.py"
    if not repo_file.exists():
        return

    tree = ast.parse(repo_file.read_text(encoding="utf-8"), filename="app/adapters/sqlite_repo.py")
    assert isinstance(tree, ast.Module)
    safe_names = _collect_safe_sql_names(tree)

    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"execute", "executemany", "executescript"}:
            continue

        if not node.args:
            violations.append(f"line {node.lineno}: {node.func.attr}() called without SQL argument")
            continue

        arg0 = node.args[0]
        is_literal = isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)
        is_safe_name = isinstance(arg0, ast.Name) and arg0.id in safe_names
        is_resource_read = _is_sql_literal_resource_read(arg0)

        if not (is_literal or is_safe_name or is_resource_read):
            violations.append(
                f"line {node.lineno}: non-literal/non-constant SQL in .{node.func.attr}(): "
                f"{ast.dump(arg0)}"
            )

    assert not violations, "Unparameterized or dynamic SQL detected:\n" + "\n".join(violations)


@pytest.mark.safety
def test_no_float_in_money_layers() -> None:
    violations: list[str] = []
    for rel in ("app/domain.py", "app/application.py"):
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "float":
                violations.append(f"{rel}:{node.lineno}: reference to 'float'")
            elif isinstance(node, ast.Constant) and isinstance(node.value, float):
                violations.append(f"{rel}:{node.lineno}: float literal {node.value!r}")
    assert not violations, "Float usage in money layers:\n" + "\n".join(violations)


@pytest.mark.safety
def test_sql_only_in_repo() -> None:
    violations: list[str] = []
    for rel, path in _iter_python_files():
        if rel == "app/adapters/sqlite_repo.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and SQL_START_PATTERN.match(node.value)
            ):
                violations.append(f"{rel}:{node.lineno}: SQL literal {node.value[:40]!r}")
    assert not violations, "SQL string outside sqlite_repo.py:\n" + "\n".join(violations)


@pytest.mark.safety
def test_no_print_outside_entrypoints() -> None:
    allowed = {"app/cli.py", "evals/run_evals.py"}
    violations: list[str] = []
    for rel, path in _iter_python_files():
        if rel in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_print_name = isinstance(func, ast.Name) and func.id == "print"
            is_builtin_print = (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "builtins"
                and func.attr == "print"
            )
            if is_print_name or is_builtin_print:
                violations.append(f"{rel}:{node.lineno}: print() call not allowed")
    assert not violations, "print() outside entrypoints:\n" + "\n".join(violations)


@pytest.mark.safety
def test_architecture_mcp_import_confined() -> None:
    allowed_rel_paths = {"app/mcp_server.py", "app/adapters/mcp_client.py"}
    violations: list[str] = []
    for rel, path in _iter_python_files():
        if rel in allowed_rel_paths:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top == "mcp":
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top = node.module.split(".")[0]
                    if top == "mcp":
                        violations.append(f"{rel}:{node.lineno}: from {node.module} import ...")
    assert not violations, "mcp imported outside allowed modules:\n" + "\n".join(violations)


@pytest.mark.safety
def test_assistant_module_has_no_adapter_or_mcp_imports() -> None:
    """Spec 012.1 Acceptance Test 11: app/agent/assistant.py purity."""
    path = REPO_ROOT / "app" / "agent" / "assistant.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden_modules = {
        "mcp",
        "app.adapters",
        "app.cli",
        "app.mcp_server",
        "sqlite3",
        "anthropic",
        "os",
        "pathlib",
        "subprocess",
        "socket",
    }
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for f in forbidden_modules:
                    if alias.name == f or alias.name.startswith(f + "."):
                        violations.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                for f in forbidden_modules:
                    if node.module == f or node.module.startswith(f + "."):
                        violations.append(f"line {node.lineno}: from {node.module} import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "open":
                violations.append(f"line {node.lineno}: call to open()")
            elif (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "builtins"
                and func.attr == "open"
            ):
                violations.append(f"line {node.lineno}: call to builtins.open()")

    assert not violations, "assistant.py has forbidden imports or calls:\n" + "\n".join(violations)
