# Handoff — Estado Actual del Proyecto

> **Última actualización:** 2026-12-09 (UTC-3)
> **Estado en producción (`origin/main` @ `c14c5037`, OCI `a0bc31c`):** **V2 DESPLEGADO Y VERIFICADO** (`nba-stats-api-v2-rw-a0bc31c` @ `sha256:1629427d...` + Vercel `J6HVWdeFvSftba1X9jQx2FAt5RGD`, scheduler activo `48389813362`, **`0` créditos Odds API**, `tracked_picks=879` intactos)
> **Rama de seguimiento abierta (sin merge ni redeploy aún):** `feat/shadow-epoch-v2-and-release-docs` (separación formal Época V2 + runbook definitivo + informe de release)
> **Repositorio remoto:** `https://github.com/gonzalo-agostino/nba-stats`

## Release Controlado V2 en Producción — Fases A + C + Fix DuckDB (`2026-12-09 ART`)

- **Despliegue y merge completados con autorización del propietario:**
  - **PR `#23` (`fix/duckdb-unified-connection-mode` @ `5976fd8`, CI `48380134832`):** unificados 4 puntos de conexión DuckDB (`slate.py` y `what_if.py`) para eliminar el error HTTP `500` por modos mixtos `RO`/`RW` dentro del mismo proceso FastAPI; incorporado en `integration/shadow-market-and-risk07` (`a0bc31c`, CI `48384883751` 4/4 verde) y mergeado en `main` vía **PR `#22`** (`c14c50373a60da05d60fd459b1e571561336bad9` el `2026-12-09T19:45:12Z`; PR `#23` marcado automáticamente `MERGED` el `19:45:15Z`).
  - **Cloud Run V2 (`nba-stats-api`):** imagen limpia `@sha256:1629427dfaa0b31e85cee70119449a02cc1259b04f12ba61b45d28445cf8bf26` validada primero en `nba-stats-api-v2-ro-a0bc31c` (mutaciones autenticadas rechazadas con **HTTP `503`**, memoria `29,87 %` de `2 GiB`, 3 cohortes sin fallback), usada luego como barrera `100 % RO` (`T_SWITCH=19:39:57Z`) verificando retiro positivo de `V1` (`nba-stats-api-00040-5x4` @ `sha256:b38c1cfe...` en `Active=False`, Monitoring `active=0/idle=0` a `19:41:00Z`, Logging `0` requests post-corte, HF `c372b945` intacto) antes de activar **`nba-stats-api-v2-rw-a0bc31c`** (`100 %`, `STORAGE_WRITE_ENABLED=true`).
  - **Vercel V2 + Scheduler + Snapshot `2c4395d7`:** Vercel `J6HVWdeFvSftba1X9jQx2FAt5RGD` sirviendo `assets/index-BACxGGR3.js`; `keepalive-and-sync.yml` reactivado y verificado en Run `48389813362` (`success`, `run_shadow=true`, `run_snapshot=false`, `0` créditos pagos, memoria pico `34,85 %`, `0` errores DuckDB). Snapshot durable `2c4395d7` (`44.314.624` B, SHA-256 `849360c2...`, `verify_production_snapshot.py` `PASS`) preserva intactos `879` `tracked_picks` (`481W/367L/31V/0P`, `+27,01u`), `31.746` `odds_observations` y `8.322` `injury_observations` pre-V2; **`190/190` (`100 %`)** de nuevas `injury_observations` incluyen `team_abbreviation` (`25` equipos / `67` OUT IDs vía `confirmed_out_by_team`). Paridad aislada sobre `2026-12-10` comprobada con `max_abs_diff=0.0` (`8` runs, `1.090` filas, `19` OUTs bajo contexto PIT).
- **Frontera metodológica Época V2 (`2026-12-09T19:44:57Z`) y rama de seguimiento (`feat/shadow-epoch-v2-and-release-docs`):**
  - El historial Sombra previo (`v1_legacy`, `< 2026-12-09T19:44:57Z`) permanece intacto `append-only` en DuckDB pero queda excluido de decisiones de promoción por `RISK-07` y asimetría previa B2B/lesiones en `shadow_active_ref`. La nueva rama añade filtro `?epoch=v2|v1_legacy|all`, bloqueo automático `promotion_eligible=false` ante filas V1, selector/banner en `ShadowCompareView.tsx`, runbook definitivo en [docs/DEPLOYMENT.md](DEPLOYMENT.md) e [informe de release V2](reports/2026-12-09-release-v2-phases-a-c-and-duckdb-fix.md).
  - **Próximo paso pendiente de autorización:** revisar/aprobar el Draft PR de `feat/shadow-epoch-v2-and-release-docs`; acumular al menos `14` jornadas NBA limpias en Época V2 (`2026-12-10+`) antes de evaluar promoción o iniciar Fase B (`lgbm-v1-prob-phase17-20261123`).

## Integración Controlada Fase C + Fase A (`integration/shadow-market-and-risk07`)

- **Estado:** Auditoría técnica independiente, remediación de hallazgos (`1 P0`, `1 P1`, `2 P2`, `1 P3`), preparación de rollback bidireccional (`DEPLOY-02`), matriz cross-version 4-vías en Chromium/HTTP real, validación aislada a escala multi-mes y suite completa offline en **verde** (`343 passed`, cobertura `82.18%`, Ruff, `tsc`, Vite build, ADR-0002 `9/9`, DEPLOY-02 `7/7`, escala `PASS`). Origen remoto confirmado con CI verde: Fase C (`a82fbbf9ccc6265a943b5041fb5c61977a834dc8`, CI Run `48318570468`) y Fase A (`756032af2bf0e580c611286c2e488fbbf8a66699`, CI Run `48325109911`).
- **Informe integral y veredicto (`GO CONDICIONADO`):** [docs/reports/2026-12-09-integration-shadow-market-and-risk07.md](reports/2026-12-09-integration-shadow-market-and-risk07.md).
- **Próximo paso autorizado pendiente del propietario:** (1) Abrir Draft PR `integration/shadow-market-and-risk07 → main` para validar CI remoto sobre el HEAD integrado; (2) ejecutar `scripts/validate_shadow_isolated.py --db ... --manifest ...` en copia aislada del snapshot durable HF antes del corte; (3) con autorización explícita del propietario, hacer merge y desplegar **1º Backend Cloud Run (V2) → 2º Frontend Vercel (V2)** preservando el digest V1 para `DEPLOY-02`.

## Evaluación Sombra por Cohorte, 7 Props Apostables y Mercado Causal (`shadow-eval-v1` + `shadow-market-v1` · Fase A)

