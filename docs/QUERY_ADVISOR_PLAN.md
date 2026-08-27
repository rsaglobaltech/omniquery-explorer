# Plan: OmniTune — optimización de queries Hibernate/JPA + plugin IntelliJ IDEA

> Nuevo caso de uso de OmniQuery Explorer orientado al **desarrollador**, no al analista.
> El dev **selecciona una query Hibernate/JPA (o SQL nativo) existente** en su código y la
> deja **optimizar**: recibe una versión equivalente y más rápida, con justificación, plan
> de ejecución comparado, anti-patrones detectados e índices recomendados.
>
> Dos entregables:
> 1. **Backend** — nuevo caso de uso sobre la arquitectura hexagonal existente.
> 2. **Plugin IntelliJ IDEA** llamado **OmniTune** (estilo `pipelinepilot`: plugin Kotlin que
>    consume la API HTTP del backend OmniQuery).
>
> Premisa clave: **la conexión a la DB siempre existe en el proyecto OmniQuery actual.** El
> plugin NO maneja credenciales: manda la query seleccionada + un `profile_id`; el backend ya
> tiene el `connection_url` y todo el contexto del esquema.

---

## ⏳ Estado de implementación (2026-06-11, rama `feature/query-optimization`)

**Fase 1 COMPLETADA** (`07349e9`) · **Fase 2 COMPLETADA** (`097b30d`) ·
**Fase 3 COMPLETADA** (repo aparte `../omnitune-intellij`, `a998bf1`+`851e629`+`3e7cd64`) ·
**Extras post-F3** (`093e523`): `GET /profiles`, `GET /profiles/{id}/check` (ping `SELECT 1`
server-side, password enmascarado en errores), Swagger `/docs` con botón Authorize
(`APIKeyHeader`) + tags OpenAPI.
Plugin verificado: compila contra IDEA CE 2024.2.5 (`useInstaller=false` — el
instalador .app macOS produce transform corrupto), 13 unit tests verdes
(SSE parser, escape literal Java, extracción PSI con `LightJavaCodeInsightFixtureTestCase`),
`buildPlugin` genera `omnitune-intellij-0.1.0.zip`, `runIde` arranca limpio
(fix: PasswordSafe fuera del EDT; `intentionDescriptions/` añadidos).
Backend verificado: 290 unit tests, ruff, mypy, smoke CLI (ejemplo §6.1 con `@Query` Java
crudo + `?1` → extraído → colapsado por `REDUNDANT_SELF_SUBQUERY`, 0 LLM) y smoke HTTP
(`POST /optimize` 200 + rewrite; perfil desconocido → 400; `/profiles/local/check` →
`ok, 4.8ms`; DB caída → `ok:false` sin credenciales; sin API key → 401; `/docs` → 200).

### Fase 4 backend — HECHO 2026-06-11 (`430fb27`, `a8b052e`)

- ✅ Persistencia: `OptimizationRecord` + `record_optimization` + migración Alembic
  `202606110001`; best-effort (fallo de storage nunca rompe el resultado).
- ✅ Spans OTel: `usecase.optimize`, `optimize.translate`, `explain_before`,
  `rewrite_det`, `rewrite_llm`, `explain_after` (por candidato).
- ✅ Índices Oracle (`ALL_INDEXES`+`ALL_IND_COLUMNS`), agrupación como función pura testeada.
- ✅ `spring_data`: parser `Entity#findBy…` → HQL (operadores, IgnoreCase, OrderBy,
  Distinct, Top/First, count/exists) → ruta JPQL existente; CLI `--lang spring_data`.
- ✅ Cache exact-match de resultados (`OptimizeResultCache`, DiskCache, TTL 15 min,
  clave fingerprint+lenguaje+SQL normalizado; nunca cachea errores).
- ✅ Integration tests SQLite real (EXPLAIN, PRAGMA índices, guard) + eval harness
  (`tests/eval/test_optimize_harness.py`, dataset YAML 7 casos):
  `false_rewrite_rate == 0`, `equivalence_rate == 1.0` en ruta sin coste. **395 tests.**
- ✅ **Despliegue Docker local verificado**: `docker compose -f docker-compose.yml -f
  docker-compose.local-db.yml up --build` → web+ollama+postgres+mysql healthy;
  `/profiles/local-pg/check` ok 176ms; `POST /optimize` contra PG dockerizado →
  `REDUNDANT_SELF_SUBQUERY` probado; spring_data E2E con llama3.2; persistencia
  verificada en `/data/omniquery.db`. API key default dev: `dev-key` (override por `.env`).

### Fidelidad de traducción — HECHO 2026-07-02 (alternativa al sidecar)

Decisión: antes de invertir en el sidecar Hibernate (coste oculto: necesita el classpath
del proyecto del usuario + su versión de Hibernate → sidecar por proyecto), cerrar el gap
por las dos vías baratas y **medirlo**:

- ✅ **LLM dedicado para traducción**: `LLM_TRANSLATE_PROVIDER`/`LLM_TRANSLATE_MODEL`
  (config + `Container`); solo el nodo `translate` usa el modelo fuerte (p.ej. `gpt-4o`),
  rewrite/prosa siguen en el barato. Fallback: modelo principal.
- ✅ **`entity_mappings` en el request** (dominio `EntityMapping`, HTTP, CLI `--mappings`):
  el plugin manda los `@Table`/`@Column` reales y el prompt los marca AUTORITATIVOS —
  cierra el gap de información (naming custom), que no es de inteligencia del modelo.
  La clave del cache de resultados incluye los mappings. Pieza reutilizable para
  `N_PLUS_ONE`/`EAGER_FETCH_ABUSE` (mismas anotaciones).
- ✅ **`translation_source`** (`none|llm`) en resultado/response/SSE `translated`:
  el cliente debe presentar "revisa manualmente" cuando hubo traducción heurística.
- ✅ **Eval harness de traducción** (`tests/eval/test_hql_translation_harness.py`,
  dataset YAML 8 casos, gated `OMNIQUERY_EVAL_LLM=1`): checks estructurales por caso
  (tablas exactas, `must_contain`/`must_not_contain` — caza el `=`→`LIKE LOWER`,
  camelCase sin traducir, mappings ignorados); métrica `translation_accuracy` ≥
  `EVAL_TRANSLATION_MIN_ACCURACY` (default 0.9).
- ✅ **Baseline corrido 2026-08-27** (`gpt-4o-mini` + `entity_mappings`):
  `translation_accuracy = 1.00` (8/8, incluidos los casos que cazaban `=`→`LIKE LOWER`,
  camelCase sin traducir y mappings ignorados). Pendiente solo el número de `llama3.2`
  (requiere Ollama/Docker levantado; no disponible en la máquina donde se corrió).
  **Decisión: el sidecar Hibernate queda descartado por defecto** — un modelo cloud barato
  con mappings autoritativos ya traduce fiel. Se reabre solo si el número de un modelo
  local cae por debajo de 0.9 y ese escenario (100% offline) resulta obligatorio.
