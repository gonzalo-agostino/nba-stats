# Informe de Release Controlado V2 — Fases A + C + Fix DuckDB y Época V2

> **Fecha:** 2026-12-09 (UTC-3)
> **Estado operativo en producción:** **DESPLEGADO Y VERIFICADO (GO OPERATIVO)**
> **Commits y PRs:**
> - **Base `main` previa:** `ce5b42b988a3cc0484c7817c1085829e0ef1fdc8`
> - **Fase C (`fix/injury-history-team-abbreviation`):** `a82fbbf9ccc6265a943b5041fb5c61977a834dc8` (CI Run `48318570468`)
> - **Fase A (`feat/shadow-market-evaluation`):** `756032af2bf0e580c611286c2e488fbbf8a66699` (CI Run `48325109911`)
> - **Fix DuckDB (`fix/duckdb-unified-connection-mode` · PR `#23`):** `5976fd8a8fb411def015a90d74b3d66930212a7f` (CI Run `48380134832`, incorporado en PR `#22` y marcado `MERGED` automáticamente el `2026-12-09T19:45:15Z`)
> - **Rama de integración (`integration/shadow-market-and-risk07` · PR `#22`):** `a0bc31c4b765f34f65421459bcd8d9d8af30370e` (CI remoto verde 4/4: Run `48384883751`)
> - **`origin/main` integrado (disparó Vercel V2):** `c14c50373a60da05d60fd459b1e571561336bad9` (`2026-12-09T19:45:12Z`)
> - **PR de seguimiento (Época V2 + Runbook + Evidencia, sin merge aún):** `feat/shadow-epoch-v2-and-release-docs`
> **Invariantes respetados:** `tracked_picks` (`879`) y ROI oficial intactos · Fase B (`lgbm-v1-prob-phase17-20261123`) NO activada · Modelo activo `legacy-prod-20261126` NO promovido · **`0` créditos adicionales de The Odds API**.

---

## 1. Artefactos, revisiones activas y rollback

| Componente | Identificador / Revisión / Digest verificado | Estado |
| --- | --- | --- |
| **Cloud Build V2** | Build `944a0b71-da4f-4541-9008-60908e10d342` (`2m 51s`, desde `git archive` limpio de `a0bc31c`) | Completado |
| **Imagen OCI V2** | `us-central1-docker.pkg.dev/project-ef97d99c-fa46-42c1-80d/cloud-run-source-deploy/nba-stats-api:v2-a0bc31c@sha256:1629427dfaa0b31e85cee70119449a02cc1259b04f12ba61b45d28445cf8bf26` | Desplegada |
| **Cloud Run activa (`nba-stats-api`)** | **`nba-stats-api-v2-rw-a0bc31c`** (`100 %` tráfico, `0` tags, `2 vCPU / 2 GiB`, `min=0`, `max=1`, `STORAGE_WRITE_ENABLED=true`, `STORAGE_AUTO_PERSIST_MIGRATIONS=false`, `AUTO_SYNC_ENABLED=false`) | Activa y sana |
| **Cloud Run rollback V1 preservada** | `nba-stats-api-00040-5x4` (`@sha256:b38c1cfe847b319285db89d9b1368bcbdabea3ffb39dd3267d9b8f3bda700b00`) · Retiro verificado en 3 señales (`Active=False(Retired)`, Monitoring `active=0/idle=0`, Logging `0` requests post-corte) | Retirada / Rollback |
| **Frontend Vercel Producción** | Deployment **`J6HVWdeFvSftba1X9jQx2FAt5RGD`** (`c14c5037`, `assets/index-BACxGGR3.js`, `/manifest.webmanifest` `200`, `/sw.js` `200`) | Activo |
| **HF Dataset durable post-release** | `gonzalo-agostino/nba-stats-data` @ **`2c4395d7388f8a649cc4afbf8ce0b0446e84983c`** (`2026-12-09 19:46:52Z`, `44.314.624` B, SHA-256 `849360c2f11e7cb8d5fc42d4e5ba8d0ed7d1002c1151ad9ab5e3ec628f02b70f`) | Verificado `PASS` |
| **Scheduler (`keepalive-and-sync.yml`)** | Estado `active` · Última ejecución verificada post-release: Run **`48389813362`** (`workflow_dispatch`, `run_shadow=true`, `run_snapshot=false`) | `success` (`1m 45s`) |

---

## 2. Resolución del bloqueante DuckDB RO/RW (`PR #23` → `PR #22`)

