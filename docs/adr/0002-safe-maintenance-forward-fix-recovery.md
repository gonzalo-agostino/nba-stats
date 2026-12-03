# ADR-0002: Propuesta de Mantenimiento Seguro y Corrección Hacia Adelante (Fallback Operativo Temporal ante Ausencia de Segundo Binario Compatible)

- **Estado:** Propuesto — **pendiente de aprobación explícita del propietario** *(no modifica criterios de aceptación ni declara resuelto `DEPLOY-02`)*
- **Fecha:** 2026-12-03
- **Candidato de referencia:** `release/phase-0-final` @ `b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe` ([Draft PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8))
- **Relación:** `DEPLOY-02`, `F-STORE-007`, `DATA-04`, `OPS-01`, Fase 0.4 / 0.6 / 0.7 / Etapa F

---

## 1. Contexto

El candidato de Fase 0 (`b57dd7e5a051c5d3d80fc95a586b2a54222f1ffe`) superó todas las validaciones técnicas automatizadas (290/290 tests en local, CI Linux y dentro de la imagen OCI, 16/16 matriz integral pre-001/001–007, 3/3 gate de recuperación, cobertura y pisos, 0 vulnerabilidades, Chromium 8/8 + laboratorio HTTPS PWA completo y doble build OCI limpio con inventarios idénticos).

Sin embargo, **`DEPLOY-02` permanece en estado NO-GO para rollback activo**:

1. Todas las revisiones históricas anteriores a la integración carecen de al menos una garantía obligatoria de Fase 0 (migraciones `001`–`007`, preservación estructural por claves/contenido `F-STORE-007`, procedencia estricta `DATA-04`, integridad temporal prepartido, contrato `client_contract=2` o construcción fijada `OPS-01`).
2. Activar un escritor anterior incompatible sobre un Dataset con migraciones `001`–`007` o restaurar un snapshot histórico antiguo sobre un HEAD durable más reciente conlleva riesgo demostrado de truncamiento o pérdida de historiales Point-in-Time, auditorías o claves de idempotencia.
3. El segundo artefacto OCI generado en CI (`rebuilt.oci.tar`, digest `sha256:724b2762094bf23f29faa082a039ddd02446cf7946abb27bf9803c00e81b82ff`) es un **rebuild limpio del mismo código** para verificar `OPS-01`, **no** una alternativa operativa distinta ni evidencia de rollback entre binarios.
4. Fabricar diferencias artificiales en el código solo para producir un segundo digest no cumple el propósito operativo de `DEPLOY-02`.

## 2. Decisión propuesta (sujeta a autorización del propietario)

Mientras no exista una segunda versión ejecutable genuinamente distinta que preserve todas las invariantes de Fase 0 (`001`–`007`, `F-STORE-007`, `DATA-04`, integridad temporal, `client_contract=2`, inmutabilidad histórica, CAS, idempotencia y contención estadística):

1. **No se declara cerrado `DEPLOY-02` ni se afirma disponibilidad de rollback activo entre binarios.** El veredicto de rollback activo permanece **NO-GO** hasta validar una transición real entre dos versiones seguras distintas (por ejemplo, cuando se apruebe el primer release posterior a Fase 0 con todas estas garantías preservadas).
2. **Aceptación temporal de riesgo (solo si el propietario la aprueba explícitamente):** Adoptar como procedimiento oficial de contingencia de Fase 0 el protocolo de **Mantenimiento Seguro + Lectura Verificada + Corrección Hacia Adelante (*Forward-Fix*)** detallado en la sección 3.
3. **Prohibiciones absolutas durante incidentes:**
   - **Nunca** activar un escritor de una revisión anterior incompatible con `001`–`007` / `F-STORE-007`.
   - **Nunca** restaurar un snapshot histórico antiguo sobre un HEAD durable más reciente descartando capturas, picks, gradings, auditorías o claves de idempotencia posteriores.
   - **Nunca** permitir dos escritores simultáneos contra `HF_DATASET_REPO` (aunque `maxScale=1` esté configurado, el drenaje completo del escritor saliente es obligatorio antes de habilitar un escritor nuevo).

## 3. Procedimiento verificable de contingencia y recuperación

### Fase A — Contención inmediata y detención del escritor