- ✅ **Pasada de pruebas completa 2026-08-27**: 413 unit/integration + eval harnesses con
  LLM real (`OMNIQUERY_EVAL_LLM=1` → 14 tests, optimize + traducción), smoke CLI (SQL,
  HQL+mappings, spring_data) y HTTP (`/health`, `/profiles`, `/profiles/local/check`,
  `POST /optimize`, SSE completo, perfil desconocido → 400, `/docs` → 200) sobre SQLite
  sembrado con `tests/eval/fixtures/optimize_workload.sql`. Plugin: 13 tests verdes,
  `clean buildPlugin` OK y **`verifyPlugin` → Compatible con IC-242.24807.4**
  (dynamic-plugin eligible). Bugs cazados y corregidos en la pasada:
  índices recomendados duplicados (regla en prosa vs DDL del LLM → dedupe normalizado,
  `_index_key` + 5 tests) y el aviso de traducción del CLI que pedía `--mappings` aun
  habiéndolos pasado. En el plugin, `verifyPlugin` no estaba configurado (`ides`) y el
  nombre llevaba em dash `—`, carácter que el Marketplace rechaza → renombrado a `-`.
- ✅ **Fix `.env`**: `env_file` estaba declarado solo en el `Settings` raíz, así que
  pydantic-settings ignoraba `.env` para las clases anidadas (`LLM_*`, `DB_*`, `CACHE_*`…);
  funcionaba en Docker solo porque compose exporta env vars reales. Ahora cada clase
  anidada declara `env_file`; tests de settings/llm_factory aislados del `.env` del dev.

### Qué falta

**Backend:** ~~sidecar Hibernate~~ (descartado: eval de traducción 8/8 con `gpt-4o-mini` +
mappings) · equivalencia por muestreo en réplica · ~~SSE incremental real
(LangGraph)~~ ✅ hecho · streaming token-a-token de la explicación (requiere
`LlmPort.stream_chat`) · reglas `N_PLUS_ONE`/`EAGER_FETCH_ABUSE`
(el request ya acepta `entity_mappings`; falta que el plugin extraiga asociaciones/fetch
y las reglas los consuman) · ~~binding de `params` reales en
EXPLAIN~~ ✅ hecho (`param_inference.py`: placeholder→columna→literal tipado; refinamiento
por MCV/profiling pendiente).

**Plugin:** inspection en tiempo real (reglas estáticas, debounce) · test de
`OptimizeQueryAction` con backend mock · render markdown de la explicación · publicación
en Marketplace.

| Pieza | Estado | Notas |
|---|---|---|
| Entidades dominio (§3) | ✅ | `domain/entities/optimization.py` + `RewriteCandidate`. |
| Puerto inbound (§4) | ✅ | Nombre real: `QueryOptimizerUseCase` (no `QueryOptimizerPort`). |
| `PlanAnalyzerPort` + adapter (§4) | ✅ | PG/MySQL/SQLite. Oracle/DuckDB → `None` (sin plan portable). |
| `IndexCatalogPort` + adapter (§4) | ✅ | PG/MySQL/SQLite/Oracle (`ALL_INDEXES`+`ALL_IND_COLUMNS`). |
| `QueryRewriterPort` + LLM adapter (§4) | ✅ | Fallback sobre `LlmPort.chat`; salida re-guardada. |
| `DialectTranslatorPort` HQL→SQL (§4, §7) | ✅ | `LlmHqlTranslatorAdapter` (heurístico LLM); sidecar Hibernate pendiente. `spring_data` → parser propio → JPQL. |
| `OptimizeQueryUseCase` (§5) | ✅ | Con persistencia (paso 12), spans OTel `optimize.*` y cache exact-match. |
| Reglas estáticas (§6) | ✅ 11 | Las 10 del plan + `ORDER_BY_NO_LIMIT` extra. |
| Reglas Hibernate (§6) | ✅ 2/4 | `MULTIPLE_BAG_FETCH`, `PAGINATION_WITH_FETCH` (texto HQL). `N_PLUS_ONE`/`EAGER_FETCH_ABUSE` necesitan anotaciones de entidad → plugin (F3/F4). |
| Preprocesado `@Query` (§6.1) | ✅ backend | `query_extractor.py`: desconcatena Java, unescapa, `?N`→`:pN`. Lado PSI en plugin (F3). |
| Rewrites AST (§6.2) | ✅ 3 | IN→EXISTS, redundant-self-subquery (PK probado), sqlglot optimizer (no probado, solo gana con plan medido). Projection pruning / CTE extraction vía sqlglot pipeline. |
| Pipeline dos niveles (§6.3) | ✅ | LangGraph `OptimizeSessionGraph` (normalize→fetch_schema→translate→context→static_analyze→rewrite_det→[rewrite_llm]→finalize). Ruta rápida sin LLM + `asyncio.gather` (índices‖plan) + cache de resultados. |
| CLI `omniquery optimize` (§9.1) | ✅ | Con `--lang sql\|hql\|jpql\|spring_data`, `--file`, `--goal`. |
| `POST /optimize` + SSE (§9.2) | ✅ | SSE incremental real vía LangGraph `astream`: `started`→`translated`→`plan_before`→`findings`→`optimized`→`plans`→`done`/`error`. Cada evento se vacía al terminar su nodo; cache-hit se reproduce con la misma secuencia. |
| Config `PROFILES` (§9.4) | ✅ | `PROFILES_MAP="id=url;id2=url2"`; `profile_id` desconocido → 400. |
| Endpoints perfiles (extra) | ✅ | `GET /profiles` (ids+dialecto, sin URL) y `GET /profiles/{id}/check` (ping server-side, errores sanitizados). |
| Swagger/OpenAPI (extra) | ✅ | `/docs` + `/redoc`; Authorize para `X-API-Key` vía `APIKeyHeader`; tags `health/eda/optimize/profiles`. |
| Plugin OmniTune (§10) | ✅ MVP | Repo `../omnitune-intellij`. Action+intention+toolwindow+settings (PasswordSafe)+replace+**Test Connection** (combo de perfiles desde backend). Inspection en vivo → F4. |
| Tests (§12) | ✅ | 413 backend (unit+integration SQLite real+eval harness+SSE stream+param inference) + 13 plugin. |
| Bonus | ✅ | Fix `sql_guard.referenced_tables`: alias de CTE ya no cuentan como tablas. |

---

## 0. Contexto del problema

Los devs escriben queries (vía Hibernate/JPA o SQL nativo) que ralentizan la DB: faltan índices,
`N+1`, `SELECT *`, joins cartesianos, funciones sobre columnas indexadas, `LIKE '%x%'`,
subconsultas correlacionadas, `OFFSET` grandes, fetch innecesario, etc.

La herramienta debe:

1. Recibir la query seleccionada en el IDE (HQL/JPQL, `@Query`, SQL nativo o repositorio Spring Data).
2. Resolver el contexto desde el **backend OmniQuery** (que ya tiene conexión): esquema, índices,
   estadísticas, plan de ejecución (`EXPLAIN`).