- **Incidente previo:** La ejecución programada `48370681776` en V1 (`18:11:04Z`) devolvió HTTP `500` y el arranque de ensayo en `V2 RO` (`18:44:17Z`) emitió warning de conflicto de modo. Cuatro puntos de llamada en `src/nba_stats/api/slate.py` (`L323`, `L337`, `L380`) y `src/nba_stats/simulator/what_if.py` (`L215`) abrían `duckdb.connect(..., read_only=True)` dentro del mismo proceso FastAPI donde el resto de rutas usaban conexiones `read_only=False`.
- **Corrección (`5976fd8`, incorporada en `a0bc31c`):** Unificados los cuatro puntos de conexión sin perder la barrera remota RO (`STORAGE_WRITE_ENABLED=false`), más dos pruebas de regresión offline en `tests/test_cache_efficiency.py`.
- **Verificación en vivo:** `0` errores HTTP `5xx` y `0` errores de conexión mixta DuckDB tanto en el ensayo `V2 RO` (`52` entradas de log), en la promoción `V2 RW` (`15` entradas) como en la sincronización real post-release `48389813362`.

---

## 3. Evidencia de corte controlado y validaciones en producción

### 3.1 Validación autenticada en `V2 RO` (`nba-stats-api-v2-ro-a0bc31c`)
- Bloqueo IAM previo verificado (`HTTP 403` público) y `keepalive-and-sync.yml` en `disabled_manually`.
- `GET /api/v1/storage/status`: `writes_enabled=false`, `remote_commit_sha=c372b94570a580f0fe1874b50efce079bb30083b` (verificado antes de mutaciones).
- **Guardas autenticadas contra escritura accidental:** `POST /api/v1/storage/sync`, `POST /api/v1/models/shadow/capture` y `POST /api/v1/props/snapshot?mode=saver` con sesión autorizada respondieron **HTTP `503`** por bloqueo de almacenamiento; `usage_before == usage_after` (`0` créditos Odds API).
- `/api/v1/models/registry`: `active_model_id="legacy-prod-20261126"`, `shadow_model_ids=["lgbm-v1-phase14-20261123"]`.
- `/api/v1/models/shadow/grade` en las 3 cohortes (con historial V1 previo `c372b945`, sin fallback silencioso):
  - `market_lines`: `200 OK` en `2.872,54 ms`, `182` player-games (`14` partidos), `850` filas de mercado emparejadas, mejora `+1,18 %` (`IC 95 % [-0,41 %, +2,86 %]`), H2H active `93-68-8V` (`ROI +5,4 %`, `+8,73u`) vs candidate `50-32-7V` (`ROI +11,5 %`, `+9,43u`).
  - `rotation`: `200 OK` en `2.457,92 ms`, `201` player-games (`14` partidos), mejora `+2,11 %` (`IC 95 % [+0,65 %, +3,71 %]`).
  - `all`: `200 OK` en `1.960,74 ms`, `280` player-games (`14` partidos), mejora `+1,05 %` (`IC 95 % [-0,10 %, +2,29 %]`).
- `/api/v1/models/shadow/compare?limit=20`: `200 OK` en `1.734,06 ms`. Memoria Cloud Monitoring: `29,87 %` de `2 GiB`.

### 3.2 Drenaje positivo `V1 → V2 RO → V2 RW`, Merge y Scheduler
- Conmutación del `100 %` a `nba-stats-api-v2-ro-a0bc31c` (`T_SWITCH=2026-12-09T19:39:57Z`) y eliminación de tag temporal.
- **Retiro positivo de `nba-stats-api-00040-5x4`:** Cloud Run `Active=False (Retired)`; Cloud Monitoring `idle=1` (`19:40:00Z`) → **`active=0, idle=0` (`19:41:00Z`)**; Cloud Logging `0` requests post-`T_SWITCH`; HF HEAD intacto en `c372b94570a580f0fe1874b50efce079bb30083b` (`SHA-256 a87d993b...`).
- Promoción `nba-stats-api-v2-rw-a0bc31c` al `100 %` (`19:44:57Z`), salud privada `200`, restauración pública `allUsers`, `/api/v1/health` público `200 OK` con `Access-Control-Allow-Origin: https://nba-stats-blond-phi.vercel.app` (`{"status":"ok","latest_game_date":"2026-12-08","storage_ready":true}`).
- Merge de PR `#22` → `c14c5037` (`19:45:12Z`) y Vercel V2 (`J6HVWdeFvSftba1X9jQx2FAt5RGD`).
- **Ejecución real post-release `keepalive-and-sync.yml` Run `48389813362`:** `POST /api/v1/sync` (`200 OK`, `SYNCED`, publicó `2c4395d7`), `GET /api/v1/models/shadow/grade` (`200 OK`), `POST /api/v1/models/shadow/capture` (`200 OK`, `game_date="2026-12-09"`, `captured_runs=0` por día sin partidos en el calendario NBA antes de la jornada del `2026-12-10` con `13` partidos), step pago `skipped` (`0` créditos Odds API), memoria pico `34,85 %` de `2 GiB`, `0` errores DuckDB.

---

## 4. Auditoría del snapshot durable `2c4395d7` y prueba de paridad post-release

