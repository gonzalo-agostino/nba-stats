# AGENTS.md — Instrucciones permanentes para agentes en NBA Stats

Este archivo define las reglas permanentes de persistencia, continuidad, calidad, seguridad y operación para cualquier agente (local u online, desde cualquier computadora) que trabaje en el repositorio `gonzalo-agostino/nba-stats`.

## 1. Regla permanente de persistencia y continuidad

Todo el desarrollo de NBA Stats debe quedar publicado y documentado en GitHub. El proyecto se desarrolla con agentes online y desde diferentes computadoras, por lo que **ninguna información crítica puede depender exclusivamente del estado local**.

- Toda decisión, avance, hallazgo, bloqueante y validación debe quedar versionada en Git.
- Antes de iniciar una tarea, leer [`docs/HANDOFF.md`](docs/HANDOFF.md), [`docs/ROADMAP.md`](docs/ROADMAP.md) y [`docs/AUDIT.md`](docs/AUDIT.md).
- Antes de crear documentación nueva, inspeccionar la documentación existente (`README.md`, `docs/`, `scripts/`) para reutilizarla y actualizarla sin duplicaciones.
- **No inventar información histórica** que no pueda verificarse en el repositorio, historial Git, PRs o ejecuciones de CI.
- **Diferenciar siempre resultados informados de resultados comprobados** (indicando comando, entorno, SHA o URL de CI cuando se afirma que algo fue comprobado).

## 2. Mapa de documentación centralizada

| Archivo / Directorio | Propósito |
| --- | --- |
| `AGENTS.md` | Instrucciones permanentes para todos los agentes. |
| `README.md` | Guía práctica de uso, inicio rápido local, CLI y vista general del proyecto. |
| `docs/ROADMAP.md` | Roadmap completo y estado verificado de cada fase/etapa. |
| `docs/HANDOFF.md` | Estado actual, ramas activas, SHAs, PRs, próxima tarea y bloqueantes. |
| `docs/AUDIT.md` | Hallazgos confirmados, riesgos pendientes y correcciones aplicadas. |
| `docs/ARCHITECTURE.md` | Arquitectura vigente del backend, almacenamiento, ML, simulador, agente IA y frontend PWA. |
| `docs/DEPLOYMENT.md` | Procedimientos de despliegue, persistencia DuckDB/HF, artefactos, recuperación y rollback. |
| `docs/reports/` | Informes técnicos reproducibles por cada implementación relevante. |
| `docs/adr/` | Registros de decisiones arquitectónicas relevantes (ADR). |

## 3. Definition of Done obligatoria

Ninguna implementación se considera terminada hasta cumplir **todos** los puntos siguientes:

1. Código completo en una rama de desarrollo identificada (`feat/...` o `fix/...`).
2. Tests y fixtures reproducibles versionados en `tests/` (sin llamadas reales a APIs pagas ni a Hugging Face).
3. Migraciones (`src/nba_stats/data/migrations.py`) y scripts necesarios (`scripts/`) versionados.
4. Suite completa y regresiones ejecutadas (`uv run pytest -v`, `uv run ruff check ...`, y en `frontend/`: `npx tsc --noEmit` + `npm run build`).
5. Diff revisado (`git status`, `git diff`) verificando ausencia de archivos temporales, secretos o cambios fuera de alcance.
6. Informe técnico guardado en `docs/reports/`.
7. `docs/ROADMAP.md` actualizado.
8. `docs/HANDOFF.md` actualizado (rama, SHA, PR, estado de CI, próxima tarea y bloqueantes).
9. Commit realizado sobre la rama de desarrollo.
10. Push de la rama a GitHub (`origin/<rama>`).
11. Draft PR abierto en GitHub cuando corresponda (o enlace/instrucción registrada en `docs/HANDOFF.md` si la sesión no tiene token de API GitHub configurado).
12. CI verificada y registrada (URL del run y resultado).

## 4. Artefactos y reproducibilidad

- No dejar scripts importantes exclusivamente en directorios temporales.
- No depender de rutas absolutas de una computadora específica en código, tests, scripts ni documentación.
- Versionar los runners de validación y benchmarks dentro de `scripts/` o `tests/`.
- Guardar resultados extensos como artefactos de CI o releases de GitHub según corresponda.
- Cuando se publiquen imágenes OCI, hacerlo únicamente en un registro autorizado de contenedores e identificarlas por digest (`sha256:...`).
- Documentar en `docs/DEPLOYMENT.md` cómo recuperar y verificar cada artefacto desde otra computadora.
- No publicar artefactos de rollback sin verificar previamente su integridad (checksums, esquema, compatibilidad) y contar con autorización explícita.

## 5. Seguridad (prohibiciones absolutas)

