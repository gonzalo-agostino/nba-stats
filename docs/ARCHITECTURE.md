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
        MIG["Migrations 001..005 (data/migrations.py)"]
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
- **Protección anti-truncamiento:** Bloquea cualquier subida si el snapshot local tiene menos filas que el baseline remoto en tablas críticas append-only (`grading_audit_log`, `odds_observations`, `odds_capture_availability`, `injury_captures`, `injury_observations`, `injury_capture_availability`, `prediction_runs`, `prediction_snapshots`, `prediction_market_bindings`, `prediction_run_availability`).
- **Recuperación en startup:** Nunca crea una base vacía silenciosa si falla el pull remoto (`RECOVERY_REQUIRED`). Al restaurar desde remoto, aplica migraciones pendientes y recupera observaciones locales no publicadas (`recover_observations`, `recover_injury_history` y `recover_prediction_history`) cuando pertenecen al mismo `storage_repo`.

## 3. Esquema y migraciones aditivas (`src/nba_stats/data/migrations.py`)

Todas las migraciones son transaccionales, aditivas e idempotentes, registradas en `schema_migrations`:

| Versión | Descripción | Tablas / Cambios clave |
| --- | --- | --- |
| `001_paper_trading_integrity` | Integridad de Paper Trading | Columnas `grading_method` y `odds_source` en `tracked_picks`; tabla append-only `grading_audit_log`. |
| `002_storage_reliability_metadata` | Idempotencia de escrituras críticas | Tabla `idempotency_keys (idempotency_key, endpoint)` para reintentos seguros. |
| `003_odds_observations` | Historial Point-in-Time de cuotas | Tablas `odds_observations` y `odds_capture_availability`. |
| `004_injury_history` | Historial Point-in-Time de lesiones | Tablas `injury_captures`, `injury_observations` e `injury_capture_availability`. |
| `005_prediction_history` | Historial Point-in-Time de predicciones y vínculos de mercado | Tablas `prediction_runs`, `prediction_snapshots`, `prediction_market_bindings` y `prediction_run_availability`. |

## 4. Arquitectura de datos Point-in-Time (Fases 0.6a, 0.6b y 0.6c)

Odds History (`src/nba_stats/data/odds_history.py`), Injury History (`src/nba_stats/data/injury_history.py`) y Prediction History (`src/nba_stats/data/prediction_history.py`) siguen un contrato causal común (ver [ADR-0001](adr/0001-point-in-time-append-only-history.md)):

1. **Append-only e idempotencia:** Cada captura tiene un `capture_id` UUID y ordinals canónicos determinísticos ordenados de forma invariante al orden del payload.
2. **Elegibilidad causal por marcador de disponibilidad:** Las consultas históricas solo ven capturas presentes en `*_capture_availability` cumpliendo `observed_at <= available_at <= cutoff` (UTC con zona horaria obligatoria).
3. **Resolución conservadora de identidad:** Se busca coincidencia exacta e inequívoca contra `players`. Si hay ambigüedad (`ambiguous_name`) o ausencia de match, `nba_player_id` queda `NULL` y las consultas por jugador fallan cerrado (*fail-closed*).
4. **Semántica explícita de ausencia y errores en Injury History:**
   - `completeness` distingue `'complete'`, `'partial'`, `'empty'`, `'provider_error'` y `'timeout'`.
   - La ausencia de un jugador en un reporte **nunca** se interpreta como `AVAILABLE` confirmado (`absence_semantics = "unknown_not_available"`, `confirmed_available = False`).
5. **Integración no bloqueante en serving (`api/injuries.py`):** `InjuryService` mantiene single-flight, caché con TTL y `stale-if-error`. Los errores al persistir historial se loguean sanitizados sin romper la respuesta en vivo.

## 5. Caché, presupuesto y contrato API/PWA

- **Single-flight y stale-if-error:** Implementados en `api/cache_control.py`, `api/injuries.py`, `api/slate.py` y `api/odds.py` para evitar tormentas de requests y preservar caché válida ante fallos de proveedores.
- **Presupuesto de The Odds API:** Control estricto de créditos con hard-stop y back-off ante HTTP 429; endpoints públicos gastan 0 créditos.
- **Compatibilidad API/PWA (`DEPLOY-01`):** Negociación de contrato nullable en `/api/v1/props/build-parlay` y `/api/v1/chat`, validada con la matriz documentada en [`scripts/browser-contract.md`](../scripts/browser-contract.md).
- **AI Copilot (`agent/`):** Grafo LangGraph con verificador numérico determinístico (`verifier.py`, `chat_verifier.py`), deadline global y fallback determinístico ante fallos o timeouts del LLM.
