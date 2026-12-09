# Informe Técnico — Evaluación Sombra por Cohorte, 7 Props Apostables y Mercado Causal (`shadow-market-v1` · Fase A)

> **Fecha:** 2026-12-09 (UTC-3)
> **Rama de trabajo:** `feat/shadow-market-evaluation` (desde `main` @ `ce5b42b`)
> **Rama independiente paralela (Fase C · `RISK-07`):** `fix/injury-history-team-abbreviation` @ `a82fbbf`
> **Siguiente etapa diferida (Fase B):** `lgbm-v1-prob-phase17-20261123` (no activada en este lote)
> **Estado:** Implementado y validado 100 % offline en rama; pendiente de revisión, CI en GitHub y autorización explícita del propietario para merge a `main` y despliegue.

---

## 1. Problema abordado

El tablero inicial `shadow-eval-v1` mezclaba en su veredicto global (`weighted_core_relative`) la métrica interna `MIN` (`30 %` de peso) junto a estadísticas defensivas con oferta de mercado escasa o nula (`STL`, `BLK`) y promediaba al plantel completo (incluidos suplentes de baja rotación sin líneas reales). En consecuencia, mejoras en `MIN`, `BLK` y `STL` o en suplentes `< 20` min podían presentar una impresión favorable que no reflejaba valor real sobre las **7 props apostables** ni contraste causal contra cuotas reales pre-decisión.

---

## 2. Archivos modificados

| Archivo | Propósito del cambio |
| --- | --- |
| `src/nba_stats/ml/shadow.py` | Separación de 7 props apostables (`BETTABLE_CORE_STATS`) vs auxiliares (`MIN`, `STL`, `BLK`, `TOV`, `PF`, `FGA`, `FTM`); cohortes simétricas (`market_lines`, `rotation` con promedio prepartido `>= 20.0` min, `all`) sin fallback silencioso; índice y emparejamiento causal de mercado (`odds_observations` + `odds_capture_availability`); selección determinística de captura/bookmaker/línea principal; métricas separadas de Acierto Direccional, Paper Trading H2H (WR/ROI/unidades netas con DNP `VOID`) y desacuerdos; bootstrap pareado por `game_id`; enriquecimiento de `read_shadow_comparisons()`. |
| `src/nba_stats/api/app.py` | Parámetro `cohort: Literal["market_lines", "rotation", "all"] = Query(default="all")` en `GET /api/v1/models/shadow/grade` (preservando compatibilidad backward); filtros `only_with_line`, `disagreements_only` y exposición de `available_dates` en `GET /api/v1/models/shadow/compare`. |
| `frontend/src/lib/api.ts` | Contratos TypeScript para `ShadowCohortMode`, `ShadowMarketEvaluation`, `weighted_bettable_relative`, `bettable_evaluation`, `minutes_diagnostic`, `cohort_info` y filtros/campos de inspección causal. |
| `frontend/src/components/ShadowCumulativeChart.tsx` | Nuevo modo `"bettable_relative"` (`bettableSeries`) graficando la serie acumulada ponderada de las 7 props apostables. |
| `frontend/src/components/ShadowCompareView.tsx` | Selector de cohorte (`market_lines` por defecto en UI sin fallback automático, con aviso explícito ante 0 filas); tarjeta principal sobre 7 props apostables; tarjeta diagnóstica separada para `MIN`; bloque `Evaluación Real contra el Mercado` (cobertura, exclusiones causales, acierto direccional vs Paper Trading H2H con IC 95 %, 4 buckets separados de desacuerdo y tabla por prop); toggle opcional para auxiliares; pestaña de Inspección Individual con selector de fechas disponibles y filtros de línea real/desacuerdo. |
| `tests/test_model_versioning.py` | Dos suites nuevas integrales 100 % offline (`test_shadow_phase_a_cohorts_bettable_separation_and_no_silent_fallback` y `test_shadow_phase_a_causal_market_evaluation_disagreements_bootstrap_and_api`). |
| `docs/HANDOFF.md`, `docs/AUDIT.md`, `docs/reports/2026-12-09-shadow-market-evaluation.md` | Registro de decisiones, inventario de riesgos (`RISK-08`, referencia cruzada a `RISK-07`), cobertura y veredicto. |

---

## 3. Decisiones técnicas clave

1. **Separación de 7 props apostables vs auxiliares (`src/nba_stats/ml/shadow.py`):**
   - `BETTABLE_CORE_STATS = ("pts", "reb", "ast", "pra", "pr", "pa", "ra")` con pesos uniformes `1/7` (`BETTABLE_STAT_WEIGHTS`), flagship `BETTABLE_FLAGSHIP_STATS = ("pts", "pra")` y familia propia Holm-Bonferroni (`p_value_holm_bettable`, `bettable_evaluation_status`).
   - `MIN` (`AUXILIARY_DRIVER_STATS`) se reporta aparte en `evaluation.minutes_diagnostic`; `STL`, `BLK`, `TOV`, `PF`, `FGA`, `FTM` (`AUXILIARY_SECONDARY_STATS`) permanecen en `by_stat` con `is_bettable = False`, ocultas por defecto tras el toggle en UI y excluidas del índice principal.
