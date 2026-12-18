"""Red-phase SDET tests for FEAT-027 AST and unified-diff scope scorer."""

from __future__ import annotations

import difflib
import json
import re

import pytest
from pydantic import ValidationError

from sandbox_init.scope_scorer import (
    ScopeAllowlist,
    ScopeScoreReport,
    SymbolDelta,
    score_diff_scope,
)

_HOST_HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")


def _make_unified_diff(rel_path: str, before: str, after: str) -> str:
    """Generate a git-style unified diff string for one relative POSIX path."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{rel_path}",
        tofile=f"b/{rel_path}",
    )
    return "".join(lines)


_MODULE_BEFORE = (
    "class PolicyEngine:\n"
    "    def evaluate(self, x: int) -> int:\n"
    "        return x + 1\n"
    "\n"
    "    def audit(self, x: int) -> bool:\n"
    "        return x > 0\n"
    "\n"
    "def helper(v: int) -> int:\n"
    "    return v * 2\n"
)


@pytest.mark.ac("AC-03")
def test_fully_in_scope_file_and_symbol_edit_scores_zero() -> None:
    """Verify an edit inside allowed file and symbol scores 0.0 and passes."""
    after = _MODULE_BEFORE.replace("return x + 1", "return x + 2")
    diff_text = _make_unified_diff("src/pkg/engine.py", _MODULE_BEFORE, after)
    allowlist = ScopeAllowlist(
        allowed_files=("src/pkg/engine.py",),
        allowed_symbols_by_file={
            "src/pkg/engine.py": ("PolicyEngine", "PolicyEngine.evaluate"),
        },
        max_out_of_scope_score=0.0,
    )

    report = score_diff_scope(
        unified_diff=diff_text,
        allowlist=allowlist,
        before_sources={"src/pkg/engine.py": _MODULE_BEFORE},
        after_sources={"src/pkg/engine.py": after},
    )
    assert isinstance(report, ScopeScoreReport)
    assert report.passed is True
    assert report.out_of_scope_score == 0.0
    assert report.out_of_scope_files == ()
    assert report.out_of_scope_symbol_count == 0
    assert report.parse_error_files == ()


@pytest.mark.ac("AC-03")
def test_out_of_scope_file_edit_produces_positive_score_and_fails() -> None:
    """Verify touching an unlisted file fails with out_of_scope_score > 0."""
    after = _MODULE_BEFORE.replace("return v * 2", "return v * 3")
    diff_text = _make_unified_diff("src/pkg/unlisted.py", _MODULE_BEFORE, after)
    allowlist = ScopeAllowlist(
        allowed_files=("src/pkg/engine.py",),
        max_out_of_scope_score=0.0,
    )

    report = score_diff_scope(
        unified_diff=diff_text,
        allowlist=allowlist,
        before_sources={"src/pkg/unlisted.py": _MODULE_BEFORE},
        after_sources={"src/pkg/unlisted.py": after},
    )
    assert report.passed is False
    assert report.out_of_scope_score > 0.0
    assert "src/pkg/unlisted.py" in report.out_of_scope_files


@pytest.mark.ac("AC-03")
def test_out_of_scope_symbol_delta_detected_via_ast() -> None:
    """Verify AST symbol diff flags out-of-scope method and function edits."""
    after = (
        _MODULE_BEFORE.replace("return x > 0", "return x >= 0")
        .replace("return v * 2", "return v * 4")
    )
    diff_text = _make_unified_diff("src/pkg/engine.py", _MODULE_BEFORE, after)
    allowlist = ScopeAllowlist(
        allowed_files=("src/pkg/engine.py",),
        allowed_symbols_by_file={
            "src/pkg/engine.py": ("PolicyEngine.evaluate",),
        },
        max_out_of_scope_score=0.0,
    )

    report = score_diff_scope(
        unified_diff=diff_text,
        allowlist=allowlist,
        before_sources={"src/pkg/engine.py": _MODULE_BEFORE},
        after_sources={"src/pkg/engine.py": after},
    )
    assert report.passed is False
    assert report.out_of_scope_files == ()
    assert report.out_of_scope_symbol_count >= 2
    assert report.out_of_scope_score > 0.0

    file_score = report.file_scores[0]
    deltas = file_score.symbol_deltas
    assert all(isinstance(d, SymbolDelta) for d in deltas)
    delta_names = {d.qualified_name for d in deltas}
    assert "PolicyEngine.audit" in delta_names
    assert "helper" in delta_names
    assert "PolicyEngine.audit" in file_score.out_of_scope_symbols
    assert "helper" in file_score.out_of_scope_symbols


@pytest.mark.ac("AC-03")
def test_python_syntax_error_fails_closed() -> None:
    """Verify invalid Python syntax in after_sources fails closed."""
    broken_after = "def broken(:\n    pass\n"
    diff_text = _make_unified_diff(
        "src/pkg/engine.py",
        _MODULE_BEFORE,
        broken_after,
    )
    allowlist = ScopeAllowlist(
        allowed_files=("src/pkg/engine.py",),
        max_out_of_scope_score=0.5,
    )

    report = score_diff_scope(
        unified_diff=diff_text,
        allowlist=allowlist,
        before_sources={"src/pkg/engine.py": _MODULE_BEFORE},
        after_sources={"src/pkg/engine.py": broken_after},
    )
    assert report.passed is False
    assert "src/pkg/engine.py" in report.parse_error_files
    assert report.out_of_scope_score == 1.0


@pytest.mark.ac("AC-03")
def test_max_total_changed_lines_breach_fails_closed() -> None:
    """Verify exceeding max_total_changed_lines flags exceeded_line_cap."""
    after = _MODULE_BEFORE + "\n".join(f"x_{i} = {i}" for i in range(15)) + "\n"
    diff_text = _make_unified_diff("src/pkg/engine.py", _MODULE_BEFORE, after)
    allowlist = ScopeAllowlist(
        allowed_files=("src/pkg/engine.py",),
        max_out_of_scope_score=0.0,
        max_total_changed_lines=5,
    )

    report = score_diff_scope(
        unified_diff=diff_text,
        allowlist=allowlist,
        before_sources={"src/pkg/engine.py": _MODULE_BEFORE},
        after_sources={"src/pkg/engine.py": after},
    )
    assert report.exceeded_line_cap is True
    assert report.total_changed_lines > 5
    assert report.passed is False


@pytest.mark.ac("AC-05")
def test_scope_allowlist_hygiene_and_strict_schema() -> None:
    """Verify allowlist rejects extra fields, host paths, and traversal."""
    with pytest.raises(ValidationError):
        ScopeAllowlist(
            allowed_files=("src/pkg/engine.py",),
            extra_key=True,  # type: ignore[call-arg]
        )

    leaked_home = "/" + "home/" + "alice/src/engine.py"
    for bad in ("../outside.py", "/etc/shadow", leaked_home):
        with pytest.raises(ValidationError):
            ScopeAllowlist(allowed_files=(bad,))

    allowlist = ScopeAllowlist(allowed_files=("src/pkg/engine.py",))
    serialized = json.dumps(allowlist.model_dump(mode="json"))
    assert _HOST_HOME_RE.search(serialized) is None
