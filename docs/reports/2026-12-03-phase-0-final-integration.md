# Integraci?n final de Fase 0 ? candidato en validaci?n

Fecha: 2026-12-03. Rama: release/phase-0-final. Sin merge a main ni despliegue.

Base c2b7d9ed3936aac9158f6c5ab16e88c8fa5e5e9a. Merges no destructivos, en orden: 54f1703b8eb7f2d2e8f46f44a384c877bd25698d, b4e89f53f1a15b403b2d0dd2c6957b263d9b442d, e1da7b3036bb8e7ed0ab4e516c02ecc9d26a9d18. Ancestro com?n comprobado: base funcional. Sin conflictos Git.

Se habilitan ambos workflows para release/** sin despliegue. Gate release conserva cobertura y pisos, carga expl?citamente la pol?tica offline para pruebas adicionales. Ruff incorpora preservation y su matriz. Override focalizado Workbox glob@14.0.6 preservado: retirarlo cuando exista alternativa oficialmente compatible y corregida, con auditor?a y regresiones repetidas.

Validaci?n local Windows/Python 3.12.16: uv sync --locked correcto; colecci?n y ejecuci?n real: 274 passed en 227,35 s; cobertura l?neas 81,23%, ramas 68,34%; pisos existentes aprobados. Gate recuperaci?n ampliado 3/3; compara hashes de todas las filas de todas las tablas del fixture no vac?o en tablas protegidas, migraciones repetidas, publicaci?n, respuesta perdida y restauraci?n. Reutiliza fixture de preservaci?n sin duplicar su matriz. No equivale todav?a a un fixture de negocio integral con todos los campos opcionales/referencias poblados y migraciones desde cada esquema anterior. Matrices existentes cubren corrupci?n, CAS, grading, borrado, pendientes y escritor obsoleto separadamente.

npm ci correcto; npm audit 0 vulnerabilidades; pip-audit sin vulnerabilidades conocidas. TypeScript y build PWA correctos, 12 entradas precache, sw.js generado. Chromium 8/8, sin errores de p?gina ni solicitudes externas. Ruff del alcance storage/release correcto. Evidencia detallada en reports de CI.

Preservaci?n: pol?ticas expl?citas y rechazo de tablas desconocidas; firmas de claves y columnas inmutables; referencias y disponibilidad comprobadas. Baseline adoptado desde snapshot publicado, incluso respuesta perdida. No se sustituye por conteos. capture usa fetchall y diccionarios Python O(filas); preparaci?n hace dos capturas fuera del lock de escritura, copia/checkpoint dentro. Memoria y serializaci?n requieren presupuesto medido antes de producci?n.

Benchmark ampliado parametrizable 10k/100k/1M: sigue siendo escalamiento de auditor?a, no distribuci?n representativa. 10k: baseline 0,854 s, comparaci?n/captura 0,983 s, total 1,837 s, pico Python 8.266.745 bytes, DB 1.585.152 bytes. 100k: 8,670 s / 9,504 s / 18,174 s, pico 86.003.722 bytes, DB 5.255.168 bytes. Con tracemalloc y cargas concurrentes: no extrapolar. RSS, locks, publicaci?n completa y mezcla representativa pendientes; configuraci?n Cloud Run no verificada. Resultados 1M en artefacto cuando finalice.

OPS-01: Docker local ausente; validaci?n linux/amd64 delegada al workflow existente, sin registro externo. Python/uv fijados por digest, instalaci?n productiva --locked --no-dev. Hatchling y dependencias de construcci?n siguen sin bloqueo transitivo: no afirmar reproducibilidad bit a bit. No hay digest final aprobado hasta completar OCI en SHA final.

DEPLOY-02: NO-GO rollback activo. No se produjo ni ensay? segundo binario distinto seguro compatible 001?007. Ante incidente: detener totalmente escritor y scheduler, conservar pendientes y ?ltimo head durable, mantenimiento/lectura verificada y correcci?n hacia adelante. Nunca promover revisi?n incompatible ni restaurar snapshot antiguo sobre head actual.

DEPLOY-01 / protocolo manual pendiente: en Android, iOS y escritorio instalar cliente anterior; ensayar frontend primero y backend primero; aviso de actualizaci?n, recarga, sesi?n, background/foreground, offline/reconexi?n, 409, 422, reintentos con misma clave y ausencia de falso guardado exitoso. Registrar dispositivo/SO/versiones/SHA/resultado. Chromium headless no sustituye dispositivos f?sicos.

Artefactos: workflow release retiene OCI, checksum de tar, build.json con digest, source-sha, inventarios, logs sanitizados, JUnit y benchmark 30 d?as; CI conserva cobertura/auditor?as/Chromium. Recuperar desde Actions del SHA exacto, verificar archive.sha256 y digest build.json frente a manifiesto OCI antes de importar. URL/tama?o/digest deben comprobarse tras ejecuci?n, no inferirse del artefacto anterior. Almacenamiento durable autorizado necesario antes de despliegue.

Veredicto actual: NO-GO aprobaci?n t?cnica y NO-GO producci?n. Pendientes: suite/pisos finales y CI del HEAD, OCI final recuperable, benchmark representativo con RSS/locks/publicaci?n, fixture integral completo, rollback entre binarios y PWA f?sica. QG-01 y F-STORE-007 integrados; OPS-01, DEPLOY-01 y DEPLOY-02 no cerrados operativamente. No comienza Fase 1. Se preservan hallazgos hist?ricos y las 25 implementaciones.

Codificaci?n: algunos informes originales contienen signos ? donde se perdi? el car?cter; comprobado con lectura UTF-8. No se reconstruyen palabras autom?ticamente sin fuente fiable. La visualizaci?n mojibake de PowerShell sin UTF-8 es un problema distinto.

## Evidencia de publicaci?n inicial

C?digo ensayado localmente: `22414a63e2cb55525c830df7a438652a8449432c` (cambios funcionales equivalentes a la suite local). [Draft PR #8](https://github.com/gonzalo-agostino/nba-stats/pull/8). Push correcto. API del conector rechaz? creaci?n 403; autenticaci?n Git local permiti? crear el borrador. [CI inicial](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47154114788) y [OCI inicial](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47154114925), en curso al registrar. Un commit documental posterior cambia HEAD y exige ambos workflows nuevamente.

Benchmark 1.000.000 filas audit completado: baseline 94,307 s, segunda captura/comparaci?n 93,300 s, total 187,607 s; CPU 184,813 s; pico Python 847.677.140 bytes; DuckDB 44.314.624 bytes; copia 0,014 s. No equivale a publicaci?n completa ni mezcla representativa. RSS no medido; muestra puntual concurrente del proceso alcanz? aproximadamente 2 GB de working set (no es RSS m?ximo instrumentado). No hay recursos Cloud Run verificados para comparaci?n. No se declara aceptable para producci?n.

Nuevo m?dulo preservation: cobertura local 93,08% l?neas / 85,94% ramas; pisos agregados 93/85 sin reducir existentes.
