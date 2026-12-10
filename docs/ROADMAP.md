# Roadmap maestro — NBA Stats

**Corte documental: 2026-12-04.** Plan de 25 implementaciones principales (7 + 7 + 5 + 6), recuperado del informe general de desarrollo del 02-12-2026 y actualizado con los resultados de Fase 0 y el diagnóstico inicial de Fase 1. Consultar `HANDOFF.md` para el último SHA y `AUDIT.md` para hallazgos y riesgos.

## 1. Visión, alcance y estados

Evolucionar la aplicación NBA de estadísticas y proyecciones puntuales hacia una plataforma de inteligencia deportiva: datos temporales confiables → features reproducibles → ML validado fuera de muestra → distribuciones y probabilidades calibradas → análisis de escenarios, backtesting, dependencias, CLV y Copiloto confiable → Web/PWA y Player Analytics. No confundir disponibilidad de una funcionalidad con su validez estadística. Mantener DuckDB + Hugging Face mientras la evidencia no justifique otra arquitectura.

**Estados:** planificada; en implementación; implementada; validada localmente; CI aprobada; integrada en rama; integrada en `main`; desplegada; cerrada operativamente. Un estado posterior requiere evidencia propia. Los resultados reportados por agentes no equivalen a una repetición independiente ni a mediciones de producción. Los criterios de aceptación de este documento desarrollan los objetivos acordados; no autorizan ampliar alcance, merge, deploy ni consumo pago.

**Actualización operativa (2026-12-09 ART — V2 en Producción):** Integradas y desplegadas en producción vía PR `#22` (`c14c5037`, OCI `nba-stats-api-v2-rw-a0bc31c` `@sha256:1629427d...` y Vercel `J6HVWdeFvSftba1X9jQx2FAt5RGD`) **Fase C (`RISK-07`)**, **Fase A (`shadow-eval-v1` + `shadow-market-v1`)** y la unificación de conexión DuckDB (`PR #23` → `#22`), manteniendo intactos `legacy-prod-20261126`, `tracked_picks` (`879`) y `0` créditos adicionales de The Odds API. Iniciada **Época V2 (`2026-12-09T19:44:57Z`)** con PR independiente `feat/shadow-epoch-v2-and-release-docs` para separar en API/UI el historial V1 pre-paridad y documentar el runbook definitivo (`DEPLOY-02`). Fase B sigue diferida sin activar. Ver [informe de release V2](reports/2026-12-09-release-v2-phases-a-c-and-duckdb-fix.md).

## 2. Índice y trazabilidad

| ID | Implementación | Estado al corte | Prioridad |
|---|---|---|---|
| 0.1 | Seguridad y autenticación | Cerrada según informe; integrada | P1 |
| 0.2 | Integridad del Paper Trading | Cerrada según informe; integrada | P0 |
| 0.3 | Confiabilidad del Copiloto IA | Cerrada según informe; integrada | P1 |
| 0.4 | Persistencia DuckDB + Hugging Face | Cerrada según informe; integrada | P0 |
| 0.5 | Caché, rendimiento y consumo de APIs | Integrada y desplegada en Fase 0 | P1 |
| 0.6 | Snapshots históricos Point-in-Time | 0.6a–0.6d integradas y desplegadas (`001`–`007` durable en HF `2c4395d7`); `RISK-07` corregido en producción (`190/190` nuevas `injury_observations` con `team_abbreviation`), cohorte causal Época V2 iniciando `2026-12-09T19:44:57Z` | P0 |
| 0.7 | Testing, CI y Quality Gates | CI de `main` verde tras PR #9; evidencia automatizada y despliegue aceptados | P2 |
| 1.1 | Corrección de What-If y WOWY | Integrada en `main` vía PR #13 (`a27355e`); ablaciones reales evaluadas en 1.4 | P1 |
| 1.2 | Eliminación de Data Leakage | Integrada en `main` vía PR #11 (`fa57a37`); aproximación por fecha para boxscores legados | P0 |
| 1.3 | Feature Builder unificado | Integrada en `main` vía PR #12 (`20eefe7`) con contrato `nba-pregame-v1`, lector legado y paridad sintética | P1 |
| 1.4 | Validación temporal y baselines | Integrada en `main` (`9231ea8`) tras revisión focalizada y CI verde (`d9affcb`) | P1 |
| 1.5 | Versionado y reentrenamiento | Desplegada en producción V2 (`PR #22` @ `c14c5037`, `nba-stats-api-v2-rw-a0bc31c`): `legacy-prod-20261126` activo intacto, `lgbm-v1-phase14-20261123` en modo sombra por cohortes (7 props apostables + mercado causal + `RISK-07` resuelto); PR de separación Época V2 abierto, iniciando ventana limpia desde `2026-12-09T19:44:57Z` | P1 |
| 1.6 | Distribuciones predictivas | Integrada en `main` (`3d86973`) tras revisión focalizada y CI verde (`c1f70aa`) | P1 |
| 1.7 | Calibración de probabilidades | Implementada, revisada focalizadamente y preservada en HF privado (`lgbm-v1-prob-phase17-20261123` @ `7b781063`, Fase B); diferida tras validación de Época V2 (sin activar ni declarar mejora de ROI) | P1 |
| 2.1 | Backtesting Lab | Planificada | P2 |
| 2.2 | Monitorización de salud del modelo | Planificada | P2 |
| 2.3 | Correlaciones entre estadísticas y jugadores | Planificada | P2 |
| 2.4 | Monte Carlo | Planificada | P2 |
| 2.5 | Line Movement y Closing Line Value | Planificada | P2 |
| 3.1 | Copiloto IA unificado con LangGraph | Planificada | P2 |
| 3.2 | Player Profile avanzado | Planificada | P3 |
| 3.3 | Frontend y PWA | Planificada | P3 |
| 3.4 | Live Game Center | Planificada | P3 |
| 3.5 | Automatización de despliegues | Planificada | P3 |
| 3.6 | Evaluación de PostgreSQL | Planificada; no implica migrar | P3 |

Referencias remotas históricas de la restauración (el estado vigente está en `HANDOFF.md`):

| Rama / PR | SHA | Evidencia |
|---|---|---|
| `main` | `831df225db0786a60fe03485492233fd002f1c70` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47088534665) |
| `fix/pwa-api-contract` — [PR #5](https://github.com/gonzalo-agostino/nba-stats/pull/5) | `9e92a310808f17bfc32425867d082d6df0b8981b` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47096953271) |
| `feat/odds-history` — [PR #4](https://github.com/gonzalo-agostino/nba-stats/pull/4) | `69dce7d12c4ed7dc0cbcc02695be9bb58f1725fb` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47090389187) |
| `feat/phase-0-integration` | `bec7f75f322a6bed14e779964f10d02471966eae` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47106653915) |
| `feat/injury-history` | `5f2d576fa45fa0697c27da8c7d040ed52375aaa3` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110806281) |
| `feat/prediction-history` | `384a5eb40c67428d6f65145947fc7948cbfd1f77` | [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) |