1. **Pausar automatización externa (scheduler):**
   - Deshabilitar el workflow `.github/workflows/keepalive-and-sync.yml` para impedir invocaciones concurrentes de `/api/v1/sync` y `/api/v1/props/snapshot` durante la ventana de incidente:
     ```bash
     gh workflow disable keepalive-and-sync.yml
     ```
   - Verificar que no haya ejecuciones `in_progress` o `queued` del workflow antes de continuar:
     ```bash
     gh run list --workflow=keepalive-and-sync.yml --limit 5
     ```
   - *(Si el propietario confirma que existe un Cloud Scheduler adicional en GCP, pausar también ese job antes del corte.)*
2. **Inspeccionar estado vivo del escritor saliente (solo lectura):**
   - Consultar `GET /api/v1/storage/status` autenticado y registrar: `state` (`CLEAN`, `DIRTY`, `SYNCING`, `CONFLICT`, `RECOVERY_REQUIRED`), `remote_head_sha`, `pending_local_changes`, `applied_migrations` y `writes_enabled`.
   - Confirmar ausencia de operaciones críticas en vuelo (`in_flight` / estado distinto de `SYNCING`).

### Fase B — Preservación de pendientes antes de detener la instancia

3. **Si `state == DIRTY` o existen pendientes locales en el escritor activo:**
   - **No reiniciar ni destruir el contenedor todavía** (la pérdida del disco efímero antes de confirmar en HF es irreversible — `RISK-01`).
   - Disparar una sincronización explícita sobre el **mismo escritor** (sin repetir capturas pagas de The Odds API):
     ```bash
     curl -fsS -X POST -H "X-Cron-Token: $CRON_API_TOKEN" --max-time 300 "$BACKEND_URL/api/v1/storage/sync"
     ```
   - Confirmar respuesta durable (`durable: true`) y `GET /api/v1/storage/status` en `CLEAN`/`SYNCED` con el nuevo `remote_head_sha`.
   - Si el sync devuelve `503`/timeout transitorio: conservar la instancia y reintentar `/api/v1/storage/sync` sobre el mismo escritor.
   - Si devuelve `409` (`CONFLICT`) o `RECOVERY_REQUIRED`: **detener inmediatamente toda mutación** y pasar al paso 4 sin forzar sobrescritura remota.
