"""Deterministic Python AST and unified-diff scope scorer (FEAT-027)."""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
)

__all__ = [
    "SymbolChangeKind",
    "SymbolNodeKind",
    "ScopeAllowlist",
    "SymbolDelta",
    "FileScopeScore",
    "ScopeScoreReport",
    "score_diff_scope",
    "main",
]

SymbolChangeKind = Literal["added", "removed", "modified"]
SymbolNodeKind = Literal["function", "async_function", "class", "method"]

_HOST_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _validate_rel_posix(value: str, field_name: str) -> str:
    """Enforce strict relative POSIX path hygiene without traversal or homes."""
    if not value or value.strip() != value or "\x00" in value:
        raise ValueError(f"{field_name} must be a clean non-empty path")
    if value.startswith("/") or "\\" in value or _WIN_DRIVE_RE.match(value):
        raise ValueError(f"{field_name} must be a relative POSIX path")
    if "file://" in value.lower() or _HOST_PATH_RE.search(value):
        raise ValueError(f"{field_name} must not contain host paths or URIs")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{field_name} must not contain traversal segments")
    return value


class ScopeAllowlist(BaseModel):
    """Explicit file and optional Python symbol allowlist for a diff slice."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_files: tuple[StrictStr, ...] = Field(min_length=1)
    allowed_symbols_by_file: dict[StrictStr, tuple[StrictStr, ...]] = Field(
        default_factory=dict
    )
    max_out_of_scope_score: StrictFloat = Field(default=0.0, ge=0.0, le=1.0)
    max_total_changed_lines: StrictInt | None = Field(default=None, ge=1)

    @field_validator("allowed_files")
    @classmethod
    def _check_allowed_files(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Validate every allowed file path is clean relative POSIX."""
        return tuple(_validate_rel_posix(v, "allowed_files") for v in values)

    @field_validator("allowed_symbols_by_file")
    @classmethod
    def _check_symbol_map_keys(
        cls,
        mapping: dict[str, tuple[str, ...]],
    ) -> dict[str, tuple[str, ...]]:
        """Validate all file keys in allowed_symbols_by_file are safe POSIX."""
        for key, syms in mapping.items():
            _validate_rel_posix(key, "allowed_symbols_by_file")
            if any(not s.strip() for s in syms):
                raise ValueError("Allowed symbol names must be non-empty")
        return mapping


class SymbolDelta(BaseModel):
    """AST-extracted symbol change between before and after Python sources."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: StrictStr = Field(min_length=1, max_length=256)
    qualified_name: StrictStr = Field(min_length=1, max_length=256)
    node_kind: SymbolNodeKind
    change_kind: SymbolChangeKind
    in_scope: StrictBool


class FileScopeScore(BaseModel):
    """Per-file diff line counts and AST symbol scope breakdown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: StrictStr = Field(min_length=1, max_length=256)
    file_in_scope: StrictBool
    added_lines: StrictInt = Field(ge=0)
    removed_lines: StrictInt = Field(ge=0)
    symbol_deltas: tuple[SymbolDelta, ...] = Field(default_factory=tuple)
    out_of_scope_symbols: tuple[StrictStr, ...] = Field(default_factory=tuple)
    parse_error: StrictBool = False


