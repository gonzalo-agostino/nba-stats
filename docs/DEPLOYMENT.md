# Guía de Despliegue, Persistencia, Artefactos y Rollback

> **Restricción permanente:** Ningún agente puede ejecutar despliegues a producción, escribir en Hugging Face real ni hacer merge a `main` sin autorización explícita del propietario del repositorio.

## 1. Arquitectura de despliegue

- **Backend (FastAPI + DuckDB + LightGBM):** Contenedor Docker (`Dockerfile`, Python 3.12-slim, usuario no-root `user`, `PORT=8080` / `app_port: 7860` en HF Spaces) desplegable en Hugging Face Spaces mediante `scripts/deploy_hf_space.py`.
- **Persistencia remota:** Dataset privado de Hugging Face (`HF_DATASET_REPO`) con publicación atómica de `data/warehouse/nba.duckdb` y `data/warehouse/nba.duckdb.manifest.json` administrada por `StorageManager`.
- **Frontend (React 19 + Vite PWA):** Desplegable en Vercel con Root Directory `frontend` (`frontend/vercel.json`) y variable `VITE_API_BASE_URL`.
- **Automatización (GitHub Actions):**
  - CI: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (ejecuta en PRs a `main` y pushes a `main`, `fix/**`, `feat/**`).
  - Keep-Alive, Auto-Sync & Daily Prop Snapshots: [`.github/workflows/keepalive-and-sync.yml`](../.github/workflows/keepalive-and-sync.yml) (requiere secrets `BACKEND_URL` y `CRON_API_TOKEN` en GitHub).

## 2. Variables de entorno y secretos (nunca versionar valores reales)

Ver plantilla sin secretos en [`.env.example`](../.env.example). Variables críticas en producción:

- `HF_DATASET_REPO`, `HF_TOKEN` (Dataset privado de persistencia).
- `THE_ODDS_API_KEY` (captura de líneas reales en `/api/v1/props/snapshot`).
- `CRON_API_TOKEN` (autenticación de endpoints administrativos/cron).
- `CORS_ORIGINS` (orígenes autorizados del frontend).
- `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `VERTEX_MODEL_NAME` (opcional, solo AI Copilot).

## 3. Procedimiento de despliegue autorizado (solo cuando el propietario lo apruebe)

### Pre-checks obligatorios (en local / CI)

1. Confirmar que el commit candidato está en GitHub y con CI verde en `.github/workflows/ci.yml`.
2. Verificar migraciones sobre una **copia aislada local** de `nba.duckdb` (nunca sobre el archivo productivo directo):
   ```bash
   uv run python scripts/verify_migration.py /ruta/a/copia_aislada_nba.duckdb
   ```
   Debe devolver código de salida `0` (`PASS: Migration preserved 100% of historical picks, parlays, legs, and checksums.`) y confirmar `applied_second_run: []`.
3. Si hay cambios en el contrato API/PWA, ejecutar la matriz reproducible documentada en [`scripts/browser-contract.md`](../scripts/browser-contract.md):
   ```bash
   uv run --no-sync python scripts/check_browser_contract.py
   ```
4. Verificar `git status` limpio (sin `.env`, sin `nba.duckdb`, sin archivos temporales).

### Despliegue Backend (HF Spaces) y Frontend (Vercel)

- **Backend:** Ejecutar únicamente con autorización explícita:
  ```bash
  uv run python scripts/deploy_hf_space.py <usuario/nombre-space>
  ```
- **Frontend:** Despliegue conectado a Vercel sobre `main` (Root Directory `frontend`).
- **Verificación post-despliegue:** Comprobar `GET /api/v1/health` y estado de persistencia (`CLEAN`/`SYNCED`, sin `RECOVERY_REQUIRED` ni `CONFLICT`).

## 4. Recuperación y verificación de artefactos desde otra computadora

Para reproducir el entorno y verificar artefactos en cualquier computadora nueva:

1. **Código fuente y dependencias bloqueadas:**
   ```bash
   git clone https://github.com/gonzalo-agostino/nba-stats.git
   cd nba-stats
   git checkout <rama-o-SHA>
   uv sync --locked --python 3.12
   npm --prefix frontend ci
   ```
2. **Validación offline completa (sin credenciales ni red externa):**
   ```bash
   uv run pytest -v
   npx --prefix frontend tsc --noEmit
   npm --prefix frontend run build
   ```
   *(En Windows PowerShell con ExecutionPolicy restringida, usar `npx.cmd` y `npm.cmd`.)*
3. **Imágenes OCI (política de registro y digest):**
   - Cuando se publiquen imágenes OCI del backend, deben publicarse únicamente en un registro autorizado (por ejemplo GHCR del propietario) e identificarse de forma inmutable por digest:
     `docker pull <registro>/<repo>@sha256:<digest>`
   - Verificar siempre el digest recibido antes de promover a un entorno. *(Nota: a la fecha de esta versión, el repositorio no tiene workflow de publicación automática de imágenes OCI; el `Dockerfile` se construye en local o en HF Spaces.)*
4. **Snapshot DuckDB y Manifiesto en HF Dataset:**
   - Al descargar `data/warehouse/nba.duckdb` y `data/warehouse/nba.duckdb.manifest.json`, verificar siempre que el SHA-256 local coincida con el campo `sha256` del manifiesto y que los conteos de `record_counts` coincidan con la base descargada.
   - `StorageManager` realiza esta verificación automáticamente al arrancar (`compute_file_sha256` + validación de esquema y tablas requeridas).

## 5. Procedimiento de rollback seguro

> **Regla:** No publicar artefactos de rollback ni sobrescribir el Dataset remoto sin verificar su integridad y contar con autorización explícita.

1. **Compatibilidad hacia atrás de migraciones:** Las migraciones `001` a `007` son estrictamente aditivas (no borran ni renombran tablas/columnas previas). Por ello, una versión anterior del backend puede leer tablas core si no exige exactamente el mismo manifiesto, **pero** `StorageManager` detecta escritores obsoletos que no actualicen el manifiesto (`test_43_rollback_old_writer_without_manifest_update_detected`).
2. **Rollback de código (Backend / Frontend):**
   - Revertir el Space o el despliegue de Vercel al commit/digest previamente verificado.
   - Si el backend anterior no soporta tablas o manifiestos más recientes, habilitar primero modo de solo lectura / desactivar escrituras antes de restaurar tráfico.
3. **Rollback de datos (HF Dataset):**
   - Identificar el commit histórico del Dataset en Hugging Face cuyo `nba.duckdb` y `nba.duckdb.manifest.json` coincidan en SHA-256 y `applied_migrations`.
   - Descargar ambos archivos a un directorio aislado, verificar SHA-256, abrir con DuckDB en modo solo lectura y validar conteos de `tracked_picks`, `tracked_parlays`, `grading_audit_log`, `odds_observations`, `injury_captures`, `prediction_runs`, `prediction_snapshots` y `paper_trading_exclusions`.
   - Solo tras verificación íntegra y autorización explícita del propietario, restaurar el par `nba.duckdb` + `nba.duckdb.manifest.json` en el Dataset.

## F-STORE-007 ? Requisitos de recuperaci?n y rollback

Antes de promover: ejecutar suite y gate scripts/release/test_recovery.py sobre candidato con data/preservation.py integrado. Verificar claves y contenido, adem?s de checksum/tama?o/conteos. Un snapshot con p?rdida hist?rica entra RECOVERY_REQUIRED sin cambiar el head remoto. No forzar publicaci?n ni volver a escritor anterior que solo compare conteos.

Si startup detecta core local divergente, conserva el archivo local y bloquea restauraci?n: preservar copias local/remota, reconciliar manualmente por referencias y auditor?as y repetir validaci?n. Los historiales repo-scoped pendientes siguen recuper?ndose autom?ticamente sin inventar timestamps. No eliminar idempotencia: todav?a no existe TTL. Borrado leg?timo de combinadas produce recibo DELETE_PARLAY en la misma transacci?n.

Las instrucciones hist?ricas de restauraci?n de un snapshot antiguo no autorizan sobrescribir el head durable con p?rdida de registros posteriores. Rollback debe preservar 001..007 y toda informaci?n posterior, y usar binario compatible con estas pol?ticas. No hay GO por esta correcci?n aislada: repetir Etapa F con Quality Gates integrados y autorizaci?n operativa. [Informe](reports/2026-12-03-storage-history-preservation.md).


## Integraci?n final Fase 0 (2026-12-03)

Rama `release/phase-0-final`: merges storage ? quality gates ? release, sin conflictos. Estado: integrada en rama, validaci?n conjunta en curso; NO-GO t?cnico/producci?n por evidencias pendientes. QG-01/F-STORE-007 preservados; OPS-01/DEPLOY-01/DEPLOY-02 requieren cierre. Ver [informe de integraci?n](reports/2026-12-03-phase-0-final-integration.md) para resultados, l?mites, recuperaci?n y protocolo manual. No implica merge, despliegue ni cierre operativo.


## Cierre de evidencias pendientes de Fase 0

Base `4200904`, rama `release/phase-0-final`, Draft PR #8. Candidato de código y OCI verificado en `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` (CI [47175077407](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077407) y OCI [47175077371](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371), digest `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`, artifact `15762499504` con expiración `2027-01-02T19:05:22Z`). Ver [informe y matriz](reports/2026-12-03-phase-0-evidence-closure.md), [protocolo físico](reports/2026-12-03-pwa-physical-protocol.md), [inventario operativo](reports/2026-12-03-phase-0-operational-inventory.md) (**actualizado en vivo solo lectura 2026-12-03:** Cloud Run `nba-stats-api-00028-lob` en `project-ef97d99c-fa46-42c1-80d`/`us-central1` con `2 vCPU / 2 GiB`, `minScale=0`, `maxScale=1`; Artifact Registry `cloud-run-source-deploy` con 20 imágenes / 4,43 GiB; Cloud Scheduler deshabilitado; HF `gonzalo-agostino/nba-stats-data` @ `5d443e40`, `18,36 MB`, migraciones `001`/`002`, SHA-256 verificado), [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md) (**Aceptado temporalmente y condicionado** el 2026-12-03) y script reproducible [`scripts/rehearse_adr0002_recovery.py`](../scripts/rehearse_adr0002_recovery.py). DEPLOY-02 sigue NO-GO / deuda operativa abierta. Pendiente del propietario: verificación puntual en Vercel Web UI + `keepalive-and-sync.yml` en GitHub Web, pruebas físicas PWA y autorización explícita de Artifact Registry/merge/despliegue. No se cierra Fase 0, no hubo merge ni despliegue. Este estado amplía, sin borrar, los hallazgos y evidencias históricos.
