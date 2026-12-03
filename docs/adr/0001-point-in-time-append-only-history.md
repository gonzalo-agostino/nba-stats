# ADR-0001: Tablas Append-Only Point-in-Time con Marcador de Disponibilidad Local y Semántica Explícita de Ausencia

- **Estado:** Aceptado (implementado en Fase 0.6a y Fase 0.6b)
- **Fecha:** 2026-12-03
- **Ámbito:** `src/nba_stats/data/odds_history.py`, `src/nba_stats/data/injury_history.py`, `src/nba_stats/data/migrations.py`, `src/nba_stats/data/storage.py`

## Contexto

NBA Stats necesita construir un historial auditable de cuotas de player props (Fase 0.6a) y reportes de lesiones NBA (Fase 0.6b) para alimentar futuras etapas de *Prediction History* y backtesting causal sin *data leakage*.

Los desafíos técnicos principales son:
1. Los proveedores externos (The Odds API, ESPN) pueden fallar, devolver payloads parciales, omitir timestamps o entregar elementos en distinto orden.
2. Un jugador que no aparece en un reporte de lesiones de ESPN no necesariamente está sano/disponible.
3. El backend corre en contenedores efímeros con DuckDB local sincronizado periódicamente contra un Dataset privado de Hugging Face mediante `StorageManager` (CAS).

## Decisión

1. **Almacenamiento estrictamente append-only:**
   - Las capturas y observaciones se insertan una sola vez por `capture_id` UUID y ordinals canónicos determinísticos (invariantes al orden de los elementos en el payload).
   - `StorageManager` incluye estas tablas en `CRITICAL_TABLES` y bloquea cualquier publicación remota que reduzca el conteo de filas respecto al baseline remoto.
2. **Elegibilidad causal mediante tabla de disponibilidad local (`*_capture_availability`):**
   - Una captura solo es visible en consultas Point-in-Time después de que se registra su `available_at` UTC (`observed_at <= available_at <= cutoff`).
   - Las consultas rechazan timestamps naive (sin zona horaria) y excluyen capturas futuras o sin confirmar.
3. **Semántica explícita de completitud y ausencia (Injury History):**
   - `injury_captures.completeness` clasifica explícitamente cada intento en `complete`, `partial`, `empty`, `provider_error` o `timeout`.
   - Jamás se sintetiza un estado `AVAILABLE` a partir de la ausencia de un jugador (`absence_semantics = "unknown_not_available"`, `confirmed_available = False`).
4. **Resolución de identidad conservadora (*fail-closed*):**
   - Solo se asigna `nba_player_id` ante coincidencia única exacta contra `players`; los casos ambiguos o conflictivos quedan trazados y las consultas por jugador fallan cerrado.
5. **Recuperación local en startup:**
   - Al restaurar el snapshot remoto en `StorageManager`, se fusionan las capturas y marcadores locales no publicados del mismo `storage_repo` (`recover_observations` y `recover_injury_history`) sin inventar timestamps y abortando con `ConstraintException` si una captura local contradice a la remota.

## Consecuencias

- **Positivas:** Elimina *data leakage* por reloj/disponibilidad, preserva evidencia de fallos de proveedores, evita falsos positivos de disponibilidad y protege contra truncamiento silencioso en sincronizaciones.
- **Compromisos aceptados:** Si un contenedor pierde su disco local antes de confirmar el snapshot + manifiesto en Hugging Face, las capturas todavía no sincronizadas se pierden (documentado en código, `docs/ARCHITECTURE.md` y `docs/AUDIT.md`). Además, la resolución conservadora deja `nba_player_id = NULL` en nombres no normalizados o ambiguos hasta contar con un mapeo externo verificado.
