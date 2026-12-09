# Informe de Revisión Técnica Independiente, Integración Controlada y Preparación de Despliegue — Fase C (`RISK-07`) + Fase A (`RISK-08`)

> **Fecha:** 2026-12-09 (UTC-3)
> **Rama de integración:** `integration/shadow-market-and-risk07`
> **Base (`origin/main`):** `ce5b42b988a3cc0484c7817c1085829e0ef1fdc8`
> **Origen Fase C (`fix/injury-history-team-abbreviation`):** `a82fbbf9ccc6265a943b5041fb5c61977a834dc8` (CI remoto verde: Run `48318570468` · merge `1fc5788`)
> **Origen Fase A (`feat/shadow-market-evaluation`):** `756032af2bf0e580c611286c2e488fbbf8a66699` (CI remoto verde: Run `48325109911` · merge `ee41759`)
> **Estado operativo:** Validada 100 % offline y publicada en rama de integración (`git push` a GitHub); **sin merge a `main`, sin despliegue a Cloud Run/Vercel, sin mutar `tracked_picks`, sin activar Fase B y con `0` créditos pagados de The Odds API.**

---

## 1. Resumen ejecutivo y veredicto

**Veredicto para producción:** **GO CONDICIONADO** (no autoriza merge automático ni despliegue hasta completar las precondiciones listadas abajo).

La integración conjunta de **Fase C (`RISK-07`)** y **Fase A (`RISK-08`)** corrigió un **bloqueante `P0` crítico** detectado por la auditoría técnica independiente —que solo se manifestaba al combinar ambas ramas— junto con **1 hallazgo `P1` de memoria/rendimiento en Cloud Run (`2 GiB`)**, **2 hallazgos `P2`** (completitud de boxscore/`VOID` en `/compare` y compatibilidad cruzada frontend/backend) y **1 mejora `P3`** de semántica visual.

### Condiciones obligatorias antes de `main` y despliegue productivo

1. **Aprobación explícita del propietario** para abrir/aprobar el PR a `main` y autorizar el corte productivo.
2. **Validación remota en GitHub Actions CI** mediante Draft PR `integration/shadow-market-and-risk07 → main` (`.github/workflows/ci.yml` ejecuta `push` sobre `main`/`feat/**`/`fix/**`/`release/**` y `pull_request` hacia `main`).
3. **Validación previa en solo lectura sobre copia aislada del snapshot durable real en HF** (`scripts/validate_shadow_isolated.py --db ... --manifest ...` + `scripts/release/verify_production_snapshot.py`), dado que en este entorno offline no existen `data/warehouse/nba.duckdb` ni credenciales de Hugging Face.
4. **Orden obligatorio y precondición `DEPLOY-02`:** desplegar **1º Backend Cloud Run (V2) → 2º Frontend Vercel (V2)**, registrando antes el digest inmutable (`sha256:...`) de la revisión V1 y drenando el escritor único (`maxScale=1`) antes de cualquier rollback.

---

## 2. Revisión técnica independiente (Auditoría distinta del implementador)

Se ejecutó una auditoría independiente de solo lectura en contexto limpio sobre las ramas publicadas (`a82fbbf` y `756032a`) frente a `main` (`ce5b42b`) mediante agente worker aislado (`gemini-4-hydrogen`, tras alcanzar límites externos de cuota en intentos previos con Codex y Claude Opus).