Los PR #4 y #5 estaban abiertos en borrador. Injury History, Prediction History y la integración están publicados, no integrados a main. El informe de Injury History identifica 199 tests locales y los commits `5087842` (implementación), `2d0ec23` (documentación y Ruff CI) y `5f2d576` (registro de CI). Posteriormente se publicó `feat/prediction-history` (`384a5eb`, base `2d0ec23`, migración `005_prediction_history`, 207 tests locales y CI [47114828551](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) verde, pendiente de revisión/aprobación). No se observó release remoto de rollback en la consulta de ramas del corte; volver a comprobar antes de trabajar. La última revisión activa de Cloud Run no se verificó en vivo. El frontend de las correcciones de combinadas se informó publicado; el backend del lote 0.5/0.6 sigue pendiente.

## 3. Fase 0 — Estabilización, confiabilidad y datos Point-in-Time

### 0.1 — Seguridad y autenticación

**Estado:** cerrada y desplegada según informe histórico; commits `77c5904`, `49091c5`. Problema original: endpoints sensibles y servicios pagos sin controles suficientes.

- JWT HS256, login/logout, contraseñas con hash, protección de rutas privadas; Secret Manager; permisos de usuario y CRON separados; CORS restringido; rate limiting; controles del Copiloto, Paper Trading y grading manual; limpieza de caché privada al cerrar sesión; no reintentos automáticos de escrituras no idempotentes; errores sanitizados; autenticación de workflows y tests sin escrituras reales.
- Validación inicial informada: 45 tests; rechazo de accesos sin autorización, JWT y token CRON diferenciados, CORS en producción según informe. Mantener regresiones de rutas, permisos, sesión, errores y consumo inducido. No publicar secretos ni perder protecciones durante futuras integraciones.

### 0.2 — Integridad del Paper Trading

