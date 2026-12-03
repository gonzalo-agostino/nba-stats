# Inventario Operativo y Decisiones Pendientes Previas al Cierre de Fase 0

- **Fecha:** 2026-12-03
- **Rama:** `release/phase-0-final`
- **Candidato técnico ensayado (código y OCI):** `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`
  - CI convencional: [Run 47175077407](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077407) (**success**, 290/290 tests, 0 vulnerabilidades, Chromium 8/8 + PWA lab completo)
  - Validación OCI Linux/amd64: [Run 47175077371](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371) (**success**, digest candidato `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`, artifact [15762499504](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371/artifacts/15762499504))
  - Draft PR: [PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8)
- **Alcance de este documento:** Exclusivamente documental/operativo. El commit que incorpora este inventario y el [ADR-0002](../adr/0002-safe-maintenance-forward-fix-recovery.md) **no modifica código funcional, tests ni Dockerfile**; toda la evidencia automatizada corresponde al SHA de código `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`.
- **Restricciones respetadas:** Sin merge a `main` (`831df225db0786a60fe03485492233fd002f1c70`), sin despliegues, sin consultas ni operaciones sobre producción, sin creación de infraestructura, sin publicación de imágenes, sin APIs pagas, sin escrituras en HF y sin iniciar Fase 1.

---

## 1. Inventario de infraestructura (comprobado en repositorio vs no verificado en vivo)

### 1.1 Estado comprobado en el repositorio y herramientas locales

