# Etapa E — Quality Gates (Fase 0.7)

Base: `c2b7d9ed3936aac9158f6c5ab16e88c8fa5e5e9a`. Rama `feat/phase-0-quality-gates`, worktree exclusivo `phase-0-quality-gates`. Sin cambios en negocio, Docker, release ni documentación central compartida. No merge ni despliegue. Evidencia local comprobada el 2026-12-03 en Windows, Python 3.12.16, uv 0.13.12, Node 24.11.0; CI configura Ubuntu/Python 3.12/Node 22.

## Resultados comprobados

- `uv sync --locked --python 3.12`: OK. Solo nuevas dependencias QA: pytest-cov, pip-audit y Playwright; transitivas en uv.lock, sin actualización masiva de dependencias existentes.
- `uv run --no-sync pytest -q --cov --cov-report=json --cov-report=xml --cov-report=html --junitxml=reports/pytest.xml`: **225 passed**, 147.06s, dos avisos ScoreboardV2. 214 existentes + 11 pruebas de aislamiento. Cero skipped.
- Cobertura global: **81.04% líneas / 67.92% ramas**. [Todos los módulos](2026-12-03-quality-gates-coverage.md). `scripts/check_coverage.py`: OK.
- Ruff: lista completa del workflow ampliada con infraestructura QA, OK.
- En frontend: `npx.cmd tsc --noEmit` y `npm.cmd run build`: OK; SW generado. Persiste aviso de bundle grande.
- `uv run --no-sync python scripts/run_browser_contract.py`: **8/8 matriz**, UI 422, reintento/idempotencia, SW controlador y actualización con aviso/recarga: OK. Usa Chromium headless real y componentes reales empaquetados en harness sintético. Artefactos `reports/chromium.json`, `ui.json`, captura PNG y log de servidores.
- `uv run --no-sync pip-audit --format=json --output=python-audit.json`: sin vulnerabilidades.
- `npm.cmd --prefix frontend audit --json`: **5 vulnerabilidades: 1 crítica, 4 moderadas**; gate bloqueante.
- `git diff --check`: OK.

## Cobertura y progresión

Los pisos de `scripts/coverage-baseline.json` son la parte entera de cada medición, sin metas inventadas: global 81/67; seguridad 88/77; Paper Trading 87/80; parlay 82/70; StorageManager 79/66; Odds History 90/80; Injury History 89/76; Prediction History 86/71; temporal_integrity 86/80; migraciones 92/83; chat 80/63, chat_verifier 87/76 y verifier 80/66. hf_sync 57/0 merece prioridad: sus rutas remotas reales no se ejercitan y StorageManager utiliza backend simulado.

Brechas prioritarias: errores/ramas del Copiloto, recuperación/errores de StorageManager y adaptador HF con transporte falso. No probar HF real para subir cobertura. Cada nuevo caso crítico debe aumentar su piso con evidencia; nunca regenerar automáticamente pisos a la baja. La medición Linux debe compararse con esta base Windows antes de aprobar. JSON/XML/HTML incluyen código nunca importado. `coverage-gate.json` conserva valores reales y diferencias; las ramas y líneas se exigen por separado.

## Aislamiento y clasificación

`tests/conftest.py` instala antes de importar módulos los bloqueos de resolución DNS, connect/connect_ex y UDP sendto. Solo permite IPs loopback y localhost. Limpia variables de proveedores y desactiva tracing. Tests comprueban dominios Odds/HF/Vertex/ESPN/NBA, IP pública IPv4/IPv6, conexiones directas, UDP y loopback real. Es una barrera para sockets Python; no es un firewall para código nativo o subprocesos arbitrarios. Los tests actuales no lanzan proveedores por esas vías. Instalación y auditorías se ejecutan fuera de la fase offline; tests usan `--no-sync`.

Clasificación por módulo conservando rutas: `uv run --no-sync pytest -m unit`, `-m integration`, `-m security`, `-m contract`, `-m persistence`, `-m ml`. Son etiquetas combinables, no particiones. E2E se ejecuta mediante `scripts/run_browser_contract.py`; marcador e2e reservado para futuros tests pytest de navegador, sin simular un grupo inexistente.

## Regresiones conjuntas y contratos

