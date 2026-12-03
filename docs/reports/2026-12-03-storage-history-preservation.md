# F-STORE-007 ? Preservaci?n estructural de snapshots

Base: c2b7d9ed3936aac9158f6c5ab16e88c8fa5e5e9a. Rama independiente fix/storage-history-preservation. Evidencia recuperada con git show desde e1da7b3036bb8e7ed0ab4e516c02ecc9d26a9d18: ?nicamente informe Etapa F y scripts/release/test_recovery.py. No cherry-pick de Docker, dependencias ni workflows.

## Reproducci?n comprobada antes del fix

Windows, Python 3.12.16, uv 0.13.12. Comando: uv run --no-sync pytest -q scripts/release/test_recovery.py. Resultado antes de cambios funcionales: 1 passed, 1 failed. El gate sembr? un remoto simulado con una exclusi?n 007, restaur? localmente, borr? la fila y public?. SyncResult devolvi? durable=True, status=SYNCED; el assert not result.durable fall?. No se utiliz? Hugging Face real. El mismo archivo se conserva sin debilitar y su gate se invoca desde la suite est?ndar.

## Dise?o y pol?ticas

preservation.py es la fuente ?nica de clasificaci?n. CRITICAL_TABLES y ALL_COUNTED_TABLES se derivan de ella; idempotency_keys queda incluida en ambos y en manifiestos nuevos. Los manifiestos anteriores siguen siendo legibles: el baseline se deriva del archivo real verificado, no de conteos declarados ausentes. No se exige migraci?n 008 ni se cambia el formato del manifiesto.

| Categor?a | Tablas | Pol?tica |
|---|---|---|
| Historial append-only | schema_migrations, grading_audit_log, odds_observations, injury_captures, injury_observations, prediction_runs, prediction_snapshots, prediction_market_bindings, paper_trading_exclusions | Preservar todas las claves y todas las columnas hist?ricas existentes |
| Disponibilidad | odds_capture_availability, injury_capture_availability, prediction_run_availability | Preservar claves, timestamps y contenido; comprobar referencias requeridas |
| Idempotencia | idempotency_keys | Preservar clave compuesta, hash, operaci?n, respuesta y fecha; el esquema/lookup actuales no tienen expiraci?n. Un TTL futuro requiere dise?o expl?cito y tests; no se simula expiraci?n inexistente |
| Picks mutables por grading | tracked_picks | Preservar clave y campos originales; permitir status, actual_value, profit_units, graded_at, grading_method y odds_source |
| Combinadas y selecciones | tracked_parlays, legs_json | Preservar campos originales y selecci?n; permitir campos de grading. Resolver game_id sint?tico/ausente a real es leg?timo, cambiar referencia real no. Eliminar exige recibo DELETE_PARLAY nuevo en audit log; servicio lo registra en la misma transacci?n de borrado |
| Referencias actuales | prop_line_provenance | Puede actualizarse al refrescar la cuota, no es historial append-only. Si la cuota actual permanece id?ntica, no se permite perder sus referencias. Capturas/ordinales no nulos deben resolver en odds_observations |
| Warehouse mutable / cach? | teams, players, games, team_game_logs, player_game_logs, team_rosters, ingestion_log, prop_lines, game_odds | Cambios leg?timos permitidos; se conserva el guard existente contra games totalmente vac?o |

Para hist?ricos, las filas se comparan por clave primaria y SHA256 de columnas inmutables con serializaci?n determinista. Esto detecta p?rdidas parciales, reemplazos con conteo igual y modificaciones in situ. Se proyectan las columnas existentes en el baseline para permitir adiciones de columnas; se incorporan columnas nuevas al baseline solo despu?s de CAS exitoso. Una tabla nueva sin pol?tica bloquea publicaci?n: ninguna migraci?n futura puede omitir silenciosamente su clasificaci?n. La suite comprueba cobertura exacta de todas las tablas del esquema.

El baseline se captura del snapshot descargado fijado al SHA remoto, despu?s de checksum/tama?o y antes de migraciones/recuperaci?n. Tambi?n se valida la preservaci?n del remoto al preparar la restauraci?n. Despu?s de publicaci?n exitosa (incluida reconciliaci?n de respuesta perdida) se adopta el baseline del snapshot realmente publicado; nunca el archivo vivo que pudo recibir nuevas escrituras durante upload. Se mantienen locks, generaciones, CAS y bloqueo de escritores obsoletos.

