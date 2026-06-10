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

## ⏳ Estado de implementación (2026-06-10, rama `feature/query-optimization`)

**Fase 1 COMPLETADA** (`07349e9`) · **Fase 2 COMPLETADA** (`097b30d`).
Verificado: 288 unit tests, ruff, mypy, bandit, smoke CLI (ejemplo §6.1 con `@Query` Java
crudo + `?1` → extraído → colapsado por `REDUNDANT_SELF_SUBQUERY`, 0 LLM) y smoke HTTP
(`POST /optimize` con `profile_id`, 200 + rewrite; perfil desconocido → 400).

| Pieza | Estado | Notas |
|---|---|---|
| Entidades dominio (§3) | ✅ | `domain/entities/optimization.py` + `RewriteCandidate`. |
| Puerto inbound (§4) | ✅ | Nombre real: `QueryOptimizerUseCase` (no `QueryOptimizerPort`). |
| `PlanAnalyzerPort` + adapter (§4) | ✅ | PG/MySQL/SQLite. Oracle/DuckDB → `None` (sin plan portable). |
| `IndexCatalogPort` + adapter (§4) | ✅ | PG/MySQL/SQLite. Oracle (`ALL_INDEXES`) pendiente. |
| `QueryRewriterPort` + LLM adapter (§4) | ✅ | Fallback sobre `LlmPort.chat`; salida re-guardada. |
| `DialectTranslatorPort` HQL→SQL (§4, §7) | ✅ | `LlmHqlTranslatorAdapter` (heurístico LLM); sidecar Hibernate F4. `spring_data` sigue rechazado. |
| `OptimizeQueryUseCase` (§5) | ✅ | Sin persistencia (paso 12) ni spans OTel propios (§11) aún. |
| Reglas estáticas (§6) | ✅ 11 | Las 10 del plan + `ORDER_BY_NO_LIMIT` extra. |
| Reglas Hibernate (§6) | ✅ 2/4 | `MULTIPLE_BAG_FETCH`, `PAGINATION_WITH_FETCH` (texto HQL). `N_PLUS_ONE`/`EAGER_FETCH_ABUSE` necesitan anotaciones de entidad → plugin (F3/F4). |
| Preprocesado `@Query` (§6.1) | ✅ backend | `query_extractor.py`: desconcatena Java, unescapa, `?N`→`:pN`. Lado PSI en plugin (F3). |
| Rewrites AST (§6.2) | ✅ 3 | IN→EXISTS, redundant-self-subquery (PK probado), sqlglot optimizer (no probado, solo gana con plan medido). Projection pruning / CTE extraction vía sqlglot pipeline. |
| Pipeline dos niveles (§6.3) | ✅ parcial | Ruta rápida sin LLM + `asyncio.gather` (índices‖plan). No LangGraph dedicado ni semantic cache ni streaming de explicación. |
| CLI `omniquery optimize` (§9.1) | ✅ | Con `--lang sql\|hql\|jpql`, `--file`, `--goal`. |
| `POST /optimize` + SSE (§9.2) | ✅ | SSE emite desde resultado terminado; emisión incremental real con LangGraph (F4). |
| Config `PROFILES` (§9.4) | ✅ | `PROFILES_MAP="id=url;id2=url2"`; `profile_id` desconocido → 400. |
| Plugin OmniTune (§10) | ❌ Fase 3 | |
| Tests (§12) | ✅ unit | 60+ nuevos (reglas, rewrites, parsers, extractor, perfiles). Integration EXPLAIN real + eval harness pendientes. |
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

**Fase 3 — Plugin OmniTune MVP.** ⬜ PENDIENTE (repo aparte `omnitune-intellij/`)
- [ ] Scaffold Kotlin + Gradle `org.jetbrains.intellij` + `plugin.xml`
- [ ] `OptimizeQueryAction` (extracción PSI de `@Query`/`createQuery`/SQL)
- [ ] `OmniTuneToolWindow` (diff, findings, plan) + Settings (`PasswordSafe`)
- [ ] Quick-fix "Replace with optimized query"
- [ ] Cliente HTTP contra `/optimize/stream`

**Fase 4 — Fidelidad y polish.** ⬜ PENDIENTE
- [ ] `HibernateSidecarTranslator` (traducción exacta vía Hibernate real)
- [ ] Validación de equivalencia por muestreo (no-prod)
- [ ] Inspection en tiempo real (reglas estáticas, debounce)
- [ ] Semantic cache para optimize + streaming de explicación markdown
- [ ] Integration tests EXPLAIN real + eval harness (`equivalence_rate`, `false_rewrite_rate`)
- [ ] Recomendación de índices con impacto estimado + dashboard

---

## 14. Decisiones abiertas

1. **Traducción HQL**: LLM heurístico (rápido) vs sidecar Hibernate (fiel) → MVP heurístico.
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