4. **Detener el escritor y activar mantenimiento seguro (solo lectura o tráfico en espera):**
   - Desactivar escrituras (`STORAGE_WRITE_ENABLED=false`, `AUTO_SYNC_ENABLED=false`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_MANIFEST=true`) o cortar el tráfico al servicio si el incidente afecta lecturas o contrato API.
   - Esperar drenaje total de conexiones activas del escritor saliente antes de lanzar cualquier revisión con escritura habilitada.

### Fase C — Verificación del último snapshot durable en Hugging Face

5. **Fijar e inspeccionar el último HEAD durable en copia aislada local:**
   - Registrar el SHA exacto del último commit verificado en `HF_DATASET_REPO`.
   - Descargar `data/warehouse/nba.duckdb` y `data/warehouse/nba.duckdb.manifest.json` de ese commit a un directorio temporal aislado (nunca al warehouse local de desarrollo).
   - Comprobar de forma verificable:
     1. SHA-256 de `nba.duckdb` == campo `sha256` del manifiesto.
     2. `applied_migrations` contiene `001` a `007`.
     3. Conteos de todas las `CRITICAL_TABLES` coinciden con `record_counts`.
     4. Integridad referencial y de esquema sin mutaciones: ejecutar `scripts/verify_migration.py <copia_aislada>` y `nba_stats.data.preservation.validate_references(<copia_aislada>)`.
   - **Caso core local divergente (si se preservó un archivo local antes de apagar):** no descartar el archivo local ni sobrescribir el remoto a ciegas; comparar filas por clave, `grading_audit_log`, `idempotency_keys` y recibos `DELETE_PARLAY`, reconciliar sobre copia verificada y validar con `F-STORE-007` antes de cualquier publicación autorizada.

### Fase D — Corrección hacia adelante (*Forward-Fix*) y reanudación

6. **Construir y validar el binario de corrección hacia adelante:**
   - Implementar el fix mínimo sobre una rama verificada, ejecutar CI completa + validación OCI (`release-validation.yml`) y registrar el nuevo digest inmutable `sha256:...` en almacenamiento durable autorizado.
7. **Ensayo previo sin tráfico público ni escrituras:**
   - Desplegar la nueva revisión con `--no-traffic`, `STORAGE_WRITE_ENABLED=false`, `AUTO_SYNC_ENABLED=false`, `STORAGE_ALLOW_EMPTY_BOOTSTRAP=false`, `STORAGE_REQUIRE_MANIFEST=true` y `maxScale=1`.
   - Verificar `GET /api/v1/health` (`storage_ready: true`) y `GET /api/v1/storage/status` (`remote_head_sha` coincide con el paso 5, `state: CLEAN`, sin `RECOVERY_REQUIRED` ni `CONFLICT`).
8. **Promoción controlada y reactivación:**
   - Confirmar nuevamente que la revisión saliente tiene 0 instancias escritoras activas.
   - Habilitar `STORAGE_WRITE_ENABLED=true` en la nueva revisión única (`maxScale=1`), promover tráfico gradualmente hasta 100%, ejecutar smoke tests de solo lectura y comprobar `storage/status`.
   - Re-habilitar `.github/workflows/keepalive-and-sync.yml` (`gh workflow enable keepalive-and-sync.yml`) solo cuando el servicio esté estable y verificado.

## 4. Alcance ensayable offline vs dependiente de producción

| Paso / Garantía | ¿Ensayable 100% offline? | Evidencia existente o ensayo realizable sin producción |
|---|---|---|
| Bloqueo de mutaciones en modo mantenimiento (`STORAGE_WRITE_ENABLED=false`) manteniendo lecturas | **Sí** | Cubierto en `tests/test_storage_reliability.py` (`test_33_canary_revision_never_publishes_migrations_or_writes`) y `tests/test_security.py`. |
| Arranque fail-closed sin bootstrap vacío (`STORAGE_ALLOW_EMPTY_BOOTSTRAP=false` → `RECOVERY_REQUIRED`) | **Sí** | Cubierto en `tests/test_storage_reliability.py` (`test_40_recovery_required_blocks_read_endpoints_from_creating_empty_db`). |
| Recuperación de historiales pendientes (`odds`/`injury`/`prediction`/`exclusions`) tras fallo de publicación y reinicio, preservando timestamps originales | **Sí** | Cubierto en `tests/test_integral_recovery.py` (`test_integral_pending_histories_recover_original_timestamps`) y `tests/test_storage_reliability.py`. |
| Protección de core local divergente (conserva archivo y bloquea sobrescritura destructiva) | **Sí** | Cubierto en `tests/test_storage_preservation.py` y `tests/test_integral_recovery.py` (`test_integral_fail_commit_restart_cas_and_grading`). |
| Verificación de manifiesto, SHA-256, CAS (`parent_commit`), bloqueo de escritor obsoleto y anti-truncamiento `001`–`007` | **Sí** | Cubierto en `tests/test_storage_preservation.py`, `tests/test_integral_recovery.py`, `scripts/release/test_recovery.py` (3/3 dentro de OCI). |
| Verificación de copia aislada con `scripts/verify_migration.py` y `validate_references` | **Sí** | Ejecutable offline sobre cualquier fixture sintético o copia aislada local. |
| Pausa/reactivación real de `.github/workflows/keepalive-and-sync.yml` y drenaje real de revisiones Cloud Run (`maxScale=1` sin solapamiento entre revisiones) | **No** *(requiere entorno real autorizado)* | Debe ejecutarse con runbook supervisado durante una ventana aprobada por el propietario. |
| Latencia real de descarga/subida del snapshot DuckDB en Hugging Face y comportamiento de clientes PWA físicos durante mantenimiento | **No** *(requiere red/entorno real o laboratorio físico)* | Validar con el tamaño real del Dataset y con el protocolo de PWA física. |

## 5. Consecuencias y condición de caducidad

- **Positivas:** Protege al 100% la integridad histórica (`F-STORE-007`), evita regresiones por escritores incompatibles y provee un protocolo auditable, determinístico y verificable en lugar de un rollback destructivo.
- **Riesgos asumidos si se aprueba:** Mayor tiempo medio de recuperación (MTTR) ante un defecto grave en producción, ya que exige construir, validar y promover un *forward-fix* en vez de conmutar inmediatamente tráfico a una revisión anterior.
- **Condición de cierre definitivo de `DEPLOY-02`:** Esta propuesta es estrictamente temporal. `DEPLOY-02` solo podrá marcarse cerrado operativamente cuando exista un segundo binario seguro genuinamente distinto (p. ej. candidato `vN` y candidato `vN+1`, ambos con `001`–`007` + `F-STORE-007` + `client_contract=2`), conservados ambos por digest en registro durable autorizado y ensayados en transición ida y vuelta sobre el fixture integral.
