# Arquitectura Vigente — NBA Stats

> Para una introducción práctica y flujo diario de uso, ver [`README.md`](../README.md). Este documento detalla la arquitectura técnica vigente verificada en el código del repositorio.

## 1. Vista general de componentes

```mermaid
flowchart TD
    subgraph External ["Fuentes Externas"]
        NBA["nba_api / NBA CDN (Boxscores)"]
        ESPN["ESPN Public API (Injuries & Spreads)"]
        ODDS["The Odds API (Player Props)"]
        VERTEX["Vertex AI / Gemini (Opcional)"]
    end

    subgraph Backend ["Backend FastAPI (src/nba_stats)"]
        API["FastAPI REST (api/app.py)"]
        INJ["InjuryService (api/injuries.py)"]
        ODDS_SVC["OddsService (api/odds.py)"]
        SLATE["SlateService (api/slate.py)"]
        PARLAY["ParlayService (api/parlay.py)"]
        PT["Paper Trading (api/paper_trading.py)"]
        SIM["What-If & WOWY Simulator (simulator/)"]
        ML["LightGBM 2-Stage + SHAP (ml/ & features/)"]
        AGENT["LangGraph Copilot + Deterministic Verifier (agent/)"]
    end

    subgraph Storage ["Persistencia & Confiabilidad (data/)"]
        SM["StorageManager + STORAGE_WRITE_LOCK (data/storage.py)"]
        MIG["Migrations 001..007 (data/migrations.py)"]
        DUCK[("DuckDB Warehouse (nba.duckdb)")]
        HF[("HF Dataset Repo (Snapshot + Manifest CAS)")]
    end

    subgraph Frontend ["Frontend SPA / PWA (frontend/)"]
        UI["React 19 + TypeScript + Tailwind + Vite PWA"]
    end

    ESPN --> INJ
    ODDS --> ODDS_SVC
    NBA --> SM
    INJ --> DUCK
    ODDS_SVC --> DUCK
    SM <--> DUCK
    SM <--> HF
    MIG --> DUCK
    DUCK --> ML --> SIM --> API
    SIM --> AGENT
    VERTEX -.-> AGENT
    PT & PARLAY & SLATE & INJ & ODDS_SVC & AGENT --> API
    API <--> UI
```

## 2. Capa de persistencia y confiabilidad (`src/nba_stats/data/storage.py`)

El warehouse local es un archivo DuckDB (`data/warehouse/nba.duckdb`) sincronizado contra un Dataset privado de Hugging Face mediante `StorageManager` (`HFStorageSync`):

- **Jerarquía estricta de locks (libre de deadlocks):**
  1. `InFlightOperationGuard` (nivel endpoint API)
  2. `StorageManager._sync_lock` (serializa pull/push remotos)
  3. `STORAGE_WRITE_LOCK` (serializa mutaciones locales en DuckDB, migraciones y captura breve de snapshot; nunca se mantiene durante I/O de red)
  4. `StorageManager._state_lock` (lock hoja para metadatos en memoria)
- **Máquina de estados de persistencia:** `CLEAN`, `DIRTY`, `SYNCING`, `SYNCED`, `ERROR`, `CONFLICT`, `RECOVERY_REQUIRED`.
- **Publicación atómica con CAS:** Cada publicación sube `data/warehouse/nba.duckdb` junto a `data/warehouse/nba.duckdb.manifest.json` (SHA-256, `size_bytes`, `applied_migrations`, `record_counts`, `parent_commit`, `local_generation`).
- **Protección anti-truncamiento:** Bloquea cualquier subida si el snapshot local tiene menos filas que el baseline remoto en tablas críticas append-only (`grading_audit_log`, `odds_observations`, `odds_capture_availability`, `injury_captures`, `injury_observations`, `injury_capture_availability`, `prediction_runs`, `prediction_snapshots`, `prediction_market_bindings`, `prediction_run_availability`, `paper_trading_exclusions`).
- **Recuperación en startup:** Nunca crea una base vacía silenciosa si falla el pull remoto (`RECOVERY_REQUIRED`). Al restaurar desde remoto, aplica migraciones pendientes y recupera observaciones locales no publicadas (`recover_observations`, `recover_injury_history`, `recover_prediction_history` y `recover_paper_trading_exclusions`) cuando pertenecen al mismo `storage_repo`.