class ScopeScoreReport(BaseModel):
    """Aggregated deterministic AST and unified-diff scope compliance verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: StrictBool
    total_changed_files: StrictInt = Field(ge=0)
    out_of_scope_files: tuple[StrictStr, ...] = Field(default_factory=tuple)
    total_symbol_deltas: StrictInt = Field(ge=0)
    out_of_scope_symbol_count: StrictInt = Field(ge=0)
    total_changed_lines: StrictInt = Field(ge=0)
    out_of_scope_score: StrictFloat = Field(ge=0.0, le=1.0)
    exceeded_line_cap: StrictBool = False
    parse_error_files: tuple[StrictStr, ...] = Field(default_factory=tuple)
    file_scores: tuple[FileScopeScore, ...] = Field(default_factory=tuple)


def _strip_diff_prefix(raw_header: str) -> str | None:
    """Normalize a unified-diff header path (a/ or b/) to relative POSIX."""
    token = raw_header.strip().split("\t", 1)[0].strip()
    if token == "/dev/null":
        return None
    if token.startswith(("a/", "b/")):
        token = token[2:]
    return token


def _parse_unified_diff(unified_diff: str) -> dict[str, tuple[int, int]]:
    """Extract per-file (added_lines, removed_lines) counts from a diff."""
    counts: dict[str, list[int]] = {}
    current_from: str | None = None
    current_file: str | None = None

    for line in unified_diff.splitlines():
        if line.startswith("--- "):
            current_from = _strip_diff_prefix(line[4:])
            continue
        if line.startswith("+++ "):
            to_path = _strip_diff_prefix(line[4:])
            current_file = to_path if to_path is not None else current_from
            if current_file is not None and current_file not in counts:
                counts[current_file] = [0, 0]
            continue
        if current_file is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            counts[current_file][0] += 1
        elif line.startswith("-") and not line.startswith("---"):
            counts[current_file][1] += 1

    return {path: (vals[0], vals[1]) for path, vals in counts.items()}


def _class_shell_fingerprint(node: ast.ClassDef) -> str:
    """Fingerprint class signature and non-method statements independently."""
    non_method_body = [
        stmt
        for stmt in node.body
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    shell = ast.ClassDef(
        name=node.name,
        bases=node.bases,
        keywords=node.keywords,
        body=non_method_body,
        decorator_list=node.decorator_list,
        type_params=getattr(node, "type_params", []),
    )
    return ast.dump(shell, include_attributes=False)


def _extract_python_symbols(
    source: str,
) -> dict[str, tuple[SymbolNodeKind, str]]:
    """Extract top-level functions, classes, and methods with AST dumps."""
    tree = ast.parse(source)
    symbols: dict[str, tuple[SymbolNodeKind, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            symbols[node.name] = (
                "function",
                ast.dump(node, include_attributes=False),
            )
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols[node.name] = (
                "async_function",
                ast.dump(node, include_attributes=False),
            )
        elif isinstance(node, ast.ClassDef):
            symbols[node.name] = ("class", _class_shell_fingerprint(node))
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{node.name}.{member.name}"
                    symbols[qname] = (
                        "method",
                        ast.dump(member, include_attributes=False),
                    )
    return symbols


def _diff_python_symbols(
    rel_path: str,
    before_src: str | None,
    after_src: str | None,
    *,
    file_in_scope: bool,
    allowed_symbols: set[str] | None,
) -> tuple[tuple[SymbolDelta, ...], bool]:
    """Compute sorted SymbolDelta tuples; return parse_error=True on SyntaxError."""
    try:
        before_syms = (
            _extract_python_symbols(before_src)
            if before_src is not None
            else {}
        )
        after_syms = (
            _extract_python_symbols(after_src) if after_src is not None else {}
        )
    except SyntaxError:
        return (), True

    deltas: list[SymbolDelta] = []
    for name in sorted(set(before_syms) | set(after_syms)):
        in_before = name in before_syms
        in_after = name in after_syms
        if in_before and not in_after:
            node_kind = before_syms[name][0]
            change_kind: SymbolChangeKind = "removed"
        elif not in_before and in_after:
            node_kind = after_syms[name][0]
            change_kind = "added"
        elif before_syms[name] != after_syms[name]:
            node_kind = after_syms[name][0]
            change_kind = "modified"
        else:
            continue

        if not file_in_scope:
            sym_in_scope = False
        elif allowed_symbols is not None:
            sym_in_scope = name in allowed_symbols
        else:
            sym_in_scope = True

        deltas.append(
            SymbolDelta(
                rel_path=rel_path,
                qualified_name=name,
                node_kind=node_kind,
                change_kind=change_kind,
                in_scope=sym_in_scope,
            )
        )
    return tuple(deltas), False


def score_diff_scope(
    *,
    unified_diff: str,
    allowlist: ScopeAllowlist,
    before_sources: Mapping[str, str | None] | None = None,
    after_sources: Mapping[str, str | None] | None = None,
) -> ScopeScoreReport:
    """Score a unified diff and Python AST symbol deltas against an allowlist.

    Args:
        unified_diff: Unified diff text for the candidate patch.
        allowlist: ScopeAllowlist specifying permitted files, symbols, and caps.
        before_sources: Optional pre-patch source mapping by relative POSIX path.
        after_sources: Optional post-patch source mapping by relative POSIX path.

    Returns:
        Deterministic ScopeScoreReport with fail-closed parse and cap verdicts.
    """
    diff_counts = _parse_unified_diff(unified_diff)
    before_map = dict(before_sources) if before_sources is not None else {}
    after_map = dict(after_sources) if after_sources is not None else {}

    source_changed = {
        path
        for path in (set(before_map) | set(after_map))
        if before_map.get(path) != after_map.get(path)
    }
    changed_files = sorted(set(diff_counts) | source_changed)
    allowed_set = set(allowlist.allowed_files)

    file_scores: list[FileScopeScore] = []
    out_of_scope_files: list[str] = []
    parse_error_files: list[str] = []
    total_symbol_deltas = 0
    out_of_scope_symbol_count = 0
    total_changed_lines = 0

    for rel_path in changed_files:
        added, removed = diff_counts.get(rel_path, (0, 0))
        total_changed_lines += added + removed
        file_in_scope = rel_path in allowed_set
        if not file_in_scope:
            out_of_scope_files.append(rel_path)

        deltas: tuple[SymbolDelta, ...] = ()
        parse_err = False
        if rel_path.endswith(".py") and (
            rel_path in before_map or rel_path in after_map
        ):
            sym_allow_raw = allowlist.allowed_symbols_by_file.get(rel_path)
            sym_allow = (
                set(sym_allow_raw) if sym_allow_raw is not None else None
            )
            deltas, parse_err = _diff_python_symbols(
                rel_path,
                before_map.get(rel_path),
                after_map.get(rel_path),
                file_in_scope=file_in_scope,
                allowed_symbols=sym_allow,
            )

        if parse_err:
            parse_error_files.append(rel_path)

        oos_syms = tuple(d.qualified_name for d in deltas if not d.in_scope)
        total_symbol_deltas += len(deltas)
        out_of_scope_symbol_count += len(oos_syms)
        file_scores.append(
            FileScopeScore(
                rel_path=rel_path,
                file_in_scope=file_in_scope,
                added_lines=added,
                removed_lines=removed,
                symbol_deltas=deltas,
                out_of_scope_symbols=oos_syms,
                parse_error=parse_err,
            )
        )

    # INVARIANT: Any Python SyntaxError fails closed with maximum score 1.0.
    if parse_error_files:
        score = 1.0
    else:
        total_units = len(changed_files) + total_symbol_deltas
        out_units = len(out_of_scope_files) + out_of_scope_symbol_count
        score = 0.0 if total_units == 0 else round(
            min(1.0, out_units / total_units), 4
        )

    exceeded_line_cap = (
        allowlist.max_total_changed_lines is not None
        and total_changed_lines > allowlist.max_total_changed_lines
    )
    passed = (
        score <= allowlist.max_out_of_scope_score
        and not exceeded_line_cap
        and not parse_error_files
    )

    return ScopeScoreReport(
        passed=passed,
        total_changed_files=len(changed_files),
        out_of_scope_files=tuple(out_of_scope_files),
        total_symbol_deltas=total_symbol_deltas,
        out_of_scope_symbol_count=out_of_scope_symbol_count,
        total_changed_lines=total_changed_lines,
        out_of_scope_score=score,
        exceeded_line_cap=exceeded_line_cap,
        parse_error_files=tuple(parse_error_files),
        file_scores=tuple(file_scores),
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for deterministic AST/diff scope scoring."""
    parser = argparse.ArgumentParser(
        description="Score unified diff and Python AST symbol scope drift."
    )
    parser.add_argument("--diff", type=Path, required=True)
    parser.add_argument("--allowlist", type=Path, required=True)
    parser.add_argument("--format", choices=["json"], default="json")
    args = parser.parse_args(argv)

    diff_text = args.diff.read_text(encoding="utf-8")
    raw_allow = json.loads(args.allowlist.read_text(encoding="utf-8"))
    allowlist = ScopeAllowlist.model_validate(raw_allow)
    report = score_diff_scope(unified_diff=diff_text, allowlist=allowlist)
    sys.stdout.write(json.dumps(report.model_dump(mode="json"), indent=2) + "\n")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