Nunca commitear ni publicar:

- Archivos `.env`, `.env.local` o cualquier `*.env` con secretos.
- Tokens, credenciales o API keys (`HF_TOKEN`, `THE_ODDS_API_KEY`, `CRON_API_TOKEN`, `API_ACCESS_TOKEN`, credenciales GCP/Vertex).
- Bases de datos reales (`data/warehouse/nba.duckdb`, backups o dumps productivos).
- Datos privados o información personal no pública.
- Archivos temporales innecesarios, logs con secretos, dependencias instaladas (`node_modules/`, `.venv/`) o directorios de build (`frontend/dist/`).

## 6. Restricciones operativas

**Autorizado:**
- Commit y push sobre ramas de desarrollo (`feat/...`, `fix/...`).
- Ejecución de tests, linters, builds locales y validaciones offline con fixtures sintéticos o copias aisladas sin acceso a red.

**No autorizado sin aprobación explícita del propietario del repositorio:**
- Merge automático a `main`.
- Despliegue a producción (Hugging Face Spaces, Vercel u otro entorno productivo).
- Escrituras en el repositorio real de Hugging Face (`HF_DATASET_REPO`).
- Consumo de APIs pagas (The Odds API, Vertex AI / LLMs pagos).
- Modificaciones destructivas del historial Git (`git push --force`, `git reset --hard` sobre commits publicados, rebase de ramas compartidas).

## 7. Convenciones técnicas clave del repositorio

- **Backend:** Python 3.12+ gestionado con `uv` (`uv sync --locked --python 3.12`).
- **Base de datos:** DuckDB con migraciones aditivas e idempotentes en `src/nba_stats/data/migrations.py`. Nunca eliminar columnas/tablas ni mutar predicciones o picks históricos.
- **Datos Point-in-Time:** Las tablas de historial (`odds_observations`, `injury_captures`, `injury_observations`) son append-only y usan tablas de disponibilidad local (`*_capture_availability`) para garantizar consultas causales (`observed_at <= available_at <= cutoff`).
- **Tests:** Deben correr 100% offline (`APP_ENV=test`, `HF_DATASET_REPO=""`, `HF_TOKEN=""`, `THE_ODDS_API_KEY=""`).
- **Windows PowerShell:** Si la política de ejecución bloquea scripts `.ps1`, invocar `npx.cmd` y `npm.cmd` para comandos del frontend.

## 8. Preservación del roadmap maestro y del historial de decisiones

- `docs/ROADMAP.md` es el plan maestro de NBA Stats (25 implementaciones principales: 0.1–0.7, 1.1–1.7, 2.1–2.5 y 3.1–3.6). Debe conservar las tareas futuras, subdivisiones, alcance técnico, prioridades, dependencias, criterios de aceptación, bloqueantes y evidencia histórica, incluso cuando todavía no exista código para ellas.
- GitHub es la fuente de verdad del código, ramas, commits y CI; las decisiones aprobadas y los informes históricos también son fuentes del **plan**. No eliminar una tarea planificada por no poder encontrar un commit que la implemente. Etiquetarla como planificada, pendiente o propuesta; no inventar resultados.
- Actualizar estados y evidencias sin resumir destructivamente, eliminar, renumerar, reemplazar o ampliar el alcance aprobado sin autorización. Si se difiere, descarta o sustituye una tarea, registrar la decisión, motivo y aprobación; conservar trazabilidad.
- Diferenciar planificada, en implementación, implementada, validada localmente, CI aprobada, integrada en rama, integrada en main, desplegada y cerrada operativamente. No inferir despliegue de un merge, ni cierre estadístico de una contención, ni pruebas propias de un informe de agente.
- `docs/HANDOFF.md` mantiene el estado de trabajo actual; no reemplaza al roadmap. `docs/AUDIT.md` conserva todos los identificadores históricos (ML-*, STAT-*, DATA-*, PT-*, OPS-*, CACHE-*, FRONT-*, AI-*, TEST-*, PIT-*, STORE-*, PARLAY-*, DEPLOY-*, AUD-* y RISK-*) y sus relaciones con las fases. Reconciliar IDs equivalentes, no perderlos ni convertir hipótesis en defectos confirmados.
- Antes del commit documental, verificar que los 25 IDs principales sigan presentes y que los requisitos previos y futuros relevantes no hayan desaparecido. Conservar las fuentes, enlaces por SHA, limitaciones y la próxima tarea autorizada. Para actualizar una rama que avanzó, reconciliar su documentación; no sobrescribir trabajo de otros agentes.
- El roadmap no autoriza por sí mismo nuevas implementaciones, despliegues, uso de datos reales o APIs pagas. Respetar aprobación por etapa y las restricciones operativas anteriores.
