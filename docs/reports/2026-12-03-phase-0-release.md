# Etapa F: candidato y recuperaci?n (NO-GO)

Base aprobada: c2b7d9ed3936aac9158f6c5ab16e88c8fa5e5e9a. Rama: fix/phase-0-release-reproducibility. No despliegues ni escrituras reales. Trabajo exclusivamente en phase-0-release. No se modificaron m?dulos funcionales, lockfile ni Quality Gates del agente 2.

## OPS-01

Dockerfile usa ?ndices OCI inmutables Python 3.12 slim bookworm y uv 0.13.12. Verificados mediante GET autenticado an?nimo al registry: encabezado Docker-Content-Digest coincide con SHA256 de los bytes del ?ndice. Python ?ndice 44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64, hijo linux/amd64 1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d. uv ?ndice 9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb, hijo linux/amd64 aa68833df3c4719948a57565dc7e2e7c536acd1dd63145ebc4ffbfb721c82116.

Dependencias: uv sync --locked --no-dev, sin fallback ni descarga alternativa de Python. Instalaci?n editable conserva project_root=/home/user/app. UID 1000, directorios data y artifacts escribibles. LightGBM conserva libgomp1. PORT conserva contrato Cloud Run. Apt usa snapshot Debian 20261201T000000Z; resuelve contra ese archivo fijo, conserva verificaci?n de firmas y omite ?nicamente expiraci?n del ?ndice hist?rico. Registrar versiones efectivas en system-packages.txt. No se afirma reproducibilidad bit a bit: timestamps, build backend hatchling no fijado en build-system, disponibilidad de archivos, herramientas CI y metadatos de capas siguen siendo l?mites. No se modific? pyproject para fijar hatchling por estar fuera de responsabilidad; coordinar con integrador.

.dockerignore usa allowlist de fuentes/configuraci?n, excluye datos, secretos, tests, frontend y artefactos. El instalador no copia datos reales.

## Hallazgo bloqueante F-STORE-007

Reproducido con scripts/release/test_recovery.py::test_007_exclusion_truncation_must_be_blocked: tras restaurar un snapshot con una exclusi?n, eliminarla localmente y publicar devuelve durable=True. storage.py incluye paper_trading_exclusions en CRITICAL_TABLES y conteos, pero sync_to_remote no la compara contra baseline en su condici?n anti-truncamiento. El test existente de 007 cubre recuperaci?n de pendientes, no esta p?rdida. No se altera StorageManager sin coordinaci?n. Integrador debe a?adir protecci?n y repetir el runner. La prueba permanece roja deliberadamente como gate. Revisar tambi?n idempotency_keys (fuera de ALL_COUNTED_TABLES) y prop_line_provenance (contada pero fuera del control anti-truncamiento); no asumir que un manifiesto garantiza preservaci?n de contenido.

## Runner y evidencia

Desde checkout limpio: uv sync --locked --python 3.12; uv run --no-sync python scripts/release/validate.py. Ejecuta suite completa de referencia y pruebas release adicionales con JUnit y logs. Fixtures sint?ticos versionados en tests/test_storage_reliability.py (InMemoryFakeHFBackend, CAS, commits at?micos, fallos, escritor obsoleto), test_odds_history.py, test_injury_history.py, test_prediction_history.py, test_paper_trading_temporal_integrity.py y test_client_contract.py. No contactan HF real. Prueba adicional calcula hashes de todas las filas/tablas antes/despu?s de migraciones repetidas y restauraci?n. Los historiales vac?os de ese seed no prueban preservaci?n no vac?a: complementan las pruebas espec?ficas existentes, no sustituyen un ensayo integral poblado del candidato final. Pendiente ampliar fixture integral para demostrar exactamente todos los campos/referencias de 001..007 en una ?nica recuperaci?n. No reconstruir features, referencias ni timestamps retrospectivamente.