- **Integridad estructural y SHA-256 (`verify_production_snapshot.py` + `validate_shadow_isolated.py`):**
  - `PASS` sobre `2c4395d7388f8a649cc4afbf8ce0b0446e84983c` (`44.314.624` B, SHA-256 `849360c2f11e7cb8d5fc42d4e5ba8d0ed7d1002c1151ad9ab5e3ec628f02b70f` antes y después, migraciones `001`–`007`, `referential_checks: PASS`).
  - Latencias aisladas sobre `2c4395d7`: `market_lines=912,44 ms`, `rotation=983,49 ms`, `all=973,22 ms`, `compare=458,76 ms`, pico heap `77,52 MiB`.
  - **Inmutabilidad histórica comprobada:** `tracked_picks=879` (`481 W / 367 L / 31 V / 0 P / 0 PEND`, `WR=56,7 %`, `ROI=3,2 %`, `net_units=27,01`), `tracked_parlays=0`, `grading_audit_log=262`, `odds_observations=31.746` (sin cambios), `prop_lines=6.475` (sin cambios).
- **Prueba en vivo de Fase C (`team_abbreviation`):**
  - `8.322` filas previas de `injury_observations` preservadas intactas con `NULL`.
  - **`190/190` (`100 %`)** de nuevas filas post-V2 en las capturas `a2b417b4-814f-497d-9468-51d9d23aa625` (`19:44:33Z`) y `0cf2d5d4-ae33-48af-ab3b-f1b15896f456` (`19:46:22Z`, `28` equipos NBA incluyendo mapeos ESPN `NY→NYK` y `WSH→WAS`) incluyen `team_abbreviation`; `confirmed_out_by_team` a las `20:00Z` resuelve **`25` equipos y `67` player IDs OUT**.
- **Prueba aislada de paridad `Active` vs `shadow_active_ref` (sobre `2c4395d7` + 4 partidos live `2026-12-10`):**
  - Captura aislada con lesiones reales de ESPN (`injury_capture_id=294396ac-01af-4764-9ec1-0dd622d0afea`, `8` corridas en `4` partidos):
    - **Paridad PIT exacta (`source="props_snapshot"` + mismo `prediction_cutoff` + `confirmed_out_by_team`):** `checked_runs=8`, `checked_player_stats=1.090`, **`out_players_applied=19`**, **`mismatches_count=0`**, **`max_abs_diff=0.0`**.
    - **Nota metodológica frente a `OddsService._resolve_out_player_ids(limit=10)` (`props_board`):** al comparar las mismas `1.090` filas contra la ruta de `props_board` con `limit=10` por nombre, se observaron `795` diferencias menores (`max_abs_diff=1,23` PTS en `WAS`) explicadas porque `confirmed_out_by_team` (usado tanto por `shadow_active_ref` como por el candidato en `Shadow`) considera bajas confirmadas fuera del top-10 por minutos EWMA de cada plantilla (p. ej. `NYK` `203903` y reservas en `DET/IND/WAS/ORL`), garantizando simetría estricta de información entre Activo Sombra y Candidato Sombra.

---

## 5. Registro de Época V2, riesgos pendientes y veredicto

- **Inicio formal de Época V2 (`2026-12-09T19:44:57Z`):** Todo registro prospectivo previo a `2026-12-09T19:44:57Z` (incluidas jornadas `2026-12-04` a `2026-12-08`) pertenece a **Época V1 (`v1_legacy`)**, se conserva intacto en DuckDB (`append-only`), pero queda excluido de decisiones de promoción por ausencia de `team_abbreviation` en lesiones (`RISK-07`) y asimetría previa B2B/lesiones en `shadow_active_ref`.
- **Separación formal en código/UI:** Implementada en la rama `feat/shadow-epoch-v2-and-release-docs` (`?epoch=v2|v1_legacy|all`, bloqueo duro de `promotion_eligible` ante cualquier snapshot V1 y selector explícito con banner de advertencia en `ShadowCompareView.tsx`), **pendiente de revisión/merge de ese nuevo PR**. Hasta integrar ese PR en producción, la primera jornada válida de Época V2 será la cartelera del `2026-12-10` y no debe promoverse ningún modelo usando lecturas acumuladas V1+V2.
- **Riesgos residuales vigentes:** `RISK-01` (ventana efímera pre-HF), `RISK-02` (ausencia en ESPN ≠ disponible), `RISK-03` (matching conservador por nombre sin `athlete.id`), `RISK-04` (bundle JS `> 500 kB`), cobertura formal acumulada de Época V2 aún pendiente de `14` jornadas NBA y `2.000` player-games elegibles, y pendiente posterior de Fase B tras validar artefacto, contratos, calibración, memoria y latencia en Cloud Run.

**Veredicto final para V2 en producción (`a0bc31c` / `c14c5037`):** **GO OPERATIVO** — servicio público sano, `0` errores DuckDB, Fase C operando al `100 %`, paridad `shadow_active_ref` comprobada (`0.0` diff bajo contexto PIT), `tracked_picks` intactos (`879`), scheduler activo y `0` créditos pagos consumidos.
