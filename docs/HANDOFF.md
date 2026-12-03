# Handoff — Estado Actual del Proyecto

> **Última actualización:** 2026-12-03 (UTC-3)
> **Rama activa de trabajo:** `feat/prediction-history`
> **Repositorio remoto:** `https://github.com/gonzalo-agostino/nba-stats`

## 1. Estado de ramas y commits (comprobado)

| Rama | SHA (HEAD comprobado) | Estado respecto a `origin` | Rol / Contenido |
| --- | --- | --- | --- |
| `main` | `831df22` | Sincronizada (`origin/main`) | Producción / base estable hasta PR #3 (Fase 0.5) |
| `fix/pwa-api-contract` | `9e92a31` | Publicada (`origin/fix/pwa-api-contract`) | PR #5 (Draft) — DEPLOY-01 compatibilidad API/PWA |
| `feat/odds-history` | `69dce7d` | Publicada (`origin/feat/odds-history`) | PR #4 (Draft) — Fase 0.6a historial Point-in-Time de cuotas |
| `feat/phase-0-integration` | `bec7f75` | Publicada (`origin/feat/phase-0-integration`) | Rama de integración que combina `main` + PR #5 (`4e674d3`) + PR #4 (`bec7f75`) |
| `feat/injury-history` | `2d0ec23` *(base aprobada de Etapa C)* | Publicada (`origin/feat/injury-history`) | Fase 0.6b (Etapa B) — historial Point-in-Time de lesiones NBA + gobernanza/documentación |
| `feat/prediction-history` | *(commit Etapa C en publicación)* | Publicada (`origin/feat/prediction-history`) | Fase 0.6c (Etapa C) — historial Point-in-Time de predicciones + vínculos de mercado (`005_prediction_history`) |

## 2. Pull Requests activos en GitHub (comprobado vía API pública)

- **PR #5 (Draft, abierto):** `fix/pwa-api-contract` → `main` — *DEPLOY-01 · Compatibilidad del contrato API y actualización PWA* — https://github.com/gonzalo-agostino/nba-stats/pull/5
- **PR #4 (Draft, abierto):** `feat/odds-history` → `main` — *Fase 0.6a: historial Point-in-Time de cuotas* — https://github.com/gonzalo-agostino/nba-stats/pull/4
- **PR de `feat/injury-history` (Fase 0.6b):** Pendiente de apertura como Draft PR porque `gh` CLI no está autenticado en el entorno local (`gh auth login` requerido o creación manual desde la web de GitHub):
  - URL sugerida (contra `feat/phase-0-integration`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/phase-0-integration...feat/injury-history?expand=1`
- **PR de `feat/prediction-history` (Fase 0.6c):** Pendiente de apertura como Draft PR porque `gh` CLI no está autenticado en el entorno local:
  - URL sugerida (contra `feat/injury-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/injury-history...feat/prediction-history?expand=1`

## 3. Estado de CI (comprobado)

- `main` (`831df22`): Run #14 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47088534665
- `fix/pwa-api-contract` (`9e92a31`): Run #18 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47096953271
- `feat/odds-history` (`69dce7d`): Run #16 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47090389187
- `feat/phase-0-integration` (`bec7f75`): Run #19 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47106653915
- `feat/injury-history` (`5087842`): Run #20 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47109268052
- `feat/injury-history` (`2d0ec23`): Run `47110391709` `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110391709
- `feat/prediction-history`: *Verificación de GitHub Actions al publicar el commit de Etapa C.*

## 4. Validaciones locales comprobadas en `feat/prediction-history`

- `uv run pytest -q`: **207 passed** (Python 3.12.16, Windows, `APP_ENV=test`, sin HF ni APIs pagas).
- `uv run ruff check` en alcance CI ampliado (incluyendo `prediction_history.py` y `test_prediction_history.py`): **All checks passed**.
- `git diff --check`: **OK**.

## 5. Próxima tarea recomendada

1. Abrir el Draft PR para `feat/prediction-history` (ver URL en sección 2) con una cuenta autenticada de GitHub.
2. Revisar el informe técnico [`docs/reports/2026-12-03-fase-0.6c-prediction-history.md`](reports/2026-12-03-fase-0.6c-prediction-history.md).
3. Iniciar **Etapa D — Integridad temporal de Paper Trading** en una nueva rama a partir de `feat/prediction-history` una vez aprobada la Etapa C.

## 6. Bloqueantes y observaciones operativas

- **GitHub CLI sin autenticar en esta máquina:** `gh` responde `To get started with GitHub CLI, please run: gh auth login`. Por ello, los PRs deben abrirse desde GitHub Web o tras autenticar `gh` con un token autorizado.
- **Directorio local no versionado `nba-stats/`:** En el entorno local donde se generó este handoff existe un subdirectorio untracked `nba-stats/` (aparente copia anidada local). **No debe commitearse ni agregarse al repositorio.**
- **Restricciones vigentes:** No hacer merge automático a `main`, no desplegar a producción, no escribir en Hugging Face real y no consumir APIs pagas sin autorización explícita.