Workflow independiente release-validation.yml construye linux/amd64, guarda OCI, digest en build.json, SHA en source-sha.txt, inventarios, UID, imports, permisos y startup sin red/credenciales. Ensaya suite sobre imagen con herramientas dev a?adidas en capa descartable; el artefacto productivo conserva solo dependencias productivas. No publica a registros. No es ensayo de rollback entre dos binarios distintos.

Recuperaci?n desde otra computadora: descargar artifact release-linux-amd64-<SHA> del run, verificar archive.sha256; comparar digest OCI de build.json con index.json del tar. Importar con skopeo copy oci-archive:candidate.oci.tar docker-daemon:nba-release:recovered. Repetir imports/arranque y runner offline. La suma del tar NO es el digest OCI. Retenci?n Actions: 30 d?as; descargar antes de expirar o conservar en almacenamiento autorizado antes de promover.

## DEPLOY-02 y pol?tica de rollback

Antecedente informado: cd62cd8ac7ebf2fd2d270902dd49a46fbd7921a8, sha256:20968237308d3401fdaf152c5bddd62dca039d92e368b89e7d8373e9c7b48801, 16 etapas/130 regresiones, ?nicamente 003. git ls-remote origin no devolvi? rama/tag de rollback ni ese SHA. No hay direcci?n de registro o URL recuperable del artefacto informado: su existencia no pudo comprobarse; no afirmar ausencia global a partir de un digest sin repositorio. gh local no autenticado. No usarlo como escritor sobre 004..007.

Rollback autorizado futuro: mantener el esquema 001..007 y el ?ltimo snapshot durable, conservar toda informaci?n posterior al corte. Elegir imagen previamente ensayada con las mismas protecciones temporales, estad?sticas, client_contract=2 y manifiesto. Si falta imagen compatible, detener escrituras y usar mantenimiento/lectura verificada; corregir hacia adelante. Nunca activar autom?ticamente un escritor antiguo ni restaurar un snapshot hist?rico sobre el head. Recuperaci?n de corrupci?n: conservar evidencia local/remota, reconciliar aditivamente pendientes e idempotencia y publicar con CAS del head actual; si no puede demostrarse preservaci?n exacta, NO-GO y bloqueo de escrituras.

## Procedimiento operativo futuro (NO ejecutado)

1. Publicar frontend de transici?n solo tras aprobaci?n: manejar ambos contratos y errores nullable sin presentar probabilidades estimadas como calibradas.
2. Validar PWA instalada y navegador, service worker previo/nuevo, cach?, login/logout, client_contract=2; usar scripts/browser-contract.md.
3. Integrar Quality Gates y fixes bloqueantes; construir candidato definitivo desde SHA exacto, archivar digest OCI y ensayar recuperaci?n/rollback sobre ese artefacto.
4. Preparar Cloud Run sin tr?fico y sin permisos de escritor; comprobar health/imports/vol?menes. maxScale=1 no evita escritores de revisiones diferentes.
5. Suspender scheduler externo y registrar estado para reactivaci?n.
6. Bloquear temporalmente todas las rutas de escritura, incluidas tareas internas; comprobar respuesta efectiva.
7. Drenar solicitudes y tareas del escritor anterior, publicar pendientes y retirar su capacidad de escritura. No basta redistribuir tr?fico.
8. Fijar ?ltimo commit remoto durable; descargar DB/manifiesto del mismo SHA; conservar copia y hashes sin secretos.
9. En copia aislada aplicar migraciones 003..007 (001/002 deben constar), repetir y comprobar cero migraciones adicionales; no backfill retrospectivo.
10. Publicar DB y manifiesto en un ?nico commit CAS contra head comprobado, ?nicamente desde escritor autorizado.
11. Descargar ambos del nuevo SHA; verificar checksum, tama?o, esquema, 7 migraciones, conteos y hashes completos de filas; validar referencias y todos los timestamps/disponibilidades, bindings, provenance, exclusiones e idempotencia. Conteos solos no bastan.
12. Habilitar tr?fico gradualmente tras verificar persistencia durable y unicidad del escritor; desbloquear escrituras solo con controles 007 corregidos.
13. Smoke de salud, contrato 2, elegibilidad prepartido, autorizaci?n y estado storage. Mantener scheduler suspendido hasta comprobar estabilidad; reactivar una ?nica instancia autorizada.
14. Recuperaci?n: detener escritores, preservar pendientes, restaurar ?ltimo par verificado y reconciliar sin p?rdida ni fechas inventadas; comprobar antes de publicar.
15. Rollback: volver exclusivamente a imagen compatible ensayada usando el head durable actual. Si no existe, mantenimiento y correcci?n hacia adelante; no downgrade de esquema ni de pol?tica.
16. GO solo despu?s de CI y Quality Gates integrados, artefactos recuperables, fixture integral no vac?o, ensayo del digest definitivo y autorizaci?n operativa. NO-GO ante truncamiento, referencias/timestamps distintos, CAS ambiguo, pendiente sin recuperar, escritor obsoleto, PWA incompatible o evidencia ausente. Este informe NO declara GO.

