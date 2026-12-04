# ADR-0002: Mantenimiento Seguro, Lectura Verificada y Corrección Hacia Adelante (Estrategia Operativa Temporal ante Ausencia de Segundo Binario Compatible)

- **Estado:** **Aceptado temporalmente (condicionado)** — aprobado por el propietario el 2026-12-03 tras validación offline (`scripts/rehearse_adr0002_recovery.py`, 8 etapas / 9 checkpoints PASS). **`DEPLOY-02` permanece abierto como deuda operativa (NO-GO para rollback activo).**
- **Fecha:** 2026-12-03
- **Candidato técnico ensayado:** `release/phase-0-final` @ `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` ([Draft PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8))
- **Relación:** `DEPLOY-02` *(deuda operativa abierta)*, `F-STORE-007`, `DATA-04`, `OPS-01`, `RISK-01`, Fase 0.4 / 0.6 / 0.7 / Etapa F

---

## 1. Contexto

El candidato técnico de Fase 0 (`b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`) alcanzó aprobación técnica automatizada (290/290 tests en local, CI Linux y dentro de la imagen OCI, 16/16 matriz integral pre-001/001–007, 3/3 gate de recuperación, cobertura y pisos, 0 vulnerabilidades, Chromium 8/8 + laboratorio HTTPS PWA completo y doble build OCI limpio con inventarios idénticos).

Sin embargo, **`DEPLOY-02` permanece abierto en estado NO-GO para rollback activo**:

1. Las revisiones históricas anteriores carecen de al menos una garantía obligatoria de Fase 0 (`001`–`007`, preservación por claves/contenido `F-STORE-007`, procedencia `DATA-04`, integridad temporal prepartido, `client_contract=2` u `OPS-01`).
2. Activar un escritor incompatible sobre `001`–`007` o restaurar un snapshot histórico antiguo sobre un HEAD durable más reciente conlleva pérdida de historiales Point-in-Time, auditorías o claves de idempotencia.
3. El segundo artefacto OCI de CI (`rebuilt.oci.tar`, digest `sha256:724b2762094bf23f29faa082a039ddd02446cf7946abb27bf9803c00e81b82ff`) es un **rebuild limpio del mismo código** (`OPS-01`), **no** un binario de rollback.

## 2. Decisión aceptada (temporal y condicionada)

El propietario aprobó el 2026-12-03 esta estrategia como contingencia operativa temporal de Fase 0 bajo las condiciones obligatorias siguientes:

