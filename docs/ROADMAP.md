# Roadmap — NBA Stats

> **Criterio de veracidad:** Este documento registra únicamente fases, commits, PRs y resultados verificables en el historial Git y en GitHub. Los resultados comprobados indican el SHA o ejecución de CI; cualquier estado no verificado directamente se marca explícitamente como *Pendiente* o *Informado / No verificado*.

## Estado general de fases (Fase 0 — Estabilización, Confiabilidad y Datos Point-in-Time)

| Fase / Etapa | Descripción | Rama / PR | Estado | Evidencia comprobada |
| --- | --- | --- | --- | --- |
| **Fase 0.1** | Endurecimiento de seguridad (API auth, CORS, rate limiting, privacidad y cron workflow) | `main` (`77c5904`) | **Completada y mergeada en `main`** | Commit `77c5904` en `main` |
| **Fase 0.2** | Integridad de Paper Trading (inmutabilidad, grading policy, timezone `America/New_York`, migración `001_paper_trading_integrity`, `verify_migration.py`, CI Python 3.12) | `fix/paper-trading-integrity` → [PR #1](https://github.com/gonzalo-agostino/nba-stats/pull/1) | **Completada y mergeada en `main`** | Merge `54126d7` (commits `198db6a`, `0be815f`) |
| **Fase 0.3** | Fiabilidad del AI Copilot (verificador numérico determinístico, fallback renderer, guardrails y suite de pruebas) | `fix/ai-copilot-reliability` → [PR #1](https://github.com/gonzalo-agostino/nba-stats/pull/1) | **Completada y mergeada en `main`** | Merge `54126d7` (commits `40d095b`, `cfad0dc`) |
| **Fase 0.4** | Persistencia confiable de DuckDB con HF CAS, manifiestos atómicos, idempotencia transaccional y migración `002_storage_reliability_metadata` | `fix/storage-reliability` → [PR #2](https://github.com/gonzalo-agostino/nba-stats/pull/2) | **Completada y mergeada en `main`** | Merge `bcd7b68` (`13f4577`), fix staging mode `893237e` |
| **Fase 0.5** | Contención de probabilidad/EV no validados en combinadas (parlays) y controles de eficiencia de caché y presupuesto de API | `fix/parlay-probability-containment` → [PR #3](https://github.com/gonzalo-agostino/nba-stats/pull/3) | **Completada y mergeada en `main`** | Merge `831df22` (`f329048`, `7dee5ce`); CI Run #14 verde |
| **DEPLOY-01** | Compatibilidad del contrato API nullable para parlays y actualización PWA entre versiones | `fix/pwa-api-contract` → [PR #5 (Draft)](https://github.com/gonzalo-agostino/nba-stats/pull/5) | **Implementada en Draft PR e integrada en `feat/phase-0-integration`** | Commit `9e92a31`, integrado en `4e674d3`; CI Run #18 verde |
| **Fase 0.6a (Etapa A)** | Historial Point-in-Time de cuotas de player props (`003_odds_observations`, `odds_observations` + `odds_capture_availability`) | `feat/odds-history` → [PR #4 (Draft)](https://github.com/gonzalo-agostino/nba-stats/pull/4) | **Implementada en Draft PR e integrada en `feat/phase-0-integration`** | Commits `699f28a`, `d12dab9`, `69dce7d`, integrado en `bec7f75`; CI Runs #16 y #19 verdes |
| **Fase 0.6b (Etapa B)** | Historial Point-in-Time de lesiones NBA (`004_injury_history`, `injury_captures` + `injury_observations` + `injury_capture_availability`), documentación centralizada y reglas permanentes | `feat/injury-history` (base `feat/phase-0-integration`) | **Implementada y verificada en rama de desarrollo** | Commits `5087842` / `2d0ec23` (CI Run #47110391709 verde); 199 tests locales aprobados |
| **Fase 0.6c (Etapa C)** | Historial Point-in-Time de predicciones y vínculos de mercado (`005_prediction_history`, `prediction_runs` + `prediction_snapshots` + `prediction_market_bindings` + `prediction_run_availability`) | `feat/prediction-history` (base `2d0ec23`) | **Implementada y verificada en rama de desarrollo (Draft PR pendiente de apertura con cuenta autenticada)** | 207 tests locales aprobados + Ruff + CI en verificación |
| **Siguiente etapa (Etapa D)** | Integridad temporal prepartido de Paper Trading (picks y combinadas) | Pendiente | **Pendiente** | A implementar sobre la base verificada de Fase 0.6c |

## Próximos hitos propuestos (sujetos a validación del propietario)

1. Revisar y abrir/actualizar los PRs de integración de Fase 0 (`DEPLOY-01`, `Fase 0.6a`, `Fase 0.6b`) hacia `main` cuando el propietario apruebe el merge.
2. Diseñar e implementar la siguiente etapa de historial Point-in-Time de predicciones (consumiendo `get_injury_context_as_of` y `odds_history`) para habilitar backtesting estrictamente causal.
3. Continuar con la validación pre-despliegue (incluyendo matriz `DEPLOY-01` en navegador real según [`scripts/browser-contract.md`](../scripts/browser-contract.md)) antes de cualquier despliegue a producción.