## Resultado local comprobado

Windows, Python 3.12.16, uv 0.13.12. `uv sync --locked --python 3.12` exitoso; suite 214 tests aprobados. Release: un test de roundtrip aprobado y un test anti-truncamiento 007 fallido (durable=True). Ruff scripts/release aprobado. Frontend build (incluye TypeScript) aprobado. Docker no instalado: digest de candidato y compatibilidad OCI pendientes del workflow. No confundir los digests verificados de bases con el digest del candidato. No se ejerci? rollback real.

## Evidencia remota verificada del candidato 5ef8c1f

SHA del c?digo ensayado: 5ef8c1fbe8d4593dad32fc0d1f244f182dbab1de. Draft PR: https://github.com/gonzalo-agostino/nba-stats/pull/6 (base aprobada feat/paper-trading-temporal-integrity).

CI verde: https://github.com/gonzalo-agostino/nba-stats/actions/runs/47144929142 . Construcci?n y validaci?n OCI: https://github.com/gonzalo-agostino/nba-stats/actions/runs/47144929661 . Build, inventarios, imports, UID/permisos y arranque sin credenciales/red externa aprobados. La suite dentro de la imagen termin? exit=0; el gate adicional termin? exit=1, reproduciendo el bloqueante 007. Workflow global rojo correctamente. La instalaci?n dev se hizo antes de cortar la red, sin credenciales reales; las pruebas se ejecutaron con --network none.

Plataforma linux/amd64. Manifest OCI exportado por ambos outputs de una ?nica construcci?n: sha256:36658e3f6985c00754942a0a0c955d0938a18ef327dfb5c1e890b14e01ae0191. Config del contenedor productivo: sha256:6ec848afa1aa8148498c3ea91c1d5cf4f7e8698d2e9184ee4f7ef170c93b8410. No confundir con la imagen temporal que agrega herramientas dev.

Artefacto recuperable (275342066 bytes ZIP): https://github.com/gonzalo-agostino/nba-stats/actions/runs/47144929661/artifacts/15747635004 . ZIP SHA256: cc80861e36556b1bcf2110bca066b9cf43246afdf287192044543c335bae32b4. Expira 2027-01-02. Incluye candidate.oci.tar, checksum del tar, build.json, image.json, inventarios productivos, startup/health y JUnit/logs de ambas suites. La suma ZIP es distinta de la suma del tar y del digest OCI. Las versiones efectivas instaladas est?n en python-packages.json y system-packages.txt del artefacto.

Consulta GitHub REST releases: lista vac?a; git ls-remote refs de rollback/tags: vac?o. La ausencia de release/rama recuperable est? comprobada; el digest anterior sin nombre de registro sigue sin poder localizarse globalmente.

Esta actualizaci?n documental no cambia el candidato ensayado. El candidato definitivo con Quality Gates integrados a?n debe construirse y repetirse. Se mantienen NO-GO y los l?mites del fixture integral indicados arriba.
