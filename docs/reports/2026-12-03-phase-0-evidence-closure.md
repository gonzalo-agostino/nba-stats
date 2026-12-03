# Cierre de evidencias técnicas — Fase 0

Base: `4200904a00129b5ff5b8cffba21ee7e46b9a5af3`, rama `release/phase-0-final`, [Draft PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8). Este informe amplía la evidencia anterior, sin sustituir los hallazgos históricos ni declarar cierre de Fase 0. SHA definitivo, runs y artefactos se registran en el PR y en `source-sha.txt` de cada ejecución; no se crea un commit documental después de validar para cambiar inadvertidamente el HEAD.

## Fixture integral y matriz requisito → prueba

`tests/integral_fixture.py` construye todos los esquemas mediante DDL core pre-001 y prefijos de las funciones reales de migración. No simula versiones borrando tablas del esquema final. Soporta como entrada pre-001 y 001–007. Cada tabla existente tiene dos filas; injury_captures agrega una captura de error explícita. Incluye un caso con referencias verificadas, JSON de 96 features numéricas, disponibilidad UTC, procedencia y grading; otro con NULL válidos y falta de referencias explícita. Las selecciones viven en legs_json (no existe tabla separada). Probabilidad sintética legacy se conserva como contenido, sin modificar ninguna fórmula ni afirmar calibración.

`contents` compara todas las columnas por clave y calcula SHA256 determinístico por fila. No sustituye integridad por conteos. Las filas antiguas se comparan proyectando sus columnas al migrar; las columnas nuevas se comprueban por esquema y migración repetida. Los timestamps de migración nuevos son del ensayo, no supuestos históricos. Los tests existentes siguen vigentes sin duplicar su matriz completa.

| Requisito | Test ejecutable | Resultado local |
|---|---|---|
| Esquemas pre-001 y 001–007, datos existentes, repetición, publicación y descarga | `test_every_supported_migration_prefix[0..7]` | PASS (8 casos) |
| Todas las tablas pobladas; NULL/no NULL, JSON, claves, hashes repetibles | `test_integral_optional_fields_and_hashes` | PASS |
| Fallo previo al commit; head intacto; core pendiente conservado al reiniciar | `test_integral_fail_commit_restart_cas_and_grading` | PASS |
| Respuesta perdida reconciliada; publicación durable; CAS/escritor obsoleto | mismo test + storage reliability 12/13/43 | PASS |
| Grading legítimo y borrado de combinada con recibo | mismo test + `test_grading_provenance_refresh_and_explicit_parlay_delete` | PASS |
| Odds, Injury, Prediction y exclusiones pendientes; marcadores/timestamps originales; reinicio y publicación | `test_integral_pending_histories_recover_original_timestamps` | PASS |
| Pérdida parcial, reemplazo igual conteo, features mutadas, referencias inválidas | `test_integral_corruption_cannot_publish[partial,same_count,historical,reference]` | PASS (4 casos) |
| Matriz por cada tabla histórica; eliminación/reemplazo/modificación | `test_historical_keys_content_and_timestamps` | conservar regresiones completas |
| Tabla desconocida, esquema incompleto, provenance, baseline realmente publicado, generaciones | tests storage preservation y storage reliability existentes | conservar regresiones completas |
| Gate release original 007 y roundtrip | `scripts/release/test_recovery.py` | conservar 3 casos |

Comando de matriz nueva: `uv run --no-sync pytest -v tests/test_integral_recovery.py`. Medición local focalizada: 15 PASS. El JUnit de la suite final determina el total combinado; no sumar suites compartidas. Recuperación de core divergente sigue fallando cerrada: se conserva el archivo y exige reconciliación, nunca descarta un grading pendiente. Esto es una limitación intencional, no recuperación automática general de todas las mutaciones.

## Benchmark mixto y límites

`scripts/benchmark_preservation.py --rows N` genera bundles enlazados para odds, injury, prediction/features, bindings, marcadores, exclusiones, auditoría, idempotencia, picks y combinadas. La distribución exacta está en cada JSON. El escenario da igual peso a 14 tablas, no infiere una distribución de producción inexistente. Cada snapshot lleva 96 features; warehouse/provenance mínimo y variantes NULL permanecen presentes. El conteo real se registra (redondeo a bundles completos), no se presenta el objetivo nominal como conteo exacto.