2. **Igualdad de universo, cohorte simétrica `>= 20.0` y cero fallback silencioso:**
   - Para `cohort="rotation"`, ambos modelos se filtran simétricamente por `(active_min + candidate_min) / 2.0 >= 20.0` (`ROTATION_MIN_PROJECTED_MINUTES = 20.0`), evitando sesgos de selección asimétrica. Se registra `sym_proj_min_by_pg` incluso en filas DNP/ausentes antes del descarte de boxscore.
   - Si una cohorte seleccionada (`market_lines` o `rotation`) arroja `0` filas emparejadas, el sistema mantiene `cohort_applied == cohort_requested`, `silent_fallback_occurred = False` y reporta muestra insuficiente explícita; nunca degrada silenciosamente a `"all"`.
   - `bettable_evaluation` y `evaluation` reciben `cohort_evaluable_player_games` y `cohort_consecutive_nba_dates` calculados sobre la cohorte solicitada para impedir que un subconjunto parcial herede la elegibilidad formal del plantel completo.
3. **Vínculo causal pre-decisión y selección determinística de mercado (`shadow-market-v1`):**
   - Solo lectura sobre `odds_observations`, `odds_capture_availability`, `prop_lines`, `game_odds`, `games`, `teams` y `players`, sin llamadas externas a The Odds API ni uso de cuotas sintéticas de fallback (`no_synthetic_fallback_odds = True`, jamás `1.87`).
   - Regla causal estricta: se aceptan únicamente observaciones donde `observed_at <= available_at <= prediction_cutoff < tipoff_utc`, identidad única de evento/jugador y pareja completa (`OVER` y `UNDER` finitos con `decimal_price > 1.0`).
   - Todas las filas apostables excluidas quedan contabilizadas bajo cinco causas explícitas: `odds_available_after_decision_cutoff`, `odds_missing_availability_marker`, `single_sided_or_incomplete_odds`, `ambiguous_player_or_event_identity` y `no_market_line_for_stat`.
   - Política determinística `latest_pre_decision_complete_pair_preferred_bookmaker_main_line`: prioriza captura pre-decisión más reciente (`available_at`, luego `observed_at`), prioridad de casa (`PREFERRED_BOOKMAKERS`: FanDuel > DraftKings > BetMGM > ...) y línea principal más equilibrada (`min |over_odds - under_odds|`), garantizando como máximo 1 oportunidad por `(canonical_matchup_key, player_id, stat)`.
4. **Separación de métricas y desacuerdos con bootstrap por partido:**
   - Se distinguen explícitamente **MAE**, **Acierto Direccional** (lado correcto excluyendo `PUSH`, sin mínimo de edge), **Win Rate (%)**, **ROI (%)** y **Unidades netas (1u)**.
   - El Paper Trading Sombra H2H evalúa a Activo y Candidato bajo los umbrales inmutables de producción (`DEFAULT_MIN_EDGE_BY_STAT`) y exclusiones oficiales (`AUTO_TRACK_EXCLUDED_STATS`), liquidando jugadores DNP (`actual_min == 0.0` / `confirmed_dnp` / `unknown_absence`) como `VOID` (excluidos del denominador de WR y ROI).
   - Los IC 95 % de `delta_win_rate_pct_ci95`, `delta_roi_pct_ci95`, `delta_net_units_ci95` y `delta_acc_pct_ci95` utilizan bootstrap pareado agrupado por `game_id`, fallando cerrado a `None` cuando hay `< 2` partidos.
   - Los desacuerdos se desglosan sin mezclar en: `opposite_sides_all_lines`, `opposite_sides_picks`, `only_candidate_picks`, `only_active_picks` y `both_same_side_picks`.
5. **Preservación de producción y contratos:**
   - El backend mantiene `cohort="all"` por defecto en `/api/v1/models/shadow/grade` y `protocol_version == "shadow-eval-v1"`.
   - `auto_promotion_enabled` permanece `False`; modelo activo (`legacy-prod-20261126`), `tracked_picks`, ROI oficial y `DEFAULT_MIN_EDGE_BY_STAT` no se modifican ni se recalibran retrospectivamente.

---

## 4. Resultados de pruebas y verificación offline