3. Detectar anti-patrones de rendimiento.
4. Proponer una query **equivalente y más óptima** + cambios complementarios (índices, hints, fetch strategy).
5. Probar que la propuesta es segura (read-only, equivalente) y que su plan es mejor.
6. Entregar el resultado **inline en IntelliJ**, sobre la query seleccionada, con quick-fix para reemplazar.

---

## 1. Por qué encaja en OmniQuery

El proyecto ya trae **casi toda la infraestructura**. Reutilizamos, no reinventamos:

| Pieza existente | Reutilización en OmniTune |
|---|---|
| `cost_guard.explain_and_check` / `EXPLAIN (FORMAT JSON)` | Comparar plan ANTES vs DESPUÉS (coste y filas estimadas). |
| `infrastructure/db/sql_guard.py` (AST sqlglot, read-only) | Garantizar que la query original y la optimizada son `SELECT` seguros. |
| `SqlProfilingAdapter` | Cardinalidad, nulls, row_count → alimentar el razonamiento del LLM. |
| `DatabasePort.get_schema` + cache de esquema | Contexto de tablas/columnas/PK/FK sin re-introspección. |
| **Conexión y `connection_url` ya gestionados por el `Container`** | El plugin no necesita credenciales; el backend ya está conectado. |
| `LlmPort` (Ollama/OpenAI/Anthropic/Bedrock/Vertex) | El motor de reescritura. Multi-proveedor ya resuelto. |
| `PiiPolicy` | No filtrar columnas sensibles al LLM al mandar esquema. |
| `Container` (DI) + `BudgetTracker` | Inyección y cuotas por sesión ya hechas. |
| Adaptadores CLI + FastAPI + SSE | Patrón de exposición ya establecido; añadimos comando/endpoint. |
| `tests/eval/` (harness text-to-SQL) | Plantilla para harness de "optimización" (plan_before > plan_after). |

Lo **nuevo**: parser/normalizador HQL→SQL, extractor de índices, comparador de planes,
reglas de anti-patrones, y el **plugin OmniTune**.

---

## 2. Arquitectura objetivo (respetando hexagonal + DDD)

```
IntelliJ Plugin "OmniTune" (Kotlin)     ← nuevo driving adapter (repo aparte)
        │ HTTP  POST /optimize { query, language, profile_id }
        ▼
adapters/web  +  adapters/cli           ← nuevo endpoint + comando `omniquery optimize`
        ▼
application/use_cases/
    OptimizeQueryUseCase                 ← NUEVO caso de uso (orquestación)
        ▼
domain/ports/inbound/
    QueryOptimizerPort                   ← NUEVA puerta de entrada
domain/ports/outbound/
    QueryRewriterPort                    ← NUEVA (LLM rewriter; cuelga de LlmPort)
    PlanAnalyzerPort                     ← NUEVA (EXPLAIN → plan estructurado)
    IndexCatalogPort                     ← NUEVA (índices existentes por tabla)
    DialectTranslatorPort                ← NUEVA (HQL/JPQL → SQL nativo)
        ▼
domain/entities/
    OptimizationRequest, OptimizationResult, QueryPlan, PerfFinding, IndexInfo
        ▼
infrastructure/
    optimization/   → rewriter_llm, antipattern_rules, plan_diff
    db/             → index_catalog_adapter, plan_analyzer_adapter
    hql/            → hql_to_sql (LLM heurístico o sidecar Hibernate)
```

Regla de oro del repo: **el dominio no importa infraestructura**. Entidades y puertos nuevos en
`domain/`; toda integración (sqlglot, EXPLAIN, Hibernate) en `infrastructure/`.

---

## 3. Modelo de dominio (entidades nuevas)

`domain/entities/optimization.py`:

- `QueryLanguage` (enum): `SQL`, `HQL`, `JPQL`, `SPRING_DATA`.
- `OptimizationRequest`: `original_query: str`, `language: QueryLanguage`, `profile_id | connection_url`,
  `dialect`, `params: dict | None` (bindings para EXPLAIN realista), `goal: str | None`.
- `IndexInfo`: `table`, `name`, `columns: list[str]`, `unique: bool`, `type: str`.
- `QueryPlan`: `total_cost: float`, `estimated_rows: int`, `operations: list[str]`,
  `raw: dict`, `warnings: list[str]` (seq scan sobre tabla grande…).
- `PerfFinding`: `rule_id`, `severity` (`info|warn|critical`), `message`, `suggestion`.
- `OptimizationResult`: `original_sql`, `optimized_sql`, `findings: list[PerfFinding]`,
  `plan_before`, `plan_after`, `recommended_indexes: list[str]`, `explanation_markdown`,
  `equivalence_checked: bool`, `improvement_ratio: float | None`.

Value objects inmutables (`frozen=True`), igual que el resto del dominio.

---

## 4. Puertos nuevos (`domain/ports`)

**Inbound**
- `QueryOptimizerPort.optimize(request) -> OptimizationResult`

**Outbound**
- `DialectTranslatorPort.to_sql(query, language, dialect) -> str` — HQL/JPQL/Spring-Data → SQL nativo.
- `IndexCatalogPort.get_indexes(connection_url, tables) -> list[IndexInfo]` — `pg_indexes`, `SHOW INDEX`, `ALL_INDEXES`…
- `PlanAnalyzerPort.explain(connection_url, sql, params) -> QueryPlan` — generaliza `cost_guard` para **devolver** el plan, no solo vetar.
- `QueryRewriterPort.rewrite(context) -> RewriteOutput` — reescritura LLM + reglas, sobre `LlmPort.chat`.

---

## 5. Caso de uso `OptimizeQueryUseCase`

Orquestación (espejo de `RunEdaUseCase`, misma inyección por constructor):

1. **Budget**: `budget.register_query(connection_url)` (anti-abuso, ya existe).
2. **Resolver conexión**: `profile_id` → `connection_url` desde la config del proyecto (siempre existe).
3. **Normalizar**: si `language != SQL` → `DialectTranslatorPort.to_sql(...)`.
4. **Guard de entrada**: SQL por `sql_guard` (solo `SELECT`; rechazar DML/DDL).
5. **Contexto**: `get_schema` (cacheado) + `IndexCatalogPort.get_indexes` + opcional `SqlProfilingAdapter`;
   `PiiPolicy.redact_schema` antes de mandar al LLM.
6. **Plan ANTES**: `PlanAnalyzerPort.explain(sql)` → `plan_before`.
7. **Reglas estáticas**: motor de anti-patrones (sqlglot AST) → `findings` deterministas.
8. **Reescritura**: `QueryRewriterPort.rewrite(...)` → SQL optimizado + índices + explicación.
9. **Guard de salida**: optimizada por `sql_guard` otra vez + **comprobación de equivalencia** (§8).
10. **Plan DESPUÉS**: `PlanAnalyzerPort.explain(optimized_sql)` → `plan_after`.
11. **Decisión**: `improvement_ratio = cost_before / cost_after`. Si `< 1` → devolver original + findings.
12. **Persistencia** (opcional, `PersistenceStore`): request/result + métricas.
13. Devolver `OptimizationResult`.