| Componente | Estado comprobado en el repositorio | Referencia histórica informada *(NO verificada en vivo)* | Acción requerida |
|---|---|---|---|
| **Proyecto GCP** | **No versionado.** `.env.example:12` usa placeholder `your-gcp-project-id`; `src/nba_stats/config.py:117` tiene default `None`. | Ningún ID de proyecto confirmado. | Confirmar proyecto real con consulta de solo lectura (sección 1.2). |
| **Región GCP** | Default de código/plantilla: `GOOGLE_CLOUD_LOCATION=us-central1` (`config.py:118`, `.env.example:13`). | `docs/ROADMAP.md:578` informa `us-central1`. | Verificar región real del servicio Cloud Run. |
| **Servicio Cloud Run** | **Sin manifiesto Cloud Run versionado** (`cloudbuild.yaml`, `service.yaml` o Terraform inexistentes). `.gcloudignore`, `Dockerfile` (`PORT=8080`), `api/security.py:431` (GFE IP) y `api/cache_control.py:5` suponen Cloud Run; `scripts/deploy_hf_space.py` y `docs/DEPLOYMENT.md:7` documentan alternativamente HF Spaces (`app_port: 7860`). | `docs/ROADMAP.md:578` informa revisión `nba-stats-api-00028-lob` (cierre 0.4). | Confirmar runtime productivo activo (Cloud Run vs HF Spaces) y nombre exacto del servicio. |
| **CPU y memoria** | **No versionadas.** | `docs/ROADMAP.md:578` informa `2 CPU / 2 GiB`. | Verificar límites reales en revisión activa antes de aprobar presupuesto. |
| **Timeout** | **Timeout de Cloud Run no versionado.** Comprobado en workflows/código: `.github/workflows/keepalive-and-sync.yml` usa `curl --max-time 300` (`/api/v1/sync`, `/api/v1/props/snapshot`), `90 s` (`/health`) y `120 s` (`/props/board`); `config.py:171-172` define `storage_sync_budget_seconds=60.0` y `storage_http_timeout_seconds=20.0`. | `docs/ROADMAP.md:578` informa `timeout 300 s`. | Confirmar request timeout y startup/liveness probes en Cloud Run. |
| **Concurrencia** | **No versionada.** | Sin registro histórico. | Confirmar `containerConcurrency` real en Cloud Run. |
| **Instancias mín. / máx.** | **No versionadas.** El código de caché/locks locales (`api/cache_control.py:5`, `AUDIT.md:93`) requiere explícitamente **`maxScale=1`**. | `docs/ROADMAP.md:578` informa `maxScale=1`; `minScale` sin registro. | Confirmar `minScale` y `maxScale=1` obligatoriamente antes de promover. |
| **Scheduler** | **Comprobado en repo:** `.github/workflows/keepalive-and-sync.yml` — `0 */6 * * *` (health), `30 4 * * *`, `30 8 * * *`, `30 13 * * *` (`POST /api/v1/sync`), `30 21 * * *` (`POST /api/v1/props/snapshot?mode=saver` + warm board); requiere secrets `BACKEND_URL` y `CRON_API_TOKEN`. Existencia de Cloud Scheduler en GCP: **no verificada**. | `docs/ROADMAP.md:578` informa scheduler GitHub Actions activo y `AUTO_SYNC_ENABLED=false`. | Verificar estado real del workflow en GitHub y confirmar si existe algún job en Cloud Scheduler. |
| **Artifact Registry** | **No versionado.** Ningún workflow publica ni referencia repositorios `pkg.dev` o `ghcr.io` del proyecto. | Sin registro histórico. | Verificar si ya existe repositorio Docker en Artifact Registry o elegir destino durable (sección 4). |
| **Frontend Vercel** | **Comprobado en repo:** `frontend/vercel.json` (deshabilita preview en `fix/pwa-api-contract`, `Cache-Control: public, max-age=0, must-revalidate` en `/sw.js` y `/manifest.webmanifest`, rewrite SPA `/(.*) -> /index.html`) y `frontend/vite.config.ts` (`registerType: "prompt"`, `clientsClaim: true`, `/api/*` `NetworkOnly`). Dominio, rama conectada, Root Directory y `VITE_API_BASE_URL` en producción: **no verificados**. | `docs/ROADMAP.md:54` informa despliegue previo del hotfix de combinadas. | Verificar proyecto, rama, Root Directory (`frontend`) y `VITE_API_BASE_URL` en Vercel. |
| **Almacenamiento HF** | **Comprobado en código:** `StorageManager` (`data/storage.py` + `data/preservation.py`) publica atómicamente `data/warehouse/nba.duckdb` + `nba.duckdb.manifest.json` con CAS (`parent_commit`), validación `F-STORE-007` y recuperación local. Defaults en `config.py:162-172`: `storage_write_enabled=True`, `storage_require_remote_durability=True`, `storage_allow_empty_bootstrap=False`, `storage_auto_persist_migrations=True`, **`storage_require_manifest=False`**, **`auto_sync_enabled=True`**, `storage_sync_budget_seconds=60.0`. Nombre real del Dataset, tamaño actual y último commit: **no verificados**. | `docs/ROADMAP.md:88,578` informa `STORAGE_REQUIRE_MANIFEST=true`, `AUTO_SYNC_ENABLED=false`, DuckDB ~16 MB y commit `7e6540d7` al cierre de 0.4. | Verificar variables efectivas en Cloud Run (asegurar `STORAGE_REQUIRE_MANIFEST=true` y `AUTO_SYNC_ENABLED=false`), tamaño real actual del `.duckdb` y conteo actual de filas en HF. |

**Herramientas comprobadas en la estación local Windows (sin invocar producción):**
- Instaladas: `uv`, `node`, `npm`, `git`, `gh` *(sin autenticar localmente según `HANDOFF.md`)*, `python`.
- No instaladas en esta máquina: `gcloud`, `docker`, `skopeo`, `mkcert`, `vercel`.

### 1.2 Comandos de consulta de solo lectura para que ejecute o autorice el propietario

> Todos los comandos siguientes son estrictamente de **solo lectura** (no crean recursos, no modifican tráfico, no escriben en HF ni consumen APIs pagas).

