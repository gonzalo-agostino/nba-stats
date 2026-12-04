# Inventario Operativo y Plan de Cierre de Fase 0

- **Fecha:** 2026-12-03
- **Rama:** `release/phase-0-final`
- **Candidato técnico ensayado (código y OCI, sin cambios):** `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`
  - CI convencional: [Run 47175077407](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077407) (**success**, 290/290 tests, 81,23% líneas / 68,37% ramas, 0 vulnerabilidades, Chromium 8/8 + PWA lab completo)
  - Validación OCI Linux/amd64: [Run 47175077371](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371) (**success**, digest candidato `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`, artifact [15762499504](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371/artifacts/15762499504), expira `2027-01-02T19:05:22Z`)
  - Draft PR: [PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8)
- **Alcance de la actualización:** Exclusivamente documental + consultas autorizadas de solo lectura + ensayo offline de [ADR-0002](../adr/0002-safe-maintenance-forward-fix-recovery.md). No modifica código funcional, tests ni `Dockerfile`.
- **Restricciones cumplidas:** Sin merge a `main` (`831df225db0786a60fe03485492233fd002f1c70`), sin despliegues, sin modificaciones productivas, sin aumento de recursos, sin escrituras en HF real, sin APIs pagas, sin creación de registros ni publicación de imágenes, sin exposición de secretos y sin iniciar Fase 1.

---

## 1. Resultados de consultas de solo lectura autorizadas e inventario real

### 1.1 Qué pudo verificarse en vivo (solo lectura) y qué quedó pendiente

> **Actualización verificada (2026-12-03, computadora personal):** `gcloud` (`gonzalo.agostino.99@gmail.com`, proyecto `project-ef97d99c-fa46-42c1-80d`), `gh` (`gonzalo-agostino`) y acceso de solo lectura a Hugging Face Dataset (`gonzalo-agostino/nba-stats-data`, credenciales locales sin exponer valores) permitieron relevar el inventario real de Cloud Run, Artifact Registry, Cloud Scheduler y Hugging Face. Solo **Vercel CLI** (`vercel`) y el scope `read:packages` de GHCR permanecen sin acceso CLI local.

| Servicio / Elemento | Resultado comprobado en vivo (2026-12-03) | Estado de verificación | Bloqueo restante |
|---|---|---|---|
| **Google Cloud Run (`nba-stats-api`)** | Proyecto **`project-ef97d99c-fa46-42c1-80d`**, región **`us-central1`**, URL `https://nba-stats-api-47dkvgelga-uc.a.run.app`. Revisión activa (`100%` tráfico): **`nba-stats-api-00028-lob`** (creada `2026-12-03T02:02:49Z`). Imagen: `us-central1-docker.pkg.dev/project-ef97d99c-fa46-42c1-80d/cloud-run-source-deploy/nba-stats-api@sha256:975dc427bcaa92b28cfe5a2cdb79eb8522780123d2689324c24d4e5cb266699c`. Recursos: **`2 vCPU` / `2 GiB`**, **`minScale` no fijado (default `0`)**, **`maxScale=1`**, `startup-cpu-boost=true`, `containerConcurrency=80`, `timeoutSeconds=300`, `startupProbe` TCP `:8080` (`periodSeconds=240`, `timeoutSeconds=240`, `failureThreshold=1`), sin `livenessProbe`. Service account: `198552486473-compute@developer.gserviceaccount.com`. Env no secretas confirmadas: `APP_ENV=production`, `AUTO_SYNC_ENABLED=false`, `STORAGE_WRITE_ENABLED=true`, `STORAGE_AUTO_PERSIST_MIGRATIONS=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_REMOTE_DURABILITY=true`, `STORAGE_REQUIRE_MANIFEST=true`, `HF_DATASET_REPO=gonzalo-agostino/nba-stats-data`, `CORS_ORIGINS=https://nba-stats-blond-phi.vercel.app`, `GOOGLE_CLOUD_PROJECT=project-ef97d99c-fa46-42c1-80d`, `GOOGLE_CLOUD_LOCATION=global`, `VERTEX_MODEL_NAME=gemini-3.8-flash`. **`STORAGE_SYNC_BUDGET_SECONDS` no está definida** (corre con default de código `60.0` s). Secretos en Secret Manager (`secretKeyRef`): `AUTH_PASSWORD_HASH`, `AUTH_TOKEN_SECRET`, `CRON_API_TOKEN`. *(Nota de higiene: `HF_TOKEN` y `THE_ODDS_API_KEY` están como env literals en la revisión actual, sin exponer valores; evaluar migrar a Secret Manager en futura ventana.)* | **Comprobado en vivo** (`gcloud run services list`) | Ninguno. |
| **Google Artifact Registry** | API `artifactregistry.googleapis.com` **habilitada**. Existe **1 repositorio Docker**: `projects/project-ef97d99c-fa46-42c1-80d/locations/us-central1/repositories/cloud-run-source-deploy` (`STANDARD_REPOSITORY`, `SCANNING_DISABLED`), tamaño real **`4.760.756.538` bytes (~4,43 GiB)** con **20 imágenes** acumuladas (~280 MB c/u entre `2026-11-28` y `2026-12-03`, solo `sha256:975dc427...` etiquetada `latest`). **Hallazgo de costo:** ya excede la capa gratuita de `0,5 GiB` (~$0,40 USD/mes); aplicar política de retención tras cierre de Fase 0 reducirá costo. | **Comprobado en vivo** (`gcloud artifacts repositories/docker images list`) | Ninguno *(sin crear repos ni publicar imágenes aún)*. |
| **Google Cloud Scheduler** | API `cloudscheduler.googleapis.com` **`SERVICE_DISABLED`** en `project-ef97d99c-fa46-42c1-80d`. **Confirmado: NO existe ningún job de Cloud Scheduler en GCP.** | **Comprobado en vivo** (`gcloud services list` / `gcloud scheduler`) | Ninguno. |
| **Hugging Face Dataset (`gonzalo-agostino/nba-stats-data`)** | Dataset **`private=true`**, HEAD remoto **`5d443e407a293fc98a3240d4d9bc04bea6034d13`** (`2026-12-03 12:31:06 UTC`). **`nba.duckdb`: `18.362.368` bytes (17,51 MiB / 18,36 MB)**, SHA-256 `0f52cd3de25e0671f3706139fd6488a2fcc3d781cdac996e80c0c4b9737e6b73` (**coincide 100% con `nba.duckdb.manifest.json`**). Migraciones aplicadas: **`001_paper_trading_integrity`**, **`002_storage_reliability_metadata`** (`14` tablas). Conteos verificados en copia aislada `read_only=True`: `player_game_logs=60.073`, `team_game_logs=5.564`, `prop_lines=5.168`, `games=2.771`, `players=766`, `team_rosters=743`, **`tracked_picks=740`**, **`grading_audit_log=88`**, `game_odds=54`, `teams=30`, `ingestion_log=9`, `schema_migrations=2`, `tracked_parlays=0`, `idempotency_keys=0`. **Hallazgo real:** ya ocurrieron **2 escrituras productivas legítimas post-0.4** por `nba-stats-api-00028-lob`: `c9e0f539` (`10:37:55 UTC`, `API grade (88 picks, 0 parlays)`) y `5d443e40` (`12:31:06 UTC`, `API snapshot (2026-12-03)`). **HF Spaces:** `0` (backend corre únicamente en Cloud Run). | **Comprobado en vivo** (`HfApi` + copia aislada `read_only=True`, sin escrituras) | Ninguno. |
| **GitHub Actions — Workflows y Scheduler (`keepalive-and-sync.yml`)** | 3 workflows `active`: `ci.yml`, `keepalive-and-sync.yml`, `release-validation.yml`. Secrets `BACKEND_URL` y `CRON_API_TOKEN` presentes (solo nombres). **Confirmado nuevamente (`2026-12-03`):** `keepalive-and-sync.yml` mantiene **`total_count: 0` ejecuciones históricas** (y Cloud Scheduler está deshabilitado, por lo que las corridas de `10:37 UTC` y `12:31 UTC` provinieron de invocación externa/manual, no del cron automático). | **Comprobado en vivo** (`gh api`) | Verificar en GitHub Web por qué `schedule` no dispara (sin pulsar Run). |
| **Vercel — Proyecto y deployment en `main`** | Commit status en `main` (`831df22`): `context=Vercel`, `state=success`, URL `https://vercel.com/elgunzas-projects/nba-stats/B9MwMxHJvka83knC9qdMW9rxHsAp`. Dominio productivo confirmado vía `CORS_ORIGINS` en Cloud Run: **`https://nba-stats-blond-phi.vercel.app`**. Config versionada en repo: `frontend/vercel.json` y `frontend/vite.config.ts`. | **Parcialmente comprobado en vivo** (deployment en `main` + `CORS_ORIGINS` Cloud Run) | **`vercel` CLI no instalada** y sin `auth.json` local: solo falta confirmar visualmente en Vercel Web que `Root Directory=frontend`, `Production Branch=main` y `VITE_API_BASE_URL=https://nba-stats-api-47dkvgelga-uc.a.run.app`. |
| **GHCR (paquetes existentes)** | Token `gh` local carece de scope `read:packages` (HTTP `403` previo). No es bloqueante porque el destino OCI principal seleccionado es Google Artifact Registry (ya existente en GCP). | **No requerido** si se usa Artifact Registry | Scope `read:packages` ausente (no bloqueante). |

