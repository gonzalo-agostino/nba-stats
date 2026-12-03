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
