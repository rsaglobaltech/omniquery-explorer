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
- POST /optimize           — query optimizer (OmniTune); /optimize/stream for SSE
- GET  /profiles           — configured profile ids + dialect (no credentials)
- GET  /profiles/{id}/check — backend-side SELECT 1 connectivity probe

All write paths require ``X-API-Key`` when ``ENVIRONMENT=production``.
Swagger UI at ``/docs`` (Authorize button for the API key), ReDoc at ``/redoc``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.engine import make_url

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
    ProfileCheckResponse,
    ProfileInfo,
    ProfilesResponse,
    SchemaRequest,
)
from omniquery.adapters.web.security import ApiKeyDep
from omniquery.config import get_settings
from omniquery.domain.entities.eda_query import EdaQuery
from omniquery.infrastructure.container import get_container
from omniquery.infrastructure.db.adapter_factory import resolve_db_adapter
from omniquery.infrastructure.db.engine_pool import get_default_pool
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
    description=(
        "Agentic EDA pipeline + query optimizer exposed over HTTP.\n\n"
        "Authenticate via the **Authorize** button with your `X-API-Key` "
        "(required when `ENVIRONMENT=production` or `WEB_API_KEYS` is set)."
    ),
    lifespan=_lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=[
        {"name": "health", "description": "Liveness and config snapshot."},
        {"name": "eda", "description": "Exploratory data analysis pipeline."},
        {
            "name": "optimize",
            "description": "Query optimizer (OmniTune). Never executes user "
            "queries: EXPLAIN + static analysis only.",
        },
        {
            "name": "profiles",
            "description": "Named connection profiles (PROFILES_MAP). IDE "
            "clients reference databases by id; credentials never leave "
            "the backend.",
        },
    ],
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


@app.get("/health", response_model=HealthResponse, tags=["health"])
async def health() -> HealthResponse:
    s = get_settings()
    return HealthResponse(
        environment=s.environment,
        llm_provider=s.llm.provider,
        llm_model=s.llm.model,
    )


@app.post("/ask", response_model=AskResponse, tags=["eda"], dependencies=[ApiKeyDep])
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