1. **Bloquear el ingreso de nuevas mutaciones y preservar/sincronizar todos los cambios locales pendientes ANTES de retirar o reemplazar cualquier revisión escritora.** **No asumir jamás que una URL directa o un tag de revisión garantiza que Google Cloud Run mantenga viva la instancia escritora anterior** (Cloud Run puede escalar a cero o reciclar contenedores efímeros sin aviso).
2. **Preservar y sincronizar los cambios locales pendientes antes de detener el escritor** (verificar `has_pending_changes == false` y `local_generation == synced_generation` tras `POST /api/v1/storage/sync`).
3. **No destruir una instancia con cambios pendientes sin preservar** (si el sync devuelve 503/timeout transitorio, reintentar en el mismo escritor; si devuelve `CONFLICT` o `RECOVERY_REQUIRED`, detener escrituras y preservar el estado para reconciliación manual).
4. **Configurar `STORAGE_AUTO_PERSIST_MIGRATIONS=false` en toda revisión de ensayo sin escritura** (además de `STORAGE_WRITE_ENABLED=false`, `AUTO_SYNC_ENABLED=false`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false` y `STORAGE_REQUIRE_MANIFEST=true`), garantizando **0 escrituras remotas** incluso si existen migraciones locales pendientes.
5. **Verificar explícitamente que no existan escritores simultáneos** (`maxScale=1`, 0 instancias escritoras en la revisión saliente antes de activar la entrante, y protección CAS por `parent_commit`).
6. **Preservar siempre el último snapshot durable** confirmado en `HF_DATASET_REPO` (verificado por SHA-256, manifiesto, conteos y referencias en copia aislada `read_only=True`).
7. **No restaurar snapshots antiguos perdiendo información posterior** (prohibición operativa reforzada técnicamente por `F-STORE-007`).
8. **No afirmar protección absoluta contra pérdida de datos:** se reconoce explícitamente `RISK-01` — si un contenedor efímero muere y pierde su disco local *antes* de confirmar la publicación remota en Hugging Face, las escrituras no confirmadas se pierden.
9. **`DEPLOY-02` permanece abierto como deuda operativa** hasta disponer de dos versiones compatibles genuinamente distintas que preserven todas las invariantes de Fase 0 y superar un ensayo real de transición ida y vuelta entre ambas.

## 3. Procedimiento verificable de contingencia y recuperación

### Fase A — Bloqueo de ingreso de nuevas mutaciones y pausa de automatización

1. **Pausar el scheduler externo y verificar ausencia de ejecuciones en vuelo:**
   ```bash
   gh workflow disable keepalive-and-sync.yml
   gh run list --workflow=keepalive-and-sync.yml --limit 5
   ```
   *(Si el inventario en vivo de GCP confirma un Cloud Scheduler adicional, pausarlo también antes de continuar.)*
2. **Ventana de mantenimiento y drenaje previo obligatorio (regla Cloud Run):**
   - **Prohibición de dependencia de tags/URLs en Cloud Run:** nunca asumir que desplegar una nueva revisión o asignar un tag/URL directa mantendrá viva la instancia escritora anterior con cambios `DIRTY`.
   - **Secuencia segura obligatoria:**
     1. Pausar el scheduler externo (Paso 1) y declarar ventana de mantenimiento deteniendo el ingreso de nuevas escrituras de usuarios (o bloqueando escrituras en frontend/operación).
     2. Con la revisión escritora actual todavía activa y recibiendo control operativo, ejecutar inmediatamente la **Fase B** (`GET /api/v1/storage/status` → `POST /api/v1/storage/sync` hasta confirmar `has_pending_changes: false`, `local_generation == synced_generation` y `state` en `CLEAN`/`SYNCED`).
     3. **Solo después de confirmar todos los pendientes preservados en HF** (o tras registrar explícitamente un estado `CONFLICT`/`RECOVERY_REQUIRED`), desplegar y enrutar 100% del tráfico a la revisión de mantenimiento en **solo lectura** (`STORAGE_WRITE_ENABLED=false`, `STORAGE_AUTO_PERSIST_MIGRATIONS=false`, `AUTO_SYNC_ENABLED=false`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_MANIFEST=true`) para impedir cualquier nueva mutación (HTTP `503`) mientras se ejecuta la Fase C y la Fase D.
     4. Verificar inmediatamente tras el cambio de tráfico que el HEAD remoto en `HF_DATASET_REPO` coincide con el `remote_commit_sha` drenado en el punto 2 (sin escrituras rezagadas).

### Fase B — Preservación y sincronización de cambios locales pendientes antes de detener el escritor

3. **Inspeccionar estado exacto del escritor saliente (`GET /api/v1/storage/status` autenticado):**
   - Campos reales verificados en código: `state`, `writes_enabled`, `has_pending_changes`, `has_pending_critical_writes`, `local_generation`, `synced_generation`, `remote_commit_sha`, `conflict_detected`, `recovery_status`, `last_error`.
4. **Si `state == "DIRTY"` o `has_pending_changes == true` (o `local_generation > synced_generation`):**
   - **No destruir ni reiniciar la instancia.**
   - Ejecutar sincronización explícita sobre ese **mismo escritor** (nunca repetir capturas pagas de The Odds API):
     ```bash
     curl -fsS -X POST -H "X-Cron-Token: $CRON_API_TOKEN" --max-time 300 "$WRITER_URL/api/v1/storage/sync"
     ```
   - Confirmar en respuesta `durable: true` y en un nuevo `GET /api/v1/storage/status`: `state` en `CLEAN`/`SYNCED`, `has_pending_changes: false`, `local_generation == synced_generation` y registrar el `remote_commit_sha` final.
   - Si ocurre `503`/timeout transitorio: conservar la instancia y reintentar `/api/v1/storage/sync` en el mismo escritor.
   - Si ocurre `409` (`conflict_detected: true` / `CONFLICT`) o `RECOVERY_REQUIRED`: **detener inmediatamente toda mutación** y preservar ambos estados (local y remoto) para reconciliación manual.
