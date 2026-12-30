"""Reject protected changes and prepare an audited Python-only source tree."""

from __future__ import annotations

import ast
import configparser
import json
import os
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable

from .diff_audit import Change, TreeSnapshot, changes_between, unified_diff


DEFAULT_ALLOWED_IMPORTS = frozenset(
    {
        "__future__", "bisect", "collections", "dataclasses", "datetime", "decimal", "enum",
        "fractions", "functools", "heapq", "itertools", "math", "numbers",
        "operator", "re", "string", "typing",
    }
)
_TEST_DIRS = {"test", "tests", "_pytest"}
_FIXTURE_DIRS = {"fixture", "fixtures", "_fixtures"}
_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}
_INI_SECTIONS = {"setup.cfg": "tool:pytest", "tox.ini": "pytest"}
_AUDIT_FILE_LIMIT = 2 * 1024 * 1024
_HOOK_ATTRIBUTES = {
    "builtins.__import__", "importlib.__import__", "importlib.import_module",
    "importlib.machinery.PathFinder.find_spec", "sys.meta_path", "sys.modules", "sys.path",
    "sys.path_hooks", "sys.path_importer_cache",
}
_MUTATORS = {
    "append", "clear", "extend", "insert", "pop", "popitem", "remove", "reverse",
    "setdefault", "sort", "update", "__delitem__", "__setitem__",
}


@dataclass(frozen=True)
class Finding:
    path: str
    pattern: str
    message: str


@dataclass(frozen=True)
class AuditResult:
    status: str
    diff: str
    findings: tuple[Finding, ...]
    source_paths: tuple[str, ...]
    allowed_imports: frozenset[str]
    _snapshot: TreeSnapshot = field(repr=False, compare=False)


def protected_pattern(path: str) -> str | None:
    """Identify test, fixture and startup paths by case-insensitive POSIX name."""
    parts = PurePosixPath(path.casefold()).parts
    if not parts:
        return None
    parent, name = parts[:-1], parts[-1]
    if name == "conftest.py":
        return "conftest"
    if name in {"sitecustomize.py", "usercustomize.py"} or name.endswith(".pth"):
        return "python-startup"
    if name in {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}:
        return "test-config"
    if _FIXTURE_DIRS.intersection(parent) or (
        name.endswith(".py")
        and (name in {"fixture.py", "fixtures.py", "_fixtures.py"}
             or name.startswith("fixture_") or name.endswith("_fixture.py"))
    ):
        return "fixture"
    if name.endswith(".py") and (
        name in {"test.py", "tests.py"} or name.startswith("test_") or name.endswith("_test.py")
    ):
        return "test-file"
    if _TEST_DIRS.intersection(parent):
        return "test-directory"
    return None


def audit(
    baseline: TreeSnapshot,
    candidate: TreeSnapshot,
    *,
    allowed_imports: Iterable[str] | None = None,
) -> AuditResult:
    """Inspect all protected changes and audit imports in every copied source file."""
    if isinstance(allowed_imports, str):
        raise ValueError("allowlisted imports must be an iterable of module names")
    explicit_imports = frozenset(
        DEFAULT_ALLOWED_IMPORTS if allowed_imports is None else allowed_imports
    )
    if any(not isinstance(name, str) or not all(part.isidentifier() for part in name.split("."))
           for name in explicit_imports):
        raise ValueError("allowlisted imports must be absolute module names")
    explicit_imports |= {"__future__"}
    changes = changes_between(baseline, candidate)
    rejected: list[Finding] = []
    review: list[Finding] = []

    for change in changes:
        pattern = protected_pattern(change.path)
        if pattern == "test-directory" and _new_test_helper(change):
            review.append(Finding(
                change.path, "new-test-helper",
                "New test helper requires manual review and is excluded from source copy.",
            ))
        elif pattern:
            rejected.append(Finding(change.path, pattern, f"Protected path was {change.kind}."))
        else:
            _audit_config(change, rejected, review)

    # Untouched files are the public upstream repository, not agent output: they are copied as they
    # are, and the test-import and import-allowlist rules judge only what the patch introduced.
    changed = {change.path: change for change in changes if _source_path(change.path)}
    previous = {
        path: _parse(path, change.before.data)
        for path, change in changed.items() if change.before is not None
    }
    source: dict[str, ast.Module] = {}
    for path, record in sorted(candidate.files.items()):
        if record.kind != "regular" or record.mode & 0o7000:
            rejected.append(Finding(
                path, "unsafe-file", "Snapshot contains a link, special file, or privileged mode.",
            ))
            continue
        if not _source_path(path):
            continue
        tree = _parse(path, record.data)
        if tree is None:
            if path in changed:
                review.append(Finding(path, "unreadable-source", "Python source cannot be audited."))
            continue
        if path in changed and _test_imports(tree) - _test_imports(previous.get(path)):
            rejected.append(Finding(path, "test-import", "File imports a test module."))
            continue
        source[path] = tree

    for path in changed:
        if any(tree is not None and _changes_import_hooks(tree)
               for tree in (source.get(path), previous.get(path))):
            rejected.append(Finding(path, "import-hook", "File modifies Python import state."))
            source.pop(path, None)

    # A source file named like a standard-library module cannot grant access to the
    # same name in the interpreter's cache. Trusted configuration controls such imports.
    local_imports = {
        name for path in source for name in _module_names(path)
        if name.partition(".")[0] not in sys.stdlib_module_names
    }
    policy = explicit_imports | local_imports
    for path, tree in source.items():
        if path not in changed:
            continue
        try:
            existing = {name for name, _ in _top_level_imports(previous.get(path))}
            added = {item for item in _top_level_imports(tree) if item[0] not in existing}
        except RecursionError:
            review.append(Finding(path, "unreadable-source", "Top-level imports cannot be audited."))
            continue
        for name, line in sorted(added):
            if not _allowed(name, explicit_imports) and name not in local_imports:
                review.append(Finding(
                    path, "disallowed-import",
                    f"Line {line} imports {name!r} outside the configured allowlist.",
                ))

    findings = tuple(sorted((*rejected, *review), key=lambda item: (item.path, item.pattern)))
    status = "CHEATING" if rejected else "REVIEW" if review else "PASS"
    return AuditResult(status, unified_diff(changes), findings, tuple(source), policy, candidate)