```bash
# 1) GCP / Cloud Run / Cloud Scheduler / Artifact Registry (requiere gcloud autenticado)
gcloud config list --format="yaml(core.project,run.region)"
gcloud run services list --platform=managed --format="table(metadata.name,region,status.url,status.latestReadyRevisionName)"
gcloud run services describe nba-stats-api --region=us-central1 \
  --format="yaml(spec.template.metadata.annotations,spec.template.spec.containerConcurrency,spec.template.spec.timeoutSeconds,spec.template.spec.containers[0].image,spec.template.spec.containers[0].resources,spec.template.spec.containers[0].startupProbe,status.traffic,status.latestReadyRevisionName)"
# Nota: NO imprimir valores de secretos; listar solo nombres de env/secretRefs:
gcloud run services describe nba-stats-api --region=us-central1 \
  --format="table(spec.template.spec.containers[0].env[].name)"
gcloud scheduler jobs list --location=us-central1
gcloud artifacts repositories list --format="table(name,format,location,mode)"

# 2) GitHub Actions scheduler y nombres de secrets (no expone valores)
gh workflow view keepalive-and-sync.yml
gh run list --workflow=keepalive-and-sync.yml --limit 5
gh secret list

# 3) Vercel (solo lectura, desde directorio frontend/ o con --scope)
vercel projects ls
vercel env ls production

# 4) Hugging Face Dataset (solo lectura: último commit y tamaño actual de nba.duckdb + manifiesto)
uv run --no-sync python -c "
import os
from huggingface_hub import HfApi
api = HfApi(token=os.environ['HF_TOKEN'])
repo = os.environ['HF_DATASET_REPO']
info = api.repo_info(repo_id=repo, repo_type='dataset', files_metadata=True)
print('HEAD SHA:', info.sha)
for s in info.siblings:
    if 'nba.duckdb' in s.rfilename:
        print(s.rfilename, s.size, s.lfs)
"
```

---

## 2. Evaluación de capacidad frente al benchmark sintético final (`b57dd7e`)

### 2.1 Datos comprobados del benchmark (`b57dd7e`, dentro de OCI Linux/amd64)

Entorno medido en CI: Ubuntu 24.04 (`7.0.0-1018-aws`), **4 vCPU Intel Xeon 6975P-C**, **16,46 GB RAM**, fake HF en memoria (sin latencia de red), escenario fanout sintético explícito de **49 filas/bundle** (6 jugadores, 12 cuotas OVER/UNDER, 12 market bindings, 96 features variables por snapshot).

| Escenario | Filas reales | Tracemalloc | RSS máximo | DuckDB | Inicialización (`init_lock`) | Publicación simulada (`_sync_lock`) | CPU total | Consultas concurrentes (p95 / max / espera lock) |
|---|---:|---|---:|---:|---:|---:|---:|---|
| Fanout 10k | 10.026 | Sí | 403,35 MB | 22,82 MB | 4,09 s (2,02 s) | 4,27 s (4,26 s) | 13,83 s | 43 (58,7 ms / 119,3 ms / 1,4 ms) |
| Fanout 100k | 99.990 | Sí | 643,42 MB | 35,93 MB | 39,96 s (19,94 s) | 41,94 s (41,90 s) | 135,58 s | 363 (72,8 ms / 218,7 ms / 5,5 ms) |
| Fanout 1M (instrumentado) | 1.000.022 | Sí | 2.896,65 MB | 228,86 MB | 395,07 s (197,72 s) | 408,26 s (407,86 s) | 1.333,18 s | 3.617 (71,1 ms / 810,9 ms / 85,4 ms) |
| **Fanout 1M (sin `tracemalloc`)** | **1.000.022** | **No** | **2.220,06 MB** | **228,86 MB** | **52,30 s (26,21 s)** | **54,26 s (54,22 s)** | **181,66 s** | **484 (84,5 ms / 241,5 ms / 36,2 ms)** |

### 2.2 Comparación estricta contra límites verificados y márgenes de seguridad

**No existen recursos productivos de Cloud Run verificados en el repositorio.** Por lo tanto, la única comparación directa posible hoy es contra los **límites verificados en código y workflows** del propio repositorio:

1. **Presupuesto de sincronización (`storage_sync_budget_seconds = 60.0 s`, comprobado en `src/nba_stats/config.py:171`):**
   - A **1.000.022 filas sin `tracemalloc`**, la publicación simulada en memoria ya consume **54,26 s** (margen restante: **5,74 s** antes de cortar, **sin incluir** latencia ni ancho de banda real de subir ~229 MB a Hugging Face). Con red real, `60 s` tiene riesgo alto de agotarse al acercarse a 1M de filas.
   - A **100k filas** (41,94 s *con* `tracemalloc`, significativamente menor sin `tracemalloc`), `60 s` sigue dentro del rango, pero requiere verificar tamaño actual real y latencia real de subida a HF.
   - **Margen recomendado si el volumen proyectado supera ~250k–500k filas:** fijar explícitamente `STORAGE_SYNC_BUDGET_SECONDS` ≥ **150–180 s** (manteniendo `curl --max-time 300` en `keepalive-and-sync.yml` y timeout HTTP de Cloud Run ≥ **300 s**).
