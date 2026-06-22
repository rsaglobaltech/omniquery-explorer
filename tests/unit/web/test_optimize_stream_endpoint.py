"""SSE wiring of /optimize/stream.

Exercises the producer directly (bypassing FastAPI) with a stub use case,
asserting that each ``(event, result)`` the use case yields is forwarded as
a matching SSE frame with the projected payload — and that an ``error``
event short-circuits the stream.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest

from omniquery.adapters.web import app as web_app
from omniquery.adapters.web.schemas import OptimizeRequest
from omniquery.domain.entities.optimization import (
    FindingSeverity,
    OptimizationResult,
    PerfFinding,
)


def _drain(frames: list[str]) -> list[str]:
    """Extract the ``event:`` names from raw SSE frames."""
    names = []
    for frame in frames:
        for line in frame.splitlines():
            if line.startswith("event: "):
                names.append(line.removeprefix("event: "))
    return names


class _StubUseCase:
    def __init__(self, events: list[tuple[str, OptimizationResult]]) -> None:
        self._events = events

    async def optimize_stream(
        self, _req: Any
    ) -> AsyncGenerator[tuple[str, OptimizationResult], None]:
        for event in self._events:
            yield event


def _container_with(use_case: _StubUseCase):
    class _Stub:
        def optimize_use_case(self, _url: str) -> _StubUseCase:
            return use_case

    return _Stub()


@pytest.mark.asyncio
async def test_forwards_every_phase_as_sse():
    result = OptimizationResult(original_query="SELECT 1")
    result.original_sql = "SELECT 1"
    result.optimized_sql = "SELECT 1"
    result.findings = [
        PerfFinding(
            rule_id="SELECT_STAR",
            severity=FindingSeverity.WARN,
            message="avoid *",
        )
    ]
    stub = _StubUseCase(
        [
            ("translated", result),
            ("plan_before", result),
            ("findings", result),
            ("optimized", result),
            ("plans", result),
            ("done", result),
        ]
    )
    req = OptimizeRequest(
        query="SELECT 1", language="sql", connection_url="postgres://u:p@h/d"
    )
    with patch.object(
        web_app, "get_container", return_value=_container_with(stub)
    ):
        response = await web_app.optimize_stream(req)
        frames = [chunk async for chunk in response.body_iterator]

    assert _drain(frames) == [
        "started",
        "translated",
        "plan_before",
        "findings",
        "optimized",
        "plans",
        "done",
    ]
    # the findings frame carries the projected finding payload
    assert any("SELECT_STAR" in f for f in frames)


@pytest.mark.asyncio
async def test_error_event_short_circuits():
    failed = OptimizationResult(original_query="UPDATE t SET x=1")
    failed.error = "SQL rejected by guard: DML not allowed"
    stub = _StubUseCase([("error", failed)])
    req = OptimizeRequest(
        query="UPDATE t SET x=1",
        language="sql",
        connection_url="postgres://u:p@h/d",
    )
    with patch.object(
        web_app, "get_container", return_value=_container_with(stub)
    ):
        response = await web_app.optimize_stream(req)
        frames = [chunk async for chunk in response.body_iterator]

    assert _drain(frames) == ["started", "error"]
    assert any("guard" in f for f in frames)