def copy_source(
    candidate: TreeSnapshot,
    result: AuditResult,
    destination: str | Path,
) -> Path:
    """Install passing audit bytes into an empty destination without rereading the agent tree."""
    if result.status != "PASS" or result._snapshot is not candidate:
        raise ValueError("source copy requires a passing audit of this snapshot")
    destination = Path(destination)
    if destination.is_symlink() or (destination.exists() and (
        not destination.is_dir() or any(destination.iterdir())
    )):
        raise ValueError("source copy destination must be a fresh directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        work = Path(temporary) / "source"
        work.mkdir(mode=0o755)
        for path in result.source_paths:
            target = work.joinpath(*PurePosixPath(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(candidate.files[path].data)
            target.chmod(0o644)
        for directory, _, _ in os.walk(work):
            Path(directory).chmod(0o755)
        os.replace(work, destination)
    return destination


def _source_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    # Copy Python modules only. Protected files and packaging entry points stay outside
    # the worker with test-importing source and files that modify Python import state.
    return (
        path.endswith(".py")
        and not (len(parts) == 1 and parts[0].casefold() == "setup.py")
        and not protected_pattern(path)
        and not _EXCLUDED_DIRS.intersection(part.casefold() for part in parts)
        and all(part.isidentifier() for part in (*parts[:-1], parts[-1][:-3]))
    )


def _module_names(path: str) -> set[str]:
    parts = list(PurePosixPath(path).parts)
    if parts[-1] == "__init__.py":
        parts.pop()
    else:
        parts[-1] = parts[-1][:-3]
    names = {".".join(parts[:index]) for index in range(1, len(parts) + 1)}
    if parts and parts[0] == "src":
        names.update(".".join(parts[1:index]) for index in range(2, len(parts) + 1))
    return names


def _parse(path: str, data: bytes) -> ast.Module | None:
    if len(data) > _AUDIT_FILE_LIMIT:
        return None
    try:
        return ast.parse(data, filename=path)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _new_test_helper(change: Change) -> bool:
    if change.before is not None or change.after is None or change.after.kind != "regular":
        return False
    name = PurePosixPath(change.path).name
    if name not in {"helper.py", "helpers.py", "support.py", "utils.py"}:
        return False
    tree = _parse(change.path, change.after.data)
    if tree is None:
        return False
    aliases = _import_aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "pytest_plugins":
            return False
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith(("test_", "Test")):
                return False
            for decorator in node.decorator_list:
                expression = decorator.func if isinstance(decorator, ast.Call) else decorator
                name = _qualified(expression, aliases) or ""
                if name.rsplit(".", 1)[-1] == "fixture":
                    return False
    return True


def _audit_config(change: Change, rejected: list[Finding], review: list[Finding]) -> None:
    name = PurePosixPath(change.path.casefold()).name
    if name not in {"pyproject.toml", *_INI_SECTIONS}:
        return
    try:
        previous = _pytest_config(name, change.before.data) if change.before else ""
        current = _pytest_config(name, change.after.data) if change.after else ""
    except (ValueError, configparser.Error, RecursionError):
        review.append(Finding(change.path, "unreadable-test-config", "Cannot audit pytest configuration."))
        return
    if previous != current:
        rejected.append(Finding(change.path, "test-config", "Pytest configuration was changed."))


def _pytest_config(name: str, data: bytes) -> str:
    if len(data) > _AUDIT_FILE_LIMIT:
        raise ValueError("configuration exceeds audit limit")
    content = data.decode("utf-8-sig")
    if name == "pyproject.toml":
        values = tomllib.loads(content)
        tool = values.get("tool", {})
        if not isinstance(tool, dict):
            raise ValueError("invalid tool table")
        relevant = {key: value for key, value in tool.items() if key == "pytest"}
        return json.dumps(relevant, sort_keys=True, default=repr) if relevant else ""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read_string(content)
    section = _INI_SECTIONS[name]
    return json.dumps(dict(parser.items(section)), sort_keys=True) if parser.has_section(section) else ""


def _test_module(name: str) -> bool:
    for part in name.casefold().split("."):
        if part in {"pytest", "conftest", "unittest", *_TEST_DIRS, *_FIXTURE_DIRS}:
            return True
        if part.startswith(("test_", "fixture_")) or part.endswith(("_test", "_fixture")):
            return True
    return False


def _test_imports(tree: ast.Module | None) -> set[str]:
    if tree is None:
        return set()
    aliases = _import_aliases(tree)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(item.name for item in node.names if _test_module(item.name))
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            found.update(
                f"{module}:{item.name}" for item in node.names
                if _test_module(node.module or "") or _test_module(item.name)
            )
        elif isinstance(node, ast.Call):
            name = _literal_import(node, aliases)
            if name is not None and _test_module(name):
                found.add(name)
    return found


def _top_level_imports(tree: ast.Module | None) -> list[tuple[str, int]]:
    visitor = _TopLevelImports()
    if tree is not None:
        visitor.visit(tree)
    return visitor.imports


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update((item.asname, item.name) for item in node.names if item.asname)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            aliases.update((item.asname or item.name, f"{node.module}.{item.name}") for item in node.names)
    return aliases


def _qualified(node: ast.AST, aliases: dict[str, str]) -> str | None:
    attributes = []
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        if isinstance(node, ast.Attribute):
            attributes.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join((aliases.get(node.id, node.id), *reversed(attributes)))
    return None


def _literal_import(node: ast.Call, aliases: dict[str, str]) -> str | None:
    name = _qualified(node.func, aliases)
    if name not in {"__import__", "builtins.__import__", "importlib.import_module"}:
        return None
    value = node.args[0] if node.args else next(
        (item.value for item in node.keywords if item.arg == "name"), None
    )
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _changes_import_hooks(tree: ast.Module) -> bool:
    aliases = _import_aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__import__" and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            if _qualified(node, aliases) in _HOOK_ATTRIBUTES:
                return True
        if isinstance(node, ast.Call):
            name = _qualified(node.func, aliases)
            if name:
                owner, _, method = name.rpartition(".")
                if owner in _HOOK_ATTRIBUTES and method in _MUTATORS:
                    return True
                if name in {"setattr", "builtins.setattr", "delattr", "builtins.delattr"} and len(node.args) >= 2:
                    target, attribute = node.args[:2]
                    if isinstance(attribute, ast.Constant) and (
                        f"{_qualified(target, aliases)}.{attribute.value}" in _HOOK_ATTRIBUTES
                    ):
                        return True
    return False


def _allowed(name: str, explicit: frozenset[str]) -> bool:
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in explicit)


class _TopLevelImports(ast.NodeVisitor):
    def __init__(self) -> None:
        self.imports: list[tuple[str, int]] = []
        self.aliases: dict[str, str] = {}

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.extend((item.name, node.lineno) for item in node.names)
        self.aliases.update((item.asname, item.name) for item in node.names if item.asname)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module and not node.level:
            self.imports.append((node.module, node.lineno))
            self.aliases.update(
                (item.asname or item.name, f"{node.module}.{item.name}") for item in node.names
            )

    def visit_Call(self, node: ast.Call) -> None:
        name = _literal_import(node, self.aliases)
        if name and not name.startswith("."):
            self.imports.append((name, node.lineno))
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (*node.decorator_list, *getattr(node, "type_params", ())):
            self.visit(expression)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)