La suite completa incluye migraciones 001–007, idempotencia, inmutabilidad, DATA-04 y parciales por lado (`test_prediction_history`, `test_odds_history`), Prediction/Injury History y cutoffs, picks/combinadas prepartido y auditoría de exclusiones (`test_paper_trading_temporal_integrity`), CAS/truncamiento/recuperación (`test_storage_reliability`), STAT-01/02 (`test_parlay`), presupuesto (`test_cache_efficiency`), deadline del Copiloto (`test_chat`) y seguridad (`test_security`). Son regresiones con fixtures; no validación de producción ni cierre de problemas estadísticos de Fase 1.

`test_client_contract` automatiza header y query client_contract=2, rechazo 409 anterior al trabajo pago, CORS permitido/denegado y preflight. La matriz reutiliza clientes TypeScript anteriores y actuales y comprueba nullable JSON por fetch real. Se actualizó el fixture del runner con slate fresco/fecha prepartido dinámica: el fixture anterior de enero 2026 era correctamente excluido por Etapa D. No se relajó elegibilidad. El harness UI responde 422 estructurado, verifica error visible, botón recuperado, ausencia de banner de éxito y reintento con misma clave. La persistencia sin inserción ante 422 la prueba el backend con DuckDB sintético. El SW real generado se registra, toma control, detecta cambio sintético y muestra Actualizar y recargar; al pulsar navega y recupera el componente.

## Hallazgos y limitaciones

**QG-01, crítica según npm audit**: cross-spawn 7.0.0–7.0.6, command injection Windows batch (GHSA-ghv9-86vm-4v8m). Reproducción `npm ci` y `npm audit --json` desde frontend. Moderadas: glob, minimatch, vite-plugin-pwa y workbox-build. No se ocultaron ni aceptaron excepciones; npm audit retorna no cero y mantiene CI roja hasta corrección coordinada. El inventario incluye herramientas de desarrollo; no demuestra explotación de la app desplegada. Revisar corrección focalizada con integrador, sin `audit fix --force`.

**QG-02, limitación de instrumentación**: el runner anterior devolvía 7/8 al candidato por fixture sin slate; corregido exclusivamente en scripts. Chromium pasa 8/8 ahora.

No se identificaron defectos funcionales adicionales en las regresiones ejecutadas. No equivale a ausencia de defectos. Pendiente manual: instalar PWA en Android/iOS y escritorio, abrir una versión anterior instalada, actualizar frontend/backend en ambos órdenes, comprobar aviso y conservación de sesión/estado, background/foreground, offline y recuperación, rechazo 409 y 422 con mensajes visibles; no mostrar guardado exitoso ni insertar combinada inválida. Registrar dispositivo, navegador, versiones/SHA, capturas y resultado. El harness no sustituye ese ensayo.

## CI, publicación y aceptación

CI conserva contents:read y concurrencia; incluye instalación locked, suite/JUnit/cobertura, pisos, Ruff, tsc, build, auditorías separadas y Chromium con historial Git completo. Reportes se suben con always, sin continue-on-error. Se revisaron fuentes oficiales checkout/setup-node/setup-uv: se migra runtime Node20 de acciones anteriores a versiones Node24 (checkout v5, setup-node v5, setup-uv v7); upload-artifact v4 sigue soportado. Referencias: https://github.com/actions/checkout, https://github.com/actions/setup-node, https://github.com/astral-sh/setup-uv, https://github.com/actions/upload-artifact.

Publicación y estado remoto se registran en el informe de entrega asociado. `gh` local sin autenticación; Git push sí disponible. Draft PR vía conector cuando sea posible. La aprobación queda pendiente de resolver QG-01, verificar CI del SHA final, ensayos manuales instalados y **repetir todos los gates después de integrar Release Engineering**. Docker/rollback corresponde al agente 3.

Para el integrador, sin sobrescribir ROADMAP/AUDIT/HANDOFF: registrar 0.7 implementada/validada localmente con limitaciones, agregar QG-01 como bloqueo, enlazar este informe y el SHA/PR/CI; conservar estados pendientes de Fase 1 y cierre operativo. No marcar Fase 0 aprobada por este informe.

## Registro de publicación

Implementación publicada: `dac60d62fc25159161c2731bfff85fdc0bfbc5a3` en origin/feat/phase-0-quality-gates. CI de ese candidato: https://github.com/gonzalo-agostino/nba-stats/actions/runs/47145346699. Comprobado por API: auditoría Python aprobada; TypeScript y build aprobados; job frontend falla en npm audit, como exige QG-01. Backend/Chromium todavía en ejecución al registrar esta evidencia. El commit documental posterior no modifica implementación; consultar los runs por el SHA final de la rama.