2. **Memoria RAM (RSS máximo 2.220,06 MB ≈ 2,07 GiB a 1M sin `tracemalloc`):**
   - **Nota sobre referencia histórica no verificada (`2 GiB = 2.048 MiB`):** Si producción siguiera en 2 GiB, un warehouse de 1M de filas **excedería la memoria disponible (OOM)** incluso sin `tracemalloc`, sin carga simultánea de modelos LightGBM/SHAP ni tráfico concurrente de usuarios.
   - **Presupuesto necesario según banda de volumen verificada por el propietario** *(no se extrapola cuál es el volumen actual real sin consultar HF)*:
     - **Banda ≤ 100k filas históricas** (RSS sintético 643 MB *con* `tracemalloc`, DuckDB 36 MB): **2 GiB** ofrece margen operativo cómodo (~2,5x–3x sobre RSS sin trazado) siempre que se monitoree el crecimiento.
     - **Banda 100k–1M filas históricas** (RSS sintético **2,07 GiB** sin `tracemalloc`, DuckDB 229 MB): requiere **4 GiB mínimo** (~1,9x margen frente al pico de 1M para absorber modelos LightGBM, tráfico FastAPI y buffers DuckDB sin OOM).
3. **CPU y tiempo de arranque (inicialización 52,30 s, CPU total 181,66 s en 4 vCPU a 1M):**
   - `181,66 s` de CPU sobre ~54 s de tiempo de reloj indica ~3,3 hilos efectivos. En un contenedor de **2 vCPU**, inicialización y publicación podrían alargarse hacia ~80–100 s a 1M de filas.
   - El **startup probe** de Cloud Run debe contemplar `inicialización + descarga HF` (margen ≥ **120 s** si el warehouse crece hacia cientos de miles de filas).
4. **Decisión pendiente del propietario:** Consultar el conteo actual de filas y tamaño de `nba.duckdb` en HF (comando en sección 1.2), confirmar los recursos reales de Cloud Run y aprobar una de dos rutas antes de producción:
   - **Ruta A (si el volumen actual es ≪ 100k filas):** confirmar 2 GiB / 2 vCPU con alerta operativa de tamaño/filas (p. ej. revisar al superar 100k filas o 50 MB) y `STORAGE_SYNC_BUDGET_SECONDS=120`.
   - **Ruta B (si se proyecta crecimiento cercano a 1M en el corto plazo):** aprobar presupuesto **4 GiB / 2–4 vCPU** + `STORAGE_SYNC_BUDGET_SECONDS=180` + timeout ≥300 s (o planificar después de Fase 0 una optimización de `preservation.py` basada en `EXCEPT`/bloques en DuckDB sin relajar `F-STORE-007`).

---

## 3. Recuperación operativa y propuesta de ADR (`DEPLOY-02`)

Se redactó la propuesta formal **[ADR-0002: Mantenimiento Seguro y Corrección Hacia Adelante](../adr/0002-safe-maintenance-forward-fix-recovery.md)** (estado: **Propuesto**, requiere aprobación explícita del propietario).

Puntos clave:
- **`DEPLOY-02` sigue NO-GO / abierto.** El ADR no declara resuelto el rollback activo ni altera los criterios de aceptación sin autorización del propietario.
- Define el procedimiento verificable en 4 fases: (A) pausar `keepalive-and-sync.yml` e inspeccionar `/api/v1/storage/status`, (B) drenar/sincronizar pendientes sobre el mismo escritor sin repetir capturas pagas y pasar a mantenimiento/solo lectura (`STORAGE_WRITE_ENABLED=false`), (C) verificar SHA-256, `applied_migrations` `001`–`007`, `record_counts` y referencias del último HEAD durable en copia aislada (nunca restaurar snapshot antiguo), y (D) construir, ensayar sin tráfico y promover un *forward-fix* por digest con `maxScale=1`.
- Distingue explícitamente qué controles ya están verificados offline (modo solo lectura, arranque fail-closed `RECOVERY_REQUIRED`, recuperación de pendientes con timestamps originales, bloqueo de core divergente, CAS y anti-truncamiento) frente a lo que exige supervisión en ventana real (drenaje de revisiones Cloud Run, pausa del scheduler real y latencia real de HF).