**Estado:** cerrada y desplegada según informe histórico; migración `001_paper_trading_integrity`, commits `198db6a`, `0be815f`, [PR #1](https://github.com/gonzalo-agostino/nba-stats/pull/1), merge `54126d7`.

- Predicciones originales inmutables (`ON CONFLICT DO NOTHING`); proteger grading manual e historial UNKNOWN; auditoría append-only `grading_audit_log`; transacciones, `PAPER_TRADING_WRITE_LOCK`, verificación prepartido de picks, protección frente a boxscores parciales, `America/New_York`/tzdata, ROI/Yield centralizados, procedencia de cuotas, identificación de partidos y patas de combinadas, migraciones explícitas idempotentes.
- Evidencia histórica informada: 705 picks preservados, checksums lógicos, estados y unidades intactos. Archivos: `src/nba_stats/api/paper_trading.py`, `src/nba_stats/data/migrations.py`, `tests/test_paper_trading.py`, `scripts/verify_migration.py`.
- Mantener pruebas de reintentos, void/push, liquidación parcial, correcciones manuales, estados y stakes. La elegibilidad de **combinadas guardadas** y las exclusiones auditables se completan en Etapa D (0.6). No alterar registros históricos para mejorar métricas.

### 0.3 — Corrección y confiabilidad del Copiloto IA

**Estado:** cerrada y desplegada según informe histórico; commits `40d095b`, `cfad0dc`, [PR #1](https://github.com/gonzalo-agostino/nba-stats/pull/1). Validación informada: 89 tests, 7 golden, 14 estadísticas soportadas.

- Resolver atributos `player_name`/`full_name`, jugadores ambiguos o inexistentes, lesiones contextuales y bajas del rival; deduplicar IDs; soportar todas las estadísticas; respuestas estructuradas; verificar cifras contextualizadas por jugador, métrica, unidad y escenario; corrección limitada y fallback determinístico; allowlist de herramientas, protección básica contra prompt injection, redacción de secretos, límites de llamadas, alineación con `simulate_team()` e importación diferida de Vertex AI.
- Flujo: consulta → seguridad → selección/ejecución de herramientas → respuesta Gemini → verificador numérico → corrección o fallback. Herramientas: `simulate_player_what_if`, `get_top_props_today`, `recommend_parlay`, `get_today_slate_and_injuries`, `get_win_rate_performance`.
- Archivos: `src/nba_stats/agent/{chat,chat_verifier,verifier,nodes,evals}.py`, `tests/test_chat.py`.
- Pendientes: números escritos con palabras/prosa libre, fidelidad SHAP individual frente al ajuste de equipo, evaluación controlada con Vertex real. Deadline global añadido en 0.5 con limitaciones; no afirmar ausencia total de alucinaciones. Evolución en 3.1.

### 0.4 — Persistencia DuckDB + Hugging Face

**Estado:** cerrada y desplegada según informe histórico; migración `002_storage_reliability_metadata`; [PR #2](https://github.com/gonzalo-agostino/nba-stats/pull/2), `13f4577`, `bcd7b68`, fix staging `893237e`.

- Snapshots consistentes, SHA-256, manifiesto, publicación atómica DB+manifiesto, CAS con `parent_commit`, escritor único, rechazo de conflictos y snapshots truncados, confirmación remota, idempotencia transaccional, canary sin escritura, bootstrap vacío deshabilitado, recuperación, migraciones persistidas, estado autenticado e indicador frontend.
- Endpoints `GET /api/v1/storage/status`, `POST /api/v1/storage/sync`. 39 tests específicos informados; 705 picks preservados, checksums y migraciones 001/002, almacenamiento CLEAN y scheduler reactivado según último informe de 0.4, no lectura actual de producción.
- Configuración histórica informada: `STORAGE_WRITE_ENABLED=true`, `STORAGE_AUTO_PERSIST_MIGRATIONS=true`, `STORAGE_REQUIRE_REMOTE_DURABILITY=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_MANIFEST=true`, `AUTO_SYNC_ENABLED=false` y scheduler externo. Confirmar configuración efectiva al corte, no copiar ciegamente.
- Pendientes transversales: primeras escrituras legítimas reales, ejecución completa del scheduler, crecimiento de snapshot, latencia, conflictos, tiempo de recuperación y dependencia HF. Validar sin duplicar escritores. Rollback con esquema actualizado (DEPLOY-02 y Etapa F).

### 0.5 — Caché, rendimiento y consumo de APIs

**Estado:** integrada en `main` (`f329048`, merge `831df22`, [PR #3](https://github.com/gonzalo-agostino/nba-stats/pull/3)), pendiente de despliegue backend y medición real. Separar de STAT-01/02 aunque se integraran en el mismo lote.

**Objetivos conservados:** presupuesto de créditos The Odds API; TTL por evento/mercado; single-flight y deduplicación; cuotas parciales por umbral/lado; reducir consultas ESPN y NBA CDN; invalidar escenarios de lesiones; optimizar Props Board y caché de What-If; deadlines Vertex y telemetría; deduplicar GET del frontend; revisar frecuencias scheduler; evitar publicaciones HF innecesarias; medir frescura, costos y latencia.

**Implementaciones informadas:** caché TTL y stale-if-error, reserva de créditos y hard-stop, headers desconocidos/consumo incierto, saver/full por mercados, conservación de umbral y timestamps en parciales, edad real en cache hit, simulación rápida, deduplicación y epoch de sesión, deadlines de chat/ask, telemetría por proceso, matriz de publicación nocturna. CACHE-01 a CACHE-05, FRONT-01, AI-01, TEST-01/02 quedan trazados en auditoría. 144 tests en primera versión y 154 tras correcciones (informes; suites no acumulables). Benchmark sintético inicial: ESPN 4→1, tablero 920,30→557,83 ms, simulaciones 48→8, consultas 39→24 y solicitudes pagas simuladas 18→6; no equivalen a ahorros reales. Paridad campo por campo reportada en fixtures. Runner inicial del benchmark no estaba versionado: recuperar o reconstruir y distinguir del original.

**Aceptación operativa:** comprobar contador, frescura por mercado/lado y evento, concurrencia y errores, TTL y datos stale, presupuesto ante headers ausentes/desordenados, sesión frontend y no consumo inesperado; comparar latencia y costos con medición controlada; verificar scheduler externo y persistencia sin picks. No aumentar consumo ni afirmar mejoras reales sin mediciones. Riesgos: MAX(fetched_at) agregado puede ocultar filas viejas, presupuesto/locks locales y reinicio, respuestas fuera de orden, publicación tras ingesta parcial, RPC que sigue ejecutándose tras deadline. Revalidar alcance efectivo sin abrir refactorizaciones innecesarias.

### 0.6 — Snapshots históricos Point-in-Time

**Estado:** parcialmente implementada. Objetivo: reconstruir solo la información realmente disponible antes de predecir; event time, observed/ingestion time, available time, joins as-of, append-only, deduplicación, captura por lotes, correcciones tardías como nuevas observaciones, provenance, cutoff y versionado de features/modelos/contexto de partido. No inventar datos antiguos. Capturar usando solicitudes ya necesarias; preservar información desconocida.

#### 0.6a — Odds History (Etapa A de integración)

Implementada en [PR #4](https://github.com/gonzalo-agostino/nba-stats/pull/4), `699f28a` → `69dce7d`, incorporada a `feat/phase-0-integration` (`bec7f75`). Migración `003_odds_observations`, tablas `odds_observations` y `odds_capture_availability`. Por captura/respuesta y selección/lado: UUID, ordinal estable, proveedor, evento, bookmaker, mercado, identidad de jugador, umbral exacto, precio, observed_at y timestamps proveedor, disponibilidad local separada. Replays idempotentes y capturas nuevas conservadas; cutoff UTC inclusivo; identidad ambigua falla cerrado; observaciones sin marcador excluidas; recuperación preserva timestamps; no falsear precios/fechas legadas. Protección contra truncamientos y manifiesto/CAS. STORE-03: publicación/reintento con cero picks y scheduler interno desactivado mediante `/sync` y `/storage/sync` comprobado en mocks. 172 tests informados sobre PR final; integración conjunta 188. Pendiente despliegue, medición y validación operativa.

#### 0.6b — Injury History (Etapa B)

Implementada en `feat/injury-history`, `5087842`, documentación `2d0ec23` y `5f2d576`. Migración `004_injury_history`, tablas `injury_captures`, `injury_observations`, `injury_capture_availability`. Captura proveedor/identidad/equipo, estados y descripciones originales, completitud (`complete`, `partial`, `empty`, `provider_error`, `timeout`), timestamps UTC, ordinal, referencia estable, error sanitizado. Ausencia no significa AVAILABLE; identidades ambiguas no se asignan arbitrariamente; cache hit no crea observaciones; reintentos idempotentes; disponibilidad local separada; recuperación, CAS, conteos, no truncamiento; cero solicitudes adicionales según tests. 199 tests locales informados, CI verde verificada; ver [informe de 0.6b](reports/2026-12-03-fase-0.6b-injury-history.md). Pendiente cierre operativo.

#### 0.6c — Prediction History (Etapa C)

Implementada en `feat/prediction-history` (`384a5eb40c67428d6f65145947fc7948cbfd1f77`, base `2d0ec23`, CI [47114828551](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) verde, 207 tests locales, migración `005_prediction_history`, tablas `prediction_runs`, `prediction_snapshots`, `prediction_market_bindings` y `prediction_run_availability`) y cerrada contra hallazgo `DATA-04` en `feat/paper-trading-temporal-integrity` (`96643e0`, migración `006_odds_line_provenance`, tabla `prop_line_provenance`, propagación estricta por lado sin inferencia por coincidencia de valores y huella de warehouse en `WhatIfSimulator.data_version`). Requisitos y criterios conservados: registrar en la inferencia efectiva: prediction_id/ejecución, jugador y partido, estadística, valor, minutos y resultados intermedios relevantes, cutoff y generated/available_at, hash del modelo realmente cargado y versión/configuración, definición/fingerprint y features efectivamente entregadas al modelo, contexto real de equipo/rival/lesiones y motivos de procedencia faltante. Distinguir inferencia nueva de reutilización de caché y de asociación posterior a una selección de mercado. Replays idempotentes; no recalcular features retrospectivamente.

Vincular cuota concreta con `(capture_id, selection_ordinal)` y lesión con `(capture_id, observation_ordinal)` cuando correspondan y coincidan con los inputs reales y cutoff. No asignar automáticamente la última captura de la DB; contemplar stale-if-error, fallo de persistencia, caché actualizada antes del commit, parciales, identidades inciertas, precios estimados y legados, umbrales distintos. Si no existe referencia exacta, guardar inputs disponibles y marcar procedencia incompleta. No asociar una cuota a una inferencia que no la utilizó. No fingir disponibilidad. Mantener paridad de simulador, tablero, Paper Trading, Copiloto, combinadas y What-If; no modificar fórmulas, features de entrenamiento, WOWY, LightGBM ni probabilidades. Sin llamadas adicionales.

Aceptación: fixtures de features reales/modelo identificado, inferencias repetidas y cache hit, idempotencia, cutoff/futuro, stale/parcial/fallo de persistencia, referencias faltantes, cuotas exactas/estimadas/legadas, contexto concurrente, migración doble y checksums históricos, manifest/CAS/recuperación/truncamientos, paridad campo por campo y cero solicitudes nuevas. Persistir scripts y pruebas. Publicar rama, documentación y CI; pendiente de revisión/aprobación operativa.

#### Integridad temporal de Paper Trading (Etapa D)

Implementada y validada localmente en `feat/paper-trading-temporal-integrity` (`43330a9`, migración `007_paper_trading_temporal_integrity`, tabla append-only `paper_trading_exclusions`, política centralizada en `src/nba_stats/data/temporal_integrity.py`, 214 tests locales aprobados + Ruff + build PWA; ver [informe de Etapa D](reports/2026-12-03-fase-0.6d-paper-trading-temporal-integrity.md)); pendiente de revisión y aprobación antes de Etapa E. Parte de 0.6, no una implementación principal extra. Verificar elegibilidad prepartido de picks y combinadas guardadas, hora real de inicio/horario desconocido, partidos aplazados, cancelados, estados ambiguos, datos desactualizados y selecciones registradas después del cutoff; conservar motivos de exclusión auditables y política de fallar cerrado cuando no se pueda confirmar. Preservar históricos, liquidaciones, claves de idempotencia y auditorías. Separar eventos no elegibles, legados UNKNOWN y datos contemporáneos. No alterar resultados históricos ni introducir estimaciones ficticias.

Cierre de 0.6: capturas de cuotas, lesiones, predicciones y contexto temporal verificables; ausencia de referencias y procedencia explicitadas; recuperación durable confirmada; controles prepartido auditables y suite conjunta. La existencia de estas tablas no implica que el modelo actual esté libre de leakage ni que haya historial suficiente para CLV/backtesting.

### 0.7 — Testing, CI y Quality Gates (Etapa E)

**Estado:** parcial. CI existente: Ubuntu, Python 3.12, Node 22, pytest, Ruff, TypeScript, `uv sync --locked`, `npm ci`, build, ZoneInfo EST/EDT, pruebas de seguridad, Paper Trading, Copiloto, persistencia, caché, odds, lesiones y contrato PWA; protección de escrituras reales. Alcance de Ruff aún selectivo. 188 tests reportados en Etapa A y 199 en B; no son cobertura porcentual.

**Pendiente del plan original:** cobertura por módulo, quality gates progresivos, aislamiento global de red en tests (loopback permitido cuando proceda), clasificación unitarios/integración/ML, cobertura frontend, E2E, regresiones estadísticas, validación Docker/lockfile, actualización de Actions deprecadas, contratos API automáticos, dependencias y seguridad. Conservar deuda histórica de Ruff y aviso de bundle sin desviarse hacia refactorizaciones generales.

**Cierre:** candidato conjunto con tests nuevos incluidos en CI, migraciones idempotentes 001–007, integridad histórica, cortes temporales, fallos/recuperación, presupuesto, paridad, matriz automatizada de navegador en versión anterior/nueva, seguridad y reproducibilidad del backend con `uv.lock` e imágenes fijadas. Verificar Docker principal (OPS-01), publicar runners/fixtures/benchmarks y documentar evidencias, digests y limitaciones. Completar la validación física desde Vercel después del despliegue.

## 4. Fase 1 — Machine Learning

Pendiente de implementación

Esta fase se concentrará directamente en mejorar la calidad, coherencia y validez predictiva de NBA Stats.

Actualmente existe un motor predictivo con LightGBM, pero todavía debemos verificar y corregir varios aspectos antes de considerar que las probabilidades o recomendaciones poseen suficiente respaldo estadístico.

### 1.1 — Corrección de What-If y WOWY

**Estado al 2026-12-04.** Implementación sobre `20eefe7` en `feat/ml-wowy-rotation`. La rotación versionada distingue minutos condicionales, reglamentarios y overtime, soporta rotaciones parciales y conserva el contrato de entrenamiento e inferencia. No se ha medido aún mejora predictiva real. [Informe](reports/2026-12-04-phase-1.1-wowy-rotation.md).


**Prioridad: alta.**

#### Problemas identificados en la auditoría

- Diferencias entre `simulate()` y `simulate_team()`.
- Posible uso retrospectivo de ausencias.
- Presupuesto de minutos inconsistente.
- Posible doble contabilización del impacto de lesiones.
- Rotaciones que podrían utilizar información futura.
- Contexto de equipo y rival insuficientemente alineado.

#### Trabajo pendiente

- Unificar el contexto de simulación.
- Validar el presupuesto de 240 minutos por equipo.
- Redistribuir minutos de manera coherente.
- Mejorar WOWY.
- Incorporar reglas temporales estrictas.
- Analizar jugadores con pocas observaciones.
- Evitar doble contabilización de efectos.
- Alinear SHAP con el escenario de equipo cuando sea viable.
- Validar resultados individuales y colectivos.

**Criterio de aceptación propuesto:** Comparar simulate() y simulate_team() bajo idéntico contexto; validar presupuesto reglamentario de minutos, redistribución, conservación y escenarios; controlar overtime por separado si aplica. Agregar datos futuros no debe alterar un escenario pasado. No usar DNP posterior como lesión conocida. Auditar ML-02/03 y efecto duplicado; alinear SHAP o documentar limitación.

### 1.2 — Eliminación de Data Leakage

**Estado al 2026-12-04.** Implementación en `feat/ml-causal-training` sobre `main` @ `2eb8ebb`. Se separaron selección de iteraciones, bloques OOF y holdout. [Informe, pruebas y contrato preliminar](reports/2026-12-04-phase-1.2-causal-training.md). Orden aprobado: 1.2 → 1.3 y diseño de 1.4 → 1.1 → ejecución de 1.4 → 1.5 → 1.6 → 1.7.

**Prioridad: crítica.**

Uno de los trabajos más importantes de todo el roadmap.

#### Riesgos que debemos comprobar y corregir

| Riesgo                                    | Impacto potencial                   |
| ----------------------------------------- | ----------------------------------- |
| Información posterior al partido          | Predicciones artificialmente buenas |
| Ausencias inferidas mediante DNP          | Conocimiento retrospectivo          |
| Rotaciones futuras                        | Simulación temporalmente inválida   |
| Early stopping sobre test externo         | Métricas optimistas                 |
| Features que incluyen el partido objetivo | Contaminación directa               |
| Traspasos mal contextualizados            | Datos históricos incorrectos        |
| Normalización con datos futuros           | Evaluación sesgada                  |

No debemos reentrenar definitivamente los modelos antes de resolver los problemas de leakage confirmados.

**Criterio de aceptación propuesto:** Corregir ML-01 y ML-05 antes del reentrenamiento: separar validación interna anterior del fold externo y de las predicciones OOF de minutos. Mutar labels del fold evaluado no debe alterar modelo, iteraciones ni predicciones de ese fold; las métricas pueden cambiar. Auditar timestamps, joins, features, normalización, rotaciones y traspasos; medir magnitud del cambio sin presuponer dirección.

### 1.3 — Feature Builder unificado

**Estado al 2026-12-04.** Contrato `nba-pregame-v1` implementado en `feat/ml-unified-features`, desde `main` @ `fa57a37`. Paridad de valores, nulos, tipos, orden y disponibilidad verificada con fixtures. La carga valida contrato, columnas y configuración. La ruta legada queda vigente hasta evaluación y promoción explícitas. [Informe y diseño de 1.4](reports/2026-12-04-phase-1.3-unified-features.md).


**Prioridad: alta.**

El objetivo será utilizar una definición coherente de features durante entrenamiento e inferencia.

Datos de entrenamiento y datos prepartido → **Feature Builder unificado** (mismas definiciones, cutoff temporal, versionado) → entrenamiento e inferencia.

Se deberán revisar EWMA, rolling averages, lags, minutos, pace, usage, localía, descanso, rival, lesiones, rotaciones y contexto temporal.

El objetivo es eliminar el **Training-Serving Skew**.

**Criterio de aceptación propuesto:** Diccionario versionado de features, fuentes, disponibilidad y cutoff; igualdad de inputs entre entrenamiento e inferencia para la misma fila/contexto. Tests de datos futuros y valores faltantes. Resolver ML-04 antes de promover modelos.

### 1.4 — Validación temporal y baselines

**Estado al 2026-12-04.** Implementada y ejecutada sobre el snapshot congelado `e10c0756` (manifiesto `9ccc9abb...`) en `feat/ml-temporal-evaluation` (`src/nba_stats/ml/phase14_evaluation.py`, `scripts/run_phase14_evaluation.py`). `lgbm_v1` supera consistentemente a todos los baselines (incluido Ridge) en las 8 estadísticas principales y `PF/FGA/FTM`, mientras `median_l10` gana en `STL/BLK` y `TOV` empata dentro del IC 95%. Cobertura histórica de lesiones/WOWY: `0,0%` (sin validación causal de bajas aún). Los modelos productivos no se reemplazaron. [Informe completo de Fase 1.4](reports/2026-12-04-phase-1.4-temporal-evaluation.md).

**Prioridad: alta.**

Necesitamos demostrar si LightGBM realmente supera alternativas sencillas fuera de muestra.

#### Métodos a implementar

- Walk-forward validation.
- Expanding window.
- Rolling window.
- Holdout temporal.
- Validación por temporada.
- Separación interna para early stopping.
- Comparación con baselines.

#### Baselines candidatos

- Media histórica.
- Media reciente.
- Mediana.
- EWMA.
- Producción esperada por minuto.
- Regresión lineal.
- Línea de mercado, cuando corresponda.

#### Métricas

MAE, RMSE, MedAE, Pinball Loss y otras métricas apropiadas para cada objetivo.

**Criterio de aceptación propuesto:** Folds cronológicos externos intactos, baselines y modelos sobre las mismas filas, reporte por objetivo/segmento/temporada con tamaño muestral y métricas fuera de muestra. No elegir hiperparámetros con el test externo. Mercado solo si hay línea contemporánea comparable.

### 1.5 — Versionado y reentrenamiento

**Estado al 2026-12-09 (Desplegada V2 · Época V2 en curso).** Integrada en `main` (`c14c5037`, PR `#22`) y desplegada en Cloud Run (`nba-stats-api-v2-rw-a0bc31c` `@sha256:1629427d...`) y Vercel (`J6HVWdeFvSftba1X9jQx2FAt5RGD`) combinando el registro versionado (`configs/model_registry.json`, `lgbm-v1-phase14-20261123` en HF `50fffc83`), **Fase A (`feat/shadow-market-evaluation` @ `756032a`)**, **Fase C (`RISK-07` @ `a82fbbf`)** y unificación DuckDB (`PR #23` @ `5976fd8`). El modelo legado `legacy-prod-20261126` sigue activo e intacto (`auto_promotion_enabled=False`, `0` créditos extra). El historial Sombra previo (`< 2026-12-09T19:44:57Z`) queda aislado como `v1_legacy` (append-only, excluido de promoción) mientras la rama `feat/shadow-epoch-v2-and-release-docs` formaliza el filtro y bloqueo de Época V2. Ver [informe de Fase 1.5](reports/2026-12-04-phase-1.5-model-versioning.md) e [informe de release V2](reports/2026-12-09-release-v2-phases-a-c-and-duckdb-fix.md).

**Prioridad: alta.**

#### Pendiente

- Registro de versiones de modelos.
- Identificación de dataset de entrenamiento.
- Versionado de features.
- Registro de hiperparámetros.
- Métricas fuera de muestra.
- Fecha de entrenamiento.
- Compatibilidad entre modelos y código.
- Reentrenamiento reproducible.
- Comparación de modelos candidatos.
- Estrategia de promoción de modelos.
- Rollback de modelos.

No se incorporará un modelo nuevo solamente porque sea más complejo o tenga mejores métricas dentro de muestra.

**Criterio de aceptación propuesto:** Artefactos y metadatos reproducibles, hashes, datos/código/configuración y resultados fuera de muestra identificados, promoción por evidencia y rollback ensayado. No reentrenar definitivamente antes de 1.2/1.3/1.4.

### 1.6 — Distribuciones predictivas

**Estado al 2026-12-04.** Implementada y evaluada offline sobre el snapshot congelado `e10c0756` en `feat/ml-predictive-distributions` (`src/nba_stats/ml/distributions.py`, `scripts/run_phase16_distributions.py`, contrato `nba-dist-v1`). `quantile_lgbm` lidera Pinball en `MIN/PTS/REB`, `heteroscedastic_oof` logra cobertura casi exacta `50/80/90/95%`, `count_negbin`/`count_zinb` dominan en conteos bajos (`STL/BLK/TOV` y `3PM/fg3m`), y los residuos conjuntos multivariados preservan coherencia en `PRA/PR/PA/RA` frente a independencia y suma de cuantiles. Probabilidades marcadas experimentales (`is_calibrated=False`) hasta Fase 1.7. [Informe de Fase 1.6](reports/2026-12-04-phase-1.6-predictive-distributions.md).

**Prioridad: alta.**

Actualmente las proyecciones puntuales no son suficientes para determinar correctamente la probabilidad de superar una línea.

Ejemplo ilustrativo: predicción de puntos de un jugador

**Predicción puntual**

Un único valor esperado.

**Distribución predictiva**

Resultados posibles e incertidumbre.

#### Alternativas a evaluar

- Quantile Regression con LightGBM.
- Modelos de distribución de residuos.
- Modelos de conteo.
- Bootstrap.
- Conformal Prediction.
- Modelos heterocedásticos.
- Intervalos predictivos.

La elección dependerá de cuál funcione mejor fuera de muestra para cada estadística.

**Criterio de aceptación propuesto:** Evaluar intervalos/cobertura, pinball loss y error fuera de muestra por estadística y segmento; preservar coherencia de conteos y estadísticas derivadas, incertidumbre de minutos y escenarios. No presentar una proyección puntual como probabilidad.

### 1.7 — Calibración de probabilidades

**Estado al 2026-12-04.** Fase 1 (1.1–1.7) implementada, con evaluación retrospectiva completada sobre `e10c0756` y revisión focalizada de 1.7 cerrada (caché de features vinculado por sidecar, compatibilidad entre fits documentada, líneas enteras con PUSH y Brier/LogLoss multiclase verificados, tablas contrastadas contra `phase17_results.json`, inferencia determinista en proceso limpio y anidamiento estricto CQR). Candidato `lgbm-v1-prob-phase17-20261123` preservado en HF privado (`7b78106300181f46e862ccd56493d92c3ba79030`, 27 archivos productivos + `phase14` intactos). **Despliegue Cloud Run, validación prospectiva y activación oficial siguen pendientes; no se declara demostrada mejora de ROI ni rentabilidad.** [Informe de Fase 1.7](reports/2026-12-04-phase-1.7-probability-calibration.md) · [Guía PC personal](DEPLOYMENT.md#guía-de-continuación-desde-pc-personal--cierre-técnico-de-fase-1-11–17).

**Prioridad: alta.**

Necesitamos distinguir correctamente:

- P(OVER).
- P(UNDER).
- P(PUSH).
- Probabilidades condicionales.
- Probabilidades conjuntas.

#### Métodos candidatos

- Isotonic Regression.
- Platt Scaling.
- Beta Calibration.
- Otros métodos según el tipo de modelo.

Si un modelo estima una probabilidad del 70% en un conjunto suficientemente grande de eventos comparables, buscamos que aproximadamente el 70% ocurra.

No simplemente que genere probabilidades altas.

**Criterio de aceptación propuesto:** Separación temporal de entrenamiento, calibración y test; Brier, log loss, diagramas de fiabilidad, tamaño muestral y cobertura; OVER/UNDER/PUSH coherentes y suma uno para eventos exhaustivos. No afirmar probabilidad conjunta ni EV sin dependencias validadas y precio real aplicable.

## 5. Fase 2 — Motor estadístico avanzado

Pendiente

Una vez que los modelos tengan una validación temporal adecuada, podremos construir herramientas de análisis más avanzadas.

### 2.1 — Backtesting Lab

Crear un laboratorio para evaluar estrategias históricas sin utilizar información futura.

#### Funcionalidades previstas

- Selección de temporadas y fechas.
- Filtros de estadísticas.
- Rangos de cuotas.
- Rangos de Edge.
- Selección de jugadores.
- Comparación de modelos.
- Comparación de estrategias.
- ROI y Yield.
- Drawdown.
- Rachas.
- Intervalos de confianza.
- Resultados fuera de muestra.
- Análisis de sensibilidad.

**Criterio de aceptación propuesto:** Replays point-in-time, filtros y reglas registrados por versión, precios contemporáneos, stakes/unidades, push/void, exclusiones y costes explícitos; separar UNKNOWN/legados; reportes reproducibles, incertidumbre y resultados fuera de muestra. No afirmar edge por ROI histórico sin evidencia.

### 2.2 — Monitorización de salud del modelo

Detectar cuándo el rendimiento predictivo comienza a deteriorarse.

#### Métricas previstas

- MAE por estadística.
- Error por jugador.
- Error por equipo.
- Error por rango de minutos.
- Error por escenario.
- Drift de features.
- Drift de predicciones.
- Cambios de distribución.
- Calibración histórica.
- Rendimiento por versión de modelo.

El objetivo será detectar degradación antes de promover automáticamente un nuevo modelo.

**Criterio de aceptación propuesto:** Métricas de error y drift segmentadas por versión/ventana con mínimos muestrales y umbrales documentados; distinguir degradación de cambios de cobertura y datos faltantes. Alertas y promoción sin reentrenamiento automático no validado.

### 2.3 — Correlaciones entre estadísticas y jugadores

La arquitectura histórica utilizaba probabilidades heurísticas para combinadas. Su exposición se contuvo con STAT-01/02; todavía no existe un motor avanzado de dependencias conjuntas validado.

#### Trabajo pendiente

- Correlaciones entre PTS, REB y AST.
- Correlaciones entre compañeros.
- Dependencias por minutos.
- Dependencias por ritmo del partido.
- Dependencias por lesiones.
- Dependencias por escenario.
- Correlaciones residuales.
- Evaluación de tamaños muestrales.

Esto permitirá mejorar la evaluación matemática de Same Game Parlays sin asumir independencia injustificada.

**Criterio de aceptación propuesto:** Probar dependencias residuales e identidades algebraicas (ej. PTS/PRA), correlación por equipo/escenario/minutos, tamaños muestrales y estabilidad fuera de muestra; no asumir independencia. STAT-01 solo podrá cerrarse estadísticamente con evidencia conjunta.

### 2.4 — Monte Carlo

Desarrollar un motor de simulación probabilística utilizando distribuciones y dependencias validadas.

#### Objetivos

- Simular múltiples resultados posibles.
- Obtener distribuciones conjuntas.
- Evaluar probabilidades de combinadas.
- Considerar incertidumbre de minutos.
- Modelar diferentes escenarios.
- Estimar riesgos.
- Analizar sensibilidad.

Monte Carlo no debe implementarse antes de disponer de distribuciones predictivas razonables y una metodología para representar dependencias. Simular miles de veces un modelo incorrecto no lo convierte en un modelo correcto.

**Criterio de aceptación propuesto:** Depende de 1.6/1.7/2.3. Simulación reproducible con seeds/versiones, distribuciones y dependencias validadas; coherencia de resultados, incertidumbre y sensibilidad. Comparar probabilidades conjuntas fuera de muestra y usar precio real si se calcula EV.

### 2.5 — Line Movement y Closing Line Value

#### Funcionalidades pendientes

- Historial de líneas.
- Historial de cuotas.
- Línea inicial.
- Línea al momento de la predicción.
- Línea de cierre.
- Movimientos de mercado.
- Comparación entre bookmakers.
- Closing Line Value.
- Evaluación del comportamiento histórico.

Esta fase depende directamente de los snapshots históricos de la Fase 0.6.

**Criterio de aceptación propuesto:** Depende de 0.6 y suficiente cobertura. Comparar evento, jugador, mercado, bookmaker, lado y umbral exactos para CLV de precio; separar movimientos de umbral de movimientos de precio, cierre prepartido y cotizaciones obsoletas/no activas. Excluir UNKNOWN y precios sintéticos. No reconstruir cierres inexistentes.

## 6. Fase 3 — Evolución del producto

Pendiente

Después de fortalecer los fundamentos estadísticos, podremos desarrollar funcionalidades avanzadas orientadas al usuario.

### 3.1 — Copiloto IA unificado con LangGraph

#### Objetivos

- Unificar flujos actuales del Copiloto.
- Estado conversacional estructurado.
- Selección de herramientas más confiable.
- Workflows determinísticos.
- Mejor manejo de contexto.
- Verificación de respuestas más robusta.
- Evaluaciones con LLM real.
- Telemetría.
- Control de costos.
- Trazabilidad de respuestas.
- Integración con los modelos estadísticos avanzados.

No se implementará una arquitectura multiagente únicamente por ser una tendencia tecnológica.

**Criterio de aceptación propuesto:** Evaluar herramientas, trazabilidad de cifras, estado conversacional, guardrails, fallback, deadlines y coste; golden tests y evaluación controlada con LLM real solo autorizada. No introducir multiagente por moda.

### 3.2 — Player Profile avanzado

Construir una ficha integral para cada jugador.

#### Funcionalidades previstas

- Estadísticas avanzadas.
- Tendencias.
- Splits.
- Matchups.
- Shot charts.
- Historial de proyecciones.
- Rendimiento del modelo.
- Lesiones.
- Distribuciones predictivas.
- Análisis de minutos.
- Comparaciones entre jugadores.

**Criterio de aceptación propuesto:** Ficha con fuentes, ventanas y frescura; distinguir métricas observadas de proyecciones; dependencias de snapshots/ML/distribuciones según funcionalidad. Pruebas de datos incompletos, accesibilidad y móvil.

### 3.3 — Frontend y PWA

#### Mejoras pendientes

- Navegación móvil.
- Optimización de tiempos de carga.
- Visualizaciones avanzadas.
- Accesibilidad.
- Estados de carga.
- Manejo de errores.
- Persistencia segura de claves de idempotencia.
- Recuperación después de cerrar o recargar la PWA.
- Mayor consistencia visual.
- Tests end-to-end.
- Mejor experiencia de usuario.

**Criterio de aceptación propuesto:** E2E, accesibilidad, rendimiento medido, coherencia visual, compatibilidad de versiones, actualización/offline, recuperación de sesión y claves de idempotencia; sin exponer métricas no validadas ni información privada.

### 3.4 — Live Game Center

#### Funcionalidades futuras

- Resultados en vivo.
- Boxscores.
- Estadísticas de jugadores.
- Seguimiento de Props.
- Estado de partidos.
- Contexto de minutos.
- Ritmo de juego.
- Evolución de estadísticas.

Las predicciones en vivo deberán diferenciarse estrictamente de las predicciones prepartido para no contaminar el Paper Trading ni las evaluaciones históricas.

**Criterio de aceptación propuesto:** Estado/horario/boxscore y frescura validados, control de coste y actualización; separar predicciones live de prepartido en schema, API y métricas. No contaminar Paper Trading.

### 3.5 — Automatización de despliegues

#### Trabajo pendiente

- Despliegues reproducibles.
- Estrategias canary.
- Validaciones automáticas.
- Coordinación backend y frontend.
- Gestión de migraciones.
- Control de escritores.
- Backups.
- Verificación automática de producción.
- Rollback seguro.
- Promoción de versiones.

**Criterio de aceptación propuesto:** Artefactos por digest, migraciones, canary, escritor único/CAS, backups y restore, smoke tests, rollback compatible y promoción auditables. Automatizar sin eludir aprobación y sin pérdida de historial.

### 3.6 — Evaluación de PostgreSQL

No está decidido que NBA Stats deba migrar a PostgreSQL.

#### Arquitecturas que evaluaremos

| Arquitectura                       | Evaluación pendiente                 |
| ---------------------------------- | ------------------------------------ |
| DuckDB + Hugging Face              | Mantener mientras resulte suficiente |
| DuckDB + almacenamiento de objetos | Evaluar versionado y durabilidad     |
| DuckDB + PostgreSQL                | Separar analítica de transacciones   |
| PostgreSQL principal               | Evaluar si cambian las necesidades   |

La decisión deberá considerar:

- Volumen de datos.
- Frecuencia de escrituras.
- Latencia.
- Concurrencia.
- Necesidad de múltiples instancias.
- Costos reales.
- Durabilidad.
- Complejidad operativa.

No migrar únicamente por alcanzar un tamaño determinado de base de datos.

**Criterio de aceptación propuesto:** Comparar opciones con volumen, frecuencia de escritura, latencia, concurrencia, escalado, costes, durabilidad y complejidad operativa medidos. ADR y pruebas de restauración; mantener arquitectura actual si suficiente. No migración por tamaño solamente.

## 7. Trabajos transversales y cierre operativo (Etapa F)

**2026-12-05 — Validación operativa de fases 0 y 1 en curso.** Se comprobó la recuperación del snapshot durable tras la terminación de una instancia, y la captura prospectiva quedó bloqueada por memoria en Cloud Run con 2 GiB. La matriz y los criterios pendientes se mantienen en el [informe de cierre operativo](reports/2026-12-05-phase-01-operational-close.md). El cierre requiere confirmar la primera captura elegible durable y la evaluación emparejada posterior a los partidos.

| ID | Estado y criterio |
|---|---|
| STAT-01 | Contención implementada en `7dee5ce` / `main`: no publicar probabilidad conjunta/EV heurísticos, precio combinado teórico explícito y campos nullable; constructor por cercanía a cuota objetivo. No resuelto estadísticamente: 1.7, 2.3 y 2.4. Preservar registros históricos; nuevos sin probabilidad no validada. |
| STAT-02 | Corrección del cero legítimo frente a nulo/ausente y muestra vacía implementada; conservar regresiones. Backend pendiente junto al lote. |
| DEPLOY-01 | PR #5 `9e92a31`, `client_contract=2`, header `X-NBA-Client-Contract`, 409 no-store antes de servicios costosos, CORS, actualización PWA; 8/8 casos Chromium informados, matriz reproducible versionada. Integrado en Etapa A. Falta matriz conjunta y PWA nativa. |
| DEPLOY-02 | Rollback escritor `831df22` NO-GO con 003: ensayo reportó truncamiento publicable y pérdida de 4 observaciones/2 marcadores pendientes. Revisión compatible `e2a0ff7`, release local `cd62cd8ac7ebf2fd2d270902dd49a46fbd7921a8`, OCI Linux/amd64 ensayado `sha256:20968237308d3401fdaf152c5bddd62dca039d92e368b89e7d8373e9c7b48801` (16 etapas, 130 regresiones informadas). Rama/OCI no disponibles remotamente al corte. Recuperar original o preparar y ensayar reemplazo identificado como nuevo; no afirmar equivalencia por reconstrucción. Validar compatibilidad frente a 004/005 y contrato final. |
| OPS-01 | Docker principal usa construcción potencialmente distinta de CI; fijar lock, Python/uv/base y comprobar paquetes/digest. 0.7 y 3.5. |

### Orden acordado para cerrar Fase 0

1. **A: integración** — aprobada; PR #5 y luego #4, merges no destructivos `4e674d3` y `bec7f75`, 188 tests informados y CI verde. No merge a main aún.
2. **B: Injury History** — aprobada; 199 tests informados, CI y documentación publicadas.
3. **C: Prediction History** — implementada en `feat/prediction-history` (`384a5eb`, CI [47114828551](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) verde) y cerrada contra `DATA-04` en `feat/paper-trading-temporal-integrity` (`96643e0`).
4. **D: integridad temporal de Paper Trading** — implementada y validada localmente en `feat/paper-trading-temporal-integrity` (`43330a9`, 214 tests aprobados + Ruff + build PWA); pendiente de revisión y aprobación antes de iniciar Etapa E.
5. **E: Quality Gates** — criterios en 0.7, candidato conjunto y reproducible.
6. **F: despliegue y cierre** — verificar backup, ensayo de paridad sobre datos reales, SHA/CI/digest y ajustes de destino. Con autorización final, publicar OCI e integrar y desplegar en el orden coordinado de [DEPLOYMENT.md](DEPLOYMENT.md). Pausar automatizaciones, bloquear mutaciones, drenar el escritor saliente y fijar el HEAD durable. Ensayar la revisión sin escrituras, habilitar un escritor con protección CAS y confirmar el snapshot 001–007. Validar la aplicación desplegada directamente en Vercel. ADR-0002 rige la recuperación temporal y el rollback activo sigue como deuda `DEPLOY-02`.

**GO de producción:** candidato y digest verificados, backup durable y ensayo real con paridad, plan de corte compatible y autorización del propietario. Durante el corte, continuar solo con escritor saliente drenado, manifiesto verificado, CAS sin conflictos y migraciones durables sin pérdida de historial. **Detener** ante escritores concurrentes, pérdida o truncamiento de filas, conflicto CAS, manifiesto inconsistente, mutaciones pendientes que no drenan, regresión de seguridad o funcionamiento o costo inesperado. Ante 503/timeout, conservar la instancia y reintentar persistencia en el mismo escritor. Ante conflicto, detener mutaciones y reconciliar. ADR-0002 conserva el último HEAD durable y evita reactivar escritores incompatibles.

**Smoke tests:** lecturas autenticadas health, auth/status, storage/status, usage/status, props/lines, performance y parlays; board/build-parlay pueden consultar ESPN/NBA; storage/sync publica HF, sync puede ingerir/calificar; snapshot puede consumir Odds API incluso saver sin force_refresh; chat/ask/explain pueden consumir Vertex. No ejecutar servicios externos/productivos sin permiso; ensayos offline con proveedores simulados. No declarar despliegue completo sin evidencia operativa.

## 8. Prioridades y dependencias

P0: eliminar leakage, preservar integridad histórica, capturar Point-in-Time, verificar primeras escrituras reales. P1: finalizar 0.5, What-If/WOWY, feature builder, validación temporal/baselines, distribuciones y calibración. P2: Backtesting Lab, salud del modelo, correlaciones, Monte Carlo, CLV, Copiloto LangGraph, CI. P3: Player Profile, frontend/PWA, Live Game Center, automatización avanzada, evaluar PostgreSQL. Prioridad puede cambiar por dependencias o defectos críticos, no por moda.

Orden vigente: Fase 0 cerrada; **1.2 → 1.3 y diseño de 1.4 → 1.1 → ejecución de 1.4 → 1.5 → 1.6 → 1.7**. Diseñar la medición antes de los cambios y realizar la comparación emparejada con 1.1/1.2/1.3 corregidos. Backtesting de mercado y CLV dependen de cobertura contemporánea suficiente; Monte Carlo de distribuciones y dependencias validadas; calibración no puede compensar datos contaminados. Fases 2 y 3 permanecen planificadas. [Dependencias y criterios](reports/2026-12-04-phase-1-ml-diagnostic.md#orden-propuesto-para-las-11–17).

## 9. Contexto histórico que no debe perderse

Último informe histórico de Paper Trading (no lectura actual de producción): 705 picks, 356 WIN, 241 LOSS, 20 VOID, 88 PENDING, 0 PUSH, +50,13u. Win rate `356/597 = 59,63%`; ROI aproximado `50,13/597 = 8,40%` solo bajo supuesto de stake fijo 1u y denominador WIN/LOSS. Procedencia de cuotas históricas UNKNOWN; no constituyen prueba de ventaja predictiva ni rentabilidad futura. No reetiquetar esos precios ni modificar liquidaciones originales.

Infraestructura de referencia informada al cierre de 0.4: Cloud Run `nba-stats-api-00028-lob`, `us-central1`, 2 CPU/2 GiB, timeout 300 s, maxScale=1, scheduler GitHub Actions activo, `AUTO_SYNC_ENABLED=false`, DuckDB ~16 MB, HF `7e6540d7`, manifiesto obligatorio, CLEAN y migraciones 001/002. Son valores históricos no consultados en vivo. Medir latencia, costos, snapshot, conflictos y restore antes de decidir migración. Mayor madurez histórica en seguridad/persistencia; principal deuda en validez predictiva, calibración y evaluación temporal. No puntuar dimensiones sin evidencia.

## 10. Metodología y Definition of Done

Aplicar [AGENTS.md](../AGENTS.md). El flujo habitual es desarrollo → tests → commit → push → integración → despliegue → pruebas en producción. Los cambios de bajo riesgo requieren validaciones proporcionales al área afectada. Para base de datos, seguridad y persistencia, mantener controles reforzados y evidencia reproducible. Publicar código y evidencia sanitizada en GitHub. Solicitar autorización final para merge, publicación de imágenes y operaciones productivas. Preservar las decisiones, las tareas futuras y los identificadores históricos.

**Fuentes de planificación:** informe general de desarrollo del 02-12-2026 (25 tareas originales), auditoría inicial de solo lectura, informes de 0.5 y correcciones, informes de Odds History, DEPLOY-01/02, integración A e Injury History B, y decisiones posteriores de cierre A–F. Los futuros criterios detallados son una consolidación propuesta a partir de esos objetivos, no una certificación de implementación. Ver `AUDIT.md`, `HANDOFF.md` y `docs/reports/` para evidencia adicional. No sustituir planificación por una lista de commits.

## Correcci?n bloqueante de Etapa F ? F-STORE-007

En fix/storage-history-preservation, desde c2b7d9e: preservaci?n estructural de claves/contenido hist?rico, idempotencia, disponibilidad y referencias; borrado de combinadas con recibo transaccional y protecci?n del core local divergente. Pertenece a persistencia 0.4 y cierre 0.6/0.7, sin iniciar Fase 1 ni alterar las 25 implementaciones. Pendiente integrar y repetir candidato definitivo de Release con Quality Gates. [Informe reproducible](reports/2026-12-03-storage-history-preservation.md).

Publicaci?n comprobada: c?digo en `1701d33614d668c983c7f732de956328988f763b`, rama `fix/storage-history-preservation`, [Draft PR #7](https://github.com/gonzalo-agostino/nba-stats/pull/7). [CI 47151043149](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47151043149) **success** (Backend pytest/Ruff + Frontend TypeScript/build). F-STORE-007 corregido y validado en esta rama; pendiente revisi?n/integraci?n y repetici?n de Etapa F sobre candidato definitivo. No implica merge ni despliegue ni GO operativo.


## Integraci?n final Fase 0 (2026-12-03)

Rama `release/phase-0-final`: merges storage ? quality gates ? release, sin conflictos. Estado: integrada en rama, validaci?n conjunta en curso; NO-GO t?cnico/producci?n por evidencias pendientes. QG-01/F-STORE-007 preservados; OPS-01/DEPLOY-01/DEPLOY-02 requieren cierre. Ver [informe de integraci?n](reports/2026-12-03-phase-0-final-integration.md) para resultados, l?mites, recuperaci?n y protocolo manual. No implica merge, despliegue ni cierre operativo.


## Cierre de evidencias pendientes de Fase 0

**Producción (2026-12-04 ART):** el PR #8 se integró y el candidato `b57dd7e` quedó desplegado en Cloud Run y Vercel. El snapshot 001–007 quedó durable y conserva el contenido de las 14 tablas originales. Pasaron los checks de API y PWA en navegador. Quedan las comprobaciones físicas en dispositivos y el seguimiento del fixture temporal que falló en la CI post-merge. `DEPLOY-02` sigue abierto como deuda, con ADR-0002 aceptado temporalmente. [Evidencia de despliegue](DEPLOYMENT.md#resultado-de-la-ventana-del-2026-12-04-art).

**Decisión operativa posterior (2026-12-03 ART):** el propietario acepta postergar la matriz física PWA hasta la validación posterior al despliegue controlado. La aceptación operativa sigue pendiente del backup durable, ensayo de migraciones con paridad sobre datos reales, OCI verificado, ventana autorizada y resultados físicos. ADR-0002 conserva su carácter temporal y `DEPLOY-02` sigue abierto. [Plan de la ventana](DEPLOYMENT.md#ventana-controlada-de-fase-0--plan-para-autorización).

Base `4200904`, rama `release/phase-0-final`, Draft PR #8. Candidato de código y OCI verificado en `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` (CI [47175077407](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077407) y OCI [47175077371](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371), 290 tests, 16 casos en matriz integral). Ver [informe y matriz](reports/2026-12-03-phase-0-evidence-closure.md), [protocolo físico](reports/2026-12-03-pwa-physical-protocol.md), [inventario operativo y guía web](reports/2026-12-03-phase-0-operational-inventory.md), [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md) (**Aceptado temporalmente y condicionado** el 2026-12-03) y script reproducible [`scripts/rehearse_adr0002_recovery.py`](../scripts/rehearse_adr0002_recovery.py) (sin alterar código productivo ni OCI `b57dd7e`). DEPLOY-02 sigue NO-GO / deuda operativa abierta. Pendiente del propietario: verificación web GCP/HF/Vercel, confirmación final Artifact Registry/presupuesto y pruebas físicas PWA. No se cierra Fase 0, no hubo merge ni despliegue. Este estado amplía, sin borrar, los hallazgos y evidencias históricos.