5. **Detener el escritor saliente y verificar ausencia de escritores simultáneos:**
   - Confirmar en Cloud Run que ninguna revisión con `STORAGE_WRITE_ENABLED=true` recibe tráfico ni mantiene instancias escritoras activas (`0` instancias escritoras antes de la Fase D).

### Fase C — Verificación del último snapshot durable en Hugging Face

6. **Fijar e inspeccionar el último HEAD durable en copia aislada (`read_only=True`):**
   - Registrar el SHA del último commit confirmado en `HF_DATASET_REPO`.
   - Descargar `data/warehouse/nba.duckdb` y `data/warehouse/nba.duckdb.manifest.json` de ese commit a un directorio temporal aislado (nunca al warehouse local de trabajo).
   - Verificar sin mutar el archivo:
     1. SHA-256 de `nba.duckdb` == campo `sha256` del manifiesto.
     2. `applied_migrations` incluye `001`–`007`.
     3. Conteos de todas las `CRITICAL_TABLES` coinciden con `record_counts`.
     4. Integridad referencial y de esquema (`validate_references` y `scripts/verify_migration.py` sobre una copia desechable).
   - **Prohibición absoluta:** nunca sobrescribir el último HEAD durable con un snapshot anterior perdiendo registros posteriores.
   - **Si existe un archivo local con core divergente no publicado:** no sobrescribir ni descartar; reconciliar manualmente por clave primaria, `grading_audit_log`, `idempotency_keys` y recibos `DELETE_PARLAY`.

### Fase D — Corrección hacia adelante (*Forward-Fix*), ensayo sin escritura y reanudación

7. **Construir y validar el binario de corrección hacia adelante:**
   - Ejecutar CI completa + `release-validation.yml` y registrar el digest inmutable `sha256:...` en el registro OCI durable autorizado.
8. **Ensayo previo sin tráfico público ni escrituras:**
   - Desplegar la nueva revisión con `--no-traffic`, `maxScale=1`, `STORAGE_WRITE_ENABLED=false`, **`STORAGE_AUTO_PERSIST_MIGRATIONS=false`**, `AUTO_SYNC_ENABLED=false`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_MANIFEST=true`.
   - Verificar `GET /api/v1/health` (`storage_ready: true`), `GET /api/v1/storage/status` (`writes_enabled: false`, `remote_commit_sha` == HEAD del paso 6, `state: CLEAN`, sin `RECOVERY_REQUIRED` ni `CONFLICT`) y comprobar que `HF_DATASET_REPO` mantiene exactamente **0 nuevos commits**.
9. **Promoción controlada y reactivación:**
   - Verificar nuevamente **0 escritores simultáneos activos**.
   - Activar `STORAGE_WRITE_ENABLED=true` (manteniendo `maxScale=1`, `AUTO_SYNC_ENABLED=false`, `STORAGE_REQUIRE_MANIFEST=true`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`), promover tráfico al 100%, ejecutar smoke tests de solo lectura y confirmar `storage/status`.
   - Re-habilitar el scheduler (`gh workflow enable keepalive-and-sync.yml`) únicamente tras confirmar operación estable.

## 4. Resultado comprobado del ensayo offline reproducible (2026-12-03)

Script versionado y reproducible en GitHub: [`scripts/rehearse_adr0002_recovery.py`](../../scripts/rehearse_adr0002_recovery.py) (`uv run --no-sync python scripts/rehearse_adr0002_recovery.py`). Ejecutado 100% offline sobre el candidato `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` (`APP_ENV=test`, sin `HF_DATASET_REPO`, sin red externa, utilizando `tests.integral_fixture` con 25 tablas / migraciones `001`–`007` y `InMemoryFakeHFBackend`):