## 3. Esquema y migraciones aditivas (`src/nba_stats/data/migrations.py`)

Todas las migraciones son transaccionales, aditivas e idempotentes, registradas en `schema_migrations`:

| Versión | Descripción | Tablas / Cambios clave |
| --- | --- | --- |
| `001_paper_trading_integrity` | Integridad de Paper Trading | Columnas `grading_method` y `odds_source` en `tracked_picks`; tabla append-only `grading_audit_log`. |
| `002_storage_reliability_metadata` | Idempotencia de escrituras críticas | Tabla `idempotency_keys (idempotency_key, endpoint)` para reintentos seguros. |
| `003_odds_observations` | Historial Point-in-Time de cuotas | Tablas `odds_observations` y `odds_capture_availability`. |
| `004_injury_history` | Historial Point-in-Time de lesiones | Tablas `injury_captures`, `injury_observations` e `injury_capture_availability`. |
| `005_prediction_history` | Historial Point-in-Time de predicciones y vínculos de mercado | Tablas `prediction_runs`, `prediction_snapshots`, `prediction_market_bindings` y `prediction_run_availability`. |
| `006_odds_line_provenance` | Propagación exacta de procedencia de cuotas por lado (`DATA-04`) | Tabla `prop_line_provenance` mapeando `prop_lines` a `(capture_id, selection_ordinal)` independientes para `OVER` y `UNDER`. |
| `007_paper_trading_temporal_integrity` | Auditoría persistente de exclusiones prepartido (Etapa D) | Tabla append-only `paper_trading_exclusions` con `exclusion_id` determinístico (UUID5) idempotente ante reintentos. |

## 4. Arquitectura de datos Point-in-Time e Integridad Temporal (Fases 0.6a–0.6d)

Odds History (`src/nba_stats/data/odds_history.py`), Injury History (`src/nba_stats/data/injury_history.py`), Prediction History (`src/nba_stats/data/prediction_history.py`) e Integridad Temporal de Paper Trading (`src/nba_stats/data/temporal_integrity.py`) siguen un contrato causal común (ver [ADR-0001](adr/0001-point-in-time-append-only-history.md)):

1. **Append-only e idempotencia:** Cada captura tiene un `capture_id` UUID y ordinals canónicos determinísticos ordenados de forma invariante al orden del payload.
2. **Elegibilidad causal por marcador de disponibilidad:** Las consultas históricas solo ven capturas presentes en `*_capture_availability` cumpliendo `observed_at <= available_at <= cutoff` (UTC con zona horaria obligatoria).
3. **Resolución conservadora de identidad y propagación exacta (`DATA-04`):** Se busca coincidencia exacta e inequívoca contra `players`. Si hay ambigüedad (`ambiguous_name`) o conflicto entre `nba_player_id` conocido y observación, falla cerrado (*fail-closed*). `resolve_exact_odds_reference` valida exclusivamente la clave primaria `(capture_id, selection_ordinal)` propagada desde `prop_line_provenance` (nunca infiere capturas por coincidencia de valores).
4. **Semántica explícita de ausencia y errores en Injury History:**
   - `completeness` distingue `'complete'`, `'partial'`, `'empty'`, `'provider_error'` y `'timeout'`.
   - La ausencia de un jugador en un reporte **nunca** se interpreta como `AVAILABLE` confirmado (`absence_semantics = "unknown_not_available"`, `confirmed_available = False`).
5. **Política temporal prepartido centralizada (`data/temporal_integrity.py`):**
   - `evaluate_game_pregame_policy` diferencia explícitamente `scheduled`, `started`, `live`, `finished`, `postponed`, `canceled`, `unknown_schedule`, `ambiguous_status` y `stale_status`, fallando cerrado cuando falta evidencia, con cutoff estricto (`now_utc < start_utc`) y fecha NBA en `America/New_York` (EST/EDT).
   - Validación en servidor en `OddsService.snapshot_and_track_picks`, `ParlayService.save_parlay` (rechazo HTTP `422` si cualquier pata es inválida) y `POST /api/v1/props/build-parlay` (filtrado de candidatos y `locked_pick_ids`), auditando cada exclusión de forma idempotente en `paper_trading_exclusions`.