Ejecución 100 % offline (`APP_ENV=test`, `HF_DATASET_REPO=""`, `HF_TOKEN=""`, `THE_ODDS_API_KEY=""`) sobre Windows / Python 3.12.16. La suite completa con cobertura (`340 passed`, `Coverage floors passed`) y el contrato Chromium (`8/8 passed`) se ejecutaron inmediatamente antes de recortar la línea en blanco final de `tests/test_model_versioning.py` señalada por `git diff --check`; tras ese recorte cosmético de EOF se re-ejecutaron `pytest -q tests/test_model_versioning.py`, Ruff (`F821` y completo) y `git diff --check`:

| Verificación | Comando | Resultado observado |
| --- | --- | --- |
| Tests focalizados de Sombra y Market Eval (post-ajuste EOF) | `uv run --no-sync pytest -q tests/test_model_versioning.py` | **10 passed** |
| Suite backend completa + cobertura (previa al recorte de línea EOF) | `uv run --no-sync pytest -q --cov --cov-report=json` | **340 passed**, 0 failed (`238.09 s`, 6 warnings) |
| Pisos de cobertura | `uv run --no-sync python scripts/check_coverage.py` | **`Coverage floors passed`** — Global: `85.20%` líneas (`11467/13459`), `71.32%` ramas (`2930/4108`), combinado `81.95%` (piso `81%`/`67%`); `shadow.py`: `90.97%` líneas (`1481/1628`), `73.92%` ramas (`445/602`), combinado `86.37%` |
| Lint estático Ruff (`F821` global + 31 rutas de CI incl. `shadow.py` y `test_model_versioning.py`) | `uv run --no-sync ruff check --select F821 src/ tests/ scripts/` y `uv run --no-sync ruff check ...` | **`All checks passed!`** en ambos comandos |
| Frontend TypeScript + Build PWA | `Push-Location frontend; npx.cmd tsc --noEmit; npm.cmd run build; Pop-Location` | **Exit 0** (`tsc -b && vite build`, 1650 módulos transformados, SW generado en `2.42 s`) |
| Contrato cross-version y UI/SW en Chromium headless | `uv run --no-sync python scripts/run_browser_contract.py` | **`8/8 passed`** (exit 0; incluyó clic a pestaña `Sombra` sin `pageerror` ante respuesta mínima `{}`) |

*(Nota: se añadieron 2 tests completos en `tests/test_model_versioning.py`, pasando el total de la suite completa de 339 tests en Fase C a 340 tests en Fase A, aunque cabe notar que Fase A parte de `main` @ `ce5b42b` que tenía 338 tests y suma 2 propios = `340 passed`.)*

---

## 5. Limitaciones, riesgos pendientes y próximos pasos

1. **Muestra exploratoria vs formal en mercado real (`MARKET_EVAL_MIN_GAMES = 30`, `MARKET_EVAL_MIN_DECIDED_PICKS = 100`):** Mientras no se acumule volumen suficiente de jornadas con cuotas pre-decisión reales en `odds_observations`, la sección de mercado mostrará el distintivo `Exploratorio` y amplios intervalos bootstrap.
2. **Resolución de `event_id` en snapshots antiguos de mercado:** `_build_causal_market_index` enlaza `odds_observations.event_id` contra `(game_date, home_team, away_team)` mediante `prop_lines`, `game_odds` o `games` oficial. Si existiera una captura en `odds_observations` sin registro en ninguna de esas tablas o con identidad ambigua, el matcher falla cerrado (`no_market_line_for_stat` o `ambiguous_player_or_event_identity`).
3. **Dependencia independiente de `RISK-07` (Fase C) y `DEPLOY-02`:** La cobertura `team_abbreviation` en lesiones nuevas y la señal WOWY dependen de integrar por separado `fix/injury-history-team-abbreviation` (`a82fbbf`); `DEPLOY-02` (rollback activo) sigue documentado como deuda operativa en `docs/AUDIT.md`.
4. **Fase B diferida (`lgbm-v1-prob-phase17-20261123`):** No se activó ni se integró el candidato probabilístico; antes de habilitarlo deberán verificarse sus artefactos, contratos de esquema, calibración, memoria y latencia bajo los límites de Cloud Run (2 vCPU / 2 GiB).
5. **Verificación visual online en Vercel Preview / Producción:** Las pruebas ejecutadas aquí son 100 % offline con fixtures sintéticos; la lectura real contra DuckDB productiva se observará en el Preview o tras autorización de merge/despliegue.

---

## 6. Veredicto

- **Veredicto técnico para integración en rama / Draft PR (`feat/shadow-market-evaluation`):** **GO**. Todas las validaciones offline (340 tests backend, pisos de cobertura, Ruff completo de CI, TypeScript, Vite build y 8/8 contrato Chromium) pasaron tras los últimos cambios de código sin mutar modelo activo, `tracked_picks`, ROI oficial ni consumir créditos de API.
- **Veredicto para merge automático a `main` o despliegue productivo:** **NO-GO sin autorización explícita del propietario** y revisión del CI remoto en los Draft PR independientes de Fase C y Fase A.