Proceso nuevo por tamaño 10k/100k/1M, sin credenciales ni HF real. RSS máximo total vía GetProcessMemoryInfo en Windows y getrusage en Linux; incluye memoria nativa, intérprete y preparación. tracemalloc mide pico Python; ambos máximos no son simultáneos y no se restan para afirmar memoria nativa exacta. CPU process_time incluye todos los hilos. cProfile mide tiempos propios de serialización/hashing en captura candidata; tiempos separados de baseline, captura candidata, comparación, inicialización, preparación/checksum de snapshot y publicación real de StorageManager contra fake HF con CAS. La publicación agrega una auditoría para evitar SKIPPED_UNCHANGED. Un hilo probe mide admisión al lock durante preparación/publicación, no throughput HTTP. Los locks de inicialización se registran separadamente en la lista; no afirmar que la captura de startup es breve.

La instrumentación tiene costo y las ejecuciones locales comparten host con QA: no son SLO productivos. El fake HF conserva bytes y commits en RAM y carece de latencia/red externa. Configuración Cloud Run ejecutable versionada no encontrada en `.github`, `scripts`, `configs`; los 2 CPU/2 GiB del roadmap son una referencia histórica, no configuración productiva verificada. No se consultó producción ni se comparó con un presupuesto supuesto.

Host local verificado: Windows 11, Python 3.12.16, 12 CPU lógicas y 16.221.278.208 B de RAM física (Win32_ComputerSystem). CI registra uname/lscpu/free y recursos Docker junto a los resultados; no se confunden con recursos Cloud Run. RSS Windows de la primera prueba 10k devolvió 0 por firma ctypes incompleta: corregida y el dato se descarta; Linux y ejecuciones posteriores usan métricas válidas.

Evaluación de escalabilidad: capture materializa filas con fetchall y conserva mapas de claves/digests O(N); features JSON elevan el tamaño transitorio. Comparación por bloques/fetchmany reduciría esa materialización, pero no el mapa O(N). Una comparación DuckDB mediante EXCEPT sobre columnas inmutables podría reducir memoria Python, aunque debe preservar exactamente normalización de legs_json, claves, adiciones de columnas, recibos, referencias y snapshot publicado. Hashing incremental exige el mismo snapshot consistente y no puede confiar en conteos. Son alternativas evaluadas, no cambios productivos: no hay SLO ni presupuesto de recursos verificado para aprobar una nueva implementación; las mediciones documentan el límite y exigen elegir recursos/latencia antes de producción. No se elude F-STORE-007 para acelerar.

Referencia local 100.016 filas mixtas: baseline 14,35 s; captura candidata 22,84 s; comparación 0,323 s; publicación 40,54 s; preparación snapshot 0,154 s; Python pico 92.529.108 B; RSS máximo 488.284.160 B; CPU 120,83 s; DB 23.867.392 B. Probe máximo de espera 0,0632 s. Inicialización 42,96 s; lock máximo de inicialización 20,87 s. Los artefactos finales contienen las tres mediciones Linux repetibles sobre OCI, incluidas las cifras 1M. No extrapolar cifras no medidas. No se cambió la preservación ni se optimizó sin un presupuesto objetivo verificado.

## OPS-01 — construcción fijada y dos builds limpios

Hatchling `1.33.0` queda fijado en build-system.requires. Constraints exactas con hashes de wheels: packaging 26.4, pathspec 1.1.1, pluggy 1.7.0, tomlkit 0.15.3, trove-classifiers 2026.9.21.13 y editables 0.6. `require-build-hashes=true` bloquea dependencias nuevas sin hash; editables fue detectada por el hook editable y agregada explícitamente. No se desactiva aislamiento de build. `uv.lock` registra las constraints; no se actualizan masivamente dependencias runtime. Se verifica descarga limpia `uv sync --locked --no-cache --verbose`, no sólo una caché previa. La opción es experimental en uv 0.13.12 fijado por digest; cualquier actualización de uv requiere revalidación.

