# Evaluación Prospectiva Activo vs Sombra y Dashboard (`shadow-eval-v1`)

> **Fecha:** 2026-12-07 (UTC-3)
> **Rama de trabajo:** `feat/shadow-evaluation-dashboard` (desde `main` @ `fa9ab0e`)
> **Modelo activo:** `legacy-prod-20261126` (sin modificaciones)
> **Modelo sombra evaluado:** `lgbm-v1-phase14-20261123` (política `raw` + `median_l10` en `STL/BLK`)
> **Promoción automática:** deshabilitada (`auto_promotion_enabled = false`)

---

## 1. Auditoría inicial sobre el snapshot durable (`d1ef6a6d`)

Se descargó en solo lectura una copia aislada fuera de Git del snapshot productivo de Hugging Face (`gonzalo-agostino/nba-stats-data` @ `d1ef6a6d4f0d88b5e45a35b78dd1ab6fd0a23d57`, `2026-12-07 11:18:24 UTC`, `40.120.320` B, SHA-256 `59d871ab45717b458d0033bb408b94e025d12da74aa3bb73942c7a287d509d0f`). La verificación con `scripts/release/verify_production_snapshot.py` aprobó migraciones 001–007, idempotencia, integridad referencial y paridad de las 25 tablas (`referential_checks: PASS`).

### Hallazgos verificados y correcciones aplicadas (Etapa 1)

1. **Resolución y deduplicación rotas para IDs sintéticos `espn_*`:** las 16 corridas (80 player-games) del `2026-12-07` capturadas antes del rollover del live scoreboard de NBA CDN quedaron registradas con `game_id = espn_401937103..401937106`. El join anterior exigía igualdad literal `s.game_id = l.game_id` y deduplicaba por `game_id`, por lo que nunca habrían resuelto ni se habrían fusionado con capturas oficiales posteriores.
   - **Corrección:** resolución canónica de solo lectura en `src/nba_stats/ml/shadow.py` (`_build_official_game_index`, `_resolve_shadow_game`, `_canonical_matchup_key`) sin mutar tablas append-only. Falla cerrado (*fail-closed*) ante identidades ambiguas (`ambiguous_game_resolution`), partidos aplazados/reprogramados (`date_mismatch_rejected`), discrepancias de equipo (`team_mismatch_rejected`) o boxscores incompletos/no finalizados.
2. **Hook automático de captura sombra roto silenciosamente en `/api/v1/props/snapshot`:** `src/nba_stats/api/app.py` llamaba `state["injury_service"].get_today_injuries(...)`, método inexistente en `InjuryService` (firma real: `get_injuries(force_refresh: bool = False)`).
   - **Corrección:** corregida la llamada a `get_injuries(force_refresh=False)` y añadida observabilidad explícita (`_record_shadow_capture_event`, `logger.exception`, expuesta en `GET /api/v1/usage/status` y `GET /api/v1/models/shadow/grade`).
3. **Sync CDN sin considerar partidos sombra pendientes:** `src/nba_stats/data/cdn_sync.py` y `_has_ungraded_recent_picks()` en `app.py` solo inspeccionaban `tracked_picks` y `tracked_parlays`.
   - **Corrección:** incorporada detección de partidos pendientes (oficiales y sintéticos `espn_*`) de `prediction_runs (source = 'shadow_candidate')`.
4. **Cobertura de capturas contra partidos oficiales:** añadida auditoría por fecha y agregada (`capture_coverage`), midiendo `8/9` partidos (`88,89 %`) en las dos fechas finalizadas de `d1ef6a6d` (`2026-12-05`: `2/2`, `2026-12-06`: `6/7`, `2026-12-07`: `4` pendientes).

---

## 2. Protocolo estadístico (`shadow-eval-v1`)

Implementado en `src/nba_stats/ml/shadow.py` y expuesto en `GET /api/v1/models/shadow/grade`:

- **Muestra estrictamente prospectiva e idéntica:** solo filas con `prospective_eligible = true`, `retrospective = false`, y `prediction_cutoff < tipoff_utc`, `generated_at < tipoff_utc`, `available_at < tipoff_utc`. El emparejamiento primario Activo vs Sombra exige únicamente finitud de `(actual, active, candidate)` con `min > 0` (nunca recortado por nulos en baselines secundarios `ewma`/`median_l10`).
- **Separación estricta de experimentos:** los snapshots se segmentan por `(active_model_id, candidate_model_id, rotation_policy, protocol_version)`. Nunca se mezclan cohortes distintas; cualquier corrida de otra cohorte se contabiliza en `excluded_other_experiments_snapshots` y se lista en `available_experiments`.
- **Bootstrap emparejado por partido:** `2.000` réplicas con semilla reproducible (`20261204`) agrupadas por `canonical_game_id` (`cluster_unit = "game_id"`), con IC del 95 % para MAE de ambos modelos, Δ MAE, `% mejora MAE` y Δ RMSE. Si `n_games < 2`, los IC y p-valores devuelven `null` (*fail-closed*).
- **Umbral de mejora práctica:** `min_practical_mae_improvement_pct = 2.0 %` (configurable por parámetro y query param). Un intervalo que excluye 0 pero cuya mejora puntual es `< 2,0 %` **no** declara superioridad y se clasifica como `inconclusive` (`below_practical_improvement_threshold`).
- **Control de comparaciones múltiples:** ajuste escalonado **Holm-Bonferroni** sobre la familia predefinida de 8 estadísticas principales (`CORE_EVAL_STATS`: `min, pts, reb, ast, pra, pr, pa, ra`) y adicionalmente sobre todas las estadísticas evaluadas.
- **Agregación global sin mezclar escalas:** nunca se promedian ni suman errores absolutos de métricas en escalas distintas. La evaluación global utiliza la **mejora relativa ponderada de MAE (%)** sobre las 8 estadísticas core con pesos explícitos uniformes (`0,125` c/u), estimando su IC 95 % mediante bootstrap conjunto por partido que preserva la covarianza intra-partido entre estadísticas.
- **Diferenciación explícita de etapas y estados:**
  - **Por estadística:**
    - `insufficient`: `< 10` partidos o `< 100` observaciones emparejadas → `insufficient_sample`.
    - `preliminary`: `>= 10` partidos y `>= 100` observaciones (por debajo del mínimo formal).
    - `formal`: `>= 30` partidos y `>= 300` observaciones (requiere además `p_holm < 0,05` y `|mejora %| >= 2,0 %`).
  - **Global:**
    - Exige `>= 14` jornadas NBA consecutivas válidas, `>= 2.000` player-games evaluables y las 8 stats core en etapa `formal`.
    - Mientras no se cumpla, `evaluation.status` permanece obligatoriamente en `insufficient_sample` (y el tablero distingue por separado la lectura exploratoria diaria `exploratory_status`).
    - En etapa formal: `candidate_inferior` si hay regresión práctica significativa ponderada o en alguna stat insignia (`pts`, `pra`, `min`); `candidate_superior` si la mejora ponderada supera `+2,0 %` con IC 95 % `> 0` y sin regresión formal en ninguna stat core; en caso contrario `inconclusive`.

---

## 3. Resultados comprobados en solo lectura sobre el snapshot `d1ef6a6d`

- **Estado formal:** `insufficient_sample` (`2/14` jornadas consecutivas, `160/2.000` player-games evaluables, `8` partidos resueltos; `80` player-games pendientes del `2026-12-07`; `1.120` snapshots no prospectivos excluidos del `2026-12-04`).
- **Mejora relativa ponderada (8 stats core, exploratoria):** `+2,80 %` (`IC 95 %` por partido: `[+1,01 %, +4,74 %]`, `n = 8` partidos) · Head-to-head core: `604V - 480D - 4E` (`55,72 %` sin empates).
- **Probabilidades Over/Under:** `available = false` (`point_models_without_prospective_ou_probabilities`).