Apertura Draft PR intentada con conector GitHub: HTTP 403 `Resource not accessible by integration`. No es rechazo de revisión automática: faltan permisos del conector para crear PRs. `gh` tampoco está autenticado. Enlace manual preparado contra la rama base aprobada: https://github.com/gonzalo-agostino/nba-stats/compare/feat/paper-trading-temporal-integrity...feat/phase-0-quality-gates?expand=1. Título: Fase 0.7: offline quality gates, coverage and Chromium contracts. Abrir como Draft. No se solicitó ni ejecutó merge.

## QG-01 — Corrección focalizada (2026-12-03)

Continuación autorizada sobre `0c7525cb1019c9d5f15923d87343ac67394fa461`. Los resultados anteriores se conservan como historia; QG-01 queda corregido localmente en esta revisión. [Evidencia JSON versionada](2026-12-03-qg01-evidence.json) contiene auditorías completas antes/después, cambios de versiones, precache y cobertura. No se modificaron controles de CI, pisos, aislamiento, negocio, StorageManager, migraciones ni Docker. La corrección independiente F-STORE-007 no está integrada aquí.

### Diagnóstico actualizado

Ejecutados desde raíz: `npm.cmd --prefix frontend ci`, `npm.cmd --prefix frontend audit --json`, `npm.cmd --prefix frontend ls --all --json` y `npm.cmd --prefix frontend explain cross-spawn glob minimatch vite-plugin-pwa workbox-build`. Consultadas versiones/dependencias/engines/peers mediante `npm view` y contrastados los advisories GitHub actuales el 2026-12-03.

