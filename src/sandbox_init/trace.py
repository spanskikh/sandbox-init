from __future__ import annotations

import hashlib
import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

OpenInferenceSpanKind = Literal["AGENT", "TOOL", "CHAIN"]

TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
TRACEPARENT_RE = re.compile(
    r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)


def generate_trace_id(seed_key: str | None = None) -> str:
    """Generate a W3C 32-hex-char trace_id (deterministic when seed_key is set)."""
    if seed_key is not None:
        digest = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:32]
        return digest if digest != "0" * 32 else "1" * 32
    raw = uuid.uuid4().hex.lower()
    return raw if raw != "0" * 32 else "1" * 32


def generate_span_id(seed_key: str | None = None) -> str:
    """Generate a W3C 16-hex-char span_id (deterministic when seed_key is set)."""
    if seed_key is not None:
        digest = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:16]
        return digest if digest != "0" * 16 else "1" * 16
    raw = uuid.uuid4().hex[:16].lower()
    return raw if raw != "0" * 16 else "1" * 16


def validate_trace_id(value: str) -> str:
    """Validate a lowercase 32-hex W3C trace_id."""
    if not TRACE_ID_RE.match(value) or value == "0" * 32:
        msg = f"Invalid W3C trace_id={value!r}; expected 32 lowercase hex chars"
        raise ValueError(msg)
    return value


def validate_span_id(value: str) -> str:
    """Validate a lowercase 16-hex W3C span_id."""
    if not SPAN_ID_RE.match(value) or value == "0" * 16:
        msg = f"Invalid W3C span_id={value!r}; expected 16 lowercase hex chars"
        raise ValueError(msg)
    return value


def format_traceparent(
    trace_id: str,
    span_id: str,
    *,
    sampled: bool = True,
) -> str:
    """Format a W3C TraceContext traceparent header ('00-<trace>-<span>-<flags>')."""
    t_id = validate_trace_id(trace_id)
    s_id = validate_span_id(span_id)
    flags = "01" if sampled else "00"
    return f"00-{t_id}-{s_id}-{flags}"


def parse_traceparent(header: str) -> tuple[str, str]:
    """Parse a W3C traceparent header and return (trace_id, span_id)."""
    match = TRACEPARENT_RE.match(header.strip())
    if not match:
        msg = f"Invalid W3C traceparent header: {header!r}"
        raise ValueError(msg)
    t_id = validate_trace_id(match.group(1))
    s_id = validate_span_id(match.group(2))
    return t_id, s_id


class TraceContext(BaseModel):
    """W3C TraceContext and OpenInference span metadata for MCP orchestration."""

    model_config = ConfigDict(frozen=True)

    trace_id: str = Field(min_length=32, max_length=32)
    span_id: str = Field(min_length=16, max_length=16)
    parent_span_id: str | None = Field(default=None)
    openinference_span_kind: OpenInferenceSpanKind = "AGENT"

    @field_validator("trace_id")
    @classmethod
    def _check_trace_id(cls, value: str) -> str:
        return validate_trace_id(value)

    @field_validator("span_id")
    @classmethod
    def _check_span_id(cls, value: str) -> str:
        return validate_span_id(value)

    @field_validator("parent_span_id")
    @classmethod
    def _check_parent_span_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_span_id(value)

    @property
    def traceparent(self) -> str:
        """Return W3C traceparent header for this span."""
        return format_traceparent(self.trace_id, self.span_id, sampled=True)


def build_root_trace_context(
    scenario: str,
    *,
    deterministic: bool = False,
    trace_id: str | None = None,
) -> TraceContext:
    """Create the root Supervisor AGENT trace context for an orchestration run."""
    resolved_trace = (
        validate_trace_id(trace_id)
        if trace_id is not None
        else generate_trace_id(
            f"trace:{scenario}" if deterministic else None
        )
    )
    root_span = generate_span_id(
        f"root-span:{scenario}:{resolved_trace}" if deterministic else None
    )
    return TraceContext(
        trace_id=resolved_trace,
        span_id=root_span,
        parent_span_id=None,
        openinference_span_kind="AGENT",
    )


def build_child_hop_context(
    root: TraceContext,
    hop_index: int,
    repo: str,
    tool_name: str,
    *,
    deterministic: bool = False,
) -> TraceContext:
    """Create a child TOOL span context linked to the Supervisor root span."""
    seed = (
        f"hop:{root.trace_id}:{hop_index}:{repo}:{tool_name}"
        if deterministic
        else None
    )
    child_span = generate_span_id(seed)
    return TraceContext(
        trace_id=root.trace_id,
        span_id=child_span,
        parent_span_id=root.span_id,
        openinference_span_kind="TOOL",
    )
