# Cierre operativo de fases 0 y 1

## Estado comprobado el 5 de diciembre de 2026

- GitHub. `origin/main` en `cbb4280`, sin PRs abiertos al inicio. Las puntas de `fix/actualizar-todo` y `fix/jornada-al-reabrir` agregan evidencia documental sobre cambios ya integrados. `fix/shadow-recovery-deployment-evidence` contiene el historial del rescate del 4 de diciembre. `keepalive-and-sync.yml` figura `disabled_manually`, con cero ejecuciones registradas. [CI de main](https://github.com/gonzalo-agostino/nba-stats/actions/runs/47557093715).
- Vercel. El estado GitHub de `cbb4280` confirmó su despliegue exitoso. El dominio productivo sirvió el bundle `index-BE_us3iD.js`. [Despliegue](https://vercel.com/elgunzas-projects/nba-stats/J15ShxD3sd7YDWwnv2ufCkzbdcmV).
- Cloud Run. `gcloud run services describe` mostró el 100% en `nba-stats-api-00037-r72`, con 2 vCPU, 2 GiB, máximo 1 y scheduler interno apagado. Se identificó el build regional `b8a4a066-ca73-44af-a361-ad42b4ac7fe0` por el digest `sha256:f1dbeeef8df75374f472bb667dda6d4303d31546263e3a63013e12f2299fd648`. Los 59 archivos versionados de `src/`, `Dockerfile`, `pyproject.toml` y `uv.lock` del ZIP de Cloud Build coincidieron con `c5abaac` y `cbb4280` tras normalizar saltos de línea. Esto incluye los fixes de preservación, política Sombra y descubrimiento CDN de los PRs #14–16. Cloud Scheduler devolvió `SERVICE_DISABLED`.
- Hugging Face. `verify_production_snapshot.py` sobre el HEAD inicial `4af636d9ee3efd6632b316639a93bec566ca5721` verificó SHA-256 `314084c16141763f4fa0f77873a28b14f6e270fcc2b37635916e83f645643f2d`, migraciones 001–007, idempotencia, referencias y paridad de 25 tablas en copia aislada. La sincronización autorizada avanzó al HEAD `42e9c61048de8cd9e4b3301e4624c2c8a4fcc4c4`. El arranque posterior volvió a ese HEAD.

## Matriz

| Recorrido | Estado | Evidencia |
| --- | --- | --- |
| Login | Aprobado | Vercel pasó de «Iniciar sesión» a «Sesión activa» y habilitó las consultas privadas. |
| Props Board | Aprobado con líneas en caché | PWA y API mostraron la fecha 2026-12-05, dos partidos y 198 ítems. Las líneas estaban marcadas `stale` y la cartelera figuraba fresca. La actualización de líneas pagas sigue pendiente. |
| Actualización NBA y sincronización HF | Parcial | `POST /api/v1/sync` completó la sincronización durable 14/14, con cero partidos y cero boxscores nuevos. Falta observar una ingestión nueva después del final. |
| Predicciones de jugadores | Aprobado | La planilla de BOS–DET y Props mostraron proyecciones numéricas por jugador. |
| Simulador What-if | Aprobado | La planilla recalculó ambas tablas con bajas. Derrick White pasó de 28,9 a 32,4 minutos y mostró el delta de puntos. |
| Copilot | Pendiente | Falta enviar una consulta de extremo a extremo con autorización para Vertex. |
| Registro de picks | Pendiente | La prueba puntual se limitó a sincronización, calificación automática y Sombra. |
| Registro de combinadas | Pendiente | La vista cargó con cero combinadas. Falta guardar y verificar una combinada real autorizada. |
| Calificación automática | Parcial | El sync ejecutó el grading, con cero transiciones. Los siete pendientes del snapshot inicial correspondían a los dos partidos aún por jugarse. |
| Calificación manual | Pendiente | Falta una operación autorizada sobre un pick real. |
| Historial de picks | Aprobado en lectura | 774 picks y nueve jornadas en la PWA. |
| Win Rate, ROI y unidades | Aprobado | La PWA mostró 56,6%, +3,0% y +22,37u. La copia durable confirmó 418 ganados, 320 perdidos, 29 anulados y siete pendientes. Las cuotas de los ganados menos las unidades perdidas produjeron +22,37u sobre 738 decisiones. |
| Captura Sombra | Fallido en revisión activa | Dos capturas prepartido devolvieron 503. Cloud Logging registró 2.243 y 2.326 MiB frente a 2.048 MiB, con terminación del contenedor. |
| Comparación activa y candidata | Parcial | La API autenticada devolvió pares históricos excluidos del 4 de diciembre. La evaluación local y productiva coincidieron en 1.120 filas excluidas y cero filas elegibles. Los registros antiguos guardaron la hora visible como estado. La corrección de estado del PR #15 está desplegada. Falta generar y calificar un par elegible nuevo. |
| Persistencia después del reinicio | Aprobado para el snapshot sincronizado | Tras el primer reinicio por memoria, `storage/status` devolvió `CLEAN`, sin pendientes y con HEAD `42e9c610`. La consulta de evaluación volvió a leer las filas históricas. |

## Modelos y automatización

| Modelo | Rol comprobado |
| --- | --- |
| `legacy-prod-20261126` | Único activo en el registro productivo. La PWA sirvió sus proyecciones. |
| `lgbm-v1-phase14-20261123` | Configurado en Sombra y con inferencia histórica persistida. La captura de una nueva jornada falló por memoria. Verificados 11 archivos y el manifiesto de cohorte en HF en `50fffc83`. |
| `lgbm-v1-prob-phase17-20261123` | Candidato experimental, fuera de la lista Sombra y con cero filas de inferencia en el snapshot. Verificados cuatro archivos y el manifiesto en HF en `7b781063`. |

Se acotó la construcción prepartido a la salida de un partido. WOWY conserva el historial de lesiones y de jugadores, y limita al partido pedido el cálculo de rotaciones destinatarias. EWMA conserva todos los partidos previos de los jugadores solicitados. La regresión compara el vector con el entrenamiento y comprueba causalidad, lesiones y jugadores nuevos. El test Sombra usa ambos modelos con fixtures offline, publica en HF simulado y valida acceso cron al resumen agregado y el permiso de usuario para el detalle.

Medición aislada en Windows, Python 3.12, DuckDB con dos hilos y el snapshot `4af636d9` abierto en solo lectura. Para BOS–DET del 5 de diciembre, comparar `pregame_frame` con el constructor completo recortado al final y con el constructor acotado. El pico residente por proceso medido con `GetProcessMemoryInfo` bajó de 2.356,5 a 213,6 MiB y el cálculo de 4,20 a 1,16 segundos. La matriz ordenada de 14 jugadores, serializada con nueve decimales, tuvo el mismo SHA-256 `a6df4e19b14b5e0078da3e2226da8bb785ca6c113447eb5d2a6a493d1c7c95eb`. El consumo del servidor completo queda por comprobar en Cloud Run.

El workflow prepara tres corridas de sync, calificación y evaluación postpartido, y cuatro ventanas de captura prepartido por día. Las capturas guardan las predicciones emparejadas del activo y Sombra. El sync y la captura comprueban durabilidad. Un turno sin partidos elegibles puede producir cero capturas y deja los motivos en el registro. La primera captura con filas elegibles y HEAD durable abre la evaluación. Después del partido, comparar los resultados emparejados y seguir el umbral de 14 jornadas consecutivas y 2.000 filas evaluables del protocolo.

- Calendario propuesto de 7 corridas y 17 solicitudes nominales al backend por día, con 0 créditos de The Odds API o Vertex. El runner estándar del repositorio público es gratuito. [GitHub Actions](https://docs.github.com/en/actions/concepts/billing-and-usage).
- Como referencia, 1–5 minutos diarios facturables en Cloud Run con los recursos actuales serían aproximadamente USD 0,10–0,48 por 30 días a tarifa bruta por solicitud en `us-central1`, antes de franquicia y transferencia. Es un escenario de consumo. El tiempo real depende de la cartelera, arranques y duración de la inferencia. [Tarifas de Cloud Run](https://cloud.google.com/run/pricing).
- El snapshot de líneas `saver` requiere dispatch manual con `run_snapshot=true` y autorización de consumo. Hasta 3 créditos por partido elegible y región configurada, con menor consumo según disponibilidad y caché. Copilot queda fuera del workflow. [Cuota de The Odds API](https://the-odds-api.com/liveapi/guides/v4/index.html).

El scheduler queda pausado hasta desplegar y comprobar una captura durable y recibir autorización separada del propietario.