6. **Integración no bloqueante en serving (`api/injuries.py`):** `InjuryService` mantiene single-flight, caché con TTL y `stale-if-error`. Los errores al persistir historial se loguean sanitizados sin romper la respuesta en vivo. `WhatIfSimulator.data_version` calcula huella del warehouse (`player_game_logs`/`games`/`players`) para que escrituras de historial no invaliden falsamente la caché de simulaciones.

## 5. Caché, presupuesto y contrato API/PWA

- **Single-flight y stale-if-error:** Implementados en `api/cache_control.py`, `api/injuries.py`, `api/slate.py` y `api/odds.py` para evitar tormentas de requests y preservar caché válida ante fallos de proveedores.
- **Presupuesto de The Odds API:** Control estricto de créditos con hard-stop y back-off ante HTTP 429; endpoints públicos gastan 0 créditos.
- **Compatibilidad API/PWA (`DEPLOY-01`):** Negociación de contrato nullable en `/api/v1/props/build-parlay` y `/api/v1/chat`, validada con la matriz documentada en [`scripts/browser-contract.md`](../scripts/browser-contract.md).
- **AI Copilot (`agent/`):** Grafo LangGraph con verificador numérico determinístico (`verifier.py`, `chat_verifier.py`), deadline global y fallback determinístico ante fallos o timeouts del LLM.

## Preservaci?n estructural F-STORE-007

La pol?tica vigente en fix/storage-history-preservation se centraliza en data/preservation.py. Listas cr?ticas y conteos/manifiesto derivan del mismo registro; una tabla sin clasificaci?n bloquea publicaci?n. El baseline se construye del snapshot remoto verificado y fijado a SHA, comparando claves y contenido hist?rico inmutable, no solo conteos. Availability e idempotencia son persistentes; grading tiene columnas mutables expl?citas; combinadas requieren recibo DELETE_PARLAY para eliminaci?n; provenance actual sigue el refresco de la cuota. Tras CAS se adopta ?nicamente el snapshot publicado. Startup verifica que la recuperaci?n no cambie remoto y bloquea antes de reemplazar core local divergente. Detalles/costos en [informe](reports/2026-12-03-storage-history-preservation.md).


## Integraci?n final Fase 0 (2026-12-03)

Rama `release/phase-0-final`: merges storage ? quality gates ? release, sin conflictos. Estado: integrada en rama, validaci?n conjunta en curso; NO-GO t?cnico/producci?n por evidencias pendientes. QG-01/F-STORE-007 preservados; OPS-01/DEPLOY-01/DEPLOY-02 requieren cierre. Ver [informe de integraci?n](reports/2026-12-03-phase-0-final-integration.md) para resultados, l?mites, recuperaci?n y protocolo manual. No implica merge, despliegue ni cierre operativo.


## Cierre de evidencias pendientes de Fase 0

Base `4200904`, rama `release/phase-0-final`, Draft PR #8. Se amplían fixture integral pre-001/001–007 (16 casos, incluida alineación de conexión DuckDB en `build_parlay` de `app.py`; 290 tests locales), benchmark fanout mixto con consultas concurrentes, construcción con versiones/hashes y doble build limpio, y laboratorio PWA HTTPS con ejercicio completo de la PWA en Playwright. Ver [informe y matriz](reports/2026-12-03-phase-0-evidence-closure.md) y [protocolo físico](reports/2026-12-03-pwa-physical-protocol.md). CI/OCI del HEAD definitivo se registran en el PR y artefactos. DEPLOY-02 sigue NO-GO: rebuild no constituye rollback y no existe alternativa operativa justificada. PWA física, recursos/SLO y almacenamiento durable autorizado permanecen pendientes. No se cierra Fase 0, no hubo merge ni despliegue. Este estado amplía, sin borrar, los hallazgos y evidencias históricos.
