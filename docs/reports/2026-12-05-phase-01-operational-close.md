# Cierre operativo de fases 0 y 1

## Estado comprobado el 5 de diciembre de 2026

El 100% del tráfico pasó a `nba-stats-api-phase01-rw-3651bc1` con 2 vCPU, 2 GiB y máximo 1. Se publicó por digest `sha256:5777d9ff21585f153bbea860fc000538cb6704198e656fd03dfea6a55e18d6fc` tras verificar los 15 descriptores del [artefacto de Release Validation](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47560644650/artifacts/15951276796). La [CI del merge](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47563856736) pasó y [Vercel registró el estado exitoso de `a4a8338`](https://vercel.com/elgunzas-projects/nba-stats/BzKuAVYgUPKEJKEyz4ok5Gn6dR4p).

Se drenó el escritor anterior en generación 18/18 al HEAD `6fa19c2830e64717fedd0577a39bc6ef27b839b0`. El respaldo coincidió con SHA-256 `bedb40d1446ef1d8c64138f4f203db0ce6f44d83e6b03f0c3cc860c80b14d16f` y pasó la verificación de 25 tablas. La revisión de ensayo arrancó `CLEAN` con escritura remota deshabilitada. El calentamiento registró cambios locales derivados, y Cloud Logging confirmó cero POST exitosos en el ensayo. Hugging Face conservó el HEAD drenado. Monitoring registró cero instancias activas y cero inactivas del escritor anterior a las 20:23 UTC. El nuevo escritor arrancó `CLEAN`, sin pendientes y desde ese mismo HEAD.

La captura prepartido para el 5 de diciembre tardó 47,39 segundos e incluyó los cuatro equipos de los dos partidos. La evaluación devolvió 560 filas elegibles de 40 jugadores-partido, una jornada observada, ninguna exclusión de esa fecha y 40 liquidaciones pendientes. `GET /api/v1/models/shadow/compare` devolvió diez pares elegibles de muestra para puntos y la pestaña Sombra de Vercel mostró ambas proyecciones y sus diferencias. Se descargó y verificó el HEAD de la captura, `9cba996cb092cef000a9cdc575cf187a1efff2c4`, SHA-256 `16db3815e729e12ffc8461b982c82d3225e71d407511f04032bd8b3e8076a078`, con 25 tablas, referencias y paridad.

### Inventario al inicio de la prueba

- GitHub. `origin/main` en `cbb4280`, sin PRs abiertos al inicio. Las puntas de `fix/actualizar-todo` y `fix/jornada-al-reabrir` agregan evidencia documental sobre cambios ya integrados. `fix/shadow-recovery-deployment-evidence` contiene el historial del rescate del 4 de diciembre. `keepalive-and-sync.yml` figura `disabled_manually`, con cero ejecuciones registradas. [CI de main](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47557093715).
- Vercel. El estado GitHub de `cbb4280` confirmó su despliegue exitoso. El dominio productivo sirvió el bundle `index-BE_us3iD.js`. [Despliegue](https://vercel.com/elgunzas-projects/nba-stats/J15ShxD3sd7YDWwnv2ufCkzbdcmV).
- Cloud Run. `gcloud run services describe` mostró el 100% en `nba-stats-api-00037-r72`, con 2 vCPU, 2 GiB, máximo 1 y scheduler interno apagado. Se identificó el build regional `b8a4a066-ca73-44af-a361-ad42b4ac7fe0` por el digest `sha256:f1dbeeef8df75374f472bb667dda6d4303d31546263e3a63013e12f2299fd648`. Los 59 archivos versionados de `src/`, `Dockerfile`, `pyproject.toml` y `uv.lock` del ZIP de Cloud Build coincidieron con `c5abaac` y `cbb4280` tras normalizar saltos de línea. Esto incluye los fixes de preservación, política Sombra y descubrimiento CDN de los PRs #14–16. Cloud Scheduler devolvió `SERVICE_DISABLED`.
- Hugging Face. `verify_production_snapshot.py` sobre el HEAD inicial `4af636d9ee3efd6632b316639a93bec566ca5721` verificó SHA-256 `314084c16141763f4fa0f77873a28b14f6e270fcc2b37635916e83f645643f2d`, migraciones 001–007, idempotencia, referencias y paridad de 25 tablas en copia aislada. La sincronización autorizada avanzó al HEAD `42e9c61048de8cd9e4b3301e4624c2c8a4fcc4c4`. El arranque posterior volvió a ese HEAD.

## Matriz

| Recorrido | Estado | Evidencia |
| --- | --- | --- |
| Login | Aprobado | Vercel pasó de «Iniciar sesión» a «Sesión activa» y habilitó las consultas privadas. |
| Props Board | Aprobado con líneas en caché | PWA y API mostraron la fecha 2026-12-05, dos partidos y 198 ítems. Las líneas estaban marcadas `stale` y la cartelera figuraba fresca. La actualización de líneas pagas sigue pendiente. |
| Actualización NBA y sincronización HF | Parcial | `POST /api/v1/sync` completó la sincronización durable 14/14, con cero partidos y cero boxscores nuevos. `GET /api/v1/games/actual-boxscore` devolvió los dos finales del 4 de diciembre con filas de jugadores. Los marcadores PHI–ATL 98–107 y SAS–DAL 129–122 coincidieron con [el scoreboard de ESPN](https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261204). Falta observar una ingestión nueva después del final. |
| Predicciones de jugadores | Aprobado | La planilla de BOS–DET y Props mostraron proyecciones numéricas por jugador. |
| Simulador What-if | Aprobado | La planilla recalculó ambas tablas con bajas. Derrick White pasó de 28,9 a 32,4 minutos y mostró el delta de puntos. |
| Copilot | Pendiente por decisión del propietario | Se difirió la consulta de extremo a extremo con Vertex. |
| Registro de picks | Pendiente por decisión del propietario | Se difirió la escritura de prueba en el historial real. |
| Registro de combinadas | Pendiente por decisión del propietario | La vista cargó con cero combinadas. Se difirió el alta de prueba. |
| Calificación automática | Parcial | El sync ejecutó el grading, con cero transiciones. Los siete pendientes del snapshot inicial correspondían a los dos partidos aún por jugarse. |
| Calificación manual | Pendiente por decisión del propietario | Se difirió la modificación manual de un pick real. |
| Historial de picks | Aprobado en lectura | 774 picks y nueve jornadas en la PWA. |
| Win Rate, ROI y unidades | Aprobado | La PWA mostró 56,6%, +3,0% y +22,37u. La copia durable confirmó 418 ganados, 320 perdidos, 29 anulados y siete pendientes. Las cuotas de los ganados menos las unidades perdidas produjeron +22,37u sobre 738 decisiones. |
| Captura Sombra | Aprobado tras el fix | La revisión anterior falló dos veces con 503 y picos de 2.243 y 2.326 MiB frente a 2.048 MiB. La nueva revisión obtuvo cuatro tandas elegibles con persistencia confirmada y el mismo límite de memoria. |
| Comparación activa y candidata | Aprobada prepartido. Evaluación postpartido pendiente. | Se comprobaron pares elegibles y avance de una jornada en producción. Las 1.120 filas del 4 de diciembre conservan sus exclusiones originales porque guardaron la hora visible como estado. |
| Persistencia después del reinicio | Aprobado para el snapshot sincronizado | Tras el primer reinicio por memoria, `storage/status` devolvió `CLEAN`, sin pendientes y con HEAD `42e9c610`. La consulta de evaluación volvió a leer las filas históricas. |

## Modelos y automatización

| Modelo | Rol comprobado |
| --- | --- |
| `legacy-prod-20261126` | Único activo en el registro productivo. La PWA sirvió sus proyecciones. |
| `lgbm-v1-phase14-20261123` | Infiere en producción como Sombra y tiene una primera captura prospectiva durable. Verificados 11 archivos y el manifiesto de cohorte en HF en `50fffc83`. |
| `lgbm-v1-prob-phase17-20261123` | Candidato experimental, fuera de la lista Sombra y con cero filas de inferencia en el snapshot. Verificados cuatro archivos y el manifiesto en HF en `7b781063`. |

Se acotó la construcción prepartido a la salida de un partido. WOWY conserva el historial de lesiones y de jugadores, y limita al partido pedido el cálculo de rotaciones destinatarias. EWMA conserva todos los partidos previos de los jugadores solicitados. La regresión compara el vector con el entrenamiento y comprueba causalidad, lesiones y jugadores nuevos. El test Sombra usa ambos modelos con fixtures offline, publica en HF simulado y valida acceso cron al resumen agregado y el permiso de usuario para el detalle.

Medición aislada en Windows, Python 3.12, DuckDB con dos hilos y el snapshot `4af636d9` abierto en solo lectura. Para BOS–DET del 5 de diciembre, comparar `pregame_frame` con el constructor completo recortado al final y con el constructor acotado. El pico residente por proceso medido con `GetProcessMemoryInfo` bajó de 2.356,5 a 213,6 MiB y el cálculo de 4,20 a 1,16 segundos. La matriz ordenada de 14 jugadores, serializada con nueve decimales, tuvo el mismo SHA-256 `a6df4e19b14b5e0078da3e2226da8bb785ca6c113447eb5d2a6a493d1c7c95eb`. El consumo del servidor completo queda por comprobar en Cloud Run.

Ensayo de la jornada completa sin red, con una copia desechable de `42e9c610` y los artefactos reales. `capture_slate_shadow_predictions` persistió cuatro tandas locales. `grade_prospective_shadow` volvió a leer 560 filas elegibles de 40 jugadores-partido con liquidación pendiente. El pico residente de Python en Windows fue 543,6 MiB y la captura tardó 24,22 segundos. El manifiesto del snapshot original coincidió con SHA-256 `7b14712d05a08fede058832d2242cf8cda9a8f49912bab9073a5b9b7d6415fbf` y se verificaron 25 tablas.

El fix `3651bc1` se integró en `a4a8338` por PR #19. Se confirmó identidad de ambos árboles Git. Pasaron 333 pruebas en CI del PR y el ensayo de preservación de Release Validation. [PR #19](https://github.com/gonzalo-agostino/nba-stats/pull/19), [CI](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47560569755), [Release Validation](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47560644650).

El workflow prepara tres corridas de sync, calificación y evaluación postpartido, y cuatro ventanas de captura prepartido por día. Las capturas guardan las predicciones emparejadas del activo y Sombra. El sync y la captura comprueban durabilidad. Un turno sin partidos elegibles puede producir cero capturas y deja los motivos en el registro. La primera captura con filas elegibles y HEAD durable abre la evaluación. Después del partido, comparar los resultados emparejados y seguir el umbral de 14 jornadas consecutivas y 2.000 filas evaluables del protocolo.

- Calendario propuesto de 7 corridas y 17 solicitudes nominales al backend por día, con 0 créditos de The Odds API o Vertex. El runner estándar del repositorio público es gratuito. [GitHub Actions](https://docs.github.com/en/actions/concepts/billing-and-usage).
- Como referencia, 1–5 minutos diarios facturables en Cloud Run con los recursos actuales serían aproximadamente USD 0,10–0,48 por 30 días a tarifa bruta por solicitud en `us-central1`, antes de franquicia y transferencia. Es un escenario de consumo. El tiempo real depende de la cartelera, arranques y duración de la inferencia. [Tarifas de Cloud Run](https://cloud.google.com/run/pricing).
- El snapshot de líneas `saver` requiere dispatch manual con `run_snapshot=true` y autorización de consumo. Hasta 3 créditos por partido elegible y región configurada, con menor consumo según disponibilidad y caché. Copilot queda fuera del workflow. [Cuota de The Odds API](https://the-odds-api.com/liveapi/guides/v4/index.html).

El propietario autorizó reactivar el scheduler tras comprobar la captura durable y GitHub confirmó el workflow activo. El dispatch en `main` con `run_shadow=true` y `run_snapshot=false` terminó en verde. Validó sync durable, grading sin transiciones, lectura de la evaluación con 40 liquidaciones pendientes y una captura durable nueva de cuatro tandas. GitHub omitió el paso pago. El HEAD `c148685d096cb57b0648d20d71f9ca5ab382a8e8` posterior a la corrida pasó la verificación de 25 tablas, referencias y SHA-256 `6bbd8578ddf92e062ce10fd3ccc021f98acf192fc0e728be40b570eca9e34d02`. Quedan por observar la primera corrida programada y el primer resultado emparejado posterior al tipoff. [Ejecución del workflow](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47565354200).
