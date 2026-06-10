"""FastAPI driving adapter exposing the EDA pipeline over HTTP + SSE.

Run with:
    uv run uvicorn omniquery.adapters.web.app:app --host 0.0.0.0 --port 8000

Endpoints
---------
- GET  /health             — liveness + config snapshot
- POST /ask                — single EDA query (JSON response)
- POST /ask/stream         — same as /ask, streamed as Server-Sent Events
- POST /explore            — schema + profiling + proposed questions
- POST /schema             — schema introspection

All write paths require ``X-API-Key`` when ``ENVIRONMENT=production``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from omniquery.adapters.web.rate_limit import TokenBucketRateLimiter, identity_for
from omniquery.adapters.web.schemas import (
    AskRequest,
    AskResponse,
    ExploreRequest,
    FindingModel,
    HealthResponse,
    OptimizeRequest,
    OptimizeResponse,
    PlanModel,
    SchemaRequest,
)
from omniquery.adapters.web.security import ApiKeyDep
from omniquery.config import get_settings
from omniquery.domain.entities.eda_query import EdaQuery
from omniquery.infrastructure.container import get_container
from omniquery.infrastructure.db.adapter_factory import resolve_db_adapter
from omniquery.infrastructure.logging.agent_observability import configure_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging()
    # Eagerly initialise the container so config errors surface at startup.
    get_container()
    logger.info("OmniQuery Web API started")
    yield


app = FastAPI(
    title="OmniQuery Explorer API",
    version="0.1.0",
    description="Agentic EDA pipeline exposed over HTTP.",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# Single shared limiter instance — created at module load so every
# request handler sees the same in-memory bucket store. The Container
# is intentionally not used here to keep the middleware decoupled.
_LIMITER = TokenBucketRateLimiter(get_settings().web)


@app.middleware("http")
async def _rate_limit_middleware(request: Request, call_next):
    """Apply the token-bucket gate to every HTTP request.

    /health is whitelisted so liveness probes never trip the limiter
    (they typically run with no API key from kube/orchestrator IPs).
    """
    if request.url.path != "/health" and _LIMITER.enabled:
        try:
            await _LIMITER.check(identity_for(request))
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )
    return await call_next(request)


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    s = get_settings()
    return HealthResponse(
        environment=s.environment,
        llm_provider=s.llm.provider,
        llm_model=s.llm.model,
    )


@app.post("/ask", response_model=AskResponse, dependencies=[ApiKeyDep])
async def ask(req: AskRequest) -> AskResponse:
    container = get_container()
    url = req.connection_url.get_secret_value()
    use_case = container.eda_use_case(url)
    # NB: thread_id is forwarded to the graph via EdaSessionGraph; the
    # non-graph use-case path is stateless by design. When MEMORY is
    # disabled, thread_id is simply ignored.
    result = await use_case.run_eda(
        EdaQuery(question=req.question, connection_url=url, max_rows=req.max_rows)
    )
    if result.error:
        raise HTTPException(status_code=400, detail=result.error)
    return AskResponse(
        question=result.question,
        generated_sql=result.generated_sql or "",
        row_count=result.row_count,
        rows=result.raw_data,
        report=result.report or "",
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@app.post("/ask/stream", dependencies=[ApiKeyDep])
async def ask_stream(req: AskRequest) -> StreamingResponse:
    container = get_container()
    url = req.connection_url.get_secret_value()
    graph = container.eda_session_graph(url)

    async def _producer() -> AsyncGenerator[str, None]:
        # Run the LangGraph pipeline as a background task so we can:
        # (a) yield SSE keep-alives while it runs, and
        # (b) react to client disconnects by cancelling the task,
        #     which propagates CancelledError down through every
        #     adapter and releases pooled DB connections.
        task: asyncio.Task = asyncio.create_task(
            graph.run(
                connection_url=url,
                question=req.question,
                max_rows=req.max_rows,
                thread_id=req.thread_id,
            )
        )

        yield _sse("started", {"question": req.question})
        try:
            result = await task
        except asyncio.CancelledError:
            # Triggered when StreamingResponse detects the client went
            # away. The connection is already dead so emitting another
            # event would just be discarded by starlette. Tear the
            # graph task down fully — that propagates CancelledError
            # through every adapter and releases the pooled DB
            # connection — and re-raise so the framework finalises the
            # response.
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
            logger.info("ask_stream cancelled by client")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("ask_stream failed")
            yield _sse("error", {"message": str(exc)})
            return

        if result.error:
            yield _sse("error", {"message": result.error})
            return

        yield _sse("sql", {"sql": result.generated_sql})
        yield _sse(
            "rows",
            {"count": result.row_count, "preview": result.raw_data[:50]},
        )
        yield _sse("report", {"markdown": result.report})
        yield _sse("done", {"row_count": result.row_count})

    return StreamingResponse(_producer(), media_type="text/event-stream")


def _resolve_optimize_url(req: OptimizeRequest) -> str:
    """profile_id wins over connection_url; unknown profile is a 400."""
    if req.profile_id:
        url = get_settings().profiles.resolve(req.profile_id)
        if url is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown profile_id {req.profile_id!r}. "
                "Configure it via PROFILES_MAP.",
            )
        return url
    if req.connection_url is not None:
        return req.connection_url.get_secret_value()
    raise HTTPException(
        status_code=400, detail="Provide profile_id or connection_url."
    )


def _optimize_request_of(req: OptimizeRequest, url: str):
    from omniquery.domain.entities.optimization import (
        OptimizationRequest,
        QueryLanguage,
    )

    return OptimizationRequest(
        original_query=req.query,
        language=QueryLanguage(req.language),
        connection_url=url,
        params=req.params,
        goal=req.goal,
    )


def _optimize_response_of(result) -> OptimizeResponse:
    def _plan(p) -> PlanModel | None:
        if p is None:
            return None
        return PlanModel(
            total_cost=p.total_cost,
            estimated_rows=p.estimated_rows,
            operations=list(p.operations),
            warnings=list(p.warnings),
        )

    return OptimizeResponse(
        original_sql=result.original_sql,
        optimized_sql=result.optimized_sql,
        was_rewritten=result.was_rewritten,
        applied_rule=result.applied_rule,
        equivalence_checked=result.equivalence_checked,
        improvement_ratio=result.improvement_ratio,
        findings=[
            FindingModel(
                rule_id=f.rule_id,
                severity=f.severity.value,
                message=f.message,
                suggestion=f.suggestion,
            )
            for f in result.findings
        ],
        plan_before=_plan(result.plan_before),
        plan_after=_plan(result.plan_after),
        recommended_indexes=result.recommended_indexes,
        explanation_markdown=result.explanation_markdown,
    )


@app.post("/optimize", response_model=OptimizeResponse, dependencies=[ApiKeyDep])
async def optimize(req: OptimizeRequest) -> OptimizeResponse:
    """Analyse and rewrite a developer query (never executes it)."""
    url = _resolve_optimize_url(req)
    use_case = get_container().optimize_use_case(url)
    result = await use_case.optimize(_optimize_request_of(req, url))
    if result.error:
        raise HTTPException(status_code=400, detail=result.error)
    return _optimize_response_of(result)


@app.post("/optimize/stream", dependencies=[ApiKeyDep])
async def optimize_stream(req: OptimizeRequest) -> StreamingResponse:
    """Same as /optimize, delivered as SSE for progressive IDE display.

    Events: ``started`` → ``findings`` → ``optimized`` → ``plans`` →
    ``done`` (or ``error``). Phase 2 emits them from the finished result;
    truly incremental emission arrives with the LangGraph pipeline.
    """
    url = _resolve_optimize_url(req)
    use_case = get_container().optimize_use_case(url)

    async def _producer() -> AsyncGenerator[str, None]:
        task: asyncio.Task = asyncio.create_task(
            use_case.optimize(_optimize_request_of(req, url))
        )
        yield _sse("started", {"language": req.language})
        try:
            result = await task
        except asyncio.CancelledError:
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
            logger.info("optimize_stream cancelled by client")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("optimize_stream failed")
            yield _sse("error", {"message": str(exc)})
            return

        if result.error:
            yield _sse("error", {"message": result.error})
            return

        payload = _optimize_response_of(result)
        yield _sse(
            "findings",
            {"findings": [f.model_dump() for f in payload.findings]},
        )
        yield _sse(
            "optimized",
            {
                "original_sql": payload.original_sql,
                "optimized_sql": payload.optimized_sql,
                "was_rewritten": payload.was_rewritten,
                "applied_rule": payload.applied_rule,
                "equivalence_checked": payload.equivalence_checked,
            },
        )
        yield _sse(
            "plans",
            {
                "plan_before": payload.plan_before.model_dump()
                if payload.plan_before
                else None,
                "plan_after": payload.plan_after.model_dump()
                if payload.plan_after
                else None,
                "improvement_ratio": payload.improvement_ratio,
            },
        )
        yield _sse(
            "done",
            {
                "recommended_indexes": payload.recommended_indexes,
                "explanation_markdown": payload.explanation_markdown,
            },
        )

    return StreamingResponse(_producer(), media_type="text/event-stream")


@app.post("/explore", dependencies=[ApiKeyDep])
async def explore(req: ExploreRequest) -> dict:
    container = get_container()
    url = req.connection_url.get_secret_value()
    graph = container.eda_session_graph(url)
    questions, scored, summary = await graph.run_explore(url, req.max_rows)
    return {
        "db_summary": summary,
        "scored_tables": [
            {
                "table_name": s.table_name,
                "score": s.score,
                "row_count": s.row_count,
                "centrality": s.centrality,
                "reasons": s.reasons,
            }
            for s in scored
        ],
        "proposed_questions": [
            {
                "question": q.question,
                "tables": q.relevant_tables,
                "difficulty": q.difficulty,
                "category": q.category,
            }
            for q in questions
        ],
    }


@app.post("/schema", dependencies=[ApiKeyDep])
async def schema(req: SchemaRequest) -> dict:
    url = req.connection_url.get_secret_value()
    adapter = resolve_db_adapter(url)
    db_schema = await adapter.get_schema(url)
    return {
        "engine": db_schema.engine.value,
        "db_name": db_schema.db_name,
        "tables": [
            {
                "name": t.name,
                "comment": t.comment,
                "columns": [
                    {
                        "name": c.name,
                        "sql_type": c.sql_type,
                        "nullable": c.nullable,
                        "is_primary_key": c.is_primary_key,
                        "foreign_key": (
                            {
                                "referred_table": c.foreign_key.referred_table,
                                "referred_column": c.foreign_key.referred_column,
                            }
                            if c.foreign_key
                            else None
                        ),
                    }
                    for c in t.columns
                ],
            }
            for t in db_schema.tables
        ],
    }
