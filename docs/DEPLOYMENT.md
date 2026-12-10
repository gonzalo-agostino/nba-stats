# Guía de Despliegue, Persistencia, Artefactos y Rollback

## Flujo habitual

Desarrollo → tests → commit → push → integración → despliegue → pruebas en [producción](https://nba-stats-blond-phi.vercel.app/). Las validaciones locales y de CI se eligen según el riesgo. Para cambios en base de datos, seguridad o persistencia, conservar las pruebas de regresión pertinentes y los controles de integridad. El push a una rama de trabajo puede generar un preview automático. Solo las operaciones productivas, el merge y la publicación de imágenes requieren autorización final. Los controles de infraestructura nuevos requieren un riesgo concreto y demostrado.

## Despliegue del fix de cierre operativo desde Cloud Shell

Tras la autorización y el merge, validar el SHA integrado con CI y Release Validation. Mantener el scheduler pausado y aplicar el drenaje de [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md). Antes de retirar el escritor, comprobar generaciones iguales, cero pendientes y el último HEAD de HF verificado. Durante el ensayo de solo lectura, confirmar cero cambios en ese HEAD y cero instancias escritoras salientes antes de habilitar al nuevo escritor.

```bash
project=project-ef97d99c-fa46-42c1-80d
region=us-central1
service=nba-stats-api
image="$region-docker.pkg.dev/$project/cloud-run-source-deploy/$service"
gcloud run services describe "$service" --project "$project" --region "$region" \
  --format='value(status.traffic)'
gh workflow run release-validation.yml --ref main -R gonzalo-agostino/nba-stats
```

Descargar el OCI de la ejecución verde de ese SHA y verificar `source-sha.txt`, `archive.sha256` y el digest de `build.json` como en la ventana de Fase 0. Publicar con `skopeo copy --preserve-digests` en el repositorio autorizado y confirmar el digest remoto. Fijar `digest` al valor verificado y ejecutar el ensayo bajo la ventana autorizada.

```bash
gcloud run deploy "$service" --project "$project" --region "$region" \
  --image "$image@$digest" --no-traffic --tag phase01-check \
  --cpu 2 --memory 2Gi --min-instances 0 --max-instances 1 \
  --concurrency 80 --timeout 300 \
  --update-env-vars 'STORAGE_WRITE_ENABLED=false,STORAGE_AUTO_PERSIST_MIGRATIONS=false,AUTO_SYNC_ENABLED=false,STORAGE_REQUIRE_MANIFEST=true,STORAGE_REQUIRE_REMOTE_DURABILITY=true,STORAGE_ALLOW_EMPTY_BOOTSTRAP=false,STORAGE_SYNC_BUDGET_SECONDS=120'
```

Comprobar salud, `storage/status`, el mismo HEAD y las lecturas autenticadas en la revisión de ensayo. Con el escritor anterior drenado y retirado de acuerdo con ADR-0002, preparar la revisión escritora con el mismo digest y configuración.

```bash
gcloud run deploy "$service" --project "$project" --region "$region" \
  --image "$image@$digest" --no-traffic \
  --update-env-vars 'STORAGE_WRITE_ENABLED=true'
writer=$(gcloud run services describe "$service" --project "$project" --region "$region" \
  --format='value(status.latestReadyRevisionName)')
gcloud run services update-traffic "$service" --project "$project" --region "$region" \
  --to-revisions "$writer=100"
```

Verificar el digest y el 100% de tráfico en la nueva revisión, reabrir el acceso de la ventana, y confirmar salud y almacenamiento en la URL productiva. Antes del primer tipoff, ejecutar la captura gratuita de Sombra autorizada. Exigir equipos elegibles, filas comparables y `persistence.durable=true` con HEAD verificable en HF. Tras los partidos, correr sync y comprobar que `models/shadow/grade` devuelve filas evaluables y métricas emparejadas. Activar `keepalive-and-sync.yml` únicamente con autorización separada y vigilar la primera ejecución prepartido y la primera postpartido.

## Ventana controlada de Fase 0 — plan para autorización

**Decisión del propietario.** La evidencia automatizada PWA permite avanzar al despliegue. La validación funcional y física se hace después, desde Vercel, sin laboratorio local, mkcert ni cambios de firewall. El propietario acepta el riesgo de detectar en producción diferencias de instalación, actualización, sesión, segundo plano y reconexión. El rollback activo se mantiene como deuda `DEPLOY-02`, fuera de los requisitos para autorizar el lanzamiento.

**Antes de pedir el GO definitivo**

1. Con acceso de solo lectura a HF, fijar el HEAD durable actual de `gonzalo-agostino/nba-stats-data`. Descargar el DuckDB y su manifiesto de ese mismo SHA a un directorio privado fuera de Git y del warehouse de trabajo. Verificar tamaño, SHA-256, migraciones y conteos del manifiesto. Ejecutar `uv run --no-sync python scripts/release/verify_production_snapshot.py <backup.duckdb> <manifest.json>`. Sobre una copia desechable aplica las migraciones pendientes de 003–007 y repite el runner para comprobar idempotencia. Compara por contenido y multiplicidad todas las filas de las tablas originales en ambos sentidos, incluyendo estados, resultados, legs, auditorías e idempotencia. Comprueba las referencias del esquema final. Si el HEAD cambia, repetir contra el nuevo par antes del corte. Publicar solo SHA, tamaños, conteos agregados y resultado.
2. Validar el ZIP de Actions, `source-sha.txt`, `archive.sha256`, `build.json` y manifiesto OCI de `candidate.oci.tar`. Candidato `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`, digest aprobado `sha256:43a084cb08c90cfb627d7afa589c7cd681c013a1205f0df66bc4312c58312301`. Confirmar permisos del repositorio existente y copia con `skopeo copy --preserve-digests` únicamente durante la ventana autorizada. Verificar entonces el digest remoto antes de usarlo en Cloud Run. [Artefacto 15762499504](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47175077371/artifacts/15762499504).
3. Confirmar en Vercel que Production sigue `main`, Root Directory es `frontend` y `VITE_API_BASE_URL` apunta al servicio Cloud Run esperado. Coordinar el despliegue automático de Production con el momento del merge. Fijar el SHA a fusionar y verificar que `src/`, `frontend/`, lockfiles y Dockerfile corresponden al candidato probado.

**Verificación OCI de escritorio.** Se descargó completo el artefacto de 969.404.237 bytes. El SHA-256 del ZIP coincide con Actions (`a48a9e477c0d1ae4aec5a3f89a972e50076c602b347c0295a0acb9ab7e2a5824`) y el de `candidate.oci.tar` coincide con `archive.sha256` (`6f70f571410899f9371140f2c3baf81568f507070f1a5e0631b08746240df2fe`). Se verificaron el SHA fuente, el digest de `build.json`, el manifiesto OCI aprobado, la plataforma Linux/amd64 y el tamaño y SHA-256 de los 15 blobs referenciados, incluidas la configuración y las capas. Se conservan el ZIP y el tar verificados fuera de Git. La publicación en Artifact Registry queda pendiente de autorización.

**Backup y ensayo con datos reales.** El HEAD de HF era `5d443e407a293fc98a3240d4d9bc04bea6034d13` antes y después del ensayo. El DuckDB de 18.362.368 bytes coincidió con el SHA-256 del manifiesto, `0f52cd3de25e0671f3706139fd6488a2fcc3d781cdac996e80c0c4b9737e6b73`, y conservó ese hash después del ensayo. El script aplicó exactamente 003–007 sobre una copia desechable del esquema 002. La segunda ejecución aplicó cero migraciones. Pasaron las referencias y la comparación exacta de las 14 tablas originales, incluidas 740 picks (388 WIN, 288 LOSS, 35 PENDING y 29 VOID), 88 auditorías, 60.073 logs de jugadores y 5.564 de equipos. La comprobación solo leyó HF.

**Secuencia de la ventana (requiere autorización explícita)**

1. Publicar el OCI verificado en `us-central1-docker.pkg.dev/project-ef97d99c-fa46-42c1-80d/cloud-run-source-deploy/nba-stats-api:phase-0-b57dd7e` y comprobar el digest. Conservar 2 vCPU, 2 GiB, `minScale=0`, `maxScale=1` y el presupuesto de sync efectivo de 60 s. Evaluar 120 s aparte si las mediciones muestran que hace falta.
2. Pausar automatizaciones, comprobar que no haya ejecuciones en curso y bloquear el ingreso de nuevas mutaciones. Drenar el escritor actual **antes de cambiarlo**. Exigir ausencia de pendientes, igualdad de generaciones y confirmar el HEAD durable. Si hubo escrituras desde el ensayo, verificar y ensayar sobre el nuevo HEAD. Ante conflicto, divergencia, pendientes que no drenan o fallo de verificación, detener el corte y preservar los estados.
3. Ensayar la revisión por digest sin tráfico público. Mantener `STORAGE_WRITE_ENABLED=false`, `STORAGE_AUTO_PERSIST_MIGRATIONS=false`, `AUTO_SYNC_ENABLED=false`, `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_REQUIRE_REMOTE_DURABILITY=true` y bootstrap vacío deshabilitado. Validar salud, estado de almacenamiento, lectura de históricos, el HEAD esperado y cero cambios en HF. Comprobar que ninguna instancia escritora saliente pueda recibir escrituras antes de habilitar la nueva.
4. Con la entrada de mutaciones aún cerrada, habilitar al único escritor nuevo y publicar la migración bajo CAS contra el HEAD drenado. Verificar el nuevo snapshot durable con manifiesto y esquema 001–007, y comparar los históricos antes de abrir mutaciones. Revisar salud, estado y errores en Cloud Run. Autorizar el merge a `main` cuando el backend esté listo para el cliente nuevo y coordinar el despliegue de Vercel al SHA aprobado. Confirmar el despliegue activo, CORS, sesión y rutas principales. Reabrir mutaciones cuando ambos servicios pasen los controles. El scheduler queda pausado hasta una decisión explícita posterior.
5. Validar desde [Vercel](https://nba-stats-blond-phi.vercel.app/) en el navegador habitual y los dispositivos disponibles. Abrir la versión desplegada, iniciar sesión, consultar históricos y resultados, recargar y comprobar la sesión. Instalar o abrir la PWA, comprobar modo standalone, actualización del service worker al actualizar o reabrir, segundo plano y reconexión con navegación de solo lectura. Verificar salud y ausencia de nuevos errores relevantes. Mantener los casos de inyección de errores, compatibilidad entre versiones y reintentos con escritura en la evidencia automatizada. Registrar fecha, SHA, dispositivo y resultado breve. Una regresión que afecte datos, seguridad o uso normal suspende el cierre operativo y se corrige con ADR-0002 cuando corresponda.

**Contingencia.** Rige [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md). Bloquear mutaciones, drenar antes de retirar al escritor, conservar el último HEAD durable y corregir hacia adelante. Tras avanzar el esquema durable, queda prohibido reactivar un escritor anterior incompatible o reemplazar el HEAD por uno histórico. `DEPLOY-02` sigue abierto. Fase 1 permanece pendiente de la aceptación operativa.

### Resultado de la ventana del 2026-12-04 (ART)

**Aceptación posterior.** El propietario cerró Fase 0. Se integró el PR #9 en `098561b`, limitado a un fixture y documentación. [CI de main](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47257970298) pasó 290 tests. Vercel registró despliegue automático exitoso del merge y Cloud Run conserva el OCI y la revisión ya desplegados. `DEPLOY-02` queda como deuda aceptada. El propietario validará físicamente la PWA desde Vercel. El scheduler quedó como incidencia operativa: `disabled_manually`, cero ejecuciones, causa inicial indeterminada. Verificar comportamiento con proveedores simulados y recibir autorización antes de reactivarlo o ejecutar tareas pagas.

- **Imagen y corte.** Se publicó `nba-stats-api:phase-0-b57dd7e` en `cloud-run-source-deploy` y se verificó remotamente el digest aprobado. Se pausó el scheduler GitHub y se retiró temporalmente el binding público de invocación existente en Cloud Run. Las dos URLs del servicio devolvieron 403. El escritor `nba-stats-api-00028-lob` quedó `CLEAN`, generaciones 0/0, en el HEAD ensayado `5d443e4`. `nba-stats-api-p0-ro-b57dd7e` aplicó 003–007 localmente, sin escribir en HF. Después del cambio de tráfico a solo lectura, Cloud Run marcó al saliente `Retired` y Monitoring registró cero instancias activas e inactivas a las 02:58 UTC.
- **Producción.** La revisión `nba-stats-api-p0-rw-b57dd7e` sirve el 100 % por el digest aprobado. Quedaron 2 vCPU, 2 GiB, mínimos 0, máximos 1 en el servicio y en la revisión, concurrencia 80, timeout 300 s y `STORAGE_SYNC_BUDGET_SECONDS=120`, con manifiesto y durabilidad requeridos, arranque vacío y sync automático deshabilitados. [PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8) se integró en `0dfaac124db5ef3dc9e3b91764fd39f4892fd9cd`. Vercel desplegó ese commit y sirvió `/assets/index-B82mNHPS.js` antes de reabrir el binding. [Despliegue de Vercel](https://vercel.com/elgunzas-projects/nba-stats/7P29p3AqQ9D22ECfvM1re3i6Z4D7).
- **Durabilidad e integridad.** El primer snapshot migrado fue `b7c5d2e34fcfb54d59f21866138d512deef467cc`. El último snapshot verificado después de persistir los historiales generados durante el arranque y los checks fue `e10c075614d58e5be6da9f7b1fc81a2b14093f3c`, 21.508.096 bytes, SHA-256 `bc0698cbead02d7d343fe09242a05cf8bb22005ed2c56a0ec89af26bb51d9ff0`. Contiene 001–007, pasó las validaciones de manifiesto, referencias y paridad exacta de las filas de las 14 tablas originales. Se preservaron los 740 picks con sus resultados y las 88 auditorías. Escritor `SYNCED`, generaciones 10/10, sin pendientes.
- **Smoke y métricas.** Diez comprobaciones de API pasaron, incluidas salud, autenticación (401 sin sesión y 200 autenticado), Props Board (314 props), predicción, Paper Trading y combinadas (409 controlado en el contrato anterior, 200 en el contrato 2). CORS permitió el dominio productivo. En Orca se renderizó el tablero, el manifest indicó `standalone` y el service worker activado mantuvo control al recargar. Quedan las comprobaciones físicas en dispositivos. Una muestra de memoria fue 26,5 % de 2 GiB y la media de 11 respuestas 2xx fue 278 ms. Son mediciones iniciales de la revisión, con tiempos de extremo a extremo de 185–2.043 ms en los checks.
- **Seguimiento.** El scheduler quedó pausado, con cero ejecuciones. ADR-0002 y DEPLOY-02 conservan su estado. La CI post-merge registró 289 tests aprobados y un fallo en un fixture de fechas del test de equivalencia de caché. Frontend, auditoría de dependencias y Chromium pasaron. El seguimiento corrige el reloj del fixture sin modificar el código funcional desplegado. [CI post-merge](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47256287301).

> **Restricción permanente:** Ningún agente puede ejecutar despliegues a producción, escribir en Hugging Face real ni hacer merge a `main` sin autorización explícita del propietario del repositorio.

## 1. Arquitectura de despliegue

- **Backend (FastAPI + DuckDB + LightGBM):** Contenedor Docker (`Dockerfile`, Python 3.12-slim, usuario no-root `user`, `PORT=8080`) en Cloud Run (`nba-stats-api`, `us-central1`).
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

## 3. Referencia histórica — procedimiento anterior con Hugging Face Spaces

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


---

## Recuperación del candidato Fase 1.5 y despliegue coordinado (Fases 1.1–1.5)

### 1. Recuperación verificada del candidato en cualquier computadora

El candidato inmutable `lgbm-v1-phase14-20261123` está publicado en el dataset privado `gonzalo-agostino/nba-stats-data` bajo el prefijo `artifacts/candidates/lgbm-v1-phase14-20261123/` en el commit remoto **`50fffc839eb85fc723fdbf31ff70b65676ae92e5`** (`parent_commit: e10c075614d58e5be6da9f7b1fc81a2b14093f3c`, con 13/13 archivos productivos verificados sin cambios).

Para descargarlo y verificar los 11 archivos + `cohort_manifest.json` por SHA-256 desde otra máquina (requiere token HF de solo lectura):

```powershell
uv run python -m scripts.package_candidate_model download lgbm-v1-phase14-20261123 <directorio-fuera-del-repo> --revision 50fffc839eb85fc723fdbf31ff70b65676ae92e5
```

### 2. Despliegue coordinado Cloud Run + Vercel (legado activo, candidato sombra)

- **Vercel:** despliega automáticamente el frontend (incluida la pestaña experimental **Sombra**) al integrar `feat/ml-model-versioning` en `main`.
- **Cloud Run (`nba-stats-api`, `project-ef97d99c-fa46-42c1-80d`, `us-central1`):** ejecutar desde una máquina con `gcloud` autenticado o Cloud Shell (esta PC de oficina no tiene `gcloud` instalado), manteniendo estrictamente:
  - `legacy-prod-20261126` activo (`artifacts/models/` sin cambios).
  - `lgbm-v1-phase14-20261123` aislado en modo sombra (descargado bajo `artifacts/candidates/lgbm-v1-phase14-20261123/` y verificado por SHA-256 al primer uso).
  - `2 vCPU / 2 GiB`, `minScale=0`, `maxScale=1`, escritor único, `STORAGE_SYNC_BUDGET_SECONDS=120`, `AUTO_SYNC_ENABLED=false`, `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`.
  - Ante cualquier incidencia de persistencia, aplicar [ADR-0002](adr/0002-safe-maintenance-forward-fix-recovery.md) sin restaurar snapshots viejos.
- **Inicio del modo sombra tras desplegar Cloud Run:**
  1. Verificar `GET /api/v1/models/registry` (confirma `active_model_id: legacy-prod-20261126`, `shadow_model_ids: ["lgbm-v1-phase14-20261123"]`).
  2. Disparar `POST /api/v1/models/shadow/capture` (o `workflow_dispatch` en `keepalive-and-sync.yml` con `run_shadow=true`, 0 créditos pagos) antes del tipoff y verificar resultados en la pestaña **Sombra** de Vercel (`GET /api/v1/models/shadow/compare` y `GET /api/v1/models/shadow/grade`).

---

## Guía de continuación desde PC personal — Cierre técnico de Fase 1 (1.1–1.7)

### 1. Estado diferenciado al cierre técnico de Fase 1
- **Fase 1 implementada:** 1.1–1.7 implementadas, revisadas y validadas offline/CI (sin modificar ranking oficial ni activar candidatos).
- **Evaluación retrospectiva realizada:** completada sobre el snapshot congelado `e10c075614d58e5be6da9f7b1fc81a2b14093f3c` (manifiesto `9ccc9abb6b55ee7ade53f6758be7ef5525447c0b112242779c17cf777245bf2a`). **No se declara demostrada mejora de ROI ni rentabilidad.**
- **Candidatos preservados (privados e inmutables en Hugging Face `gonzalo-agostino/nba-stats-data`):**
  1. **Candidato sombra puntual (`lgbm-v1-phase14-20261123`):**
     - Prefijo: `artifacts/candidates/lgbm-v1-phase14-20261123/`
     - Commit remoto HF: **`50fffc839eb85fc723fdbf31ff70b65676ae92e5`** (`parent_commit: e10c075614d58e5be6da9f7b1fc81a2b14093f3c`)
     - Archivos verificados (11 + `cohort_manifest.json`):
       - `min_model.joblib`: `1ffc9b4eca51fc83c71a8873309c456752935c9240008037cbe1dfd44a35c04b`
       - `pts_model.joblib`: `904d56831d8734339f1a3c77cdf8b72973bffab61d42469346de144cde9285b5`
       - `reb_model.joblib`: `64fe15f70b73a9938f097438553979a2acffe16e9d4967746c4a4ec381b9b4ca`
       - `ast_model.joblib`: `e9c6c1345e8b26919cd5429ef185bd0119f82924bec88a5a452140d0da0dd0cc`
       - `stl_model.joblib`: `27100c76b5c0981d001dcaa9046dd2508bf203831c25a9fd7b6e28c8afc8fb90`
       - `blk_model.joblib`: `ff20969d6d8c4695959e08a9faf6dc57b47810afcf579c9703562d71f0eba515`
       - `tov_model.joblib`: `070f8da36cc853651c1725f8c34b1394250561459226235f34fc8cc0debd6719`
       - `pf_model.joblib`: `a147acff01fc9122c27a7a1b61cdb8fd7ba3d7040b4c49d66352c5eee46a3426`
       - `fga_model.joblib`: `1b8646ced85a51dc44844fcab45bae003aa83e05b5cf93b94f160b1c3728415e`
       - `ftm_model.joblib`: `2a39d842c5b1a7013d4afb583eb9ed97eda18fbd7e411512fe0e8a679f2d7afa`
       - `metadata.json`: `49204d4010333eaec39279acf5eb4bdbaabeff153b4a620280ed83cd00cce5b2`
       - `cohort_manifest.json`: `9ccc9abb6b55ee7ade53f6758be7ef5525447c0b112242779c17cf777245bf2a`
  2. **Candidato probabilístico (`lgbm-v1-prob-phase17-20261123`):**
     - Prefijo: `artifacts/candidates/lgbm-v1-prob-phase17-20261123/`
     - Commit remoto HF: **`7b78106300181f46e862ccd56493d92c3ba79030`** (`parent_commit: 50fffc839eb85fc723fdbf31ff70b65676ae92e5`, 27 archivos productivos + `phase14` verificados sin cambios)
     - Archivos verificados (4 + `cohort_manifest.json`):
       - `point_models.joblib`: `875ada46688142cb7d97c540e934702baaccd78813a86af9d3c0556ddac7dee4`
       - `distribution_models.joblib`: `493d6d7a4d949556c3bff862c1c72b9b2e2893dbe4ce861a4625ffe39c19765e`
       - `quantile_and_cqr_models.joblib`: `50eeda942b7a6e5d9a0f3408f136565ece04ff06c8b13b73bc614d9db475aa81`
       - `calibrators.joblib`: `3dfefcd20a22802a0a921b7a6fa6cc3034bc0a6a6e72f5bedc51d38c46bc7241`
       - `cohort_manifest.json`: `9ccc9abb6b55ee7ade53f6758be7ef5525447c0b112242779c17cf777245bf2a`
- **Despliegue pendiente:** Cloud Run sigue en la revisión de Fase 0 **`nba-stats-api-p0-rw-b57dd7e`** (pendiente de desplegar desde PC personal con `gcloud` o Cloud Shell).
- **Validación prospectiva pendiente:** la ventana prospectiva del modo sombra (14 jornadas / >=2.000 filas prepartido) no se considera iniciada hasta la primera captura durable en producción tras desplegar Cloud Run.
- **Activación oficial pendiente:** `legacy-prod-20261126` continúa siendo el único modelo activo; ningún candidato ha sido promovido ni modificado el ranking oficial.

### 2. Comandos de recuperación desde la PC personal (requiere token HF de solo lectura)

```bash
git pull origin main
uv sync --locked --python 3.12

# Recuperar y verificar candidato sombra puntual (Fase 1.4/1.5)
uv run python scripts/package_candidate_model.py download lgbm-v1-phase14-20261123 \
  /ruta/fuera/del/repo/lgbm-v1-phase14-20261123 \
  --revision 50fffc839eb85fc723fdbf31ff70b65676ae92e5

# Recuperar y verificar candidato probabilístico (Fase 1.7)
uv run python scripts/package_candidate_model.py download lgbm-v1-prob-phase17-20261123 \
  /ruta/fuera/del/repo/lgbm-v1-prob-phase17-20261123 \
  --revision 7b78106300181f46e862ccd56493d92c3ba79030
```

### 3. Variables de configuración requeridas en Cloud Run (sin cambios de recursos ni APIs pagas)

- Mantener los recursos y controles vigentes de `nba-stats-api-p0-rw-b57dd7e`:
  - Servicio: `nba-stats-api` · Proyecto: `project-ef97d99c-fa46-42c1-80d` · Región: `us-central1`
  - `2 vCPU`, `2 GiB`, `minScale=0`, `maxScale=1`, `concurrency=80`, `timeout=300s`
  - `STORAGE_SYNC_BUDGET_SECONDS=120`, `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_REQUIRE_REMOTE_DURABILITY=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `AUTO_SYNC_ENABLED=false`
  - Secretos ya configurados en el servicio: `HF_DATASET_REPO`, `HF_TOKEN`, `CRON_API_TOKEN`, `JWT_SECRET_KEY`, `APP_USERS_JSON` (o auth configurado), `CORS_ORIGINS`, `THE_ODDS_API_KEY` (opcional; el modo sombra usa `0` créditos de The Odds API).

### 4. Procedimiento de despliegue de Cloud Run desde la PC personal o Cloud Shell

1. Confirmar el estado actual del servicio y el último HEAD durable de HF (`e10c0756` o posterior si hubo actividad):
   ```bash
   gcloud run services describe nba-stats-api \
     --project project-ef97d99c-fa46-42c1-80d --region us-central1 \
     --format="value(status.latestReadyRevisionName,status.traffic)"
   ```
2. Verificar que el scheduler `keepalive-and-sync.yml` sigue pausado (`disabled_manually`) y que no hay escrituras en curso.
3. Construir y desplegar el backend desde `main` (con `legacy-prod-20261126` activo y `lgbm-v1-phase14-20261123` en modo sombra), conservando exactamente los límites de recursos y variables anteriores (sin modificar `artifacts/models/` ni activar candidatos):
   ```bash
   gcloud run deploy nba-stats-api \
     --project project-ef97d99c-fa46-42c1-80d \
     --region us-central1 \
     --source . \
     --cpu 2 --memory 2Gi --min-instances 0 --max-instances 1 \
     --concurrency 80 --timeout 300
   ```
4. Verificar salud, persistencia y registro:
   - `GET /api/v1/health` → `200 OK`
   - `GET /api/v1/models/registry` (autenticado) → `active_model_id: "legacy-prod-20261126"`, `shadow_model_ids: ["lgbm-v1-phase14-20261123"]`.

### 5. Comprobación del modo sombra desde Vercel e inicio de capturas prospectivas

1. Abrir [https://nba-stats-blond-phi.vercel.app/](https://nba-stats-blond-phi.vercel.app/), iniciar sesión y entrar en la pestaña **Sombra**.
2. Antes del tipoff de una jornada NBA, disparar la primera captura prepartido (consume `0` créditos pagos):
   - Opción A (API con `CRON_API_TOKEN`): `POST /api/v1/models/shadow/capture`
   - Opción B (GitHub Actions manual): ejecutar `workflow_dispatch` sobre `.github/workflows/keepalive-and-sync.yml` con `run_shadow=true` (y el resto en `false`).
3. Confirmar en la pestaña **Sombra** de Vercel que aparecen las proyecciones comparadas (`GET /api/v1/models/shadow/compare`) y, tras finalizar la jornada, la calificación emparejada (`GET /api/v1/models/shadow/grade`).
4. **Estado del scheduler:** `.github/workflows/keepalive-and-sync.yml` permanece **`disabled_manually`** (0 ejecuciones automáticas) hasta decisión explícita del propietario tras validar en vivo el nuevo despliegue.

---

## Ventana Segura Fase C + Fase A: Orden de Despliegue, Rollback `DEPLOY-02` Verificado y Validación Aislada

Esta guía complementa la sección anterior para integrar conjuntamente **Fase C (`fix/injury-history-team-abbreviation`)** y **Fase A (`feat/shadow-market-evaluation`)** sin mutar `tracked_picks`, sin activar Fase B y con `0` créditos adicionales de The Odds API.

### 1. Orden seguro de despliegue (`1º Backend Cloud Run → 2º Frontend Vercel`)

La compatibilidad cruzada entre `ce5b42b` (`main`, V1) y `integration/shadow-market-and-risk07` (V2) se validó en Chromium + servidor FastAPI real (`scripts/run_browser_contract.py`):

1. **Primero — Backend Cloud Run (`nba-stats-api`, V2):** el contrato API es estrictamente aditivo y retrocompatible con el frontend publicado V1 (`ce5b42b`: `shadow-eval-v1`, `weighted_core_relative`, `cumulative_evolution.core_weighted_relative`, `by_stat`, `/models/shadow/compare`).
2. **Segundo — Frontend Vercel (V2):** una vez sano el backend V2 (`/api/v1/health`, `/api/v1/models/shadow/grade?cohort=market_lines`), desplegar Vercel V2. Como defensa ante despliegues desfasados o caché transitoria del Service Worker, el frontend V2 detecta respuestas heredadas (`!grade?.cohort_info` / `!weighted_bettable_relative`) y evita etiquetar falsamente datos heredados como cohorte de mercado o 7 props apostables.

### 2. Validación de solo lectura sobre copia aislada (pre-corte)

Antes de autorizar el corte en Cloud Run, descargar el snapshot durable vigente en un directorio temporal aislado fuera de Git y ejecutar en modo **estrictamente solo lectura** (`APP_ENV=test`, sin credenciales de escritura ni llamadas pagas):

```bash
uv run --no-sync python scripts/release/verify_production_snapshot.py /tmp/isolated/nba.duckdb /tmp/isolated/nba.duckdb.manifest.json
uv run --no-sync python scripts/validate_shadow_isolated.py --db /tmp/isolated/nba.duckdb --manifest /tmp/isolated/nba.duckdb.manifest.json
```

Para reproducir sin datos productivos un almacén multi-mes representativo (`43.200` boxscores, `50.400` observaciones de cuotas, `12.000` snapshots sombra, `6.030` observaciones de lesiones y `740` picks oficiales intactos) verificando invariancia SHA-256, latencia y memoria bajo el límite de Cloud Run (`2 GiB`):

```bash
uv run --no-sync python scripts/validate_shadow_isolated.py --synthetic-scale
```

### 3. Procedimiento de rollback `DEPLOY-02` verificado (`V2 ↔ V1` bidireccional)

Dado que Fase C y Fase A no introducen migraciones destructivas ni modifican `tracked_picks` o el esquema DuckDB append-only, el rollback binario en Cloud Run es seguro bajo estas reglas obligatorias:

1. **Antes de desplegar V2:** registrar el nombre y digest inmutable (`sha256:...`) de la revisión V1 activa en `nba-stats-api` (`gcloud run revisions list --service nba-stats-api --region us-central1 --project project-ef97d99c-fa46-42c1-80d`) y confirmar el último `commit_sha` durable en Hugging Face.
2. **Si se requiere rollback de V2 → V1:**
   - **Drenar el escritor único (`maxScale=1`):** asegurar que no haya sincronizaciones ni cron activos en la revisión V2 (`STORAGE_WRITE_ENABLED=false` o revisión escalada a 0 tráfico) antes de habilitar escrituras en V1. Cualquier escritor V2 rezagado que intente subir con un `parent_commit` desactualizado es rechazado por CAS (`HTTP 412 / CONFLICT`) sin sobrescribir el historial durable.
   - **No borrar ni revertir el dataset durable en Hugging Face:** los registros nuevos escritos por V2 (`injury_observations` con `team_abbreviation`, `prediction_runs`, `grading_audit_log`) son completamente legibles e inmutables bajo V1 (`ce5b42b`).
   - **Reenrutar 100 % del tráfico Cloud Run** a la revisión V1 fijada por digest (`gcloud run services update-traffic nba-stats-api --to-revisions=<REV_V1>=100 ...`) y, solo si el propietario decide revertir también la UI, promover el deployment V1 previo en Vercel.
3. **Verificación reproducible offline (7 etapas con binarios reales `ce5b42b` ↔ `HEAD` y CAS HTTP 412):**

```bash
uv run --no-sync python scripts/rehearse_deploy02_rollback.py
```

---

## Runbook Definitivo de Producción — Exclusividad de Escritor entre Revisiones y Rollback `DEPLOY-02` (Validado en Release V2 · 2026-12-09)

### 1. Invariantes críticos de arquitectura

- **Por qué `maxScale=1` NO garantiza escritor único entre revisiones:** En Cloud Run, `--max-instances=1` limita a 1 instancia **por revisión**, no a nivel de servicio. Durante un despliegue directo de revisión escritora nueva, una revisión `V1` anterior con instancias activas o solicitudes en vuelo puede coexistir con `V2 RW` contra el mismo dataset HF; aunque CAS rechaza escritores con `parent_commit` vencido (`HTTP 412 / CONFLICT`), las mutaciones locales en disco antes del push remoto quedarían aisladas o perdidas sin un drenaje positivo mediante barrera `100 % RO`.
- **Invariante DuckDB de modo unificado (`PR #23` → `PR #22`):** Dentro de un mismo proceso FastAPI (`app.py`, `slate.py`, `what_if.py`, `odds.py`), **todas** las conexiones a `nba.duckdb` deben abrirse con configuración compatible (`read_only=False` / `_connect()`). Abrir `duckdb.connect(..., read_only=True)` en un módulo auxiliar mientras el servidor mantiene conexiones RW provoca `Binder Error / IO Error` HTTP `500` intermitente en sincronizaciones y consultas.

### 2. Secuencia validada de corte controlado (`0` ventanas dual-writer)

1. **Pausar automatizaciones y cerrar acceso público:**
   - Deshabilitar `.github/workflows/keepalive-and-sync.yml` (`gh workflow disable keepalive-and-sync.yml -R gonzalo-agostino/nba-stats`) y confirmar estado `disabled_manually` sin ejecuciones activas.
   - Remover el binding público `allUsers` (`roles/run.invoker`) en Cloud Run y verificar propagación real sondeo tras sondeo hasta recibir **`HTTP 403`** en la URL pública (esperar ~45–60 s de propagación IAM).
2. **Construir imagen OCI inmutable por digest:**
   - Empaquetar únicamente archivos versionados (`git archive` del SHA auditado, sin `.env` ni DBs locales) y construir vía Cloud Build fijando el digest inmutable `@sha256:...`.
3. **Ensayar `V2 RO` aislada con tag sin tráfico general:**
   - Desplegar `--no-traffic --tag v2-ro-check --image <repo>@sha256:<digest>` conservando límites (`2 vCPU / 2 GiB`, `min=0`, `max=1`, `concurrency=80`, `timeout=300`) y flags de bloqueo (`STORAGE_WRITE_ENABLED=false,STORAGE_AUTO_PERSIST_MIGRATIONS=false,AUTO_SYNC_ENABLED=false`).
   - Con IAM auth (`gcloud auth print-identity-token`) + sesión JWT autenticada (`getpass` local sin persistir secretos):
     * Confirmar `GET /api/v1/storage/status` con `writes_enabled: false` y `remote_commit_sha` igual al HEAD HF fijado **antes** de probar mutaciones.
     * Verificar que `POST /api/v1/storage/sync`, `POST /api/v1/models/shadow/capture` y `POST /api/v1/props/snapshot?mode=saver` devuelven **HTTP `503`** por bloqueo de almacenamiento (consumo Odds API `0`).
     * Validar `/api/v1/models/registry`, `/api/v1/models/shadow/grade?cohort=market_lines|rotation|all` (zero fallback silencioso), `/api/v1/models/shadow/compare`, memoria Cloud Monitoring (< 2 GiB) y `0` errores DuckDB en Cloud Logging.
4. **Barrera `100 % RO` y comprobación positiva del drenaje del escritor saliente (`V1`):**
   - Retirar el tag temporal y conmutar el `100 %` del tráfico a la revisión `V2 RO` (`T_SWITCH`), impidiendo cualquier nueva escritura pública o interna en `V1`.
   - Confirmar el retiro completo de la revisión saliente `V1` con **las tres señales positivas** (nunca interpretar ausencia inmediata de métricas en Monitoring como `0` instancias dado su retraso de publicación de ~60–120 s):
     1. Cloud Run revision condition `Active=False` (`Retired`).
     2. Cloud Monitoring `run.googleapis.com/container/instance_count` con puntos posteriores a `T_SWITCH` mostrando transición explícita a **`state=active: 0`** y **`state=idle: 0`**.
     3. Cloud Logging con **`0`** peticiones HTTP atendidas por la revisión saliente después de `T_SWITCH`.
5. **Verificación de durabilidad HF post-retiro:**
   - Confirmar que el `commit_sha` HEAD de `gonzalo-agostino/nba-stats-data` permanece idéntico (o verificar `verify_production_snapshot.py` + SHA-256 si `V1` drenó una última escritura pendiente) antes de crear el escritor `V2 RW`.
6. **Promoción controlada de `V2 RW` (Backend → Frontend → Scheduler):**
   - Desplegar `V2 RW` usando exactamente el **mismo `@sha256:<digest>`** con `STORAGE_WRITE_ENABLED=true,STORAGE_AUTO_PERSIST_MIGRATIONS=false,AUTO_SYNC_ENABLED=false`, conmutar `100 %` del tráfico y validar salud privada (`/api/v1/health`, `/openapi.json`, `0` errores DuckDB).
   - Restaurar `allUsers` en `roles/run.invoker` y comprobar `/api/v1/health` `200 OK` + cabecera CORS productiva (`https://nba-stats-blond-phi.vercel.app`).
   - Hacer merge a `main` para disparar Vercel V2, comprobar activos PWA (`/manifest.webmanifest`, `/sw.js`), reactivar `keepalive-and-sync.yml` (`gh workflow enable`) y ejecutar corrida controlada `workflow_dispatch` (`run_shadow=true`, `run_snapshot=false`, `0` créditos pagos), auditando en solo lectura el nuevo snapshot durable HF resultante.

### 3. Procedimiento exacto de Rollback `DEPLOY-02` (`V2 → V1`) usando barrera `100 % RO`

Ante cualquier bloqueo operativo en producción, revertir de `V2` a `V1` (`nba-stats-api-00040-5x4` @ `sha256:b38c1cfe847b319285db89d9b1368bcbdabea3ffb39dd3267d9b8f3bda700b00`) aplicando el mismo principio de barrera RO (nunca conmutar tráfico directo de `V2 RW` → `V1 RW`):

1. Pausar `keepalive-and-sync.yml` (`gh workflow disable`) y remover temporalmente `allUsers` (`HTTP 403`).
2. Desplegar o conmutar `100 %` del tráfico a `V2 RO` (`STORAGE_WRITE_ENABLED=false`) con el digest de `V2` (`sha256:1629427dfaa0b31e85cee70119449a02cc1259b04f12ba61b45d28445cf8bf26`) — nunca eliminar ni truncar el dataset durable en Hugging Face.
3. Esperar retiro positivo del escritor `V2 RW` en Cloud Run (`Active=False`), Monitoring (`active=0, idle=0`) y Logging (`0` requests post-corte), y verificar el último HEAD durable de HF con `verify_production_snapshot.py`.
4. Conmutar `100 %` a la revisión preservada `V1` (`nba-stats-api-00040-5x4` @ `sha256:b38c1cfe847b319285db89d9b1368bcbdabea3ffb39dd3267d9b8f3bda700b00`), validar salud/almacenamiento, restaurar `allUsers` y, solo si es necesario revertir UI, promover el deployment previo en Vercel.