| Severidad | ID / Área | Hallazgo confirmado | Estado y remediación integrada | Evidencia de verificación |
| --- | --- | --- | --- | --- |
| **P0 (Bloqueante)** | **Paridad Activo vs Sombra al unir Fase C + Fase A** (`src/nba_stats/ml/shadow.py`, `src/nba_stats/simulator/what_if.py`) | `capture_slate_shadow_predictions()` invocaba `active_simulator.simulate_team()` con `source="shadow_active_ref"`, `prediction_cutoff=None` e `is_back_to_back=False`. Al poblar Fase C `injury_observations.team_abbreviation`, el Candidato recibía ausencias `confirmed_out`, señales WOWY y descanso real, mientras el Activo legacy quedaba con `boundary=None`, **0 lesiones** y B2B falso. Además, simplemente activar `prediction_cutoff` hacía que `legacy-prod-20261126` (`unified=False`) devolviera `scenario=None` para jugadores `is_out`, dejando `active_value=None` y rompiendo `both_pred_finite` en `grade_prospective_shadow()` (perdiendo contabilidad `VOID` DNP y pares si el jugador terminaba jugando). | **Resuelto en rama:** `capture_slate_shadow_predictions()` pasa `prediction_cutoff=now_utc`, calcula/transmite `is_back_to_back` causal por equipo (`home_b2b`/`away_b2b` o fallback `< boundary.before_date` en `team_game_logs`) y puebla `active_projs` en `0.0` cuando `r.get("is_out")` con `scenario=None`. | `test_phase_c_and_phase_a_shadow_capture_injury_and_b2b_parity` (`tests/test_model_versioning.py`) |
| **P1 (Alto)** | **Escaneos completos DuckDB y riesgo OOM en Cloud Run `2 GiB`** (`src/nba_stats/ml/shadow.py`) | `_build_official_game_index()` y `_build_causal_market_index()` escaneaban `odds_observations`, `player_game_logs`, `prop_lines`, `game_odds`, `games` y `players` sin acotar por fecha/evento; `read_shadow_comparisons()` parseaba JSON de todo el historial antes de aplicar `limit` y recorría eventos linealmente. | **Resuelto en rama:** índices acotados por rango `game_date` + `game_id` usando parámetros `UNNEST` compatibles con conexiones `read_only=True` (sin tablas temporales), descubrimiento de `available_dates` con `QUALIFY row_number()`, lookup `O(1)` por `event_id` y recorte anticipado cuando no hay post-filtros de mercado. | Benchmark multi-mes (`scripts/validate_shadow_isolated.py --synthetic-scale`): `1,27–1,45 s` `grade`, `54.57 ms` `compare`, `80.67 MiB` heap pico, `315.13 MiB` RSS |
| **P2 (Medio)** | **Guardia `team_tot_min >= 235.0` y DNPs sin log como `"Pend."` en `/compare`** (`src/nba_stats/ml/shadow.py`, `frontend/src/lib/api.ts`, `ShadowCompareView.tsx`) | `read_shadow_comparisons()` no exigía `team_tot_min >= 235.0` y dejaba filas DNP sin registro en `player_game_logs` como `market_ou_winner=None` (`"Pend."`) en lugar de `"VOID"`; la unión TypeScript omitía `"VOID"`. | **Resuelto en rama:** aplicada guardia `team_tot_min >= 235.0`, liquidación `"VOID"` consistente para DNPs sin log o con `min <= 0.0`, `"VOID"` añadido a `ShadowComparisonRow.market_ou_winner` y renderizado `"DNP"` en tabla. | `test_shadow_compare_incomplete_boxscore_and_missing_log_dnp_void` + Playwright Chromium |
| **P2 (Medio)** | **Desfase cross-version Frontend V2 contra Backend V1 (`ce5b42b`)** (`ShadowCompareView.tsx`) | Si Vercel V2 hablaba con Cloud Run V1 (`ce5b42b`), mostraba `"Cohorte aplicada: Con línea real · sin fallback"` sobre respuesta `"all"`, etiquetaba el índice de 8 stats (con `MIN`) como `"7 Props Apostables"` y dejaba el gráfico vacío buscando `bettable_weighted_relative`. | **Resuelto en rama:** guardas explícitas `hasCohortSupport`, `hasBettableSupport` y `hasBettableChart` con etiqueta `"Todo el plantel (backend heredado)"` y fallback visual a serie `core_relative`. | Playwright Chromium (`shadow_new_fe_legacy_be_ce5b42b: passed`) |
| **P3 (Bajo)** | **Barras de progreso globales vs cohorte** (`ShadowCompareView.tsx`) | Las barras superiores mostraban jornadas y player-games globales (`"all"`) mientras el estado formal evaluaba `cohort_consecutive_nba_dates` / `cohort_evaluable_player_games`. | **Resuelto en rama:** barras enlazadas a contadores de la cohorte activa manteniendo referencia global como texto secundario cuando `cohort !== "all"`. | Inspección + Playwright Chromium |
| **P3 (Bajo / Documentado)** | **Capturas ESPN `completeness="partial"` y `RISK-03`** (`src/nba_stats/ml/shadow.py`, `injury_history.py`) | Una entrada malformada marca la captura como `"partial"` (`confirmed_out_by_team` y `wowy.py` la consumen, mientras `verify_injury_capture_at_cutoff()` la excluye del KPI `verified_injury_capture_coverage`). Además, payloads reales sin `athlete.id` conservan matching conservador *fail-closed* por nombre (`RISK-03`). | **Documentado sin relajar controles:** se mantiene semántica estricta *fail-closed* para no inflar cobertura verificada con capturas incompletas. | Inspección de código |

### Verificación de invariantes auditados

- **Ausencia de leakage temporal (Fase A):** cortes causales `observed_at <= available_at <= prediction_cutoff < tipoff_utc` (`shadow.py`), rechazo *fail-closed* de capturas futuras o sin marcador de disponibilidad, resolución oficial por fecha/enfrentamiento exactos y boxscore completo (`>= 235.0` min).
- **Parser ESPN y efecto en motor activo (Fase C):** `extract_espn_team_abbreviations()` valida esquemas `athlete.team` (incluidas 6 abreviaturas no estándar `GS/NO/NY/SA/UTAH/WSH`, traspasos dentro de `athlete.team`, payloads malformados y ausencia de `athlete.id`); `tracked_picks` y el motor activo (`OddsService._resolve_out_player_ids` vía `by_name`) no se alteran; el historial `append-only` previo con `NULL` permanece inmutable.