| Dependencia instalada inicialmente | Tipo / cadena | Advisory y severidad comprobada | Corrección publicada |
|---|---|---|---|
| cross-spawn 7.0.6 | Transitiva dev: vite-plugin-pwa → workbox-build → glob → foreground-child → cross-spawn | [GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m), crítica, inyección de argumentos batch Windows; afecta >=7.0.0 <7.1.0 o <6.0.7 | 7.1.0 / 6.0.7; aquí se elimina la cadena que lo incorpora |
| glob 11.1.0 | Transitiva dev: vite-plugin-pwa → workbox-build → glob | [GHSA-3g3m-2fjr-6pw4](https://github.com/advisories/GHSA-3g3m-2fjr-6pw4), moderada; cancelación sin detener recorrido; >=9 <13.0.7 y 14.0.0–14.0.1 | 13.0.7 / 14.0.2 para este advisory; ver restricción adicional abajo |
| minimatch 10.2.6 | Transitiva dev: vite-plugin-pwa → workbox-build → glob → minimatch | [GHSA-g3hv-75wg-m249](https://github.com/advisories/GHSA-g3hv-75wg-m249), moderada, amplificación de patrones >=7 <11.0.1; [GHSA-c859-jr93-m5j4](https://github.com/advisories/GHSA-c859-jr93-m5j4), moderada, escape no literal >=7.4 <=11.0.7 | 11.0.1 y 11.0.8 respectivamente; instalada finalmente 11.0.10 |
| vite-plugin-pwa 2.0.0 | Directa dev | Moderada propagada desde workbox-build; sin advisory propio en la auditoría | Se conserva 2.0.0, última publicada consultada |
| workbox-build 7.4.1 | Transitiva y peer de vite-plugin-pwa | Moderada propagada desde glob; sin advisory propio en la auditoría | Se conserva 7.4.1, última publicada consultada |

La copia separada de minimatch 5.1.9 usada por filelist no está dentro de los rangos informados y se conserva. `npm audit` cuenta cinco paquetes afectados, con cuatro advisories originales; no son cinco fallos independientes. El build se ejecuta en Node y recorre archivos locales: el impacto corresponde a herramientas de desarrollo/build/CI, incluida exposición Windows si reciben argumentos no confiables. Estas dependencias no forman parte del runtime JavaScript del navegador. Esto no elimina el riesgo de supply chain ni prueba que ninguna aplicación que use esos paquetes sea explotable.

### Selección y compatibilidad

Único override, acotado: `overrides.workbox-build.glob = "14.0.6"`. Se retienen versiones y rangos de todas las dependencias directas. No se ejecutó audit fix ni se aceptaron excepciones.

Justificación: Workbox 7.4.1 sigue declarando glob ^11.0.1; no ofrece actualización directa corregida. Downgradear vite-plugin-pwa a la versión que propone audit cambiaría el plugin principal y la cadena de generación PWA. glob 13.0.7 todavía declara minimatch ^10, que requeriría otra sustitución incompatible. La serie 14 declara minimatch 11 y conserva `require('glob').globSync(pattern, {cwd, follow, ignore})`, interfaz utilizada por Workbox (inspección de get-file-details.js y documentación de glob). Los cambios mayores incluyen eliminación de CLI y cambios de matcher/ignore; Workbox no usa CLI ni interfaces internas de matcher. [README oficial](https://github.com/isaacs/node-glob/blob/v14.0.6/README.md) y [changelog](https://github.com/isaacs/node-glob/blob/v14.0.6/changelog.md).

Al evaluar 14.0.2 se detectó además [GHSA-qxr8-q827-836c](https://github.com/advisories/GHSA-qxr8-q827-836c), moderada, límites de expansión de patrones ignore, afecta 13.0.5–14.0.5 y se corrige en **14.0.6**. Por ello se fijó 14.0.6, mínimo de esa serie que cubre todos los advisories consultados, en lugar de saltar a glob 15. La cadena final elimina foreground-child y cross-spawn. Compatibilidad comprobada en Windows Node 24; CI usa Node 22. glob admite Node 18/20/>=22; minimatch admite 20/>=22; plugin PWA exige >=20.19 y admite Vite 6; Workbox exige >=20. Vite permanece 6.4.6.

Lockfile: glob 11.1.0 → 14.0.6, minimatch 10.2.6 → 11.0.10, path-scurry 2.0.2 → 3.0.3, brace-expansion 5.1.0 → 5.1.2 y lru-cache anidado 11.5.3 → 11.5.4; nuevo @isaacs/nonrecursive-glob-match 1.1.0. Se retiran las herramientas CLI de glob y su cadena cross-spawn. Todos los cambios de versión quedan enumerados en evidencia JSON; sin actualización de React/Vite/TypeScript/Workbox/plugin PWA. Se usó npm install para reconciliar el lock: package-lock-only produjo inicialmente faltantes opcionales WASI al ejecutar npm ci; la instalación normal los reconcilió y la instalación limpia final pasó, sin añadir dependencias directas.

### Validaciones de esta corrección

- Instalación limpia `npm.cmd --prefix frontend ci`: OK; `npm audit --json`: **0 vulnerabilidades en todas las severidades**, frente a 1 crítica + 4 moderadas. `npm ls --all --json`: OK, sin dependencias inválidas; `npm explain` confirma el override y las versiones finales.
- En frontend `npx.cmd tsc --noEmit` y `npm.cmd run build`: OK, Vite y generateSW. Precache antes/después: **12 entradas idénticas incluyendo revisiones**, runtime Workbox con mismo hash. Persiste aviso histórico de bundle >500 kB.
- `uv run --no-sync python scripts/run_browser_contract.py`: **8/8 passed**, contratos nullable/client_contract=2, HTTP 409 y CORS real de la matriz; modal 422, ausencia de falso guardado exitoso, reintento con misma clave, SW controlador y aviso/actualización/recarga: OK, sin pageerrors. Backend comprueba además CORS rechazado y ninguna inserción ante 422.
- `uv run --no-sync pytest -q --cov --cov-report=json --cov-report=xml --cov-report=html --junitxml=reports/pytest.xml`: **225 passed, 2 warnings**, 129.68s. Incluye seguridad, persistencia sintética, contratos e idempotencia. Protección global de red sin cambios.
- Cobertura: **81.0444% líneas / 67.9152% ramas**; `uv run --no-sync python scripts/check_coverage.py`: OK, pisos globales y por módulo preservados.
- Ruff: lista completa de ci.yml, OK. `git diff --check`: OK.

Publicación en un commit independiente QG-01 sobre feat/phase-0-quality-gates. Consultar la [CI de esta rama](https://github.com/gonzalo-agostino/nba-stats/actions/workflows/ci.yml?query=branch%3Afeat%2Fphase-0-quality-gates) por el SHA publicado; el resultado y URL exacta se entregan tras verificar el run. El informe histórico conserva el bloqueo anterior sin presentarlo como resultado actual. Retirar el override cuando Workbox publique una cadena corregida compatible, después de repetir estos gates. La compatibilidad comprobada cubre la configuración actual; patrones nuevos requieren nueva validación. Siguen pendientes PWA instalada en dispositivos y repetición conjunta después de Release Engineering/F-STORE-007. Sin merge, producción, APIs pagas ni HF real.