- **Estado en rama de origen (`feat/shadow-market-evaluation` @ `756032a`, CI Run `48325109911`):** Implementado, validado 100 % offline y CI remoto aprobado; integrado en `integration/shadow-market-and-risk07` sobre Fase C. Ver [informe técnico de Fase A](reports/2026-12-09-shadow-market-evaluation.md).
- **Decisiones clave incorporadas:**
  - **Separación estricta de stats apostables vs auxiliares (`src/nba_stats/ml/shadow.py`):** El resumen principal y el gráfico ponderado (`weighted_bettable_relative`, `bettable_evaluation`, `p_value_holm_bettable`) evalúan únicamente las **7 props apostables** (`pts, reb, ast, pra, pr, pa, ra` con peso uniforme `1/7`). `MIN` pasa a `minutes_diagnostic` y `STL`, `BLK`, `TOV`, `PF`, `FGA`, `FTM` quedan en `by_stat` bajo toggle opcional de auxiliares.
  - **Igualdad de universo, cohorte simétrica y cero fallback silencioso:** `cohort="rotation"` aplica `(active_min + candidate_min) / 2.0 >= 20.0` (simétrico entre ambos modelos) y `cohort="market_lines"` restringe al subconjunto con cuota verificada pre-decisión, propagando `cohort_evaluable_player_games` y `cohort_consecutive_nba_dates` a los criterios de etapa (`formal` vs `preliminary`) sin jamás degradar silenciosamente a `"all"` si la cohorte seleccionada tiene 0 filas. Se preserva `cohort="all"` como default del endpoint para compatibilidad backward (`shadow-eval-v1`).
  - **Vínculo causal estricto al momento de decisión y selección determinística de mercado:** Emparejamiento solo lectura sobre `odds_observations` + `odds_capture_availability` exigiendo `observed_at <= available_at <= prediction_cutoff < tipoff_utc`, ambas caras (`OVER` y `UNDER` válidas), sin cuotas sintéticas (`1.87`), desglosando exclusiones causales (`odds_available_after_decision_cutoff`, `odds_missing_availability_marker`, `single_sided_or_incomplete_odds`, `ambiguous_player_or_event_identity`, `no_market_line_for_stat`) y aplicando política determinística (captura pre-decisión más reciente → prioridad de bookmaker `PREFERRED_BOOKMAKERS` → línea principal más equilibrada `min(|over - under|)`) con máximo 1 oportunidad por `(canonical_matchup_key, player_id, stat)`.
  - **Separación de métricas de mercado y desacuerdos (`market_evaluation`):** Distingue Acierto Direccional vs MAE vs Paper Trading H2H (Win Rate, ROI, Unidades netas con umbrales inmutables `DEFAULT_MIN_EDGE_BY_STAT` y DNP en `VOID`) con IC 95 % por bootstrap pareado por `game_id` (fail-closed `None` si `< 2` partidos), y separa explícitamente `opposite_sides_all_lines`, `opposite_sides_picks`, `only_candidate_picks`, `only_active_picks` y `both_same_side_picks`.
  - **Protección de producción y Fase B:** Modelo activo (`legacy-prod-20261126`), `tracked_picks`, ROI oficial y `AUTO_TRACK_EXCLUDED_STATS` permanecen intactos (`auto_promotion_enabled = False`, 0 consumo extra de The Odds API). Fase B (`lgbm-v1-prob-phase17-20261123`) queda diferida para la etapa siguiente previa verificación de artefacto, contratos, calibración, memoria y latencia en Cloud Run.

## Corrección `RISK-07` — `team_abbreviation` en Lesiones Point-in-Time (Fase C)

**Implementado y validado offline en rama independiente `fix/injury-history-team-abbreviation` (`a82fbbf`, CI Run `48318570468`) e integrado en `integration/shadow-market-and-risk07`; sin merge a `main` ni despliegue.**

- **Causa raíz verificada:** El feed público real de ESPN (`/apis/site/v2/sports/basketball/nba/injuries`) omite `team_block["team"]` y anida el equipo en `item["athlete"]["team"]["abbreviation"]` / `displayName`.
- **Corrección implementada:** Añadidos `ESPN_TEAM_DISPLAY_NAME_TO_NBA_ABBR` y `extract_espn_team_abbreviations()` en `src/nba_stats/data/injury_history.py` (precedencia `athlete.team.abbreviation` → `team_block.team.abbreviation` → `team_block.abbreviation` → fallback por `displayName` sin inventar `raw_team_abbreviation`, *fail-closed*) y actualizado `by_team` en `src/nba_stats/api/injuries.py`.
- **Invariantes preservados:** Historial `append-only` previo con `NULL` intacto; `by_name`, modelo activo (`legacy-prod-20261126`) y `tracked_picks` intactos; `0` llamadas adicionales ni mutación de DB productiva.
- **Validación offline en rama de origen (`APP_ENV=test`, Python 3.12.16):** `uv run --no-sync pytest -q --cov --cov-report=json` → **339 passed** (`27 passed` en suite dirigida), `scripts/check_coverage.py` → **`Coverage floors passed`** (`injury_history.py`: `91.02%` líneas / `79.63%` ramas), Ruff y `git diff --check` en verde.
- **Informe técnico:** [docs/reports/2026-12-09-risk07-injury-history-team-abbreviation.md](reports/2026-12-09-risk07-injury-history-team-abbreviation.md).

## Dashboard de Evaluación Prospectiva Activo vs Sombra (`shadow-eval-v1`)

**Implementado, validado offline y aprobado en CI (4/4 verde, run `47840097912`) en `feat/shadow-evaluation-dashboard`, integrado en `main` (2026-12-07 ART).** Sin modificar el modelo activo (`legacy-prod-20261126`), sin autopromoción, sin consumo de APIs pagas y sin alterar producción ni tablas append-only.

- **Etapa 1 — Integridad de captura y resolución (`79ed081`):**
  - Corregido el hook automático de `/api/v1/props/snapshot` en `src/nba_stats/api/app.py` (`InjuryService.get_injuries(force_refresh=False)` en lugar del inexistente `get_today_injuries`), con observabilidad estructurada expuesta en `/api/v1/usage/status` y `/api/v1/models/shadow/grade`.
  - Implementada resolución canónica *fail-closed* de `game_id` sintéticos (`espn_*`) a IDs oficiales NBA por fecha y enfrentamiento exactos sin mutar historial append-only, más deduplicación por enfrentamiento canónico y auditoría de cobertura contra partidos oficiales (`capture_coverage`).
  - Incorporado backfill de corridas sombra pendientes en `src/nba_stats/data/cdn_sync.py` (integrado con descubrimiento oficial `scheduleLeagueV2` de `origin/main`) y `_has_ungraded_recent_picks()`.
- **Etapa 2 — Protocolo estadístico `shadow-eval-v1` (`3ae5ad7`):**
  - Separación estricta de experimentos por `(active_model_id, candidate_model_id, rotation_policy, protocol_version)`.
  - Bootstrap emparejado agrupado por partido (`game_id`, `2.000` réplicas, semilla `20261204`, IC 95 %), control de comparaciones múltiples **Holm-Bonferroni** sobre las 8 stats core, umbral práctico configurable del `2,0 %` MAE, agregación global exclusivamente mediante **mejora relativa ponderada (%)** sin mezclar escalas, conteo de victorias/derrotas/empates, serie temporal acumulada y bloque condicional de calibración Over/Under reutilizando `src/nba_stats/ml/calibration.py`.
  - Diferenciación explícita entre seguimiento exploratorio diario y evaluación formal (`preliminary`: ≥10 part. / ≥100 obs.; `formal` por stat: ≥30 part. / ≥300 obs.; `global formal`: ≥14 jornadas consecutivas y ≥2.000 player-games evaluables).