---

## 3. Integración controlada y archivos modificados

- **Secuencia Git:** rama `integration/shadow-market-and-risk07` creada desde `ce5b42b` (`origin/main`) → merge Fase C (`1fc5788`) → merge Fase A (`ee41759`) → reconciliación documental sin pérdida histórica (`docs/ROADMAP.md` conserva los `25/25` IDs `0.1–3.6`; `docs/AUDIT.md` conserva todos los IDs históricos + `DEPLOY-02`, `RISK-07`, `RISK-08`) → remediación P0–P3 y preparación de despliegue.
- **Archivos tocados sobre el merge:**
  - Código/UI/Tests: [src/nba_stats/ml/shadow.py](../../src/nba_stats/ml/shadow.py), [frontend/src/lib/api.ts](../../frontend/src/lib/api.ts), [frontend/src/components/ShadowCompareView.tsx](../../frontend/src/components/ShadowCompareView.tsx), [tests/test_model_versioning.py](../../tests/test_model_versioning.py)
  - Scripts de validación y contratos: [scripts/run_browser_contract.py](../../scripts/run_browser_contract.py), [scripts/rehearse_deploy02_rollback.py](../../scripts/rehearse_deploy02_rollback.py), [scripts/validate_shadow_isolated.py](../../scripts/validate_shadow_isolated.py)
  - Documentación: [docs/AUDIT.md](../AUDIT.md), [docs/DEPLOYMENT.md](../DEPLOYMENT.md), [docs/HANDOFF.md](../HANDOFF.md), [docs/reports/2026-12-09-integration-shadow-market-and-risk07.md](2026-12-09-integration-shadow-market-and-risk07.md)

---

## 4. Resultados de verificación offline (ejecutados después de la última edición)

Entorno estricto offline: `APP_ENV=test`, `HF_DATASET_REPO=""`, `HF_TOKEN=""`, `THE_ODDS_API_KEY=""`.

| Verificación | Comando | Resultado observado exacto |
| --- | --- | --- |
| **TypeScript** | `Push-Location frontend; npx.cmd tsc --noEmit; Pop-Location` | Exit `0` (sin errores) |
| **Frontend Build + PWA** | `Push-Location frontend; npm.cmd run build; Pop-Location` | `✓ built in 2.75s` · `1650` módulos · precache PWA `12` entradas (`666.33 KiB`) · bundle principal `609.74 kB` (`155.80 kB` gzip, aviso conocido `RISK-04`) |
| **Suite completa pytest + cobertura** | `uv run --no-sync pytest -q --cov --cov-report=json` | **`343 passed, 6 warnings in 267.67s (0:04:27)`** |
| **Pisos de cobertura (`reports/coverage.json`)** | `uv run --no-sync python scripts/check_coverage.py` | **`Coverage floors passed`** · Global: `82.18%` (`85.36%` líneas `11,575/13,560`, `71.77%` ramas `2,980/4,152`) · `shadow.py`: `87.39%` (`91.65%` líneas `1,570/1,713`, `75.87%` ramas `481/634`) · `injury_history.py`: `87.54%` (`91.02%` líneas `223/245`, `79.63%` ramas `86/108`) · `injuries.py`: `83.19%` (`86.56%` líneas `161/186`, `71.15%` ramas `37/52`) |
| **Recovery suite (`scripts/release`)** | `uv run --no-sync pytest -q scripts/release/test_recovery.py --confcutdir=. -p tests.conftest` | **`3 passed in 6.90s`** |
| **Ruff (`F821` + CI completo + nuevos scripts)** | `uv run --no-sync ruff check --select F821 src/ tests/ scripts/` y lista CI + scripts | **`All checks passed!`** |
| **Contrato Chromium + Cross-Version Real** | `uv run --no-sync python scripts/run_browser_contract.py` | **`8/8 passed`** matriz combinadas/chat + `eligibility_422`, `retry_idempotency`, `service_worker_control`, `pwa_update_reload`, `shadow_full_new_fe_new_be`, `shadow_empty_market_no_fallback`, `shadow_new_fe_legacy_be_ce5b42b`, `shadow_old_fe_ce5b42b_real_new_be_http` en **`passed`**, `page_errors: []`, 0 URLs bloqueadas |
| **Ensayo ADR-0002** | `uv run --no-sync python scripts/rehearse_adr0002_recovery.py` | **`9/9` etapas en `PASS`** (FS-007 y bloqueo CAS `HTTP 412`) |
| **Ensayo Rollback `DEPLOY-02` (`V1 ↔ V2`)** | `uv run --no-sync python scripts/rehearse_deploy02_rollback.py` | **`PASS` 7/7 etapas** con código real extraído de `ce5b42b` vs `HEAD` (`V1 seed -> V2 RO -> V2 write -> V1 RO rollback -> V1 write rollback + F-STORE-007 -> V2 stale CAS 412 CONFLICT -> V2 forward recovery`) |
| **Validación aislada a escala multi-mes** | `uv run --no-sync python scripts/validate_shadow_isolated.py --synthetic-scale` | **`PASS`** (`read_only_sha256_preserved: true`, `11.51 MB`, `43,200` `player_game_logs`, `50,400` `odds_observations`, `12,000` `prediction_snapshots`, `6,030` `injury_observations`, `740` `tracked_picks`) · Latencias: `market_lines=1,272.25 ms`, `rotation=1,355.41 ms`, `all=1,452.00 ms`, `compare=54.57 ms` (`70` filas) · `injury_pre_phase_c_teams=0` → `injury_post_phase_c_teams=30` · Pico heap Python `80.67 MiB`, RSS `262.90 → 315.13 MiB` |