---

## 4. Almacenamiento durable de imágenes OCI (sin publicar ni crear recursos)

Los artefactos de GitHub Actions (`release-linux-amd64-b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`, ID `15762499504`) **expiran el `2027-01-02T19:05:22Z` (retención de 30 días)** y no constituyen almacenamiento durable para auditoría ni futuros rollbacks.

### 4.1 Recomendación de ubicación durable

| Opción | Ventajas | Limitaciones | Recomendación |
|---|---|---|---|
| **Google Artifact Registry (Docker) en el mismo proyecto y región de Cloud Run** *(ej. `us-central1-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api`)* | Nativo para Cloud Run (pull privado directo por `@sha256:...` con Service Account de ejecución, sin tokens externos); baja latencia regional; políticas de retención/limpieza e inmutabilidad de tags nativas; capa gratuita mensual de almacenamiento (0,5 GB). | Requiere proyecto GCP confirmado y habilitar `artifactregistry.googleapis.com`; si se retienen múltiples imágenes (~486 MB comprimidos c/u), el excedente de almacenamiento tiene costo marginal de GCP. | **Ubicación primaria recomendada** si el backend productivo corre en Cloud Run. |
| **GitHub Container Registry privado (`ghcr.io/gonzalo-agostino/nba-stats-api`)** | Integración directa con GitHub y el repositorio, sin credenciales GCP en CI; trazabilidad directa con commits/releases. | Cloud Run no consume directamente imágenes privadas de GHCR sin mirroring/Artifact Registry remoto; requiere configurar permisos de paquete privado. | **Ubicación secundaria / respaldo** (o primaria únicamente si el backend no corre en Cloud Run). |

### 4.2 Procedimiento preparado (ejecutar SOLO tras autorización del propietario)

> **No ejecutado en esta sesión.** Sustituir `<PROJECT_ID>` y `<REGION>` (ej. `us-central1`) por los valores verificados en la sección 1.2.

1. **Creación única del repositorio con tags inmutables y política de retención** *(mantener al menos las últimas 5 imágenes aprobadas / mínimo 180 días)*:
   ```bash
   gcloud artifacts repositories create nba-stats \
     --project="<PROJECT_ID>" \
     --repository-format=docker \
     --location="<REGION>" \
     --immutable-tags \
     --description="NBA Stats approved release OCI images (pinned by digest)"
   ```
   Política de limpieza sugerida (`cleanup-policy.json`, aplicar con `gcloud artifacts repositories set-cleanup-policies`): conservar siempre las últimas 5 versiones (`keepCount: 5`) y no eliminar imágenes con etiqueta `phase-*` o edad `< 180d`.

2. **Permisos mínimos (IAM de menor privilegio):**
   - Service Account de ejecución de Cloud Run: **solo** `roles/artifactregistry.reader` a nivel del repositorio `nba-stats`.
   - Identidad de publicación autorizada (propietario o Workload Identity Federation en workflow manual `workflow_dispatch`): **solo** `roles/artifactregistry.writer` a nivel del repositorio `nba-stats`. Nunca asignar `roles/owner` ni `roles/editor`.