Fuentes primarias de metodología: [uv build dependencies y hashes](https://docs.astral.sh/uv/concepts/projects/build/), [uv settings](https://docs.astral.sh/uv/reference/settings/). Los metadatos/hash PyPI usados están versionados en `scripts/release/build-constraints.json` y pyproject.toml. Las restricciones no instalan herramientas de build como dependencias productivas; la resolución aislada efectiva queda en `build-resolution-{validation,rebuilt}.log` y se verifica contra el inventario exacto. No se depende de desactivar aislamiento ni de agregar paquetes QA al runtime.

Release workflow realiza dos `docker buildx build --no-cache` independientes, ambos Linux/amd64. `compare_builds.py` compara inventarios productivos, sistema, materiales base y versiones efectivas de construcción de logs; comprueba ambos imports, LightGBM, UID 1000, directorios escribibles y arranque health sin red/credenciales. Retiene ambos OCI y checksums. Cualquier diferencia de inventarios bloquea CI; diferencias de digest por timestamps/metadatos se registran en clean-build-comparison.json. No se afirma reproducibilidad bit a bit. El segundo es un **rebuild**, no un rollback operativo.

## DEPLOY-02 — alternativa operativa

**NO-GO para rollback activo.** Las ramas anteriores disponibles carecen de alguna combinación de F-STORE-007/Quality Gates/OPS-01 o representan el mismo código funcional. No hay una alternativa segura con una razón operativa independiente que justifique otro binario. Inventar un cambio para obtener otro digest o llamar rollback al rebuild incumpliría el requisito. No se produjo ni ensayó transición entre dos binarios operativamente distintos. No se publica artefacto identificado como rollback.

Ante incidente: detener y drenar totalmente escritor/scheduler; conservar pendientes y último head durable; mantenimiento/lectura verificada y corrección hacia adelante. Nunca restaurar snapshot antiguo ni activar escritor incompatible. Esta ausencia mantiene abierto DEPLOY-02 aunque todos los controles automatizados del candidato pasen.

## PWA y almacenamiento durable

[Guía física específica](2026-12-03-pwa-physical-protocol.md), runner HTTPS LAN `scripts/release/pwa_lab.py`, smoke `scripts/release/check_pwa_lab.py`. Builds reales old/new, APIs sintéticas aisladas con autenticación real de laboratorio, selección por state.json, 409 real y 422 inyectado explícitamente para UI. El evaluador temporal real se prueba en pytest; no confundir inyección con evaluación. Sesión, HTTPS, manifest y SW se comprueban automatizadamente en cuatro combinaciones. Android/iOS/Windows físicos siguen pendientes del propietario.

Artefactos Actions conservan SHA, ambos OCI, digests, checksums, inventarios, JUnit, cobertura, benchmark y logs. CI normal conserva auditorías/Chromium. Recuperar el artifact del run cuyo head_sha coincida, verificar ZIP digest del API, checksum de cada tar y manifiesto OCI de build.json/index.json antes de importar con `skopeo copy oci-archive:candidate.oci.tar docker-daemon:nba-release:recovered`. Repetir smoke offline. Retención 30 días: no constituye almacenamiento permanente para rollback.

Opciones **sin ejecutar y sujetas a autorización**: GHCR privado bajo el propietario, copiando el OCI aprobado por digest y evitando etiquetas mutables como única referencia; o Artifact Registry Docker en el proyecto/región de GCP que el propietario confirme, con permisos mínimos y política de retención aprobada. Infraestructura existente menciona Cloud Run pero no define registro, proyecto ni permisos verificables. Ningún registro fue creado ni recibió imágenes. También puede autorizarse archivo durable del OCI+evidencias con checksum y copia independiente; verificar recuperación antes de promoción. No depender sólo del artifact temporal ni de una URL firmada transitoria.

## Veredictos y revisión

Validación automatizada del candidato: condicionada a CI y OCI del SHA final, sin umbrales reducidos. Aceptación técnica completa: pendiente de PWA física y decisión sobre criterio de rollback obligatorio. Rollback activo: NO-GO. Producción: NO-GO por pruebas físicas, ausencia de rollback operativo, presupuesto de recursos/SLO no aprobado y almacenamiento durable sin autorizar. No se cierra Fase 0 ni se inicia Fase 1.

Limitaciones aceptables con alcance explícito: fixture enteramente sintético, latencia de red no modelada, contención estadística preservada sin afirmar calibración, core divergente bloqueado para reconciliar, builds con inventarios fijados sin promesa bit a bit. No implican autorización de merge ni despliegue.