---

## 5. Matriz de compatibilidad FE/BE, orden de despliegue y rollback (`DEPLOY-02`)

| Combinación | Resultado verificado | Comportamiento observado |
| --- | --- | --- |
| **FE Nuevo ↔ BE Nuevo** | **PASS (Chromium + FastAPI)** | Cohorte por defecto `market_lines`, switch `rotation`/`all`, banner explícito sin fallback en cohorte vacía, 7 props apostables + `Diagnóstico MIN`, desacuerdos separados, filtros individuales y badge `DNP` (`VOID`). |
| **FE Viejo (`ce5b42b`) ↔ BE Nuevo (`HEAD`)** | **PASS (HTTP real `127.0.0.1:4194`)** | Cliente real transpiled `ce5b42b` (`loginSession` + `fetchShadowGrade` + `fetchShadowComparisons`) recibe `protocol_version="shadow-eval-v1"`, `weighted_core_relative`, `cumulative_evolution.core_weighted_relative`, `by_stat` y filas `fanduel` sin errores ni regresiones. |
| **FE Nuevo ↔ BE Viejo (`ce5b42b`)** | **PASS degradado seguro (Chromium)** | Tras corrección P2, muestra `"Todo el plantel (backend heredado)"`, encabezado `"8 Stats Core · backend heredado"` y fallback visual del gráfico a `core_relative`; sin soporte de mercado causal ni cohortes hasta actualizar Cloud Run. |
| **FE Viejo ↔ BE Viejo** | **PASS (`8/8 passed`)** | Preservado en matriz de compatibilidad y en `scripts/rehearse_deploy02_rollback.py`. |

- **Orden seguro de despliegue:** **1º Backend Cloud Run (V2) → 2º Frontend Vercel (V2)**.
- **Rollback `DEPLOY-02`:** Procedimiento operativo documentado en [docs/DEPLOYMENT.md](../DEPLOYMENT.md#ventana-segura-fase-c--fase-a-orden-de-despliegue-rollback-deploy-02-verificado-y-validación-aislada) y actualizado en [docs/AUDIT.md](../AUDIT.md): registrar digest `sha256:...` de la revisión V1 antes de desplegar V2, drenar el escritor único (`maxScale=1`) antes de conmutar tráfico, no truncar el snapshot durable en Hugging Face y verificar `F-STORE-007` sobre cualquier recuperación.

---

## 6. Riesgos pendientes fuera de alcance de este lote

1. **Snapshot productivo real aún no ensayado localmente:** por política de aislamiento (`HF_TOKEN` ausente localmente), `scripts/validate_shadow_isolated.py --db ... --manifest ...` debe ejecutarse sobre copia aislada antes del corte en Cloud Run.
2. **CI remoto sobre el commit integrado:** ejecutar vía Draft PR `integration/shadow-market-and-risk07 → main` antes del merge final.
3. **`RISK-03` y cobertura inicial `cohort="market_lines"`:** hasta que acumulen jornadas post-despliegue con líneas pre-decisión y `team_abbreviation` poblado tras el corte, `market_lines` puede mostrar inicialmente `0` filas emparejadas sin fallback silencioso (`silent_fallback_occurred=False`).
4. **Fase B diferida (`lgbm-v1-prob-phase17-20261123`):** sigue desactivada a la espera de verificación dedicada de artefacto, contratos, calibración, memoria y latencia en Cloud Run.
5. **Deudas históricas preservadas:** `RISK-01..06` (pérdida de disco efímero previa al commit HF, bundle > 500 kB `RISK-04`), `DEPLOY-02` en entorno vivo de Cloud Run (digest + drain entre revisiones), `scheduler` pausado (`disabled_manually`) hasta validación post-despliegue.