- **Etapa 3 — Dashboard en frontend (`3bd2832`):**
  - Renovada la pestaña **Sombra** (`ShadowCompareView.tsx` + gráfico SVG nativo `ShadowCumulativeChart.tsx` + tipos `api.ts`) con estado de evaluación (4 estados), barras de progreso, conteos y cobertura, mejora relativa ponderada, detalle por estadística, evolución temporal, V/D/E, bloque Over/Under condicional e inspección individual.
- **Evidencia comprobada sobre copia aislada de HF (`d1ef6a6d`, `40.120.320` B, SHA-256 `59d871ab...`, 25 tablas PASS):**
  - `240` player-games prospectivos deduplicados (`80` pendientes del `2026-12-07` con `espn_*`, `160` resueltos en `8` partidos / `2` jornadas, `136` jugados emparejados), cobertura `8/9` (`88,89 %`), mejora relativa ponderada exploratoria `+2,80 %` (`IC 95 % [+1,01 %, +4,74 %]`), estado formal **`insufficient_sample`** (`2/14` jornadas, `160/2.000` player-games).
  - Probabilidades Over/Under: `available = false` en los modelos puntuales actuales; requisitos para experimento independiente con `lgbm-v1-prob-phase17-20261123` documentados en el informe.
  - **Incidencia independiente (`RISK-07`):** `6.260/6.260` filas de `injury_observations` tienen `team_abbreviation = NULL`, dejando `wowy_signal_coverage = 0,0 %`; registrada en `docs/AUDIT.md` para etapa posterior sin modificar el modelo activo.
- **Informe técnico completo:** [docs/reports/2026-12-07-shadow-evaluation-dashboard.md](reports/2026-12-07-shadow-evaluation-dashboard.md).
- **Pendiente operativo:** despliegue coordinado de backend Cloud Run pendiente de autorización explícita (el frontend PWA en Vercel despliega automáticamente al integrar en `main`).

## Cierre operativo de fases 0 y 1 — 2026-12-05 ART

[Matriz y evidencia en producción](reports/2026-12-05-phase-01-operational-close.md). `origin/main` en `cbb4280` tiene CI verde y Vercel sirve el cambio del PR #18. Verificados el código del backend en Cloud Run, el backup en Hugging Face, el login y los recorridos de consulta. La prueba autorizada de sync publicó `42e9c610`. Sombra falló dos veces al superar los 2 GiB de la revisión activa y el backend recuperó el HEAD durable tras el primer reinicio. La ventana prospectiva aún tiene cero observaciones elegibles.