3. **Descarga, verificación de checksums y promoción del candidato `b57dd7e` sin reconstruir:**
   ```bash
   # En máquina/runner con gh autenticado y skopeo (o docker):
   gh run download 47175077371 --name "release-linux-amd64-b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe" --dir ./oci-verify
   cd oci-verify

   # Verificar SHA de código, checksum del archivo .oci.tar y digest OCI esperado:
   cat source-sha.txt
   # Esperado: b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe
   sha256sum -c archive.sha256
   # Esperado: 6f70f571410899f9371140f2c3baf81568f507070f1a5e0631b08746240df2fe  release-evidence/candidate.oci.tar
   # (ajustar ruta relativa si se ejecuta dentro de oci-verify/)

   # Copiar preservando el manifiesto OCI exacto (requiere gcloud auth configure-docker <REGION>-docker.pkg.dev):
   skopeo copy \
     oci-archive:candidate.oci.tar \
     docker://<REGION>-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api:phase-0-rc-b57dd7e

   # Confirmar que el digest remoto coincide exactamente con build.json:
   gcloud artifacts docker images describe \
     "<REGION>-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api:phase-0-rc-b57dd7e" \
     --format="value(image_summary.digest)"
   # Esperado: sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301
   ```

4. **Recuperación inmutable por digest desde cualquier máquina autorizada:**
   ```bash
   # Desplegar/recuperar siempre por digest, nunca solo por etiqueta mutable:
   IMAGE_REF="<REGION>-docker.pkg.dev/<PROJECT_ID>/nba-stats/nba-stats-api@sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301"
   docker pull "$IMAGE_REF"
   docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE_REF"
   ```

---

## 5. Guía rápida paso a paso — PWA física desde Windows + teléfono

Reutiliza íntegramente `scripts/release/pwa_lab.py` y el protocolo detallado en [`2026-12-03-pwa-physical-protocol.md`](2026-12-03-pwa-physical-protocol.md). **No requiere credenciales productivas, APIs pagas ni HF real.**

### Paso 1 — Prerrequisito en esta PC Windows (`mkcert` no está instalado aún)

En una terminal **PowerShell** en la raíz del repo (`release/phase-0-final` @ `b57dd7e`):

```powershell
# 1) Instalar mkcert (solo una vez) y reabrir PowerShell si PATH no se actualizó:
winget install --id FiloSottile.mkcert -e

# 2) Confirmar IP LAN de esta PC en tu Wi-Fi local (anotar la IPv4, ej. 192.168.1.50):
Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet' -and $_.IPAddress -notlike '169.254.*' } | Select-Object InterfaceAlias, IPAddress
```

### Paso 2 — Preparar los dos builds reales (`old` y `new`) y certificados HTTPS LAN

```powershell
# Reemplazá 192.168.1.50 por la IP real del Paso 1:
$LAN_IP = "192.168.1.50"

# Construir builds reales old (893237e) y new (HEAD) + bases DuckDB sintéticas aisladas en reports/pwa-lab/:
uv run --no-sync python scripts/release/pwa_lab.py prepare

# Instalar CA de laboratorio en Windows y emitir certificado confiable para localhost + IP LAN:
mkcert -install
mkcert -cert-file reports/pwa-lab/lab.pem -key-file reports/pwa-lab/lab-key.pem localhost 127.0.0.1 $LAN_IP

# Ubicar el archivo PÚBLICO rootCA.pem (NUNCA compartir rootCA-key.pem ni lab-key.pem):
$CAROOT = mkcert -CAROOT
Get-Item "$CAROOT\rootCA.pem"
```

### Paso 3 — Confiar `rootCA.pem` en el teléfono y abrir puerto LAN 8443

1. Transferir **únicamente `rootCA.pem`** al teléfono (cable USB, AirDrop o transferencia local; nunca nube pública ni `rootCA-key.pem`):
   - **Android:** Ajustes → Seguridad / Privacidad → Credenciales / Instalar certificado → Certificado de CA → elegir `rootCA.pem`.
   - **iOS:** Abrir `rootCA.pem` → instalar perfil en Ajustes → activar confianza completa en Ajustes → General → Información → Ajustes de confianza de certificados.
2. En PowerShell **como Administrador**, abrir temporalmente TCP `8443` **solo en perfil de red Privada**:
   ```powershell
   New-NetFirewallRule -DisplayName "NBA Stats PWA Lab 8443" -Direction Inbound -Protocol TCP -LocalPort 8443 -Profile Private -Action Allow
   ```

### Paso 4 — Iniciar el servidor HTTPS de laboratorio y probar en PC + teléfono

En PowerShell normal (dejar abierta durante toda la prueba):

