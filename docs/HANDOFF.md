# Handoff — Estado Actual del Proyecto

> **Última actualización:** 2026-12-03 (UTC-3)
> **Rama activa de trabajo:** `feat/paper-trading-temporal-integrity` (basada en `feat/prediction-history` @ `384a5eb` + merge documental de `docs/restore-master-roadmap` @ `c216990`)
> **Repositorio remoto:** `https://github.com/gonzalo-agostino/nba-stats`

## 1. Estado de ramas y commits (comprobado)

| Rama | SHA (HEAD comprobado) | Estado respecto a `origin` | Rol / Contenido |
| --- | --- | --- | --- |
| `main` | `831df22` | Sincronizada (`origin/main`) | Producción / base estable hasta PR #3 (Fase 0.5) |
| `fix/pwa-api-contract` | `9e92a31` | Publicada (`origin/fix/pwa-api-contract`) | PR #5 (Draft) — DEPLOY-01 compatibilidad API/PWA |
| `feat/odds-history` | `69dce7d` | Publicada (`origin/feat/odds-history`) | PR #4 (Draft) — Fase 0.6a historial Point-in-Time de cuotas |
| `feat/phase-0-integration` | `bec7f75` | Publicada (`origin/feat/phase-0-integration`) | Rama de integración que combina `main` + PR #5 (`4e674d3`) + PR #4 (`bec7f75`) |
| `feat/injury-history` | `5f2d576` *(implementación `5087842` + docs/CI `2d0ec23` + registro CI `5f2d576`)* | Publicada (`origin/feat/injury-history`) | Fase 0.6b (Etapa B) — historial Point-in-Time de lesiones NBA + gobernanza/documentación |
| `feat/prediction-history` | `384a5eb` *(base `2d0ec23`)* | Publicada (`origin/feat/prediction-history`) | Fase 0.6c (Etapa C) — historial Point-in-Time de predicciones y vínculos de mercado (`005_prediction_history`), CI verde |
| `docs/restore-master-roadmap` | `c216990` *(base `5f2d576`)* | Publicada (`origin/docs/restore-master-roadmap`) | Restauración del roadmap maestro (25 implementaciones) y auditoría histórica sin alterar código |
| `feat/paper-trading-temporal-integrity` | *(en desarrollo)* | Rama de trabajo local (base `384a5eb` + merge `c216990`) | Reconciliación documental + cierre DATA-04 (Etapa C) + Etapa D (integridad temporal de Paper Trading) |

## 2. Pull Requests activos en GitHub (comprobado vía API pública)

- **PR #5 (Draft, abierto):** `fix/pwa-api-contract` → `main` — *DEPLOY-01 · Compatibilidad del contrato API y actualización PWA* — https://github.com/gonzalo-agostino/nba-stats/pull/5
- **PR #4 (Draft, abierto):** `feat/odds-history` → `main` — *Fase 0.6a: historial Point-in-Time de cuotas* — https://github.com/gonzalo-agostino/nba-stats/pull/4
- **PR de `feat/injury-history` (Fase 0.6b):** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/phase-0-integration`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/phase-0-integration...feat/injury-history?expand=1`
- **PR de `feat/prediction-history` (Fase 0.6c):** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/injury-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/injury-history...feat/prediction-history?expand=1`
- **PR de `docs/restore-master-roadmap`:** Pendiente de apertura como Draft PR (`gh` CLI no autenticado localmente):
  - URL sugerida (contra `feat/injury-history`): `https://github.com/gonzalo-agostino/nba-stats/compare/feat/injury-history...docs/restore-master-roadmap?expand=1`

## 3. Estado de CI (comprobado)

- `main` (`831df22`): Run #14 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47088534665
- `fix/pwa-api-contract` (`9e92a31`): Run #18 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47096953271
- `feat/odds-history` (`69dce7d`): Run #16 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47090389187
- `feat/phase-0-integration` (`bec7f75`): Run #19 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47106653915
- `feat/injury-history` (`5087842`): Run #20 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47109268052
- `feat/injury-history` (`2d0ec23`, docs + Ruff CI): Run #21 `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110391709
- `feat/injury-history` (`5f2d576`, registro CI): Run `47110806281` `success` — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110806281
- `feat/prediction-history` (`384a5eb`, Fase 0.6c): Run `47114828551` `success` (Backend `pytest & ruff` + Frontend `tsc & vite build`) — https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551

## 4. Validaciones locales comprobadas

- `feat/injury-history` (`5087842`/`2d0ec23`): `uv run pytest -v` **199 passed**, Ruff y build PWA en verde.
- `feat/prediction-history` (`384a5eb`): `uv run pytest -q` **207 passed**, Ruff y `git diff --check` en verde. Informe técnico: [`docs/reports/2026-12-03-fase-0.6c-prediction-history.md`](reports/2026-12-03-fase-0.6c-prediction-history.md).
- `docs/restore-master-roadmap` (`c216990`): diff exclusivamente documental (4 archivos: `docs/ROADMAP.md`, `docs/AUDIT.md`, `AGENTS.md`, `docs/HANDOFF.md`); `git diff --check` verificado.

## 5. Próxima tarea recomendada

1. Corregir hallazgo confirmado `DATA-04` para el cierre de **Etapa C — Prediction History** en `feat/paper-trading-temporal-integrity`.
2. Implementar **Etapa D — Integridad temporal de Paper Trading** (política centralizada, validación servidor de picks y combinadas, auditoría de exclusiones y suite de regresiones).
3. Validar suite completa, actualizar documentación y publicar `feat/paper-trading-temporal-integrity` con CI verde.

## 6. Bloqueantes y observaciones operativas

- **GitHub CLI sin autenticar en esta máquina:** `gh` responde `To get started with GitHub CLI, please run: gh auth login`. Por ello, los PRs deben abrirse desde GitHub Web o tras autenticar `gh` con un token autorizado.
- **Directorio local no versionado `nba-stats/`:** En el entorno local donde se generó este handoff existe un subdirectorio untracked `nba-stats/` (aparente copia anidada local). **No debe commitearse ni agregarse al repositorio.**
- **Restricciones vigentes:** No hacer merge automático a `main`, no desplegar a producción, no escribir en Hugging Face real y no consumir APIs pagas sin autorización explícita.

## 7. Nota de continuidad — restauración del roadmap maestro

El roadmap original contiene 25 implementaciones principales en cuatro fases (0: 7; 1: 7; 2: 5; 3: 6). Consultar `docs/ROADMAP.md` para el plan completo y `docs/AUDIT.md` para el registro histórico de hallazgos. Los estados de implementación, CI, merge y despliegue deben mantenerse separados. No borrar tareas futuras cuando se actualice el handoff.

Base histórica comprobada al 2026-12-03: `feat/injury-history` en `5f2d576fa45fa0697c27da8c7d040ed52375aaa3`, CI [47110806281](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47110806281) verde; avance posterior en GitHub: `feat/prediction-history` en `384a5eb40c67428d6f65145947fc7948cbfd1f77`, CI [47114828551](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47114828551) verde (pendiente de revisión/aprobación). Etapas D/E/F pendientes. Rollback 003 local `cd62cd8ac7ebf2fd2d270902dd49a46fbd7921a8`, digest `sha256:20968237308d3401fdaf152c5bddd62dca039d92e368b89e7d8373e9c7b48801` reportado, no disponible remotamente al corte; recuperar/ensayar sustituto y validar 004/005 antes del cierre operativo. Sin merge a main ni despliegue sin aprobación.