| Stat | Método | N / Part. | Act MAE | Cand MAE | Mejora MAE % | IC 95% Δ MAE (partido) | Act / Cand RMSE | Act / Cand Bias | V-D-E | p (Holm) | Estado |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- | ---: | --- |
| `min` | `lgbm_v1` | 136 / 8 | 4.6202 | 4.1946 | +9.21% | `[-0.6116, -0.2236]` | 5.6880 / 5.5334 | -1.5576 / -0.0536 | 88-47-1 | 0.0080 | `insufficient_sample` |
| `pts` | `lgbm_v1` | 136 / 8 | 4.5587 | 4.4951 | +1.40% | `[-0.1734, +0.0358]` | 5.9033 / 5.7477 | -1.2999 / -0.4056 | 72-64-0 | 1.0000 | `insufficient_sample` |
| `reb` | `lgbm_v1` | 136 / 8 | 1.7901 | 1.7914 | -0.07% | `[-0.0582, +0.0529]` | 2.3932 / 2.3521 | -0.5568 / -0.2452 | 71-65-0 | 1.0000 | `insufficient_sample` |
| `ast` | `lgbm_v1` | 136 / 8 | 1.3174 | 1.3135 | +0.30% | `[-0.0129, +0.0042]` | 1.8138 / 1.7909 | -0.3520 / -0.2051 | 68-66-2 | 1.0000 | `insufficient_sample` |
| `pra` | compuesto | 136 / 8 | 5.7474 | 5.4804 | +4.65% | `[-0.4093, -0.1009]` | 7.4666 / 7.1840 | -2.2088 / -0.8560 | 80-56-0 | 0.0140 | `insufficient_sample` |
| `pr` | compuesto | 136 / 8 | 5.4765 | 5.3055 | +3.12% | `[-0.2748, -0.0558]` | 7.0847 / 6.8583 | -1.8568 / -0.6508 | 77-59-0 | 0.0240 | `insufficient_sample` |
| `pa` | compuesto | 136 / 8 | 4.8531 | 4.7184 | +2.78% | `[-0.2372, -0.0104]` | 6.2476 / 6.0434 | -1.6519 / -0.6107 | 77-59-0 | 0.1799 | `insufficient_sample` |
| `ra` | compuesto | 136 / 8 | 2.4775 | 2.4514 | +1.05% | `[-0.1037, +0.0542]` | 3.2237 / 3.1348 | -0.9088 / -0.4504 | 71-64-1 | 1.0000 | `insufficient_sample` |
| `stl` | `median_l10` | 136 / 8 | 0.7129 | 0.6949 | +2.54% | `[-0.0737, +0.0444]` | 0.9111 / 1.0227 | +0.0525 / -0.0919 | 80-55-1 | 1.0000 | `insufficient_sample` |
| `blk` | `median_l10` | 136 / 8 | 0.5551 | 0.5331 | +3.97% | `[-0.0443, +0.0122]` | 0.7391 / 0.8776 | -0.0316 / -0.1728 | 80-54-2 | 1.0000 | `insufficient_sample` |
| `tov` | `lgbm_v1` | 136 / 8 | 0.8897 | 0.9040 | -1.61% | `[-0.0096, +0.0338]` | 1.1952 / 1.2065 | -0.0121 / +0.0985 | 63-71-2 | 1.0000 | `insufficient_sample` |
| `pf` | `lgbm_v1` | 136 / 8 | 1.2531 | 1.2554 | -0.18% | `[-0.0140, +0.0219]` | 1.5623 / 1.5467 | -0.2482 / -0.1733 | 64-71-1 | 1.0000 | `insufficient_sample` |
| `fga` | `lgbm_v1` | 136 / 8 | 2.8887 | 2.7477 | +4.88% | `[-0.2536, -0.0199]` | 3.5881 / 3.4396 | -1.0032 / -0.2308 | 80-56-0 | 0.2089 | `insufficient_sample` |
| `ftm` | `lgbm_v1` | 136 / 8 | 1.4066 | 1.4202 | -0.97% | `[-0.0099, +0.0377]` | 2.0866 / 2.0812 | -0.4750 / -0.3299 | 56-73-7 | 1.0000 | `insufficient_sample` |

---

## 4. Requisitos para incorporar `lgbm-v1-prob-phase17-20261123` en un experimento prospectivo independiente

El candidato probabilístico `lgbm-v1-prob-phase17-20261123` (HF commit `7b78106300181f46e862ccd56493d92c3ba79030`) **no se activa en este lote**. Para incorporarlo en una etapa posterior como experimento independiente:

1. **Aislamiento de experimento:** registrarlo en `shadow_model_ids` (o cohorte separada) con `protocol_version` y `model_id` propios, sin mezclarlo con el experimento puntual `lgbm-v1-phase14-20261123` ni con el ranking oficial.
2. **Carga verificada de los 4 artefactos (`nba-dist-v1` + `nba-prob-v1` + CQR):** descargar y verificar por SHA-256 `point_models.joblib`, `distribution_models.joblib`, `calibrators.joblib` y `quantile_and_cqr_models.joblib`, documentando la compatibilidad entre fits.
3. **Vinculación causal de líneas prepartido:** capturar únicamente líneas de mercado reales ya disponibles en `odds_observations` + `odds_capture_availability` (`observed_at <= available_at <= prediction_cutoff < tipoff_utc`), preservando `(capture_id, selection_ordinal)` en `prediction_market_bindings` y sin realizar llamadas pagas adicionales.
4. **Persistencia de probabilidades en `intermediate_json`:** registrar `market_line`, `is_integer_line`, `candidate_p_over`, `candidate_p_under`, `candidate_p_push` (sumando `1.0`), `calibrator`, `is_calibrated`, y el comparador de referencia (`active_p_over` o probabilidad implícita *no-vig* del mercado debidamente etiquetada si el modelo activo sigue siendo puntual).
5. **Evaluación probabilística:** el motor `grade_prospective_shadow()` ya cuenta con `_evaluate_over_under_calibration_from_records()` reutilizando `src/nba_stats/ml/calibration.py`: Brier Score, Log Loss, ECE 10-bin, diagrama de fiabilidad, slope/intercept, Brier/LogLoss multiclase para líneas enteras (UNDER/PUSH/OVER) y bootstrap agrupado por partido para Δ Brier / Δ LogLoss. Mantener DNP/VOID separado de los eventos condicionados a jugar.

---

## 5. Incidencia independiente registrada — Lesiones (`team_abbreviation = NULL`) y cobertura WOWY

**Comprobado en `d1ef6a6d`:** las `6.260/6.260` filas de `injury_observations` tienen `team_abbreviation = NULL` y `raw_team_abbreviation = NULL`, mientras que `4.553` filas `OUT` sí tienen `nba_player_id` resuelto (`matched_catalog_name`). Como resultado, el lookup conservador de `unified.py` no confirma `confirmed_out` por equipo y tanto `confirmed_out` como `wowy_signal_coverage` permanecen en `0` (`0,0 %`).

- **Impacto en este lote:** acotado y simétrico — ambos modelos (activo y sombra) se comparan hoy sin exclusión de lesionados sobre los mismos jugadores que efectivamente jugaron (`min > 0`), y los `24` ausentes se segregan en `unknown_absence`.
- **Seguimiento:** registrada como incidencia independiente **RISK-07** en `docs/AUDIT.md` para corregir el parser de `injury_history.py` frente al esquema real del JSON de ESPN en una etapa posterior sin alterar el modelo activo en este lote.

---

## 6. Validación offline comprobada (Windows · Python 3.12.16 · Node 22)

- **Suite backend completa (`APP_ENV=test`, sin red/HF/APIs pagas):** `uv run --no-sync pytest -q --cov` → **334 passed, 0 failed** (`254.66 s`).
- **Pisos de cobertura:** `uv run --no-sync python scripts/check_coverage.py` → **`Coverage floors passed`**.
- **Lint y estática:** `uv run --no-sync ruff check --select F821 src/ tests/ scripts/` y Ruff en alcance CI → **`All checks passed!`**.
- **Frontend:** `npx.cmd tsc --noEmit` (0 errores) y `npm.cmd run build` (PWA OK en `3.56 s`).
- **Integridad de snapshot durable (solo lectura):** `scripts/release/verify_production_snapshot.py` sobre copia aislada de HF `d1ef6a6d` (`40.120.320` B, SHA-256 `59d871ab45717b458d0033bb408b94e025d12da74aa3bb73942c7a287d509d0f`) → `referential_checks: PASS`, 25/25 tablas preservadas.
- **Commits en `feat/shadow-evaluation-dashboard`:**
  - `79ed081` — Etapa 1: resolución canónica ESPN/NBA fail-closed, fix `get_injuries`, observabilidad de capturas y backfill CDN para sombra.
  - `3ae5ad7` — Etapa 2: protocolo estadístico `shadow-eval-v1`, bootstrap por partido (2.000 réplicas), Holm-Bonferroni, umbral práctico 2 %, agregación relativa ponderada, evolución acumulada y calibración Over/Under condicional.
  - `3bd2832` — Etapa 3: dashboard de evaluación en la pestaña **Sombra** (`api.ts`, `ShadowCumulativeChart.tsx`, `ShadowCompareView.tsx`).