### 1.2 Investigación de solo lectura: por qué `keepalive-and-sync.yml` tiene `0` ejecuciones

Comprobado mediante GitHub API REST y `git` (sin disparar manualmente el scheduler):
- **Repositorio:** `gonzalo-agostino/nba-stats`, **`private: False`**, **`default_branch: main`**, `archived: False`, `disabled: False`, `fork: False`, creado el `2026-11-26T04:26:25Z`.
- **Permisos de Actions:** `enabled: True`, `allowed_actions: "all"`, `sha_pinning_required: False`.
- **Existencia y validez en `main`:** `.github/workflows/keepalive-and-sync.yml` **existe en `main`** (blob `30d21b59e8d9e5b790fb869311f2e566f639459f`, idéntico al de `release/phase-0-final`), incorporado en `77c5904` el **`2026-12-02T22:33:05Z`**; YAML válido con 5 expresiones cron POSIX (`0 */6 * * *`, `30 4 * * *`, `30 8 * * *`, `30 13 * * *`, `30 21 * * *`) más `workflow_dispatch`.
- **Ciclo de vida del workflow (`438942242`):** `state: active`, `created_at: 2026-12-02T23:27:18Z`, `updated_at: 2026-12-03T02:05:38Z` (coincide con el cierre de PR #2 / Fase 0.4). Secrets `BACKEND_URL` (`2026-11-28T17:16:09Z`) y `CRON_API_TOKEN` (`2026-12-02T22:43:27Z`) presentes.
- **Runs registrados en todo el repositorio:** `61` runs totales entre `2026-12-03T00:30:48Z` y `2026-12-03T18:33:13Z` (45 de `ci.yml` y 16 de `release-validation.yml`), **`0` runs** para `keepalive-and-sync.yml` pese a haber transcurrido **6 ventanas cron** (`04:30Z`, `06:00Z`, `08:30Z`, `12:00Z`, `13:30Z`, `18:00Z`) hasta `2026-12-03T20:23:58Z`.
- **Causas posibles no verificables por API de repositorio (comprobar en UI Web sin disparar el workflow):**
  1. Comportamiento conocido de GitHub Actions `schedule`: al deshabilitar/re-habilitar o introducir un workflow cron nuevo, GitHub puede descartar los primeros disparos bajo carga de cola o no reprogramarlo hasta un push posterior a `main` que toque el workflow.
  2. Restricción de cuenta/cuota de Actions a nivel usuario (no expuesta por el endpoint de repositorio) o corridas eliminadas manualmente.
  3. Existencia de un **Cloud Scheduler en GCP** reemplazando este cron (verificar en Cloud Console).
- **Verificación segura recomendada:** abrir `https://github.com/gonzalo-agostino/nba-stats/actions/workflows/keepalive-and-sync.yml` en el navegador (comprobar si hay banner de aviso y si aparece corrida automática en el próximo slot `21:30 UTC` / `00:00 UTC`), **sin pulsar "Run workflow"**.

### 1.3 Instrucciones por interfaz web para el propietario (sin instalar herramientas nuevas en Windows)

> No necesitás instalar `gcloud` ni `vercel` en Windows. Todo lo siguiente es estrictamente de **solo lectura** desde el navegador (nunca copiar valores de secretos/tokens).

#### A) Google Cloud Console (Cloud Run, Cloud Scheduler y Artifact Registry)

1. **Proyecto GCP:** abrir `https://console.cloud.google.com/home/dashboard` → anotar **Project ID** (barra superior o tarjeta *Project info*).
2. **Cloud Run (`https://console.cloud.google.com/run`):**
   - Anotar **nombre del servicio** y **región** (ej. `us-central1`).
   - Entrar al servicio → pestaña **Revisions**: anotar el nombre de la revisión activa con tráfico (`100%`).
   - Pestaña **YAML** (solo lectura): copiar/reportar **únicamente** estos campos (omitir/tachar cualquier valor secreto):
     - `spec.template.metadata.annotations`: `autoscaling.knative.dev/minScale`, `autoscaling.knative.dev/maxScale`, `run.googleapis.com/startup-cpu-boost`.
     - `spec.template.spec.containerConcurrency` y `spec.template.spec.timeoutSeconds`.
     - `spec.template.spec.containers[0].image` (imagen/digest desplegado).
     - `spec.template.spec.containers[0].resources.limits` (`cpu` y `memory`).
     - `spec.template.spec.containers[0].startupProbe` (si existe).
     - De `env`: valores **solo** de variables no secretas (`APP_ENV`, `AUTO_SYNC_ENABLED`, `STORAGE_WRITE_ENABLED`, `STORAGE_AUTO_PERSIST_MIGRATIONS`, `STORAGE_REQUIRE_REMOTE_DURABILITY`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP`, `STORAGE_REQUIRE_MANIFEST`, `STORAGE_SYNC_BUDGET_SECONDS`, `HF_DATASET_REPO`, `CORS_ORIGINS`, `GOOGLE_CLOUD_LOCATION`); del resto indicar únicamente si están definidas como secret/env sin copiar valores.
3. **Cloud Scheduler (`https://console.cloud.google.com/cloudscheduler`):** confirmar si existe algún job apuntando al backend (nombre, frecuencia, estado `ENABLED`/`PAUSED`).
4. **Artifact Registry (`https://console.cloud.google.com/artifacts`):** confirmar si ya existe algún repositorio Docker (nombre, región) o si la lista está vacía.

#### B) Hugging Face Dataset (interfaz web — sin descargar nada primero)

1. Abrir tu Dataset privado en `https://huggingface.co/datasets/<tu-usuario>/<tu-dataset>/tree/main/data/warehouse`.
2. **SHA remoto:** abrir la pestaña **History / Commits** y copiar el SHA del último commit.
3. **Tamaño real de DuckDB:** en `data/warehouse/`, anotar el tamaño exacto que muestra Hugging Face para `nba.duckdb` y confirmar si existe `nba.duckdb.manifest.json`.
4. **Conteos por tabla y migraciones sin descargar la DB:** hacer clic directamente sobre **`nba.duckdb.manifest.json`** en la web de Hugging Face y copiar su contenido JSON (no contiene secretos; incluye `sha256`, `size_bytes`, `applied_migrations`, `record_counts`, `parent_commit` y `created_at`).
5. *(Opcional, solo si `nba.duckdb.manifest.json` no existiera o faltaran tablas)*: ejecutar el bloque PowerShell aislado `read_only=True` usando `uv` (ya instalado en Windows), sin guardar `.env` ni mutar nada:

```powershell
$env:HF_DATASET_REPO = "<tu-usuario>/<tu-dataset>"
$env:HF_TOKEN = "<tu-token-hf-readonly>"
@'
import hashlib, json, os, tempfile
from pathlib import Path
import duckdb
from huggingface_hub import HfApi

repo = os.environ["HF_DATASET_REPO"]
api = HfApi(token=os.environ["HF_TOKEN"])
info = api.repo_info(repo_id=repo, repo_type="dataset", files_metadata=True)
print("HF_REMOTE_HEAD_SHA:", info.sha)
with tempfile.TemporaryDirectory() as tmp:
    db_path = Path(api.hf_hub_download(repo_id=repo, repo_type="dataset", filename="data/warehouse/nba.duckdb", revision=info.sha, local_dir=tmp))
    print("SIZE_BYTES:", db_path.stat().st_size, "SHA256:", hashlib.sha256(db_path.read_bytes()).hexdigest())
    with duckdb.connect(str(db_path), read_only=True) as con:
        for (t,) in sorted(con.execute("SHOW TABLES").fetchall()):
            print(f"  {t}: {con.execute(f'SELECT COUNT(*) FROM \"{t}\"').fetchone()[0]}")
        if ("schema_migrations",) in con.execute("SHOW TABLES").fetchall():
            print("MIGRATIONS:", con.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall())
'@ | uv run --no-sync --preview-features build-dependency-hashes python -
Remove-Item Env:HF_TOKEN, Env:HF_DATASET_REPO
```

#### C) Vercel (interfaz web)

Abrir `https://vercel.com/elgunzas-projects/nba-stats/settings`:
- **General:** confirmar `Root Directory` (`frontend`) y `Production Branch` (`main`).
- **Domains:** anotar dominio productivo activo.
- **Environment Variables:** confirmar que `VITE_API_BASE_URL` en `Production` apunta a la URL de Cloud Run (no compartir ningún token/secreto si hubiera otros).

---

## 2. Presupuesto, eficiencia y alertas (prioridad: mínimo costo sin perder integridad)

> **Separación explícita de fuentes:**
> - **Mediciones reales comprobadas en producción (solo lectura, 2026-12-03):** `nba.duckdb` = **`18,36 MB`** (`18.362.368` B, ~75.2k filas totales, `740` picks, `88` `grading_audit_log`, `60.073` `player_game_logs`); Cloud Run `nba-stats-api-00028-lob` en `us-central1` = **`2 vCPU / 2 GiB`**, `minScale=0`, `maxScale=1`, `timeout=300 s`, `startupProbe=240 s`, `STORAGE_SYNC_BUDGET_SECONDS` en default `60.0` s; Artifact Registry `cloud-run-source-deploy` = **`4,43 GiB`** (`20` imágenes).
> - **Mediciones reales comprobadas en CI/OCI (`b57dd7e`):** benchmarks Linux OCI (tabla 2.1), tamaño de `candidate.oci.tar` (`486,82 MB`), timeout de `keepalive-and-sync.yml` (`300 s`).
> - **Estimaciones orientativas:** rangos de costos USD basados en tarifas públicas estándar de referencia de GCP Tier 1 (`us-central1`) y GitHub Free; **no son facturación real medida**.

### 2.1 Comparativa con el benchmark sintético final (`b57dd7e`, Ubuntu 24.04, 4 vCPU, 16,46 GB RAM)

| Escenario medido (`b57dd7e`) | Filas reales | Tracemalloc | DuckDB | RSS máximo | Inicialización | Publicación simulada *(sin red HF)* | Espera máx. lock / p95 consulta |
|---|---:|---|---:|---:|---:|---:|---|
| Fanout 10k | 10.026 | Sí | 22,82 MB | 403,35 MB | 4,09 s | 4,27 s | 1,4 ms / 58,7 ms |
| Fanout 100k | 99.990 | Sí | 35,93 MB | 643,42 MB | 39,96 s | 41,94 s | 5,5 ms / 72,8 ms |
| Fanout 1M (instrumentado) | 1.000.022 | Sí | 228,86 MB | 2.896,65 MB | 395,07 s | 408,26 s | 85,4 ms / 71,1 ms |
| **Fanout 1M (sin `tracemalloc`)** | **1.000.022** | **No** | **228,86 MB** | **2.220,06 MB (~2,07 GiB)** | **52,30 s** | **54,26 s** | **36,2 ms / 84,5 ms** |

### 2.2 Configuración económica recomendada (sin aumentar recursos facturables hoy)

1. **Mantener recursos actuales sin escalar todavía** *(sujeto a confirmar en sección 1.2 que el warehouse actual está en la banda ≤ 100k filas / ≤ 50 MB, coherente con la referencia histórica de ~16 MB)*:
   - **Instancias:** `minScale=0` (escala a cero sin tráfico → máximo ahorro), **`maxScale=1`** obligatorio (escritor único).
   - **CPU / RAM:** conservar el perfil actual si es **`2 vCPU / 2 GiB`** (o incluso verificar si ya corre en 2 GiB). A 100k filas el RSS sintético *con `tracemalloc`* fue 643 MB (~31% de 2 GiB), dejando amplio margen económico sin pagar por 4 GiB todavía. **No aumentar a 4 GiB antes de observar crecimiento real.**
   - **Variables de persistencia seguras (costo $0):** `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_REMOTE_DURABILITY=true`, `AUTO_SYNC_ENABLED=false`, **`STORAGE_SYNC_BUDGET_SECONDS=120`** (eleva el margen de 60 s a 120 s sin costo extra, cubriendo picos de red HF y crecimiento hasta ~250k filas; timeout de Cloud Run y `curl --max-time` = `300 s`; startup probe ≥ `90–120 s`).
   - **Revisar `keepalive-and-sync.yml`:** el cron `0 */6 * * *` hace solo un `GET /api/v1/health` (costo despreciable en `minScale=0`), pero actualmente registra `0` corridas en GitHub Actions; confirmar si es deseado reactivarlo o si ya existe otro scheduler.

### 2.3 Impacto económico estimado de alternativas *(estimaciones orientativas, no facturación medida)*

| Alternativa | Configuración | Costo mensual estimado *(supuesto: tráfico personal/bajo + 4 crons diarios)* | Cuándo elegirla |
|---|---|---|---|
| **Opción 1 — Económica (Recomendada inicialmente)** | Cloud Run `minScale=0`, `maxScale=1`, `2 vCPU / 2 GiB`, `STORAGE_SYNC_BUDGET_SECONDS=120`, `timeout=300 s` | **~$0–$3 USD/mes** *(gran parte cubierta por capa gratuita mensual GCP Tier 1: 180k vCPU-s y 360k GiB-s)* | Si el volumen real en HF confirma **≤ 100k filas** (prioridad mínimo costo). |
| **Opción 2 — Solo subir RAM si crece el historial** | Igual que Opción 1 pero `4 GiB` RAM (manteniendo `minScale=0`) | **~$0–$6 USD/mes** *(duplica solo el componente GiB-segundo durante segundos activos; sigue en escala a cero)* | Solo si las alertas muestran crecimiento hacia **> 250k filas** o RSS > 1,4 GiB **y** no se optimizó aún `preservation.py`. |
| **Opción 3 — Instancia siempre tibia (`minScale=1`)** | `minScale=1`, `2 vCPU / 2 GiB` | **~$40–$65 USD/mes** *(instancia encendida 730 h/mes; consume capa gratuita rápidamente)* | **No recomendada** para esta etapa por alto costo innecesario. |
| **Opción 4 — Optimizar `preservation.py` (Fase futura)** | Comparación incremental / `EXCEPT` en DuckDB manteniendo `F-STORE-007` exacto | **$0 infraestructura extra** *(costo de ingeniería, sin subir RAM)* | Recomendada antes de pagar 4 GiB si el historial crece rápido hacia >250k filas. |

### 2.4 Umbrales de alerta operativos (crecimiento, memoria y latencia)

| Dimensión | Métrica a monitorear | Alerta Amarilla (planificar acción) | Alerta Roja (acción obligatoria) | Acción asociada |
|---|---|---|---|---|
| **Crecimiento DuckDB** | Tamaño `nba.duckdb` y filas en `CRITICAL_TABLES` (`storage/status` / HF) | **> 50 MB** o **> 100.000 filas** | **> 120 MB** o **> 250.000 filas** | Evaluar optimización de `preservation.py` (sin debilitar `F-STORE-007`) o aumento autorizado de RAM/budget antes de acercarse a 1M. |
| **Memoria Cloud Run** | `container/memory/utilizations` (p95 / max) y salidas `OOM (137)` | **≥ 70%** del límite (1,4 GiB en 2 GiB) | **≥ 85%** (1,7 GiB en 2 GiB) o **1 OOM** | Activar revisión de capacidad / Opción 2 (4 GiB) o reducción de pico en captura. |
| **Latencia de sync y salud** | `last_sync_duration_ms`, `consecutive_failures`, `state` en `/api/v1/storage/status` | Sync **> 30.000 ms** (30 s) o startup **> 30 s** | Sync **> 60.000 ms** (60 s), `consecutive_failures ≥ 2`, o `state` en `CONFLICT`/`RECOVERY_REQUIRED` | Revisar `STORAGE_SYNC_BUDGET_SECONDS`, latencia HF o aplicar [ADR-0002](../adr/0002-safe-maintenance-forward-fix-recovery.md). |

---

## 3. Estado de ADR-0002 y script reproducible de ensayo offline

- **Documento:** [ADR-0002](../adr/0002-safe-maintenance-forward-fix-recovery.md)
- **Script reproducible versionado:** [`scripts/rehearse_adr0002_recovery.py`](../../scripts/rehearse_adr0002_recovery.py) (`uv run --no-sync python scripts/rehearse_adr0002_recovery.py`)
- **Estado:** **Aceptado temporalmente (condicionado)** por el propietario el 2026-12-03, con la condición explícita de drenar y preservar pendientes **antes** de retirar cualquier revisión escritora y **sin asumir que una URL directa o tag garantice que Cloud Run mantenga viva la instancia anterior**. Validado offline (`9/9` checkpoints / 8 etapas PASS, Ruff limpio) sobre `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` con fixtures sintéticos (`25` tablas, `001`–`007`) y `InMemoryFakeHFBackend`:
  - Bloqueo de mutaciones con HTTP `503` antes de drenar + `STORAGE_AUTO_PERSIST_MIGRATIONS=false` con `0` commits remotos incluso frente a esquema pre-007 (`Stage 2A/2B PASS`).
  - Preservación y drenaje durable de pendientes del escritor activo antes de detenerlo (`Stage 1/3 PASS`).
  - Verificación aislada `read_only=True` del último HEAD durable por SHA-256, manifiesto, conteos, referencias y paridad de hashes (`Stage 4 PASS`).
  - Rechazo de escritor simultáneo/obsoleto por CAS (`HTTP 412` → `CONFLICT`, `Stage 5A PASS`).
  - Rechazo de restauración de snapshot antiguo por `F-STORE-007` (`Preservation violation`, `Stage 5B PASS`).
  - Protección fail-closed de core local divergente preservando archivo intacto (`Stage 6 PASS`).
  - Ensayo *forward-fix* sin escritura (`0` commits) → promoción a escritor único y nueva publicación durable conservando 100% de los datos previos (`Stage 7 PASS`).
  - Reconocimiento explícito de `RISK-01` (sin promesa de protección absoluta si muere el disco efímero antes de confirmar en HF).
- **`DEPLOY-02` permanece abierto como deuda operativa (NO-GO para rollback activo)** hasta contar con dos versiones compatibles y ensayar la transición real entre ambas.

---

## 4. Plan de almacenamiento durable OCI (evaluación — sin crear ni publicar aún)

> **Vencimiento crítico:** el artefacto temporal de GitHub Actions [15762499504](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371/artifacts/15762499504) (`release-linux-amd64-b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`, 969.404.237 B) **expira el `2027-01-02T19:05:22Z`**.

### 4.1 Evaluación comparativa: Google Artifact Registry (principal) vs GHCR privado (alternativa / respaldo)

| Criterio | Google Artifact Registry *(principal si se confirma Cloud Run)* | GHCR privado (`ghcr.io/gonzalo-agostino/...`) *(alternativa / respaldo)* |
|---|---|---|
| **Registro existente** | **Pendiente de verificación** (`gcloud artifacts repositories list`, sección 1.2). | **Pendiente de verificación** (token actual devolvió HTTP `403` sin `read:packages`). |
| **Compatibilidad con Cloud Run** | **Nativa** (pull privado directo `@sha256:...` en la misma región `us-central1`, egress $0). | Indirecta (Cloud Run no hace pull nativo directo de GHCR privado sin espejo/Artifact Registry). |
| **Costos estimados** *(tarifas públicas estándar, no facturación real)* | **0,5 GB/mes gratis**; excedente ~$0,10 USD/GB-mes. 1 imagen aprobada (`486,82 MB` ≈ 0,45 GiB) → **~$0/mes**; 2 imágenes (necesarias para futuro `DEPLOY-02`) ≈ 0,95 GiB → **~$0,05 USD/mes**; 3 imágenes ≈ 1,45 GiB → **~$0,10 USD/mes**. | Plan GitHub Free: **500 MB** almacenamiento privado gratis. 1 imagen (`486,82 MB`) queda al **97%** del tope; una 2.ª imagen excede la capa gratuita (~$0,25 USD/GB-mes). |
| **Permisos mínimos** | Runtime Cloud Run SA: `roles/artifactregistry.reader`. Publicador autorizado (propietario o WIF): `roles/artifactregistry.writer` solo en el repo `nba-stats`. | PAT o `GITHUB_TOKEN` con `packages:write` solo en workflow manual autorizado; `packages:read` para descarga. |
| **Retención recomendada (económica)** | `--immutable-tags` + política de limpieza: **conservar las últimas 3 imágenes aprobadas** (cubre versión activa + anterior compatible para `DEPLOY-02` + candidata, costo estimado ≤ ~$0,10 USD/mes) y purgar borradores sin etiqueta > 30 días. | Si se usa como respaldo en plan gratuito: conservar **solo 1 imagen aprobada vigente** para no exceder 500 MB. |
| **Preservación exacta sin reconstruir** | `skopeo copy oci-archive:candidate.oci.tar docker://<REGION>-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api:phase-0-b57dd7e` **sin `docker build`**, preservando el manifiesto exacto `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`. | `skopeo copy oci-archive:candidate.oci.tar docker://ghcr.io/gonzalo-agostino/nba-stats-api:phase-0-b57dd7e` preservando exactamente el mismo digest. |
| **Recuperación por digest** | `docker pull <REGION>-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api@sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301` y `gcloud run deploy ... --image=<repo>@sha256:...`. | `docker pull ghcr.io/gonzalo-agostino/nba-stats-api@sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`. |

**Recomendación económica y operativa (actualizada con inventario real GCP):**
- **Confirmado en vivo:** el proyecto `project-ef97d99c-fa46-42c1-80d` ya tiene `artifactregistry.googleapis.com` habilitada y un repositorio Docker en `us-central1` (`cloud-run-source-deploy`, actualmente con **20 imágenes / 4,43 GiB** sin política de limpieza).
- Usar **únicamente Google Artifact Registry en `us-central1`** (reutilizando un repositorio dedicado con `--immutable-tags` o `cloud-run-source-deploy` tras autorizar política de limpieza a **3 imágenes aprobadas**, reduciendo los 4,43 GiB actuales hacia la capa gratuita de 0,5 GiB) y `skopeo copy` desde el archivo `candidate.oci.tar` ya validado (sin reconstruir).
- Usar GHCR privado **solo** si el propietario desea un respaldo redundante adicional (limitado a 1 imagen si se mantiene en capa gratuita).
- **No se creó ningún registro, no se modificaron políticas ni se publicó ninguna imagen.** Esperando autorización explícita del propietario antes de ejecutar la promoción del archivo antes del `2027-01-02`.

---

## 5. Instrucciones concretas para pruebas físicas de la PWA (Windows + dispositivos)

> **Estado:** **Pendiente de ejecución física por el propietario.** No se repitieron builds ni pruebas automatizadas (ya aprobadas en `b57dd7e`). Todo corre 100% aislado con datos sintéticos, sin producción, sin HF real y sin APIs pagas. Referencia completa de criterios: [`2026-12-03-pwa-physical-protocol.md`](2026-12-03-pwa-physical-protocol.md).

### Orden exacto de comandos en Windows PowerShell

1. **Instalar `mkcert` (única herramienta faltante en esta PC) y obtener tu IP LAN:**
   ```powershell
   winget install --id FiloSottile.mkcert -e
   # Reabrir PowerShell si mkcert no aparece en PATH, luego ejecutar en la raíz del repo:
   Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet' -and $_.IPAddress -notlike '169.254.*' } | Select-Object InterfaceAlias, IPAddress
   ```
   - **Evidencia a registrar:** anotar la IPv4 LAN elegida (ejemplo debajo: `192.168.1.50`) y el SHA local (`git rev-parse HEAD`).

2. **Preparar builds reales `old` (`893237e`) y `new` (`b57dd7e`) + emitir certificado HTTPS LAN:**
   ```powershell
   $LAN_IP = "192.168.1.50"   # <- reemplazar por tu IP real del paso 1
   uv run --no-sync python scripts/release/pwa_lab.py prepare
   mkcert -install
   mkcert -cert-file reports/pwa-lab/lab.pem -key-file reports/pwa-lab/lab-key.pem localhost 127.0.0.1 $LAN_IP
   $CAROOT = mkcert -CAROOT
   Get-Item "$CAROOT\rootCA.pem"
   ```
   - **Evidencia a registrar:** confirmación de generación de `reports/pwa-lab/old-dist`, `reports/pwa-lab/new-dist` y `lab.pem`.

3. **Instalar solo `rootCA.pem` en tus teléfonos y abrir temporalmente TCP `8443` en red Privada:**
   - Copiar **únicamente `rootCA.pem`** (nunca `rootCA-key.pem` ni `lab-key.pem`) al teléfono:
     - **Android:** Ajustes → Seguridad / Privacidad → Instalar certificado → Certificado de CA → `rootCA.pem`.
     - **iOS:** Abrir `rootCA.pem` → instalar perfil → Ajustes → General → Información → Ajustes de confianza de certificados → activar confianza total.
   - En PowerShell **como Administrador**:
     ```powershell
     New-NetFirewallRule -DisplayName "NBA Stats PWA Lab 8443" -Direction Inbound -Protocol TCP -LocalPort 8443 -Profile Private -Action Allow
     ```
   - **Evidencia a registrar:** modelo, SO/versión y navegador/versión de cada dispositivo disponible (Windows + Android y/o iOS).

4. **Levantar el servidor HTTPS de laboratorio (Terminal 1 — dejar abierta):**
   ```powershell
   $LAN_IP = "192.168.1.50"
   uv run --no-sync python scripts/release/pwa_lab.py serve --bind $LAN_IP --cert reports/pwa-lab/lab.pem --key reports/pwa-lab/lab-key.pem
   ```

5. **Ejecutar la secuencia de pruebas y alternar versiones desde Terminal 2 (`reports/pwa-lab/state.json`):**

   | Paso | Comando en Terminal 2 (`state.json`) | Acción en el dispositivo (`https://<TU_IP_LAN>:8443`) | Evidencia a registrar |
   |---|---|---|---|
   | **5.1 Instalación `old/old`** | `'{"frontend":"old","backend":"old","save_mode":"normal"}' \| Set-Content -Encoding ascii reports/pwa-lab/state.json` | Abrir URL (verificar candado HTTPS válido), instalar PWA, abrir en modo *standalone* e iniciar sesión con contraseña **`synthetic-lab-only`**. Recargar y confirmar sesión activa. | Captura de instalación standalone + sesión tras recarga (PASS/FAIL). |
   | **5.2 Backend primero (`old/new` + background/foreground + 409)** | `'{"frontend":"old","backend":"new","save_mode":"normal"}' \| Set-Content -Encoding ascii reports/pwa-lab/state.json` | Enviar PWA a segundo plano **30 s** (y repetir prueba de **5 min**), cambiar `state.json`, volver a primer plano y abrir **Combinada**. Debe devolver **HTTP `409`** controlado sin probabilidades inválidas ni falso éxito. | Captura del aviso/error `409`, conducta al volver de background y ausencia de falso guardado. |
   | **5.3 Actualización a `new/new` + SW** | `'{"frontend":"new","backend":"new","save_mode":"normal"}' \| Set-Content -Encoding ascii reports/pwa-lab/state.json` | Recargar / disparar actualización de SW; confirmar carga del cliente nuevo, sesión preservada y funcionamiento normal de Combinada sin bucles de recarga. | Captura antes/después de actualizar y confirmación de sesión intacta. |
   | **5.4 Frontend primero (`old/old` → `new/old` → `new/new`)** | Limpiar datos del sitio en `old/old`, luego pasar a `'{"frontend":"new","backend":"old","save_mode":"normal"}'` y finalmente `new/new`. | Comprobar compatibilidad con campos nullable en `new/old` y luego actualización a `new/new` manteniendo sesión y origen; con `new` instalado probar aviso «Hay una nueva versión de NBA Stats» / «Actualizar y recargar». | Capturas de `new/old` y del aviso/recarga de SW en `new/new`. |
   | **5.5 HTTP `422` y reintento (`Idempotency-Key`)** | `'{"frontend":"new","backend":"new","save_mode":"422"}' \| Set-Content -Encoding ascii reports/pwa-lab/state.json` | En `new/new`, intentar **Guardar en Historial** dos veces. Debe mostrar error de elegibilidad, mantener el botón recuperable y **no** mostrar guardado exitoso. En DevTools (Windows / USB Android), verificar `Idempotency-Key` en reintentos y tras recargar. Luego volver `save_mode` a `normal`. | Captura de error `422`, ausencia de falso éxito y nota de `Idempotency-Key` (HAR sanitizado en Windows, sin cookies ni `Authorization`). |
   | **5.6 Offline y recuperación** | Con `state.json` en `new/new` + `normal`. | Activar modo avión / desconectar red tras cargar; verificar que una escritura fallida no se muestre como guardada; reconectar y reintentar comprobando ausencia de duplicados. | Captura offline + captura tras reconexión y reintento. |

6. **Limpieza obligatoria al terminar:**
   ```powershell
   # 1. Detener Terminal 1 con Ctrl+C.
   # 2. En PowerShell como Administrador:
   Remove-NetFirewallRule -DisplayName "NBA Stats PWA Lab 8443"
   # 3. Retirar la CA de laboratorio (rootCA.pem) de los teléfonos y opcionalmente en Windows: mkcert -uninstall
   ```

---

## 6. Tablero consolidado de decisiones aprobadas y bloqueantes restantes

| # | Ítem | Estado actual | Bloqueante para producción |
|---|---|---|---|
| 1 | **ADR-0002 (mantenimiento seguro + *forward-fix*)** + script [`scripts/rehearse_adr0002_recovery.py`](../../scripts/rehearse_adr0002_recovery.py) | **Aceptado temporalmente (condicionado)** por el propietario (`9/9` checkpoints PASS) | Resuelto como contingencia temporal; **`DEPLOY-02` sigue abierto como deuda operativa** |
| 2 | **Inventario real Cloud Run, Artifact Registry, Cloud Scheduler y Hugging Face** | **Comprobado en vivo (solo lectura, 2026-12-03):** `project-ef97d99c-fa46-42c1-80d` / `us-central1` / `nba-stats-api-00028-lob` (`2 vCPU / 2 GiB`, `minScale=0`, `maxScale=1`, `timeout=300 s`, `startupProbe=240 s`); Cloud Scheduler **deshabilitado**; Artifact Registry `cloud-run-source-deploy` (**20 imágenes / 4,43 GiB**); HF `gonzalo-agostino/nba-stats-data` @ `5d443e40` (**18,36 MB**, `740` picks, `001`/`002`, SHA-256 verificado). | **Resuelto** (solo resta validar visualmente 3 campos en Vercel Web y banner de `keepalive-and-sync.yml` en GitHub Web). |
| 3 | **Presupuesto económico base (`minScale=0`, `maxScale=1`, `2 vCPU / 2 GiB` sin aumento)** | **Confirmado viable con volumen real (`18,36 MB`, ≪ 100k filas críticas).** Recomendado agregar `STORAGE_SYNC_BUDGET_SECONDS=120` ($0) y limpieza de Artifact Registry (`4,43 GiB` → ≤ 3 imágenes) cuando se autorice despliegue. | **Resuelto** (sujeto a aprobación en ventana de despliegue). |
| 4 | **Destino OCI principal: Google Artifact Registry (`us-central1`)** | **Seleccionado preliminarmente**; API y región `us-central1` confirmadas en vivo (sin crear repos ni publicar aún; artifact Actions expira `2027-01-02`). | **Sí** (autorización explícita del propietario para publicar `b57dd7e` por digest). |
| 5 | **Verificación puntual en Web UI: Vercel Settings + `keepalive-and-sync.yml`** | **Pendiente del propietario** (`vercel` CLI ausente localmente; dominio `https://nba-stats-blond-phi.vercel.app` ya confirmado vía `CORS_ORIGINS`, falta confirmar `Root Directory`, `Production Branch`, `VITE_API_BASE_URL` y motivo de `0` corridas de `keepalive-and-sync.yml` sin pulsar Run). | **Sí** (rápido, solo lectura en navegador). |
| 6 | **Pruebas físicas PWA** (Windows + dispositivos — sección 5) | **Laboratorio preparado en computadora personal** (`reports/pwa-lab/`); pendiente instalar `mkcert`, emitir cert LAN, abrir firewall 8443 y ejecutar casos físicos en dispositivos. | **Sí** |
| 7 | **`DEPLOY-02` (rollback activo entre dos binarios compatibles)** | **NO-GO / Deuda operativa abierta** | Aceptada temporalmente vía ADR-0002 hasta disponer de 2.º binario compatible |
| 8 | **Merge a `main` y ventana controlada de despliegue** | **Bloqueado / NO-GO** | **Sí** (solo tras cerrar 4–6 y aprobación explícita) |

## 7. Reanudación en la PC de escritorio (2026-12-04 UTC)

- **Checkout.** `git fetch origin` y `git switch --track origin/release/phase-0-final` recuperaron `cb1f6c6be9226eb3ac182625d210882086251873` desde un checkout limpio con un solo worktree. La base remota era `831df225db0786a60fe03485492233fd002f1c70`. `git diff b57dd7e..HEAD -- src tests frontend Dockerfile` no mostró cambios. El PR sigue abierto como borrador y se revisó su [última actualización](https://github.com/gonzalo-agostino/nba-stats/pull/8#issuecomment-7393023848).
- **Herramientas y acceso.** Git 2.55.0, gh 2.106.0, uv 0.13.12, Python 3.12.16 administrado por uv y WinGet 1.29.380. Node 24/npm 11 del sistema. Para construir el laboratorio se aisló Node 22.23.5/npm 10.9.11 con `npm exec`, sin reemplazar las herramientas del sistema. mkcert 1.4.4 disponible localmente con SHA-256 contrastado con el manifiesto WinGet. Docker, gcloud y Vercel CLI ausentes del PATH. Git Credential Manager permitió consultas autenticadas sin login independiente en gh. En las rutas y variables habituales consultadas no se encontraron credenciales de GCP, HF o Vercel.
- **Scheduler.** `GET /actions/workflows/keepalive-and-sync.yml` devolvió `active` y `GET /actions/workflows/keepalive-and-sync.yml/runs` devolvió `total_count=0`. El `schedule` está presente en `main`. La causa de la ausencia de corridas sigue indeterminada. [Historial del workflow](https://github.com/gonzalo-agostino/nba-stats/actions/workflows/keepalive-and-sync.yml).
- **Vercel.** El JavaScript servido por el dominio productivo contiene `https://nba-stats-api-198552486473.us-central1.run.app`. Se consultaron únicamente el HTML y el bundle público. Pendiente contraste en Settings de Root Directory, Production Branch y el valor de `VITE_API_BASE_URL` para Production. El estado de commit de `cb1f6c6` registró `Vercel: Deployment has completed` pese a `[skip ci]`. El push documental queda pendiente de confirmar que Vercel omita los despliegues de `release/phase-0-final`. [Configuración de Vercel](https://vercel.com/elgunzas-projects/nba-stats/settings).
- **Laboratorio.** `uv sync --locked --python 3.12` y `scripts/release/pwa_lab.py prepare` terminaron en Windows. Se generaron los dos frontends, las bases sintéticas y `state.json` en el directorio ignorado `reports/pwa-lab`. Cliente y API históricos parten de `893237e0a214164ce290a49d7b66f965b85a9d9b`, los nuevos de `cb1f6c6`. Se emitieron certificados con una CA exclusiva del laboratorio. En loopback, ambos pares devolvieron HTTP 200 para HTML, manifest, SW y `auth/status` con verificación TLS contra esa CA. Se cerró el servidor de comprobación. El propietario debe instalar la confianza, abrir temporalmente el firewall para la subred de laboratorio y ejecutar la matriz por dispositivo. Todos los resultados físicos siguen pendientes. [Protocolo físico y formato de evidencia](2026-12-03-pwa-physical-protocol.md).

### Publicación futura y presupuesto

GitHub Actions confirmó `expired=false` para el artefacto `15762499504` de `b57dd7e`, de 969.404.237 bytes, con vencimiento `2027-01-02T19:05:22Z`. El SHA-256 del ZIP informado por la API es `a48a9e477c0d1ae4aec5a3f89a972e50076c602b347c0295a0acb9ab7e2a5824`. Contrastar el ZIP descargado con ese SHA-256, `candidate.oci.tar` con `archive.sha256` y los manifiestos del OCI con `build.json`, `index.json` y el digest aprobado. Conservar una copia verificada fuera de Git antes del vencimiento. [Artefacto aprobado](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371/artifacts/15762499504).

Tras la autorización de publicación, usar el repositorio existente `us-central1-docker.pkg.dev/project-ef97d99c-fa46-42c1-80d/cloud-run-source-deploy`, con imagen propuesta `nba-stats-api:phase-0-b57dd7e`. Obtener los permisos de escritura para la ventana y copiar desde el archivo OCI con `skopeo copy --preserve-digests`. Si el registro o el transporte exige reescribir el manifiesto, detener la publicación. Confirmar remotamente `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301` y conservar el vínculo entre SHA, run, artefacto y referencia por digest.

Antes de proponer borrados, cruzar digests del registro con revisiones Cloud Run activas, revisiones con tag y referencias de recuperación. Proteger el candidato y las imágenes usadas en esos caminos. Inventariar capas compartidas para estimar ahorro y revisar en modo simulación qué versiones antiguas sin referencias serían elegibles. Someter la lista por digest a aprobación explícita antes de habilitar una política de borrado.

Conservar inicialmente 2 vCPU, 2 GiB, `minScale=0` y `maxScale=1`. Los benchmarks sintéticos respaldan evaluar ese punto de partida. En la futura ventana autorizada, comprobar latencia de arranque, memoria pico, latencia de consultas y drenaje durable con la carga prevista. Evaluar 120 s de presupuesto de sync frente a los 60 s actuales si las escrituras legítimas agotan el presupuesto. Confirmar margen dentro de los timeouts efectivos de Cloud Run y sus clientes, y medir cuánto tiempo adicional queda activa la instancia para estimar costo. Un snapshot de tamaño comparable y una red lenta en un entorno aislado ayudan a comparar ambos valores antes de la ventana. `DEPLOY-02` sigue abierto y la aceptación operativa continúa pendiente.
