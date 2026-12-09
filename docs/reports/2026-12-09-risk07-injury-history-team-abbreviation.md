# Informe Técnico — Corrección de `team_abbreviation` en Lesiones (`RISK-07` · Fase C)

> **Fecha:** 2026-12-09 (UTC-3)
> **Rama de trabajo:** `fix/injury-history-team-abbreviation` (desde `main` @ `ce5b42b`)
> **Alcance:** Corrección del parser de equipo en historial Point-in-Time de lesiones (`injury_history.py`) y agrupación `by_team` (`injuries.py`) sin mutar historial append-only ni modificar el modelo activo (`legacy-prod-20261126`).
> **Estado:** Implementado y validado offline en rama; pendiente de revisión, merge a `main` y despliegue.

---

## 1. Causa raíz verificada (`RISK-07`)

Durante la auditoría del snapshot durable `d1ef6a6d` (`docs/AUDIT.md` / `docs/reports/2026-12-07-shadow-evaluation-dashboard.md`) se comprobó que `6.260/6.260` observaciones en `injury_observations` tenían `team_abbreviation = NULL` y `raw_team_abbreviation = NULL`, dejando `confirmed_out_by_team` y `wowy_signal_coverage` en `0.0%`.

Al inspeccionar el payload real servido por el endpoint público de ESPN (`https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries`):
- Cada bloque de equipo en `payload["injuries"]` tiene únicamente `{"id": ..., "displayName": "Atlanta Hawks", "injuries": [...]}` **sin** la clave anidada `"team"`.
- La estructura `"team"` (con `"abbreviation"` y `"displayName"`) reside dentro de cada ítem en **`item["athlete"]["team"]`**.
- Adicionalmente, los atletas en el feed actual omiten `athlete["id"]`, pero proveen `athlete["displayName"]` y `athlete["team"]` (28 equipos, 96 ítems en el muestreo observado, 0 ítems sin `athlete.team.abbreviation`).

El código previo en `parse_injury_capture()` y `InjuryService.get_injuries()` leía exclusivamente `team_block.get("team", {}).get("abbreviation")`, produciendo siempre `None` / `""`.

---

## 2. Archivos modificados y decisiones técnicas

| Archivo | Cambio realizado |
| --- | --- |
| `src/nba_stats/data/injury_history.py` | Añadido `ESPN_TEAM_DISPLAY_NAME_TO_NBA_ABBR` (30 franquicias NBA) y `extract_espn_team_abbreviations(team_block, item)` con precedencia determinística y *fail-closed*; actualizado `parse_injury_capture()` para resolver el equipo por ítem y validar `athlete["team"]`. |
| `src/nba_stats/api/injuries.py` | Actualizado `InjuryService.get_injuries()` para poblar `by_team` mediante `extract_espn_team_abbreviations(team_block, item)` manteniendo intactos `by_name` y la reexportación de `ESPN_TO_NBA_ABBR`. |
| `tests/test_injury_history.py` | Añadido test `test_live_espn_payload_team_abbreviations_confirmed_out_and_append_only_preservation` con fixture representativo del esquema real de ESPN, validando las 6 abreviaturas no estándar (`GS`, `NO`, `NY`, `SA`, `UTAH`, `WSH`), fallback por `displayName`, detección de `athlete.team` malformado, integración con `confirmed_out_by_team`, `InjuryService.get_injuries()` y preservación append-only de filas históricas `NULL`. |
| `docs/AUDIT.md`, `docs/HANDOFF.md`, `docs/reports/2026-12-09-risk07-injury-history-team-abbreviation.md` | Registro de evidencia y actualización de estado de `RISK-07`. |

### Precedencia y semántica *fail-closed* de `extract_espn_team_abbreviations`

1. `item["athlete"]["team"]["abbreviation"]` (fuente primaria real de ESPN, exacta incluso ante traspasos).
2. `team_block["team"]["abbreviation"]` (compatibilidad con esquema/fixtures legados).
3. `team_block["abbreviation"]`.
4. Si existe abreviatura no vacía en (1)–(3): normaliza con `ESPN_TO_NBA_ABBR` y devuelve `(raw_abbr, nba_abbr)`.
5. Si no hay abreviatura, busca `displayName` en la misma jerarquía contra `ESPN_TEAM_DISPLAY_NAME_TO_NBA_ABBR` y devuelve `(None, nba_abbr)` sin inventar `raw_team_abbreviation`.
6. En cualquier otro caso devuelve `(None, None)`.

### Preservación histórica y modelo activo

- **Historial append-only intacto:** No se modifican, borran ni rellenan retrospectivamente las filas históricas existentes en `injury_observations` que tenían `team_abbreviation = NULL`.
- **Modelo activo intacto:** `OddsService._resolve_out_player_ids()` sigue resolviendo bajas por `by_name`, cuya salida permanece inalterada; `tracked_picks` y el ROI oficial no cambian.

---

## 3. Resultados de pruebas y validación offline

Ejecución 100 % offline (`APP_ENV=test`, `HF_DATASET_REPO=""`, `HF_TOKEN=""`, `THE_ODDS_API_KEY=""`) sobre Windows / Python 3.12.16:

| Verificación | Comando | Resultado |
| --- | --- | --- |
| Pruebas dirigidas Fase C | `uv run --no-sync pytest -q tests/test_injury_history.py tests/test_unified_features.py tests/test_model_versioning.py tests/test_leakage.py` | **27 passed** (`21.53 s`) |
| Suite backend completa | `uv run --no-sync pytest -q --cov --cov-report=json` | **339 passed**, 0 failed (`258.52 s`) |
| Pisos de cobertura | `uv run --no-sync python scripts/check_coverage.py` | **`Coverage floors passed`** (Global: `84.75%` líneas / `70.86%` ramas; `injury_history.py`: `91.02%` líneas / `79.63%` ramas vs piso `89%`/`76%`) |
| Lint estático | `uv run --no-sync ruff check --select F821 src/ tests/ scripts/` y Ruff focalizado sobre los 3 archivos modificados | **`All checks passed!`** |
| Higiene de diff | `git diff --check` | **Sin errores** (exit 0) |

---

## 4. Limitaciones, riesgos pendientes y veredicto

- **No retroactivo sobre capturas previas:** Las `6.260` observaciones previas con `team_abbreviation = NULL` en producción permanecen inmutables (append-only). La cobertura de `team_abbreviation` y `confirmed_out_by_team` comenzará a crecer únicamente en capturas nuevas posteriores al despliegue de este fix.
- **Identidad por nombre (`RISK-03`):** En el payload real observado, `athlete["id"]` está ausente (`0/96`), por lo que la resolución a `nba_player_id` sigue dependiendo de `matched_catalog_name` conservador (`resolve_injury_players`); nombres ambiguos o ausentes de `players` continúan fallando cerrado.
- **Ramas aún sin integrar:** No se ejecutó en esta rama la suite de Chromium/frontend ni el despliegue en Cloud Run; se requiere autorización explícita del propietario para merge a `main` y despliegue.
- **Veredicto Fase C:** **GO para revisión e integración en Draft PR (`fix/injury-history-team-abbreviation`)**, **NO-GO automático a `main`/producción sin autorización del propietario**.