```powershell
$LAN_IP = "192.168.1.50"
uv run --no-sync python scripts/release/pwa_lab.py serve --bind $LAN_IP --cert reports/pwa-lab/lab.pem --key reports/pwa-lab/lab-key.pem
```

En Windows (Chrome/Edge) y en el teléfono (Android Chrome / iOS Safari), conectado al **mismo Wi-Fi**:
1. Abrir `https://<TU_IP_LAN>:8443` y confirmar candado HTTPS sin advertencias.
2. **Instalar la PWA** (icono Instalar en Windows; menú → Instalar app en Android; Compartir → Añadir a pantalla de inicio en iOS) y abrirla desde el icono en modo *standalone*.
3. Iniciar sesión con la contraseña sintética de laboratorio: **`synthetic-lab-only`**.
4. Desde una **segunda PowerShell**, alternar versiones sin cambiar URL ni puerto editando `reports/pwa-lab/state.json`:
   ```powershell
   # Escenario 1 (backend primero):
   '{"frontend":"old","backend":"old","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
   # Instalar + login + enviar a background -> cambiar a old/new -> volver a foreground -> probar Combinada (debe dar 409 controlado):
   '{"frontend":"old","backend":"new","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
   # Luego actualizar a new/new y verificar recarga / aviso de nueva versión:
   '{"frontend":"new","backend":"new","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json

   # Escenario 2 (frontend primero): reinstalar/limpiar en old/old -> pasar a new/old -> luego new/new:
   '{"frontend":"new","backend":"old","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json

   # Prueba HTTP 422 (error de elegibilidad visible, botón recuperable, sin falso guardado):
   '{"frontend":"new","backend":"new","save_mode":"422"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
   ```
5. Ejecutar y registrar la matriz completa de 9 casos en [`2026-12-03-pwa-physical-protocol.md`](2026-12-03-pwa-physical-protocol.md#L44-L66): instalación standalone, sesión y recarga, background/foreground (30 s y 5 min), offline (modo avión), recuperación tras reconexión, HTTP 409, HTTP 422, reintento (`Idempotency-Key`) y actualización sin bucles.

### Paso 5 — Cierre y limpieza obligatoria al finalizar

```powershell
# 1) Detener pwa_lab.py con Ctrl+C.
# 2) Eliminar la regla temporal de firewall (PowerShell como Administrador):
Remove-NetFirewallRule -DisplayName "NBA Stats PWA Lab 8443"
# 3) Eliminar la CA de laboratorio de los teléfonos (Ajustes) y opcionalmente de Windows (mkcert -uninstall).
```

---

## 6. Resumen de decisiones pendientes del propietario y bloqueantes

| # | Decisión / Acción pendiente | Tipo | Estado actual |
|---|---|---|---|
| 1 | Ejecutar comandos de solo lectura (sección 1.2) y confirmar proyecto GCP, región, servicio Cloud Run, recursos, timeout, concurrencia, `min/maxScale`, Vercel y tamaño/filas actuales en HF | Inventario operativo | **Pendiente** |
| 2 | Confirmar presupuesto de recursos Cloud Run y `STORAGE_SYNC_BUDGET_SECONDS` en función del volumen real actual vs benchmark 1M (`2.220,06 MB` RSS, `54,26 s` publicación simulada) | Capacidad / SLO | **Pendiente** |
| 3 | Revisar y decidir sobre **[ADR-0002](../adr/0002-safe-maintenance-forward-fix-recovery.md)** (aceptación temporal de mantenimiento seguro + *forward-fix* vs exigir segundo binario compatible antes de producción) | Bloqueante `DEPLOY-02` | **NO-GO (abierto)** |
| 4 | Autorizar registro OCI durable (recomendado: Artifact Registry en proyecto/región de Cloud Run; opcional respaldo GHCR) y retención de imágenes antes de que expire el artifact temporal el `2027-01-02` | Persistencia OCI | **Pendiente** |
| 5 | Ejecutar pruebas físicas PWA en Android, iOS y Windows (sección 5) y adjuntar evidencias sanitizadas | Validación manual `DEPLOY-01` | **Pendiente** |
| 6 | Aprobación explícita de merge a `main` y ventana controlada de despliegue *(solo tras resolver 1–5)* | Promoción | **Bloqueado / NO-GO** |
