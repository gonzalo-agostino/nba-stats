# Handoff — Estado Actual del Proyecto

> **Última actualización:** 2026-12-03 (UTC-3)
> **Rama activa de trabajo:** `feat/injury-history`
> **Repositorio remoto:** `https://github.com/gonzalo-agostino/nba-stats`

## 1. Estado de ramas y commits (comprobado)

| Rama | SHA (HEAD comprobado) | Estado respecto a `origin` | Rol / Contenido |
| --- | --- | --- | --- |
| `main` | `831df22` | Sincronizada (`origin/main`) | Producción / base estable hasta PR #3 (Fase 0.5) |
| `fix/pwa-api-contract` | `9e92a31` | Publicada (`origin/fix/pwa-api-contract`) | PR #5 (Draft) — DEPLOY-01 compatibilidad API/PWA |
| `feat/odds-history` | `69dce7d` | Publicada (`origin/feat/odds-history`) | PR #4 (Draft) — Fase 0.6a historial Point-in-Time de cuotas |
| `feat/phase-0-integration` | `bec7f75` | Publicada (`origin/feat/phase-0-integration`) | Rama de integración que combina `main` + PR #5 (`4e674d3`) + PR #4 (`bec7f75`) |
| `feat/injury-history` | `2d0ec23` *(implementación `5087842` + docs/CI `2d0ec23`)* | Publicada (`origin/feat/injury-history`) | Fase 0.6b (Etapa B) — historial Point-in-Time de lesiones NBA + gobernanza/documentación |

## 2. Pull Requests activos en GitHub (comprobado vía API pública)

- **PR #5 (Draft, abierto):** `fix/pwa-api-contract` → `main` — *DEPLOY-01 · Compatibilidad del contrato API y actualización PWA* — https://github.com/gonzalo-agostino/nba-stats/pull/5
- **PR #4 (Draft, abierto):** `feat/odds-history` → `main` — *Fase 0.6a: historial Point-in-Time de cuotas* — https://github.com/gonzalo-agostino/nba-stats/pull/4
- **PR de `feat/injury-history` (Fase 0.6b):** Pendiente de apertura como Draft PR porque `gh` CLI no está autenticado en el entorno local (`gh auth login` requerido o creación manual desde la web de GitHub):
  - URL sugerida (contra `feat/phase-0-integration`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/phase-0-integration...feat/injury-history?expand=1`
  - URL alternativa (contra `main`): `https://github.com/gonzalo-agostino/nba-stats/compare/main...feat/injury-history?expand=1`

## 3. Estado de CI (comprobado)

- `main` (`831df22`): Run #14 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47088534665
- `fix/pwa-api-contract` (`9e92a31`): Run #18 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47096953271
- `feat/odds-history` (`69dce7d`): Run #16 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47090389187
- `feat/phase-0-integration` (`bec7f75`): Run #19 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47106653915
- `feat/injury-history` (`5087842`): Run #20 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47109268052
- `feat/injury-history` (`2d0ec23`, docs + Ruff CI): Run #21 `success` (Backend `pytest & ruff` + Frontend `tsc & vite build`) — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110391709

## 4. Validaciones locales comprobadas en `feat/injury-history`

- `uv run pytest -v`: **199 passed** en 65.29s (Python 3.12.16, Windows).
- `uv run ruff check` en módulos de `injury_history`, `odds_history`, `injuries`, `migrations`, `storage` y sus tests: **All checks passed**.
- Frontend (`frontend/`): `npx.cmd tsc --noEmit` + `npm.cmd run build`: **0 errores**, bundle y PWA generados correctamente.

## 5. Próxima tarea recomendada

1. Abrir el Draft PR para `feat/injury-history` (ver URLs en sección 2) con una cuenta autenticada de GitHub.
2. Revisar el informe técnico [`docs/reports/2026-12-03-fase-0.6b-injury-history.md`](reports/2026-12-03-fase-0.6b-injury-history.md) y decidir estrategia de merge de `feat/phase-0-integration` + `feat/injury-history`.
3. Iniciar **Etapa C — Prediction History** (historial Point-in-Time de predicciones enlazado con `odds_history` e `injury_history`) en una nueva rama de desarrollo a partir de la base integrada.

## 6. Bloqueantes y observaciones operativas

- **GitHub CLI sin autenticar en esta máquina:** `gh` responde `To get started with GitHub CLI, please run: gh auth login`. Por ello, los PRs deben abrirse desde GitHub Web o tras autenticar `gh` con un token autorizado.
- **Directorio local no versionado `nba-stats/`:** En el entorno local donde se generó este handoff existe un subdirectorio untracked `nba-stats/` (aparente copia anidada local). **No debe commitearse ni agregarse al repositorio.**
- **Restricciones vigentes:** No hacer merge automático a `main`, no desplegar a producción, no escribir en Hugging Face real y no consumir APIs pagas sin autorización explícita.