> Nunca **ejecutamos** la query del usuario. Solo `EXPLAIN` (no ejecuta) + análisis estático.
> Mantiene la promesa read-only y no toca datos productivos.

---

## 6. Motor de anti-patrones (reglas estáticas, sqlglot)

`infrastructure/optimization/antipattern_rules.py`. Cada regla recorre el AST y emite `PerfFinding`.

| rule_id | Detecta | Sugerencia |
|---|---|---|
| `SELECT_STAR` | `SELECT *` | Proyectar solo columnas usadas. |
| `LEADING_WILDCARD_LIKE` | `LIKE '%...'` | Index no usable; full-text/trigram. |
| `FUNC_ON_INDEXED_COL` | `WHERE func(col)=...` | Índice funcional o reescritura. |
| `IMPLICIT_CAST` | comparación de tipos distintos | Alinear tipos para usar índice. |
| `MISSING_WHERE_INDEX` | filtro sobre columna sin índice | Recomendar índice (cruzar `IndexCatalogPort`). |
| `CARTESIAN_JOIN` | join sin condición | Añadir condición / `EXISTS`. |
| `CORRELATED_SUBQUERY` | subconsulta correlacionada | Reescribir como JOIN/`LATERAL`. |
| `OFFSET_PAGINATION` | `OFFSET` grande | Keyset pagination (`WHERE id > ?`). |
| `DISTINCT_AS_FIX` | `DISTINCT` enmascarando join malo | Revisar cardinalidad del join. |
| `IN_LARGE_LIST` | `IN (...)` enorme | `JOIN` con `VALUES`/temporal. |

Específicas de Hibernate (sobre HQL/anotaciones, o tras traducir):

| rule_id | Detecta |
|---|---|
| `N_PLUS_ONE` | asociación `LAZY` iterada / falta `JOIN FETCH`. |
| `EAGER_FETCH_ABUSE` | `FetchType.EAGER` en colecciones. |
| `MULTIPLE_BAG_FETCH` | dos `JOIN FETCH` de colecciones (`MultipleBagFetchException`). |
| `PAGINATION_WITH_FETCH` | `setMaxResults` + `JOIN FETCH` colección (paginación en memoria). |

Deterministas y baratas; el LLM añade la reescritura semántica encima.

---

## 6.1 Preprocesado de `@Query` (extracción y limpieza)

El dev rara vez escribe SQL limpio. Lo típico es HQL embebido en `@Query` con **concatenación
Java multilínea**. Ejemplo real:

```java
@Query("SELECT a FROM entity b where a.id in ( \n"
     + "  SELECT a.id \n"
     + "  FROM entity a \n"
     + "  WHERE a.pr = :pr \n"
     + ")")
```

Pipeline de normalización (`infrastructure/optimization/query_extractor.py` + lado plugin con PSI):

1. **Extraer el literal**: en el plugin, vía PSI (`PsiAnnotation` → `value`) reconstruimos la
   constante concatenada — IntelliJ ya evalúa `"..." + "..."` a un único `String`. En backend,
   fallback con parser Java ligero o regex para unir los trozos `"…\n" +`.
2. **Desconcatenar y unescapar**: quitar comillas, `+`, y resolver `\n`, `\t`, `\"`.
3. **Colapsar whitespace**: a un espacio; preservar mayúsculas de literales.
4. **Parametrizar**: sustituir `:pr` (named) y `?1` (posicional) por placeholders tipados,
   guardando el mapeo `{:pr → $1}`. Necesario para que sqlglot parsee y para un `EXPLAIN` realista
   (bindeamos valores de muestra o `NULL` tipado).

Resultado canónico:
```sql
SELECT a FROM entity b WHERE a.id IN (SELECT a.id FROM entity a WHERE a.pr = :pr)
```
→ se traduce HQL→SQL (`DialectTranslatorPort`) y entra al motor de reescritura.

---

## 6.2 Algoritmos de reescritura (AST, deterministas — la ruta rápida)

El núcleo de optimización son **transformaciones de AST sobre sqlglot**, NO el LLM. Son técnicas
clásicas de optimizadores, deterministas, reproducibles y en microsegundos:

| Algoritmo | Qué hace | Aplica al ejemplo |
|---|---|---|
| **Subquery unnesting / decorrelation** (Kim'82, magic decorrelation) | Aplana subconsultas anidadas a joins. | `IN (SELECT …)` → semi-join. |
| **Semi-join transformation** (`IN`/`EXISTS` ↔ `JOIN`) | `IN (subquery)` → `EXISTS` correlacionado o `INNER JOIN … DISTINCT`. | sí. |
| **Redundant self-subquery elimination** | Si la subconsulta es sobre la misma tabla/PK sin filtro extra, empuja el predicado al outer. | `… IN (SELECT a.id FROM entity a WHERE a.pr=:pr)` ⇒ `SELECT b FROM entity b WHERE b.pr=:pr`. |
| **Predicate pushdown** | Baja filtros lo más cerca posible del escaneo. | sí. |
| **Projection pruning / column elimination** | Elimina columnas no usadas (mata `SELECT *`). | complementa. |
| **Constant folding / dead-predicate removal** | Simplifica `1=1`, `OR false`, dobles `NOT`. | — |
| **CTE / common-subexpression extraction** | Factoriza subexpresiones repetidas. | — |

> **No** reordenamos joins ni elegimos índices físicos: eso lo hace mejor el planner de la DB.
> Nosotros entregamos un AST equivalente más "amable" para el planner + recomendaciones de índice.

Sobre el ejemplo, dos salidas válidas (el `improvement_ratio` con EXPLAIN decide cuál proponer):

```sql
-- (a) semi-join explícito
SELECT b FROM entity b WHERE EXISTS (SELECT 1 FROM entity a WHERE a.id = b.id AND a.pr = :pr);
-- (b) eliminación del subquery redundante (si id es PK de entity)
SELECT b FROM entity b WHERE b.pr = :pr;
```

Cada transformación va con una **precondición de seguridad** (p.ej. (b) solo si `id` es PK y la
subconsulta no añade cardinalidad). Si la precondición no se prueba, la transformación se descarta.

---

## 6.3 Pipeline de agentes y presupuesto de latencia

Objetivo: **respuesta rápida**. Estrategia de dos niveles — reglas deterministas primero, LLM solo
cuando aporta. El grafo (LangGraph, como el EDA actual) es ligero y **paraleliza** lo independiente:

```
            ┌──────────── normalize (det., µs) ────────────┐
            │                                              │
            ▼                                              ▼
   translate HQL→SQL (LLM solo si HQL)        ── (si ya es SQL: salta) ──
            │
            ▼
   ┌─────────────── asyncio.gather (paralelo) ───────────────┐
   │  static_analyze (reglas AST, det.)                       │
   │  fetch_context  (schema cacheado + index_catalog)        │
   │  explain_before (EXPLAIN, no ejecuta)                    │
   └──────────────────────────┬──────────────────────────────┘
                              ▼
   rewrite_det (transformaciones AST §6.2) ── produce candidato(s)
                              ▼
        ¿candidato determinista con precondición probada?
            sí → SALTA EL LLM (ruta rápida)        no → rewrite_llm (modelo rápido)
                              ▼
   verify (det.): sql_guard + equivalencia + explain_after + improvement_ratio
                              ▼
   explain_md (LLM, modelo rápido) — STREAMING, no bloquea el SQL ya devuelto
```

**Cómo los agentes hacen el trabajo sin tardar:**

- **Ruta rápida sin LLM**: si las reglas AST (§6.2) producen un candidato con precondición probada
  y `improvement_ratio > 1`, se devuelve **sin tocar el LLM**. El ejemplo `IN`-subquery cae aquí.
- **LLM acotado**: el `rewrite_llm` solo entra cuando las reglas no bastan; usa un **modelo rápido**
  (`LLM_MODEL` pequeño, p.ej. Haiku/llama pequeño) y un prompt corto (esquema redactado + findings,
  no la DB entera). El `explain_md` (prosa) se **streamea al final** y no bloquea la entrega del SQL.
- **Paralelismo**: `static_analyze`, `fetch_context` y `explain_before` corren con `asyncio.gather`.
- **Caché**: `SemanticQueryCache` ya existente — query normalizada idéntica/parecida → resultado cacheado.
- **Streaming SSE**: `findings` y `optimized` se emiten en cuanto están; el dev ve resultado mientras
  el LLM aún redacta la explicación.

**Presupuesto de latencia (objetivo):**

| Caso | Ruta | p50 objetivo |
|---|---|---|
| SQL nativo, reglas resuelven | sin LLM | **< 1 s** (dominado por 2× EXPLAIN) |
| Cache hit (query repetida) | sin LLM/DB | **< 150 ms** |
| HQL → necesita traducción + reescritura LLM | 1 LLM rápido | **< 3–4 s** |
| Explicación markdown | LLM streaming | no cuenta (asíncrona) |

---

## 6.4 FAQ — criterio de selección y validación de la mejora

Respuestas a las cuatro preguntas clave, ancladas a la implementación real
(`OptimizeQueryUseCase._pick_winner`, `ast_rewrites.py`, `plan_analyzer_adapter.py`).

### ¿Cómo se sabe que la query propuesta es "la mejor"?

**No afirmamos "la mejor" en términos absolutos — afirmamos "la mejor de los candidatos
generados, medida por el planner de la propia DB".** Distinción importante:

- El espacio de reescrituras posibles es enorme; explorar todo es el trabajo del optimizador
  de la DB, no el nuestro. Nosotros generamos un conjunto acotado de candidatos
  (transformaciones AST §6.2 + opcionalmente 1 propuesta LLM) y los sometemos a un **torneo**:
  cada candidato se EXPLAINa y gana el de menor coste estimado (`best_ratio` en
  `_pick_winner`).
- El árbitro es el **planner del motor real conectado**, con sus estadísticas reales
  (histogramas, cardinalidades, índices presentes). No usamos heurísticas propias de coste —
  usamos exactamente el mismo estimador que decidirá el plan en producción.
- Si ningún candidato gana, se devuelve la **query original** + findings. La herramienta
  prefiere "no tengo nada mejor" antes que una reescritura no justificada
  (`optimized_sql = original_sql`, `was_rewritten = false`).

### ¿Cómo se elige la optimización? (algoritmo de selección exacto)

Implementado en `_pick_winner` (`optimize_query_use_case.py`):

```
para cada candidato (orden: AST probados primero, LLM último, cap max_candidates=5):
    1. sql_guard.assert_read_only(candidato)        → falla ⇒ DESCARTADO
    2. validate_against_schema(candidato)           → tabla desconocida ⇒ DESCARTADO
    3. plan_after = EXPLAIN(candidato)

    caso A — hay plan con coste (Postgres, MySQL):
        ratio = coste_antes / coste_después
        elegible si ratio ≥ 1.05  (umbral _MIN_IMPROVEMENT)
        gana el candidato con MAYOR ratio entre los elegibles

    caso B — no hay coste (SQLite, EXPLAIN falló):
        elegible SOLO si proven_equivalent=True (transformación AST con
        precondición probada). Candidatos LLM/sqlglot ⇒ DESCARTADOS:
        sin prueba formal Y sin medición ⇒ no hay base para proponer.
```

El umbral **1.05× no es decorativo**: las estimaciones del planner tienen jitter; una "mejora"
del 1-2% es ruido estadístico, no una victoria. Solo proponemos cambio de código al dev
cuando la diferencia es material.

### ¿Bajo qué condiciones, reglas y buenas prácticas se eligen?

Tres niveles de exigencia, de más a menos estricto:

**Nivel 1 — Corrección semántica (eliminatorio, no negociable).**
Cada transformación AST lleva una *precondición formal* verificada contra el esquema
introspectado; si no se prueba, la transformación **se abstiene** (devuelve nada, no "quizás"):

| Transformación | Precondición probada antes de proponer |
|---|---|
| `IN → EXISTS` | IN no negado (NOT IN tiene semántica NULL distinta); lado izquierdo columna simple; subquery con 1 proyección, sin LIMIT/OFFSET/GROUP BY/DISTINCT; sin colisión de alias entre scopes. |
| Eliminación self-subquery | Columna proyectada = **PK de la misma tabla** (cardinalidad no puede cambiar); outer sin joins; subquery sin joins/DISTINCT/GROUP/LIMIT. |
| Pipeline sqlglot | Sin precondición formal ⇒ marcado `proven_equivalent=False` ⇒ solo puede ganar con mejora medida (caso A). |
| Propuesta LLM | Nunca probada ⇒ mismas condiciones que sqlglot + re-guard + re-validación de esquema. |

**Nivel 2 — Buenas prácticas codificadas (las 13 reglas).**
El catálogo de reglas ES la lista de buenas prácticas de la industria, codificada y
determinista: predicados sargables (`FUNC_ON_COLUMN_IN_WHERE`, `IMPLICIT_CAST`,
`LEADING_WILDCARD_LIKE`), proyección mínima (`SELECT_STAR`), keyset sobre OFFSET
(`LARGE_OFFSET`), semi-joins sobre IN-subqueries (`CORRELATED_SUBQUERY`), joins con
condición (`CARTESIAN_JOIN`), e Hibernate-específicas (`MULTIPLE_BAG_FETCH`,
`PAGINATION_WITH_FETCH`). Estas reglas generan findings SIEMPRE — incluso cuando no hay
reescritura, el dev recibe el diagnóstico y la sugerencia.

**Nivel 3 — Principio de división de trabajo con el planner.**
No reordenamos joins, no elegimos índices físicos, no inyectamos hints: en eso el planner
con estadísticas reales es estrictamente mejor. Nuestro rol: entregar un AST *equivalente y
más amable* (formas que los planners optimizan bien) + diagnóstico de lo que el planner no
puede arreglar (índice ausente, SELECT *, anti-patrones ORM).

### ¿Cómo se sabe que la nueva query mejora el performance en la DB?

**Evidencia primaria — el coste lo dice la DB, no nosotros:** `EXPLAIN` pide al planner del
motor conectado su estimación de coste y filas para ambas queries. Es el mismo estimador que
elegirá el plan en producción, alimentado por las estadísticas reales de ESA base de datos
(tamaños de tabla, histogramas, índices existentes). `improvement_ratio = coste_antes /
coste_después` viaja en la respuesta junto a ambos planes (`plan_before`, `plan_after`) para
que el dev audite la evidencia, no solo el veredicto.

**Límites honestos de esa evidencia (y cómo se mitigan):**

| Límite | Mitigación |
|---|---|
| EXPLAIN es *estimación*, no medición — el coste real puede divergir (estadísticas desactualizadas, parameter sniffing). | Umbral 1.05× filtra ruido; F4 añade validación por muestreo en réplica no-prod (`EXPLAIN ANALYZE`/ejecución real con `LIMIT` + comparación de hash de filas). |
| Coste en unidades del planner, no en milisegundos. | Irrelevante para la decisión: comparamos dos queries en el MISMO motor y la MISMA conexión — la unidad se cancela en el ratio. |
| SQLite no expone costes. | Caso B: solo transformaciones con equivalencia probada (semánticamente seguras por construcción, generalmente neutras-o-mejores); el resto se descarta. |
| Las estadísticas de dev/test pueden no representar producción. | Decisión abierta §14.2: apuntar EXPLAIN a una réplica de producción (EXPLAIN no ejecuta — solo necesita las estadísticas, no los datos calientes). |
| Parámetros sin valor real (`:pr` → NULL en el EXPLAIN). | ✅ `param_inference.py` mapea cada placeholder no provisto a su columna (sqlglot) y sustituye un literal tipado desde el esquema — el planner usa su histograma en vez del camino NULL "0 filas". El request sigue aceptando `params` explícitos (ganan). Refinamiento por MCV/valor muestreado del profiling, pendiente. |

**Evidencia futura (F4, eval harness):** dataset de queries lentas reales con métricas
agregadas — `% casos con coste mejorado`, `equivalence_rate`, `false_rewrite_rate`
(propuestas peores o no equivalentes, el KPI que debe tender a 0). Eso convierte "confiamos
en el método" en "medimos el método".

---

## 6.5 Referencias del catálogo de reglas (verificabilidad)

El catálogo §6 no es invención propia: cada regla proviene de literatura canónica, docs
oficiales de motor, o log codes del propio Hibernate. Mapa regla → fuente verificable:

| rule_id | Fuente canónica |
|---|---|
| `SELECT_STAR` | Karwin, *SQL Antipatterns*, cap. "Implicit Columns". También jOOQ blog. |
| `LEADING_WILDCARD_LIKE` | Karwin, cap. "Poor Man's Search Engine"; Winand, use-the-index-luke.com → "LIKE filters" (índice B-tree exige prefijo); PostgreSQL docs `pg_trgm`. |
| `FUNC_ON_COLUMN_IN_WHERE` | Winand, cap. "Obfuscated Conditions" (sargabilidad); Oracle SQL Tuning Guide (function-based indexes). |
| `IMPLICIT_CAST` | MySQL Reference Manual, §"Type Conversion in Expression Evaluation" — documenta explícitamente que comparar columna numérica con string anula el índice. |
| `MISSING_WHERE_INDEX` | MySQL Manual §"Multiple-Column Indexes" (regla left-prefix); Winand, cap. "The Where Clause". |
| `CARTESIAN_JOIN` | Toda guía de tuning de vendor; Karwin (spaghetti queries). |
| `CORRELATED_SUBQUERY` | Kim (1982), "On Optimizing an SQL-like Nested Query", ACM TODS — base académica del unnesting; MySQL docs (dependent subquery). |
| `LARGE_OFFSET` | Winand, use-the-index-luke.com/no-offset — la campaña keyset pagination es suya; *SQL Performance Explained*, cap. "Paging Through Results". |
| `ORDER_BY_NO_LIMIT` | PostgreSQL docs "Using EXPLAIN" (coste de nodos Sort sobre result set completo). |
| `IN_LARGE_LIST` | Oracle: límite duro 1000 elementos (`ORA-01795`); jOOQ blog sobre degradación de parseo/plan-cache. |
| `DISTINCT_AS_FIX` | Lukas Eder (jOOQ), "DISTINCT is a code smell"; regla equivalente en SonarSource RSPEC. |
| `MULTIPLE_BAG_FETCH` | Hibernate: excepción real `org.hibernate.loader.MultipleBagFetchException`; Mihalcea, *High-Performance Java Persistence* + vladmihalcea.com. |
| `PAGINATION_WITH_FETCH` | **Log code oficial de Hibernate HHH000104**: "firstResult/maxResults specified with collection fetch; applying in memory" — no es opinión, es el warning del propio ORM. |
| `N_PLUS_ONE`, `EAGER_FETCH_ABUSE` (F3/F4) | Hibernate User Guide, cap. "Fetching"; Mihalcea (caps. fetching y proyecciones). |

Transformaciones §6.2 (base académica):
- **Subquery unnesting**: Kim (1982), ACM TODS 7(3).
- **Decorrelación**: Ganski & Wong (1987), SIGMOD; "magic decorrelation" (Seshadri et al., 1996).
- **Optimización cost-based** (el principio del torneo por EXPLAIN): Selinger et al. (1979),
  "Access Path Selection in a Relational Database Management System", SIGMOD.

Libros de cabecera para auditar/ampliar el catálogo:
1. Bill Karwin — *SQL Antipatterns: Avoiding the Pitfalls of Database Programming* (Pragmatic, 2ª ed. 2022).
2. Markus Winand — *SQL Performance Explained* (2012) + https://use-the-index-luke.com (gratis).
3. Vlad Mihalcea — *High-Performance Java Persistence* (2016) + https://vladmihalcea.com.
4. Docs oficiales: PostgreSQL "Performance Tips", MySQL "Optimization", Oracle "SQL Tuning Guide".

Linters/herramientas que codifican reglas equivalentes (útiles para contrastar):
sqlfluff, SonarSource (RSPEC SQL/Java), pganalyze, EverSQL, Hypersistence Optimizer (de Mihalcea, mismo
problema que OmniTune para el lado JPA).

---

## 7. Traducción HQL/JPQL → SQL (`DialectTranslatorPort`)

1. **Heurística + LLM (MVP, sin JVM)**: el LLM traduce HQL→SQL con el esquema como contexto.
2. **Sidecar Hibernate (fiel, fase 4)**: microservicio Java/Spring Boot que usa el propio Hibernate
   (`Session.createQuery` + `hibernate.show_sql`) para emitir el SQL **real** que correría en prod.
   El backend Python lo invoca por HTTP.
3. **Spring Data**: parsear método derivado (`findByXAndY`) → HQL → estrategia 1 o 2.

> Recomendado: **MVP estrategia 1**; `DialectTranslatorPort` con segunda impl `HibernateSidecarTranslator`
> en fase 4. El puerto aísla la elección.

---

## 8. Comprobación de equivalencia

1. **Normalización AST**: comparar columnas proyectadas, tablas, predicados canonicalizados.
2. **EXPLAIN exitoso**: plan generado sin error ⇒ sintaxis y tipos cuadran.
3. **(Opcional, no-prod) muestreo**: ejecutar ambas con `LIMIT` sobre réplica y comparar hash de filas.
4. Marcar `equivalence_checked`; degradar a "sugerencia, revisa manualmente" si no se pudo probar.

---

## 9. Adaptadores de exposición (backend)

### 9.1 CLI (`adapters/cli/main.py`)
```
omniquery optimize --file query.hql --lang hql --url $DATABASE_URL
omniquery optimize "SELECT * FROM orders WHERE ..." --lang sql
```
Salida Rich: findings coloreados por severidad, diff SQL antes/después, coste antes→después.

### 9.2 HTTP (`adapters/web/app.py` + `schemas.py`)
- `POST /optimize` (`X-API-Key`, rate limit ya existente):
  ```jsonc
  { "query": "...", "language": "hql", "profile_id": "main-db", "params": {...}, "goal": "..." }
  ```
  → `OptimizationResult` serializado. **No se manda `connection_url` ni credenciales**: solo `profile_id`.
- `POST /optimize/stream` (SSE, patrón `/ask/stream`): eventos
  `translated`, `plan_before`, `findings`, `optimized`, `plan_after`, `done`.

### 9.3 Wiring (`infrastructure/container.py`)
Añadir `optimize_use_case(connection_url)` construyendo `OptimizeQueryUseCase` con los nuevos
adaptadores + `llm`, `budget`, `pii`, `store` existentes. Mismo patrón que `eda_use_case`.

### 9.4 Perfiles de conexión
Config nueva `PROFILES` (en `config.py`): mapa `profile_id -> connection_url`. El backend ya conoce
las conexiones del proyecto; el plugin solo referencia un `profile_id`. Cero secretos en el IDE.

---

## 10. Plugin IntelliJ IDEA — **OmniTune**

`pipelinepilot` es un plugin JetBrains (Kotlin, Gradle IntelliJ Plugin) que habla con un backend.
**OmniTune** replica ese patrón: el IDE es un **cliente fino** de `/optimize`.

Repo nuevo separado (no Python): `omnitune-intellij/`.
- **Plugin ID**: `com.omniquery.omnitune`
- **Display name**: "OmniTune — Hibernate/SQL Query Optimizer"

### 10.1 Stack
- Kotlin + Gradle `org.jetbrains.intellij`.
- `plugin.xml`: acción, tool window, settings, intention/quick-fix, (fase 4) inspection.
- Cliente HTTP (`OkHttp` o `java.net.http.HttpClient`) → backend OmniQuery `/optimize/stream`.

### 10.2 Flujo del dev (caso de uso central)
1. El dev **selecciona** una query Hibernate/JPA en `.java`/`.kt` (`@Query`, `createQuery`, `EntityManager`),
   o SQL nativo, o un fichero `.sql`/`.hbm.xml`/mapping.
2. `Alt+Enter` / menú contextual → **"OmniTune: Optimize query"**.
3. OmniTune detecta el lenguaje (anotación `@Query`, string SQL, fichero), extrae la query.
4. Manda `{ query, language, profile_id }` al backend (streaming).
5. Muestra resultado en tool window: SQL optimizado, findings con severidad, diff, coste antes→después,
   índices recomendados con botón **"Copy as Flyway migration"** (genera el fichero
   `V<n>__add_index_….sql` listo para el directorio de migraciones — nunca lo aplica).
6. **Quick-fix**: "Replace with optimized query" reemplaza la selección por la versión optimizada.

### 10.3 Componentes
- **Action** `OptimizeQueryAction` (editor context + intention).
- **ToolWindow** `OmniTuneToolWindow`: panel con diff (usa `DiffManager` de IntelliJ), findings, plan.
- **Settings** `OmniTuneSettings`: URL backend, API key (en `PasswordSafe`), `profile_id` por defecto,
  dialecto, toggle "validar equivalencia".
- **Intention/QuickFix** `ReplaceWithOptimizedQuery`.
- **Inspection** (fase 4) `HibernatePerfInspection`: subraya anti-patrones (`SELECT *`, N+1) on-demand /
  con debounce usando solo reglas estáticas (no llamar al LLM en cada tecla).

### 10.4 Seguridad del plugin
- API key en `PasswordSafe`, nunca en `plugin.xml`.
- El plugin **no** maneja `connection_url` ni credenciales: solo `profile_id`. El backend ya está conectado.
- Toda query enviada pasa por `sql_guard` en el backend (read-only garantizado).

---

## 11. Observabilidad, gobernanza y seguridad (reutilizar lo del repo)

- **OpenTelemetry**: spans `usecase.optimize`, `optimize.translate`, `optimize.explain_before`,
  `optimize.rewrite`, `optimize.explain_after`, igual que los nodos LangGraph actuales.
- **sql_guard** en entrada y salida (innegociable: read-only).
- **Los índices recomendados son TEXTO, jamás se ejecutan.** Regla dura: muchas DBs están
  gestionadas por migraciones del backend (Flyway/Liquibase/Alembic); un `CREATE INDEX` aplicado
  a mano desincroniza el esquema versionado y rompe test/producción. Por eso:
  1. `recommended_indexes` es una lista de strings en la respuesta — ningún código los ejecuta.
  2. `sql_guard` rechaza todo DDL por AST en cualquier camino de ejecución (test
     `TestDdlNeverExecutable` documenta el invariante).
  3. CLI/plugin presentan el DDL como "añádelo vía tu herramienta de migraciones", nunca
     como acción aplicable.
  4. Despliegue recomendado: rol de DB **read-only** — defensa en profundidad, ni la app
     podría crear índices aunque tuviera un bug.
- **PiiPolicy** sobre el esquema antes de enviarlo al LLM.
- **BudgetTracker**: el optimizador cuenta contra la cuota por sesión.
- **Logging JSON estructurado** con `session_id`.

---

## 12. Tests

- **Unit** (`tests/unit/`): cada regla de anti-patrón (SQL → findings esperados); traductor HQL→SQL;
  parser de plan (JSON Postgres/MySQL → `QueryPlan`).
- **Integration**: SQLite/Postgres efímero (fixtures `tests/eval/fixtures/`): EXPLAIN real, `IndexCatalogPort` real.
- **Eval harness** (`tests/eval/`, espejo del existente): dataset YAML de queries lentas;
  métricas `optimized_plan_cost < original_plan_cost`, `equivalence_rate`, `false_rewrite_rate`.
- **Plugin**: `IntelliJ Platform Test Framework` + backend mockeado (acción, parsing de `@Query`, quick-fix).

---

## 13. Roadmap por fases

**Fase 1 — Núcleo SQL (backend, sin IDE, sin HQL).** ✅ **HECHA** (`07349e9`)
- [x] Entidades + puertos
- [x] `PlanAnalyzerPort` (generaliza cost_guard, devuelve plan) — PG/MySQL/SQLite
- [x] `IndexCatalogPort` — PG/MySQL/SQLite
- [x] Motor de reglas (9 reglas SQL)
- [x] `OptimizeQueryUseCase` + `QueryRewriterPort` (LLM fallback)
- [x] Guard salida + selección por mejora de plan (≥1.05×) o equivalencia probada
- [x] CLI `omniquery optimize` + 44 unit tests
- [x] Fix CTE en `sql_guard.referenced_tables`

**Fase 2 — HTTP + HQL heurístico + perfiles.** ✅ **HECHA** (`097b30d`)
- [x] `POST /optimize` + `POST /optimize/stream` (SSE) en `adapters/web`
- [x] `DialectTranslatorPort` + impl LLM (HQL/JPQL→SQL) + `--lang` en CLI
- [x] `query_extractor.py` (desconcatenar `@Query` Java, `?N`→`:pN`)
- [x] Reglas Hibernate: `MULTIPLE_BAG_FETCH`, `PAGINATION_WITH_FETCH` (N+1/EAGER → plugin, F3/F4)
- [x] Reglas restantes: `IMPLICIT_CAST`, `DISTINCT_AS_FIX`
- [x] Config `PROFILES` (`PROFILES_MAP`) en `config.py`
- [ ] Persistencia de resultados (`PersistenceStore`) + spans OTel `optimize.*` → movido a F4
- [ ] Índices Oracle (`ALL_INDEXES`) → movido a F4

**Fase 3 — Plugin OmniTune MVP.** ✅ **HECHA** (repo aparte `../omnitune-intellij`, `a998bf1`)
- [x] Scaffold Kotlin + IntelliJ Platform Gradle Plugin 2.x + `plugin.xml` (IDEA CE 2024.2, `sinceBuild=242`)
- [x] `OptimizeQueryAction` + intention Alt+Enter (PSI: `@Query` con constant-folding de
      concatenación, `nativeQuery` → sql, `createQuery`/`createNativeQuery`, selección, `.sql`)
- [x] `OmniTuneToolWindow` (SQL antes/después, findings con severidad, diff via `DiffManager`,
      plan/ratio, índices con "Copy as Flyway Migration" — solo clipboard, jamás aplica) +
      Settings `Tools → OmniTune` (API key en `PasswordSafe`)
- [x] Quick-fix "Replace in Editor" (`RangeMarker` sobrevive ediciones; re-escapa como
      literal Java si el origen era anotación/argumento)
- [x] Cliente HTTP/SSE contra `/optimize/stream` (`java.net.http`, parser SSE testeado)
- [x] 13 unit tests (SSE, escape, extracción PSI). Test de action con backend mock → F4.
- [x] **Test Connection** en Settings: backend (`/health`) → API key + combo de perfiles
      (`/profiles`) → ping DB del perfil (`/profiles/{id}/check`). El chequeo de conexión
      corre SIEMPRE en OmniExplorer; el plugin nunca abre conexión a DB.
- [x] Fixes post-runIde: PasswordSafe fuera del EDT (SlowOperations) + `intentionDescriptions/`.

**Fase 4 — Fidelidad y polish.** 🟨 PARCIAL (backend hecho `430fb27`; ver Estado arriba)
- [x] Persistencia de resultados + spans OTel `optimize.*` (movidos de F2)
- [x] Índices Oracle (`ALL_INDEXES`)
- [x] Semantic cache para optimize (exact-match, TTL 15 min)
- [x] Integration tests EXPLAIN real + eval harness (`equivalence_rate`, `false_rewrite_rate`)
- [x] `spring_data`: parser de método derivado (`findByXAndY`) → HQL
- [x] Despliegue Docker local (compose + perfiles + smoke E2E)
- [x] SSE incremental real (LangGraph `OptimizeSessionGraph.astream`) — eventos por nodo
- [x] Binding de `params` reales en EXPLAIN (`param_inference.py`: placeholder→columna→literal tipado)
- [x] Fidelidad de traducción sin sidecar: `LLM_TRANSLATE_*`, `entity_mappings`
      autoritativos (HTTP/CLI/dominio), `translation_source` en respuesta, eval harness
      de traducción (gated por `OMNIQUERY_EVAL_LLM=1`)
- [x] Baseline del eval de traducción: `gpt-4o-mini` + mappings → `translation_accuracy 1.00`
- [ ] ~~`HibernateSidecarTranslator`~~ **descartado** (el eval lo hace innecesario);
      reabrir solo si un modelo 100% local no llega a 0.9
- [ ] Validación de equivalencia por muestreo (no-prod)
- [ ] Inspection en tiempo real (reglas estáticas, debounce)
- [ ] Streaming token-a-token de la explicación markdown (requiere `LlmPort.stream_chat`)
- [ ] Recomendación de índices con impacto estimado + dashboard
- [ ] Plugin: test de `OptimizeQueryAction` con backend mock, render markdown de explicación,
      publicación en Marketplace

---

## 14. Decisiones abiertas

1. **Traducción HQL**: LLM heurístico (rápido) vs sidecar Hibernate (fiel) → MVP heurístico.
   *Update 2026-07-02:* reforzado con modelo dedicado (`LLM_TRANSLATE_*`) + `entity_mappings`
   autoritativos; el eval harness de traducción decide con datos si el sidecar sigue vivo.
   *Cerrado 2026-08-27:* eval 8/8 con `gpt-4o-mini` → **sidecar descartado**.
2. **EXPLAIN en prod vs réplica**: EXPLAIN no ejecuta pero usa estadísticas reales; ¿apuntar a réplica?
3. **Equivalencia por ejecución**: solo no-prod; ¿hay réplica disponible?
4. **Dialecto prioritario**: el repo cubre PG/MySQL/Oracle/SQLite/DuckDB; ¿cuál primero?
5. **Reemplazo del `@Query`**: ¿el quick-fix reescribe el HQL original o inyecta SQL nativo (`nativeQuery=true`)?

---

## 15. Resumen ejecutivo

- Reutilizamos ~70% de OmniQuery (EXPLAIN, sql_guard, profiling, esquema, **conexión ya gestionada**,
  LLM multi-proveedor, DI).
- Añadimos: 1 caso de uso, 1 puerto inbound, 4 puertos outbound, ~5 entidades, motor de reglas,
  traductor HQL, comparador de planes; expuestos por CLI + HTTP(SSE).
- **OmniTune** = plugin IntelliJ cliente fino de `/optimize`. El dev selecciona la query Hibernate/JPA →
  la optimiza inline; sin credenciales en el IDE (solo `profile_id`).
- Seguridad intacta: **nunca se ejecuta la query del usuario**, solo `EXPLAIN` + análisis estático.
- Entrega incremental en 4 fases; la Fase 1 ya aporta valor sin tocar el IDE.