| Etapa | Condición ensayada | Resultado comprobado |
|---|---|---|
| **Stage 0** | Seed inicial de HEAD durable (`001`–`007`, 25 tablas pobladas) | **PASS** — HEAD inicial fijado, `commits=0`. |
| **Stage 1** | Escritor activo acumula mutación local pendiente | **PASS** — `state=DIRTY`, `has_pending_changes=True`, `local_generation=1 > synced_generation=0`. |
| **Stage 2A** | Bloqueo de mutaciones en API de mantenimiento (`STORAGE_WRITE_ENABLED=false`, `STORAGE_AUTO_PERSIST_MIGRATIONS=false`) | **PASS** — `GET /api/v1/health` = `200` (`storage_ready=True`), `GET /api/v1/storage/status` = `200` (`writes_enabled=False`), `POST /api/v1/props/parlays` = **HTTP `503`**, `0` commits remotos. |
| **Stage 2B** | Revisión de ensayo sin escritura frente a snapshot pre-007 (esquema `006`) con `STORAGE_AUTO_PERSIST_MIGRATIONS=false` | **PASS** — arranque `ok=True`, **`pre007_remote_commits=0`**, HEAD remoto intacto. |
| **Stage 3** | Preservación y drenaje de pendientes del escritor activo antes de detenerlo | **PASS** — `sync_to_remote` `durable=True`, nuevo HEAD durable, `state=SYNCED`, `has_pending_changes=False`. |
| **Stage 4** | Descarga y verificación aislada (`read_only=True`) del último HEAD durable | **PASS** — `sha256_match=True`, 7 migraciones aplicadas, conteos exactos en todas las tablas del manifiesto, `validate_references` aprobado y paridad 100% de hashes determinísticos por fila (`contents`). |
| **Stage 5A** | Escritor simultáneo/obsoleto (arrancado sobre HEAD previo) intenta publicar | **PASS** — rechazado por CAS (`HTTP 412 Precondition Failed`), `durable=False`, `state=CONFLICT`, HEAD durable preservado intacto. |
| **Stage 5B** | Intento de restaurar snapshot antiguo perdiendo auditoría posterior | **PASS** — rechazado por `F-STORE-007` (`Preservation violation (truncamiento): lost key in grading_audit_log`), `durable=False`, `state=RECOVERY_REQUIRED`, HEAD durable preservado intacto. |
| **Stage 6** | Core local divergente al reiniciar instancia | **PASS** — falla cerrado (`boot_ok=False`, `state=RECOVERY_REQUIRED`), archivo local preservado intacto para reconciliación manual. |
| **Stage 7** | Ensayo *forward-fix* (`STORAGE_WRITE_ENABLED=false`, `STORAGE_AUTO_PERSIST_MIGRATIONS=false`) → promoción a escritor único y escritura post-recuperación | **PASS** — ensayo con `0` commits y paridad 100% de hashes; reanudación publica nuevo HEAD durable conservando 100% de las filas previas + el nuevo registro post-recuperación. |

**Resultado global del ensayo offline:** **8/8 etapas aprobadas (código de salida `0`)**, complementando las regresiones permanentes `tests/test_integral_recovery.py` (16/16), `tests/test_storage_preservation.py`, `tests/test_storage_reliability.py` y `scripts/release/test_recovery.py` (3/3 dentro de OCI).

**Qué NO puede probar el ensayo offline (limitaciones explícitas):**
- Drenaje real de conexiones y ausencia de solapamiento entre revisiones vivas en Google Cloud Run.
- Latencia y fallos de red reales contra Hugging Face Hub.
- Pérdida irreversible de disco efímero del contenedor antes de confirmar el commit remoto (`RISK-01`: no existe protección absoluta contra pérdida de datos no confirmados).
- Comportamiento de PWA física en Android/iOS/Windows durante una ventana real de mantenimiento.

## 5. Consecuencias y cierre pendiente de `DEPLOY-02`

- **Estado vigente:** Aceptado temporalmente por el propietario el 2026-12-03 bajo las condiciones de la sección 2 (drenaje previo obligatorio antes de retirar revisiones escritoras, sin asumir persistencia de instancias por URL directa o tag en Cloud Run) y respaldado por el script reproducible [`scripts/rehearse_adr0002_recovery.py`](../../scripts/rehearse_adr0002_recovery.py).
- **Deuda operativa persistente (`DEPLOY-02`):** **`DEPLOY-02` permanece abierto (NO-GO para rollback activo)** hasta que exista una segunda versión ejecutable compatible con `001`–`007` + `F-STORE-007` + `client_contract=2`, conservada por digest en el registro durable autorizado y validada mediante transición real ida y vuelta sobre el fixture integral.