@app.post("/ask/stream", tags=["eda"], dependencies=[ApiKeyDep])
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
        EntityMapping,
        OptimizationRequest,
        QueryLanguage,
    )

    return OptimizationRequest(
        original_query=req.query,
        language=QueryLanguage(req.language),
        connection_url=url,
        params=req.params,
        goal=req.goal,
        entity_mappings=tuple(
            EntityMapping(
                entity=m.entity,
                table=m.table,
                properties=tuple(m.properties.items()),
            )
            for m in req.entity_mappings
        ),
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
        translation_source=result.translation_source.value,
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


@app.post(
    "/optimize",
    response_model=OptimizeResponse,
    tags=["optimize"],
    dependencies=[ApiKeyDep],
)
async def optimize(req: OptimizeRequest) -> OptimizeResponse:
    """Analyse and rewrite a developer query (never executes it)."""
    url = _resolve_optimize_url(req)
    use_case = get_container().optimize_use_case(url)
    result = await use_case.optimize(_optimize_request_of(req, url))
    if result.error:
        raise HTTPException(status_code=400, detail=result.error)
    return _optimize_response_of(result)


def _optimize_sse_payload(event: str, result) -> dict:
    """Project the result-so-far onto the slice a given SSE event carries."""
    payload = _optimize_response_of(result)
    if event == "translated":
        return {
            "original_sql": payload.original_sql,
            "translation_source": payload.translation_source,
        }
    if event == "plan_before":
        return {
            "plan_before": payload.plan_before.model_dump()
            if payload.plan_before
            else None,
        }
    if event == "findings":
        return {"findings": [f.model_dump() for f in payload.findings]}
    if event == "optimized":
        return {
            "original_sql": payload.original_sql,
            "optimized_sql": payload.optimized_sql,
            "was_rewritten": payload.was_rewritten,
            "applied_rule": payload.applied_rule,
            "equivalence_checked": payload.equivalence_checked,
        }
    if event == "plans":
        return {
            "plan_before": payload.plan_before.model_dump()
            if payload.plan_before
            else None,
            "plan_after": payload.plan_after.model_dump()
            if payload.plan_after
            else None,
            "improvement_ratio": payload.improvement_ratio,
        }
    if event == "done":
        return {
            "recommended_indexes": payload.recommended_indexes,
            "explanation_markdown": payload.explanation_markdown,
        }
    return {}


@app.post("/optimize/stream", tags=["optimize"], dependencies=[ApiKeyDep])
async def optimize_stream(req: OptimizeRequest) -> StreamingResponse:
    """Same as /optimize, delivered as SSE for progressive IDE display.

    Events: ``started`` → ``translated`` → ``plan_before`` → ``findings`` →
    ``optimized`` → ``plans`` → ``done`` (or ``error``). Emission is now
    truly incremental: each event flushes as its LangGraph node finishes, so
    findings reach the IDE while the rewrite/EXPLAIN work is still running.
    """
    url = _resolve_optimize_url(req)
    use_case = get_container().optimize_use_case(url)

    async def _producer() -> AsyncGenerator[str, None]:
        # Drive the streaming use case inside a task so a client disconnect
        # cancels the underlying graph (releasing pooled DB connections).
        stream = use_case.optimize_stream(_optimize_request_of(req, url))
        yield _sse("started", {"language": req.language})
        try:
            async for event, result in stream:
                if event == "error":
                    yield _sse(
                        "error",
                        {"message": result.error if result else "unknown"},
                    )
                    return
                yield _sse(event, _optimize_sse_payload(event, result))
        except asyncio.CancelledError:
            await stream.aclose()
            logger.info("optimize_stream cancelled by client")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("optimize_stream failed")
            yield _sse("error", {"message": str(exc)})
            return

    return StreamingResponse(_producer(), media_type="text/event-stream")


def _dialect_of(connection_url: str) -> str:
    """`postgresql+asyncpg://…` → `postgresql`. Never exposes the URL itself."""
    return connection_url.partition("://")[0].partition("+")[0]


def _sanitized_db_error(connection_url: str, exc: Exception) -> str:
    """Driver errors may echo the DSN; mask the password before returning."""
    message = f"{type(exc).__name__}: {exc}"
    try:
        password = make_url(connection_url).password
    except Exception:  # noqa: BLE001 — unparseable URL, nothing to mask
        password = None
    if password:
        message = message.replace(password, "***")
    return message[:300]


@app.get(
    "/profiles",
    response_model=ProfilesResponse,
    tags=["profiles"],
    dependencies=[ApiKeyDep],
)
async def profiles() -> ProfilesResponse:
    """List configured connection profiles (id + dialect, no credentials)."""
    settings = get_settings()
    return ProfilesResponse(
        profiles=[
            ProfileInfo(
                id=pid,
                dialect=_dialect_of(settings.profiles.resolve(pid) or ""),
            )
            for pid in settings.profiles.profile_ids
        ]
    )


@app.get(
    "/profiles/{profile_id}/check",
    response_model=ProfileCheckResponse,
    tags=["profiles"],
    dependencies=[ApiKeyDep],
)
async def check_profile(profile_id: str) -> ProfileCheckResponse:
    """Probe a profile's database with SELECT 1, server-side.

    The connectivity check always happens in the backend: IDE clients only
    ever see ok/latency/error, never the connection URL.
    """
    url = get_settings().profiles.resolve(profile_id)
    if url is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown profile_id {profile_id!r}. "
            "Configure it via PROFILES_MAP.",
        )
    started = time.perf_counter()
    try:
        engine = await get_default_pool().get(url)
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 — surface any driver failure as ok=False
        return ProfileCheckResponse(
            profile_id=profile_id,
            ok=False,
            dialect=_dialect_of(url),
            error=_sanitized_db_error(url, exc),
        )
    return ProfileCheckResponse(
        profile_id=profile_id,
        ok=True,
        dialect=_dialect_of(url),
        latency_ms=round((time.perf_counter() - started) * 1000, 1),
    )


@app.post("/explore", tags=["eda"], dependencies=[ApiKeyDep])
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


@app.post("/schema", tags=["eda"], dependencies=[ApiKeyDep])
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