La rama `fix/phase-01-operational-close` acota el cálculo prepartido a las filas solicitadas, conserva el historial causal y prepara la automatización sin consumo de APIs pagas programado. Quedan la validación de la revisión corregida y las autorizaciones de integración, despliegue y scheduler. [Comandos de Cloud Shell](DEPLOYMENT.md#despliegue-del-fix-de-cierre-operativo-desde-cloud-shell).

## Incidente de producción — Capturar sombra

**Cartelera predeterminada, comprobada el 2026-12-05 a las 13:59 ART.** La salud pública de Cloud Run respondió `status=ok` y `storage_ready=true`. `GET /api/v1/slate/today` devolvió la fecha 2026-12-04 con dos partidos `post`, mientras `GET /api/v1/slate/today?game_date=2026-12-05` devolvió dos partidos `pre`. La PWA pasaba esa fecha predeterminada a Sombra e ignoraba el resumen de captura. Los partidos finalizados quedan excluidos por la política prepartido. La consulta pública permite reproducir el desvío de fecha. La ejecución autenticada del usuario queda sin verificar.

**Corrección en `fix/actualizar-todo`.** La PWA pide explícitamente la fecha NBA de Nueva York con corte a las 04:00 ET y conserva la fecha elegida manualmente. Una acción global ejecuta la sincronización con calificación, ofrece las líneas en modo ahorro con confirmación de créditos y ejecuta Sombra una vez mediante la captura de líneas o el endpoint gratuito. La PWA muestra el resultado y actualiza las vistas. Se reutilizan las rutas y los controles de durabilidad de Cloud Run. Localmente pasaron `npm.cmd --prefix frontend run build`, `git diff --check`, 29 pruebas offline de `test_model_versioning.py` y `test_security.py`, y la regresión de Chromium `check_update_all` con respuestas sintéticas y ambas decisiones de créditos.

**Reapertura de la PWA.** En `8594608`, una página restaurada podía retener la fecha elegida, y el tablero podía iniciar con el caché de otra fecha mientras se resolvía la cartelera. `fix/jornada-al-reabrir` inicializa la fecha NBA antes de leer el tablero, vuelve a la jornada vigente al regresar al primer plano o restaurar la página y consulta la nueva jornada al cruzar el corte con la app visible. La reapertura usa consultas de lectura. El build de Vite y la regresión `check_update_all` en Chromium con datos sintéticos comprobaron el caché anterior, la reapertura tras navegar a otra fecha, el cambio a las 04:00 ET y la ausencia de POST al volver.

**Comprobado el 2026-12-04 a las 16:25 ART.** El bundle público de Vercel `/assets/index-D6MkU6fa.js` apunta a `https://nba-stats-api-198552486473.us-central1.run.app`. En ese destino, `curl.exe -i` a `GET /api/v1/health` devolvió HTTP 200 con `status=degraded` y `storage_ready=false`. El preflight `OPTIONS /api/v1/models/shadow/capture` desde el origen de Vercel con `authorization,content-type` devolvió 200 y el origen permitido. El `POST` sin credenciales devolvió 401 con el mismo origen permitido y no ejecutó una captura.

En el código de `main` en `1b26999`, ambos estados que degradan la salud (`RECOVERY_REQUIRED` y `CONFLICT`) bloquean la escritura al inicio de la captura (503 o 409, respectivamente). El endpoint público no distingue el estado exacto. Queda consultar `GET /api/v1/storage/status` con una sesión autorizada y correlacionar los logs del POST original en Cloud Run para explicar el mensaje del navegador «Failed to fetch». La corrección de errores de ejecución de captura `c5f5f89` está integrada en `main`; su presencia en la revisión activa de Cloud Run no se verificó.

**Diagnóstico ampliado (2026-12-04 ART).** La sesión autenticada de Vercel mostró «Recuperación requerida» y `Preservation violation: changed immutable content in tracked_picks`. En `1b26999`, el grading puede completar un `game_id` ausente o reemplazar uno provisional `espn_` por el oficial, pero la validación durable comparaba ese campo como inmutable. La corrección de esta rama permite esa transición en el control de referencias y sigue rechazando cambios de una referencia oficial y de los campos originales. El detalle de columnas de la instancia bloqueada y sus generaciones pendientes aún requieren verificación.

**Copia durable comprobada.** La verificación local de solo lectura de Hugging Face en `1a881e772bd1f01500c03b8a26a715a81a08af14` mediante `scripts/release/verify_production_snapshot.py` (`verify_snapshot`) comprobó SHA-256 `61b6e58c905dfb095c0dbdf09180479fd5d93aa8cf235b032fe145285cb2aa79`, migraciones 001–007, idempotencia, referencias y paridad de 25 tablas. También pasó el control de preservación entre `9241e852` y `1a881e77`. `scripts/package_candidate_model.py download lgbm-v1-phase14-20261123` verificó los 11 artefactos y el manifiesto del candidato en `50fffc83`.

**Validación offline en Windows y Python 3.12.** `pytest -q tests/test_storage_reliability.py tests/test_paper_trading.py tests/test_model_versioning.py` pasó 76 pruebas con la corrección de preservación. La prueba reforzada `pytest -q tests/test_model_versioning.py -k shadow_capture_endpoint` pasó con el gestor de almacenamiento real y el backend HF simulado. Verifica que el botón pueda publicar las filas sombra y que el pick oficial permanezca intacto. Ruff y `git diff --check` pasaron.

**Pendiente operativo.** Verificar la revisión y los pendientes del escritor activo antes de autorizar una sustitución. Si hay cambios locales sin publicar, preservarlos y reconciliarlos según [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md). Tras la autorización, ensayar el candidato con escritura deshabilitada y promover solo después de verificar el snapshot y el escritor único. Confirmar en producción `storage_ready=true`, una captura prepartido durable desde Vercel y la calificación de los picks pendientes.

### Evaluación prospectiva y consultas de Sombra

**Producción observada después de la recuperación del PR #14.** La API quedó en `nba-stats-api-pr14-rw-49d7729`. La [evidencia de recuperación](https://github.com/gonzalo-agostino/nba-stats/blob/8d08f0f/docs/HANDOFF.md#incidente-de-producción--capturar-sombra) registra cuatro ejecuciones guardadas en `f12c46a3` que quedaron fuera de la evaluación prospectiva porque se pasó la hora visible del partido como estado. Cloud Logging confirmó `OPTIONS 200` seguido de `GET 500` en `/api/v1/models/shadow/compare` entre las 20:08:03 y las 20:08:32 UTC del 4 de diciembre. DuckDB rechazó la conexión `read_only=True` al archivo en uso por conexiones con configuración de escritura. El navegador mostró un error CORS porque el 500 se produjo fuera de la respuesta habitual de esa consulta. Workbox repitió el fallo al procesar esa misma solicitud.

**Corrección preparada en `fix/shadow-prospective-comparisons`.** La captura utiliza la política prepartido compartida con Paper Trading y guarda el estado canónico verificado. La evaluación exige que el corte, la generación y la disponibilidad precedan estrictamente al inicio. Las consultas de comparación y evaluación usan la conexión común de la API. Las cuatro ejecuciones históricas siguen registradas con la evidencia original. La validación posterior al despliegue debe comprobar una nueva captura elegible y ambas consultas autenticadas desde Vercel. Integración y despliegue pendientes de autorización del propietario.

**Validación offline en Windows.** `uv run --no-sync pytest -q tests/test_model_versioning.py tests/test_security.py tests/test_paper_trading.py` pasó 47 pruebas. La regresión reproduce una hora visible de ESPN, comprueba que la captura durable entra en el conteo prospectivo y que un estado aplazado prevalece sobre una señal prepartido conflictiva. También mantiene abierta una conexión de escritura mientras las dos consultas autenticadas responden HTTP 200 con el origen permitido. Ruff, la comprobación global F821 y `git diff --check` pasaron.

## Continuidad vigente — Cierre técnico de Fase 1 (1.1–1.7) y preparación para PC personal

- **Estado diferenciado al 2026-12-04:**
  - **Fase 1 implementada:** 1.1–1.7 completadas (1.7 revisada focalizadamente en puntos A.1–A.7: caché de features vinculado por sidecar `.meta.json` a snapshot+manifiesto+contrato+config, compatibilidad entre fits documentada, líneas enteras con PUSH y Brier/LogLoss multiclase verificados con coherencia `1,11e-16`, tablas contrastadas contra `phase17_results.json`, carga e inferencia en proceso limpio bit-a-bit determinista, anidamiento estricto CQR `50% ⊆ 80% ⊆ 90% ⊆ 95%` y respeto de soporte).
  - **Evaluación retrospectiva realizada:** sobre el snapshot congelado `e10c0756` (manifiesto `9ccc9abb`). **No se declara demostrada mejora de ROI ni rentabilidad.**
  - **Candidatos preservados (privados e inmutables en HF `gonzalo-agostino/nba-stats-data`):**
    - Sombra puntual `lgbm-v1-phase14-20261123`: commit HF **`50fffc839eb85fc723fdbf31ff70b65676ae92e5`**.
    - Probabilístico `lgbm-v1-prob-phase17-20261123`: commit HF **`7b78106300181f46e862ccd56493d92c3ba79030`** (CAS `parent_commit: 50fffc83`, 27 archivos productivos + `phase14` verificados intactos, descarga y verificación `4/4 + cohort_manifest.json` comprobadas).
  - **Despliegue pendiente:** Cloud Run permanece en `nba-stats-api-p0-rw-b57dd7e` (despliegue pendiente desde PC personal con `gcloud` o Cloud Shell; guía completa en [docs/DEPLOYMENT.md](DEPLOYMENT.md#guía-de-continuación-desde-pc-personal--cierre-técnico-de-fase-1-11–17)).
  - **Validación prospectiva pendiente:** ventana sombra (14 jornadas / >=2.000 filas prepartido) no iniciada hasta primera captura durable en producción.
  - **Activación oficial pendiente:** `legacy-prod-20261126` sigue siendo el único modelo activo; ranking oficial intacto.
  - **Scheduler:** `keepalive-and-sync.yml` permanece `disabled_manually`.
  - **Licencia:** verificado que `README.md` no contiene declaración MIT y mantiene reserva de propiedad intelectual preservando licencias de terceros.
  - **Próxima acción (desde PC personal):** desplegar Cloud Run desde `main`, comprobar modo sombra en Vercel e iniciar capturas prospectivas. **No iniciar Fase 2 todavía.**
  - Informe técnico: [docs/reports/2026-12-04-phase-1.7-probability-calibration.md](reports/2026-12-04-phase-1.7-probability-calibration.md).

## Continuidad anterior — Fase 1.6

- **1.5 integrada en `main` (`db16f87`):** CI post-merge 4/4 verde. Candidato `lgbm-v1-phase14-20261123` preservado inmutablemente en HF privado (`50fffc839eb85fc723fdbf31ff70b65676ae92e5`, intacto). Despliegue Cloud Run pendiente de consola `gcloud` personal/Cloud Shell; ventana prospectiva aún no iniciada hasta primera captura real prepartido en producción.
- **1.6 implementada y evaluada sobre datos reales en `feat/ml-predictive-distributions`:**
  - Contrato versionado `nba-dist-v1` ([src/nba_stats/ml/distributions.py](../src/nba_stats/ml/distributions.py)) con reglas `OVER/UNDER/PUSH` en líneas enteras vs medio punto y separación `DNP/VOID` vs cero jugado.
  - Evaluación causal offline ([scripts/run_phase16_distributions.py](../scripts/run_phase16_distributions.py)) con embargo interno `d9affcb` (`cal_oof n=15.785`, desarrollo `n=5.505`, holdout retrospectivo `n=1.267`): `quantile_lgbm` lidera Pinball en `MIN/PTS/REB`, `heteroscedastic_oof` entrega cobertura casi exacta (`50/80/90/95%`), `count_negbin`/`count_zinb` dominan en `STL/BLK/TOV` y `3PM (fg3m)`, y `joint_heteroscedastic_oof` preserva dependencia en `PRA/PR/PA/RA` (demostrando sub-cobertura bajo independencia y sobre-cobertura +20% en suma ingenua de cuantiles).
  - Artefacto experimental aislado fuera de Git (`phase16_distribution_models.joblib`, SHA-256 `afdd486a...`). Sin cambios productivos ni escritura en HF.
  - Informe técnico: [docs/reports/2026-12-04-phase-1.6-predictive-distributions.md](reports/2026-12-04-phase-1.6-predictive-distributions.md).
- **Próxima tarea:** revisar y aprobar Fase 1.6; luego avanzar con **Fase 1.7 — Calibración de probabilidades** (Isotonic/Platt/Beta/CQR con separación temporal estricta), manteniendo el modo sombra en paralelo tras el deploy de Cloud Run.

## Continuidad anterior — Fase 1.5

- **1.4 integrada en `main` (`9231ea8`):** revisión focalizada completada en `d9affcb` (baseline de referencia congelado en desarrollo para holdout, embargo calendario interno/OOF y trazabilidad explícita del universo ex-post de `budget`), con 5/5 checks de CI en verde.
- **1.5 implementada en `feat/ml-model-versioning`:**
  - Registro versionado (`configs/model_registry.json` + `src/nba_stats/ml/registry.py`) con `legacy-prod-20261126` (`active`) y `lgbm-v1-phase14-20261123` (`shadow`), hashes SHA-256 de los 11 artefactos, versiones de dependencias, políticas de rotación (`raw` principal) y selección por estadística (`median_l10` en `STL/BLK`, `TOV` incierto, `3PM` no evaluado).
  - Empaquetado inmutable publicado y verificado en HF privado (`gonzalo-agostino/nba-stats-data`, prefijo `artifacts/candidates/lgbm-v1-phase14-20261123/`, commit remoto **`50fffc839eb85fc723fdbf31ff70b65676ae92e5`**, CAS `parent_commit=e10c0756`, 11/11 artefactos + `cohort_manifest.json` verificados tras descarga y 13/13 archivos productivos intactos).
  - Modo sombra reforzado (7 controles de temporalidad/deduplicación/emparejamiento/lesiones/boxscore/transacciones) conectado operativamente a `POST /api/v1/models/shadow/capture`, hook no bloqueante en `POST /api/v1/props/snapshot`, `GET /api/v1/models/shadow/grade` y pestaña experimental **Sombra** en Vercel (`ShadowCompareView.tsx`).
  - Informe técnico: [docs/reports/2026-12-04-phase-1.5-model-versioning.md](reports/2026-12-04-phase-1.5-model-versioning.md).
- **Pendiente de autorización explícita del propietario:** (1) escritura remota del paquete inmutable `artifacts/candidates/lgbm-v1-phase14-20261123/` en HF privado; (2) merge a `main` y despliegue coordinado Cloud Run/Vercel con legado activo y candidato en modo sombra.
- **Próximas etapas:** publicación autorizada del paquete + inicio de validación prospectiva (14 jornadas / 2.000 filas), en paralelo con **Fase 1.6** (distribuciones predictivas) y **1.7** (calibración).

## Continuidad anterior — Fase 1.4

- **1.1 integrada:** revisión focalizada de [PR #13](https://github.com/gonzalo-agostino/nba-stats/pull/13) (`9b9b2ad`) aprobada (conservación de minutos, escalado único, causalidad, compatibilidad legacy, ausencia de doble contabilización de WOWY y CI verde); integrado en `main` (`a27355e`).
- **1.4 ejecutada sobre datos reales en `feat/ml-temporal-evaluation`:** snapshot congelado `e10c075614d58e5be6da9f7b1fc81a2b14093f3c` verificado (`21.508.096` B, SHA-256 `bc0698cb...`); manifiesto real materializado fuera del repo (`9ccc9abb...`); 5 folds walk-forward en desarrollo (`n=5.505` principal, 34 jornadas) + sensibilidad embargo `+1` + fit congelado `<= 2026-11-23` evaluado en holdout (`n=1.267`, 7 jornadas) + 5 ablaciones reales + diagnóstico de minutos + bootstrap por jornada (`2.000` réplicas, semilla `20261204`).
- **Resultados principales:** `lgbm_v1` (`nba-pregame-v1`) supera a todos los baselines (incluido Ridge) en `MIN, PTS, REB, AST, PRA, PR, PA, RA` y `PF, FGA, FTM` (IC 95% `< 0` en desarrollo; confirmado en holdout salvo `AST/FGA` con IC rozando 0 en 7 jornadas). En `STL` y `BLK` gana `median_l10` (objetivo `poisson` penaliza MAE); `TOV` empata dentro del IC 95%. Cobertura histórica de lesiones y WOWY: `0,0%` (`injury_captures` inicia `2026-12-03`). La ablation `budget` mejora MIN y stats sobre rotaciones jugadas (cota superior retrospectiva). Artefactos candidatos aislados fuera del repo con hashes registrados en [informe de Fase 1.4](reports/2026-12-04-phase-1.4-temporal-evaluation.md).
- **Sin cambios productivos:** no se reemplazaron modelos productivos, no se desplegó el backend ni se escribió en Hugging Face.
- **Próxima tarea:** revisar y aprobar Fase 1.4; luego iniciar **Fase 1.5** (versionado reproducible del candidato, publicación recuperable autorizada y validación prospectiva en modo sombra). DEPLOY-02 y scheduler siguen como seguimiento separado.

## Continuidad anterior — Fase 1.1

- 1.3 integrada vía [PR #12](https://github.com/gonzalo-agostino/nba-stats/pull/12), merge `20eefe735341507e3d1a40eb1ccc124e8bbddedb`. [CI de revisión](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47344651822) aprobada. Las simulaciones hipotéticas no se almacenan como observaciones.
- Implementación 1.1 en `feat/ml-wowy-rotation`, commit [`ec4b555`](https://github.com/gonzalo-agostino/nba-stats/commit/ec4b555564d1754e6513f051f12d7302297ce970), [Draft PR #13](https://github.com/gonzalo-agostino/nba-stats/pull/13). [CI aprobada](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47346527449) con 304 pruebas, pisos de cobertura, Ruff, frontend, Chromium y auditoría de dependencias. [Informe de rotaciones y ablaciones](reports/2026-12-04-phase-1.1-wowy-rotation.md).
- Vercel registró un [despliegue automático del frontend al integrar #12](https://vercel.com/elgunzas-projects/nba-stats/E6bh8Q4wmF4TpUDc7X6KYANBP6nw) y [omitió el despliegue de #13](https://github.com/gonzalo-agostino/nba-stats/pull/13#issuecomment-7413276749).
- Próxima tarea: ejecutar el benchmark congelado de 1.4 sobre datos reales y candidatos aislados, luego 1.5, 1.6 y 1.7. El holdout retrospectivo tiene conocimiento descriptivo parcial y se prevé una prueba prospectiva. DEPLOY-02 y scheduler siguen como seguimiento separado.

## Registro de continuidad — Fase 1.3

- 1.2 integrada vía [PR #11](https://github.com/gonzalo-agostino/nba-stats/pull/11), merge `fa57a376e85f556cf490db8902f62c9b29986a3b`. [CI de la revisión focalizada](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47338557538) aprobada. Replays de solo lectura, lectores actuales legados preservados.
- Vercel registró un [despliegue automático del frontend al integrar #11](https://vercel.com/elgunzas-projects/nba-stats/8cEvSqUsqzkaN5k6XWXLzJJp1QyM). El backend y los modelos productivos no se desplegaron desde esta sesión.
- Implementación 1.3 en `feat/ml-unified-features`, commit [`ccaa1c9`](https://github.com/gonzalo-agostino/nba-stats/commit/ccaa1c911bfd736d0999b3ee4aaaaa05d1bbc520), [Draft PR #12](https://github.com/gonzalo-agostino/nba-stats/pull/12). [CI aprobada](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47340445276) con 299 pruebas, pisos de cobertura, Ruff, frontend, Chromium y auditoría de dependencias. [Informe y diseño de 1.4](reports/2026-12-04-phase-1.3-unified-features.md).
- Próxima implementación: 1.1 (What-if, WOWY y presupuesto de minutos). Después corresponde ejecutar el diseño congelado de 1.4, seguido de 1.5, 1.6 y 1.7. Queda pendiente materializar el manifiesto real de 1.4 desde el snapshot fijado. DEPLOY-02 y scheduler siguen como seguimiento separado.

## Registro de continuidad — Fase 1.2

- [PR #10](https://github.com/gonzalo-agostino/nba-stats/pull/10) integrado en `2eb8ebb09fe145ececfd8ac89bb289fa4bf4a850` tras verificar el diff y [CI de `5949247`](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47259146920). PR #6/#7 cerrados administrativamente tras comprobar que sus SHAs ya eran ancestros de `main`.
- El merge documental de #10 disparó el [build automático de Vercel](https://vercel.com/elgunzas-projects/nba-stats/CfMtANMZysnzYCw6B3TgD6mos5Ck). La implementación 1.2 continúa en la rama de desarrollo.
- Implementación 1.2 en `feat/ml-causal-training`, commit [`4d36526`](https://github.com/gonzalo-agostino/nba-stats/commit/4d365263241a6215fd857d94d4687f979140cb44) y [Draft PR #11](https://github.com/gonzalo-agostino/nba-stats/pull/11). [CI de implementación](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47334934997) aprobada (backend, pisos de cobertura, Ruff, frontend, auditoría de dependencias y Chromium). Suite local Windows/Python 3.12: 295 aprobados, más regresión de replay del último ajuste. TypeScript y build local aprobados. [Informe técnico y plan de 1.4](reports/2026-12-04-phase-1.2-causal-training.md).
- Próximo trabajo tras revisión de 1.2: 1.3 y diseño de 1.4, luego 1.1, ejecución de 1.4, 1.5, 1.6 y 1.7. El bloqueo para una evaluación productiva causal es la cobertura histórica verificable. El scheduler y DEPLOY-02 siguen como deuda operativa independiente.

## Estado vigente — cierre de Fase 0

**Fase 0 cerrada por aceptación del propietario (2026-12-04 ART).** PR #8 integrado en `0dfaac1` y PR #9, limitado a tests y documentación, integrado en `098561b`. [CI posterior a #9](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47257970298) pasó sus cuatro jobs y 290 tests. Cloud Run sigue al 100 % en `nba-stats-api-p0-rw-b57dd7e`, con el OCI aprobado y sin reconstrucción ni redespliegue de backend tras #9. Vercel registró un despliegue automático exitoso en el merge #9. El snapshot durable comprobado es `e10c0756` con 001–007 y paridad del historial. El propietario hará las pruebas físicas desde Vercel. [Resultado de la ventana](DEPLOYMENT.md#resultado-de-la-ventana-del-2026-12-04-art).

El propietario aprobó el flujo habitual **desarrollo → tests → commit → push → integración → despliegue → pruebas en producción**. Las pruebas físicas PWA se hacen en el dominio productivo de Vercel después del despliegue. El laboratorio, los certificados locales y el firewall quedan fuera de este flujo. El propietario acepta detectar durante la validación posterior diferencias de instalación, actualización, sesión y reconexión. Aplicar validación proporcional en cambios de bajo riesgo y controles reforzados en seguridad, persistencia y base de datos.

La evidencia previa al corte está en `release/phase-0-final` y [PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8). El candidato técnico fue `b57dd7e` y pasaron el backup HF, el ensayo 003–007 con paridad sobre datos reales y la validación local completa del OCI Linux/amd64 antes de la autorización de producción.

Mantener 2 vCPU / 2 GiB, `minScale=0`, `maxScale=1` y presupuesto de sync de 120 s. [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md) conserva su carácter temporal y `DEPLOY-02` sigue abierto como deuda operativa aceptada. El workflow `keepalive-and-sync.yml` permanece pausado (`disabled_manually`), con cero ejecuciones y causa original sin determinar. Verificar su comportamiento en seco o en un entorno aislado antes de solicitar autorización para reactivarlo. Mantener deshabilitado `AUTO_SYNC_ENABLED` y evitar llamadas pagas.

**Fase 1 iniciada con diagnóstico.** ML-01/05, ML-02 y ML-03 presentan rutas de fuga confirmadas. ML-04 tiene diferencias semánticas verificadas entre entrenamiento e inferencia. La primera implementación propuesta es 1.2, seguida del contrato de features 1.3 y de la validación causal 1.4, incorporando antes de la comparación final los cambios de What-If/WOWY de 1.1. Los resultados de picks son descriptivos. No hay entrenamiento ni promoción. [Diagnóstico y plan](reports/2026-12-04-phase-1-ml-diagnostic.md).

## 1. Estado de ramas y commits (histórico)

| Rama | SHA (HEAD comprobado) | Estado respecto a `origin` | Rol / Contenido |
| --- | --- | --- | --- |
| `main` | `831df22` | Sincronizada (`origin/main`) | Producción / base estable hasta PR #3 (Fase 0.5) |
| `fix/pwa-api-contract` | `9e92a31` | Publicada (`origin/fix/pwa-api-contract`) | PR #5 (Draft) — DEPLOY-01 compatibilidad API/PWA |
| `feat/odds-history` | `69dce7d` | Publicada (`origin/feat/odds-history`) | PR #4 (Draft) — Fase 0.6a historial Point-in-Time de cuotas |
| `feat/phase-0-integration` | `bec7f75` | Publicada (`origin/feat/phase-0-integration`) | Rama de integración que combina `main` + PR #5 (`4e674d3`) + PR #4 (`bec7f75`) |
| `feat/injury-history` | `5f2d576` *(implementación `5087842` + docs/CI `2d0ec23` + registro CI `5f2d576`)* | Publicada (`origin/feat/injury-history`) | Fase 0.6b (Etapa B) — historial Point-in-Time de lesiones NBA + gobernanza/documentación |
| `feat/prediction-history` | `384a5eb` *(base `2d0ec23`)* | Publicada (`origin/feat/prediction-history`) | Fase 0.6c (Etapa C) — historial Point-in-Time de predicciones y vínculos de mercado (`005_prediction_history`), CI verde |
| `docs/restore-master-roadmap` | `c216990` *(base `5f2d576`)* | Publicada (`origin/docs/restore-master-roadmap`) | Restauración del roadmap maestro (25 implementaciones) y auditoría histórica sin alterar código |
| `feat/paper-trading-temporal-integrity` | `b809861` (merge docs) → `96643e0` (DATA-04) → `43330a9` (Etapa D) | En publicación (`origin/feat/paper-trading-temporal-integrity`) | Reconciliación documental + cierre `DATA-04` (`006_odds_line_provenance`) + Etapa D (`007_paper_trading_temporal_integrity`, política prepartido centralizada y auditoría de exclusiones) |

## 2. Pull Requests activos en GitHub (comprobado vía API pública)

- **PR #5 (Draft, abierto):** `fix/pwa-api-contract` → `main` — *DEPLOY-01 · Compatibilidad del contrato API y actualización PWA* — https://github.com/gonzalo-agostino/nba-stats/pull/5
- **PR #4 (Draft, abierto):** `feat/odds-history` → `main` — *Fase 0.6a: historial Point-in-Time de cuotas* — https://github.com/gonzalo-agostino/nba-stats/pull/4
- **PR de `feat/injury-history` (Fase 0.6b):** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/phase-0-integration`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/phase-0-integration...feat/injury-history?expand=1`
- **PR de `feat/prediction-history` (Fase 0.6c):** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/injury-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/injury-history...feat/prediction-history?expand=1`
- **PR de `docs/restore-master-roadmap`:** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/injury-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/injury-history...docs/restore-master-roadmap?expand=1`
- **PR de `feat/paper-trading-temporal-integrity` (Cierre Etapa C + Etapa D):** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/prediction-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/prediction-history...feat/paper-trading-temporal-integrity?expand=1`

## 3. Estado de CI (comprobado)

- `main` (`831df22`): Run #14 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47088534665
- `fix/pwa-api-contract` (`9e92a31`): Run #18 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47096953271
- `feat/odds-history` (`69dce7d`): Run #16 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47090389187
- `feat/phase-0-integration` (`bec7f75`): Run #19 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47106653915
- `feat/injury-history` (`5087842`): Run #20 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47109268052
- `feat/injury-history` (`2d0ec23`, docs + Ruff CI): Run #21 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110391709
- `feat/injury-history` (`5f2d576`, registro CI): Run `47110806281` `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110806281
- `feat/prediction-history` (`384a5eb`, Fase 0.6c): Run `47114828551` `success` (Backend `pytest & ruff` + Frontend `tsc & vite build`) — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551

## 4. Validaciones locales comprobadas

- `feat/injury-history` (`5087842`/`2d0ec23`): `uv run pytest -v` **199 passed**, Ruff y build PWA en verde.
- `feat/prediction-history` (`384a5eb`): `uv run pytest -q` **207 passed**, Ruff y `git diff --check` en verde. Informe técnico: [`docs/reports/2026-12-03-fase-0.6c-prediction-history.md`](reports/2026-12-03-fase-0.6c-prediction-history.md).
- `docs/restore-master-roadmap` (`c216990`): diff exclusivamente documental (4 archivos: `docs/ROADMAP.md`, `docs/AUDIT.md`, `AGENTS.md`, `docs/HANDOFF.md`); `git diff --check` verificado.
- `feat/paper-trading-temporal-integrity` (`b809861` / `96643e0` / `43330a9`): `uv run pytest -v` **214 passed** (Python 3.12.16, Windows, `APP_ENV=test`, sin HF ni APIs pagas), `uv run ruff check` en alcance CI ampliado (**All checks passed**), `npx.cmd tsc --noEmit` + `npm.cmd run build` (PWA OK en 3.07 s), `git diff --check` OK. Informe técnico: [`docs/reports/2026-12-03-fase-0.6d-paper-trading-temporal-integrity.md`](reports/2026-12-03-fase-0.6d-paper-trading-temporal-integrity.md).

## 5. Próxima tarea recomendada

1. Revisar y aprobar el cierre de **Etapa C (`DATA-04`)** y **Etapa D (Integridad temporal de Paper Trading)** en `feat/paper-trading-temporal-integrity`.
2. Abrir Draft PR contra `feat/prediction-history` (ver URL en sección 2).
3. Solo tras aprobación explícita, iniciar **Etapa E — Quality Gates (Fase 0.7)**. Sin merge a `main` ni despliegue sin aprobación.

## 6. Bloqueantes y observaciones operativas

- **GitHub CLI sin autenticar en esta máquina:** `gh` responde `To get started with GitHub CLI, please run: gh auth login`. Por ello, los PRs deben abrirse desde GitHub Web o tras autenticar `gh` con un token autorizado.
- **Directorio local no versionado `nba-stats/`:** En el entorno local donde se generó este handoff existe un subdirectorio untracked `nba-stats/` (aparente copia anidada local). **No debe commitearse ni agregarse al repositorio.**
- **Restricciones vigentes:** No hacer merge automático a `main`, no desplegar a producción, no escribir en Hugging Face real y no consumir APIs pagas sin autorización explícita.

## 7. Nota de continuidad — restauración del roadmap maestro

El roadmap original contiene 25 implementaciones principales en cuatro fases (0: 7; 1: 7; 2: 5; 3: 6). Consultar `docs/ROADMAP.md` para el plan completo y `docs/AUDIT.md` para el registro histórico de hallazgos. Los estados de implementación, CI, merge y despliegue deben mantenerse separados. No borrar tareas futuras cuando se actualice el handoff.

Base histórica comprobada al 2026-12-03: `feat/injury-history` en `5f2d576fa45fa0697c27da8c7d040ed52375aaa3`, CI [47110806281](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110806281) verde; avance posterior en GitHub: `feat/prediction-history` en `384a5eb40c67428d6f65145947fc7948cbfd1f77`, CI [47114828551](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) verde (pendiente de revisión/aprobación). Etapas D/E/F pendientes. Rollback 003 local `cd62cd8ac7ebf2fd2d270902dd49a46fbd7921a8`, digest `sha256:20968237308d3401fdaf152c5bddd62dca039d92e368b89e7d8373e9c7b48801` reportado, no disponible remotamente al corte; recuperar/ensayar sustituto y validar 004/005 antes del cierre operativo. Sin merge a main ni despliegue sin aprobación.

## Continuidad F-STORE-007 ? fix/storage-history-preservation

Base aprobada c2b7d9ed3936aac9158f6c5ab16e88c8fa5e5e9a, worktree independiente storage-history-preservation. Recuperados solamente informe y gate de evidencia e1da7b3. No se modifican Docker ni Quality Gates de agente 2. Implementaci?n y l?mites en [informe](reports/2026-12-03-storage-history-preservation.md). Pr?ximo: integrar correcci?n tras revisi?n y repetir Etapa F sobre candidato definitivo, manteniendo NO-GO de producci?n hasta esa validaci?n. Recuperaci?n core divergente requiere preservar/reconciliar ambas copias; no forzar un escritor anterior ni restaurar snapshot antiguo perdiendo informaci?n.

Validaci?n final local: **263 passed en 143.40 s**, gate original **2 passed**, Ruff de todos los archivos de alcance aprobado, TypeScript/build PWA aprobados, git diff --check aprobado. Sin modificaciones a Docker, lockfiles, frontend ni workflows de Quality Gates. CI y SHA de publicaci?n se registrar?n tras el push.

Publicaci?n comprobada: c?digo en `1701d33614d668c983c7f732de956328988f763b`, rama `fix/storage-history-preservation`, [Draft PR #7](https://github.com/gonzalo-agostino/nba-stats/pull/7). [CI 47151043149](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47151043149) **success** (Backend pytest/Ruff + Frontend TypeScript/build). F-STORE-007 corregido y validado en esta rama; pendiente revisi?n/integraci?n y repetici?n de Etapa F sobre candidato definitivo. No implica merge ni despliegue ni GO operativo.


## Integraci?n final Fase 0 (2026-12-03)

Rama `release/phase-0-final`: merges storage ? quality gates ? release, sin conflictos. Estado: integrada en rama, validaci?n conjunta en curso; NO-GO t?cnico/producci?n por evidencias pendientes. QG-01/F-STORE-007 preservados; OPS-01/DEPLOY-01/DEPLOY-02 requieren cierre. Ver [informe de integraci?n](reports/2026-12-03-phase-0-final-integration.md) para resultados, l?mites, recuperaci?n y protocolo manual. No implica merge, despliegue ni cierre operativo.

Draft PR final: https://github.com/gonzalo-agostino/nba-stats/pull/8 . C?digo inicial validado `22414a63e2cb55525c830df7a438652a8449432c`; HEAD documental posterior requiere repetici?n CI/OCI autom?tica. Benchmark audit 1M: 187,607 s, pico Python 847,7 MB; sin aprobaci?n de presupuesto operativo.


## Cierre de evidencias pendientes de Fase 0

Base `4200904`, rama `release/phase-0-final`, Draft PR #8. Se amplían fixture integral pre-001/001–007 (16 casos, incluida coexistencia de conexión DuckDB en `build_parlay` corregida en `app.py`; 290 tests locales), benchmark fanout mixto con consultas concurrentes, construcción con versiones/hashes y doble build limpio, y laboratorio PWA HTTPS con ejercicio completo de la PWA en Playwright. Ver [informe y matriz](reports/2026-12-03-phase-0-evidence-closure.md) y [protocolo físico](reports/2026-12-03-pwa-physical-protocol.md).

**Candidato de código y OCI verificado:** `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` — CI [47175077407](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077407) (`success`, 290/290, 81,23%/68,37%) y OCI [47175077371](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371) (`success`, digest `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`, artifact `15762499504`).

**Inventario operativo y decisiones aprobadas (commits documentales + script de ensayo offline sin alterar código productivo ni OCI `b57dd7e`):** ver [inventario operativo y guía web](reports/2026-12-03-phase-0-operational-inventory.md), [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md) (**Aceptado temporalmente y condicionado** por el propietario el 2026-12-03: drenar pendientes antes de retirar cualquier escritor, sin asumir que una URL directa o tag mantenga viva la instancia en Cloud Run) y script reproducible [`scripts/rehearse_adr0002_recovery.py`](../scripts/rehearse_adr0002_recovery.py) (9/9 checkpoints PASS offline, Ruff limpio). Investigación `keepalive-and-sync.yml`: existe en `main` (`77c5904`, YAML válido, `active`, `actions.enabled=True`, `private=False`, secrets `BACKEND_URL`/`CRON_API_TOKEN` presentes), `updated_at=2026-12-03T02:05:38Z`, **`0` corridas registradas** pese a 6 slots transcurridos (sin disparo manual). Decisiones aprobadas preliminarmente: `minScale=0`, `maxScale=1`, sin aumento de CPU/RAM todavía, Artifact Registry como destino OCI principal condicionado a confirmar proyecto/región/permisos/costos (expira `2027-01-02`, sin recursos creados). `DEPLOY-02` sigue NO-GO / deuda operativa abierta. Pendiente del propietario: consultas por interfaz web (Cloud Run, HF, Vercel), pruebas físicas PWA y autorización final de Artifact Registry/merge/despliegue. No se cierra Fase 0, no hubo merge ni despliegue. Este estado amplía, sin borrar, los hallazgos y evidencias históricos.

**Actualización inventario en vivo (solo lectura, computadora personal, 2026-12-03):** comprobado en vivo vía `gcloud`, `gh` y `HfApi` (sin modificar infraestructura ni exponer secretos) — ver detalle en [inventario operativo](reports/2026-12-03-phase-0-operational-inventory.md):
- **Cloud Run (`nba-stats-api`, `project-ef97d99c-fa46-42c1-80d`, `us-central1`):** revisión activa `nba-stats-api-00028-lob` (`100%` tráfico, `2 vCPU / 2 GiB`, `minScale=0`, `maxScale=1`, `timeout=300 s`, `startupProbe=240 s`, `AUTO_SYNC_ENABLED=false`, `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `CORS_ORIGINS=https://nba-stats-blond-phi.vercel.app`, `STORAGE_SYNC_BUDGET_SECONDS` sin definir → default `60.0` s).
- **Artifact Registry (`us-central1`):** repositorio existente `cloud-run-source-deploy` con **20 imágenes / 4,43 GiB** (`4.760.756.538` B, por encima de 0,5 GiB gratis); sin crear nuevos repos ni publicar imágenes.
- **Cloud Scheduler:** API `cloudscheduler.googleapis.com` **deshabilitada (`SERVICE_DISABLED`)** — no existen jobs en GCP.
- **Hugging Face (`gonzalo-agostino/nba-stats-data`, `private=true`):** HEAD `5d443e407a293fc98a3240d4d9bc04bea6034d13` (`2026-12-03 12:31:06 UTC`), `nba.duckdb` = **`18,36 MB`** (`18.362.368` B), SHA-256 verificado 100% contra manifiesto, migraciones `001`/`002`, `740` picks, `88` `grading_audit_log`, `60.073` `player_game_logs`, **2 escrituras legítimas post-0.4** confirmadas (`10:37 UTC` grade + `12:31 UTC` snapshot); `0` HF Spaces.
- **Laboratorio PWA físico:** preparado en local (`reports/pwa-lab/old-dist`, `new-dist`, DBs sintéticas y `state.json`); pendiente instalar `mkcert`, emitir certificado LAN, abrir regla firewall 8443 y ejecutar casos físicos + verificación puntual en Vercel Web UI y banner de `keepalive-and-sync.yml` en GitHub Web. Sin merge a `main`, sin despliegues y sin iniciar Fase 1.

**Reanudación desde la PC de escritorio (2026-12-04 UTC):** laboratorio sintético reconstruido con Python 3.12 y Node 22, CA exclusiva y HTTPS verificado en loopback. Pendientes la confianza de CA, el firewall LAN temporal y la matriz física. GitHub confirmó scheduler `active` con cero corridas y el artefacto OCI vigente. El bundle de producción contiene la URL Cloud Run. Falta verificar los ajustes efectivos y evitar el despliegue automático de Vercel antes del push de evidencia. Ver [evidencia de escritorio y propuesta de publicación](reports/2026-12-03-phase-0-operational-inventory.md#7-reanudación-en-la-pc-de-escritorio-2026-12-04-utc).

**Decisión posterior del propietario (2026-12-03 ART):** se suspendió el laboratorio local. El verificador de snapshot y migraciones pasó con un fixture sintético 002, incluidas la idempotencia y la paridad de filas. La verificación real sigue pendiente de acceso de solo lectura a HF (HTTP 401 en esta PC). Actions confirmó el run OCI y los metadatos del artefacto, con descarga completa y verificación local pendientes. El estado vigente de esta página reemplaza la espera de confirmación de previews antes del push.