Recuperaci?n: historiales pendientes mantienen mecanismos repo-scoped existentes y timestamps originales. Las tablas core carecen de metadatos suficientes para decidir si un grading local divergente es m?s nuevo que el remoto: si su contenido local no est? en remoto, se bloquea antes de reemplazar el archivo local. Operador debe conservar ambas copias y reconciliar, sin inventar orden temporal. No se publica ni se descarta silenciosamente idempotencia pendiente. No es una recuperaci?n autom?tica general de mutaciones core; esa limitaci?n es expl?cita.

## Costo

No se agregan solicitudes HF ni APIs pagas: se usa el archivo descargado ya verificado y snapshots locales. CPU y memoria son O(filas protegidas + cuotas actuales). Hay dos capturas locales por publicaci?n para comparar columnas previas y adoptar esquema nuevo; validaciones de referencias agregan consultas locales. scripts/benchmark_preservation.py permite repetir medici?n sint?tica. En este Windows, 10000 filas audit: dos capturas + comparaci?n con tracemalloc activado = 1.0359 s, pico Python 8262009 bytes. No extrapolar a producci?n: faltan medir millones de filas y presupuesto de memoria de Cloud Run. El guard es conservador y puede bloquear un snapshot remoto avanzado frente a disco local obsoleto: conservar/reconciliar, no forzar publicaci?n.

## Regresiones y reproducci?n

uv sync --locked --python 3.12
uv run --no-sync pytest -v
uv run --no-sync pytest -q scripts/release/test_recovery.py
uv run --no-sync ruff check src/nba_stats/data/storage.py src/nba_stats/data/preservation.py src/nba_stats/api/parlay.py tests/test_storage_preservation.py tests/test_storage_reliability.py scripts/release/test_recovery.py scripts/benchmark_preservation.py
git diff --check

Fixtures no vac?os en tests/test_storage_preservation.py, matrices delete/replace/modify para 13 tablas, head remoto intacto tras rechazo, referencias, idempotencia, grading leg?timo, borrado expl?cito/no autorizado, selecci?n inmutable, snapshot pre007 y core pendiente. Se mantienen regresiones existentes de CAS, escritor obsoleto, publicaci?n at?mica, reintentos, respuesta perdida, generaciones concurrentes y recuperaci?n de Odds/Injury/Prediction/Exclusions. La prueba antigua que esperaba dos auditor?as pasa a exigir tres y verifica el recibo DELETE_PARLAY: conserva las dos anteriores y agrega una garant?a, no debilita el gate.

## L?mites operativos

Estos controles validan persistencia, no sustituyen autorizaci?n de API ni autentican un administrador capaz de alterar c?digo/DB y falsificar auditor?as. El grading sigue sujeto a la pol?tica existente; no se cambian estad?sticas. No hubo merge, despliegue, datos reales, llamadas pagas ni escrituras HF. Debe repetirse Etapa F sobre candidato definitivo con Quality Gates integrados y esta correcci?n antes de considerar GO.

## Validaci?n local comprobada

Suite completa antes del guard adicional de esquema incompleto: 262 passed (136.80 s). Gate original recuperado: 2 passed (4.72 s). Ruff en todos los archivos modificados/nuevos: aprobado. git diff --check aprobado. Frontend tsc y build PWA aprobados; dependencias y archivos frontend no modificados. Verificaci?n documental: conservados los 25 IDs principales del roadmap. Se agreg? adem?s una regresi?n que impide perder una tabla migrada vac?a antes de su primera publicaci?n; se repite suite completa para el estado final.

Validaci?n final local: **263 passed en 143.40 s**, gate original **2 passed**, Ruff de todos los archivos de alcance aprobado, TypeScript/build PWA aprobados, git diff --check aprobado. Sin modificaciones a Docker, lockfiles, frontend ni workflows de Quality Gates. CI y SHA de publicaci?n se registrar?n tras el push.

Publicaci?n comprobada: c?digo en `1701d33614d668c983c7f732de956328988f763b`, rama `fix/storage-history-preservation`, [Draft PR #7](https://github.com/gonzalo-agostino/nba-stats/pull/7). [CI 47151043149](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47151043149) **success** (Backend pytest/Ruff + Frontend TypeScript/build). F-STORE-007 corregido y validado en esta rama; pendiente revisi?n/integraci?n y repetici?n de Etapa F sobre candidato definitivo. No implica merge ni despliegue ni GO operativo.
