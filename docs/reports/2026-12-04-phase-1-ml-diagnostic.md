# Diagnóstico inicial de Fase 1 — calidad predictiva

**Fecha y alcance.** 2026-12-04 ART. Código auditado en `main` @ `098561b3c3a35c9db2326913e1312565c7dab69c`. Producción sigue en el candidato funcional `b57dd7e`. Diagnóstico de solo lectura, sin ajustar fórmulas, entrenar, desplegar ni consumir proveedores pagos.

## Resumen

1. **La evaluación histórica del modelo tiene fugas comprobadas.** Los labels del fold evaluado influyen en early stopping (ML-01 y ML-05). El WOWY de entrenamiento infiere ausencias a partir de quién jugó el partido objetivo (ML-02). El replay del simulador puede leer boxscores, planteles y datos de rival posteriores al cutoff que declara (ML-03).
2. **Hay diferencias de features y minutos entre entrenamiento e inferencia** (ML-04). Confirmé por código y pruebas de sensibilidad que son cambios materiales en los inputs, sin atribuirles todavía una magnitud en el error final del modelo.
3. **Hay errores reales en las proyecciones guardadas**, pero la muestra de picks es retrospectiva, seleccionada y de seis jornadas liquidadas. La captura Point-in-Time todavía no permite medir el rendimiento causal del modelo ni confirmar un sesgo rentable por lado o convicción.

## Datos y trazabilidad

- Dataset privado Hugging Face fijado en `e10c075614d58e5be6da9f7b1fc81a2b14093f3c`, DuckDB de 21.508.096 bytes y SHA-256 `bc0698cbead02d7d343fe09242a05cf8bb22005ed2c56a0ec89af26bb51d9ff0`, contrastado con manifiesto. Los resultados de boxscore llegan hasta el **2 de diciembre**. Hay 60.073 filas jugador-partido, cinco con minutos no positivos y cero filas con duplicidad jugador/fecha en el corte. Las copias reales permanecen fuera de Git.
- El hash de contenido de los 11 archivos de modelos y metadatos coincide con los siete runs archivados, `2fdab233a49f3310b54748424a2cfb84d85eef5d6eb47566efbee4c77d05eb04`, esquema `0f0e836e9710ee57`. El metadato declara entrenamiento el 2026-11-26, 55.272 filas elegibles y 31.088 OOF. El artefacto no identifica el manifiesto de entrenamiento, último cutoff de datos ni el SHA de código de entrenamiento. El fingerprint de esquema y hash de binario no certifican causalidad.
- El warehouse contiene **7 runs, 714 proyecciones** (51 filas de minutos, una por jugador/run), **273 bindings** y **1 captura de lesiones**. Hay **0 cruces exactos de proyecciones con boxscore** al corte, **0 bindings con captura de cuota** y **0 observaciones de cuotas**. Las proyecciones archivadas se refieren al 3 de diciembre y ningún run se confirma disponible antes del comienzo del día local del partido. Sin tipoff archivado en ese corte, este filtro conservador no demuestra qué ocurrió durante el día. Las cifras del 3 no se trataron como resultados. Los picks más recientes registrados corresponden al 3 de diciembre y 35 estaban pendientes. No hay una exportación separada de las jugadas observadas por el propietario durante la sesión.

## Hallazgos ML y mapa de disponibilidad

| ID | Comprobado | Alcance y prueba pendiente |
| --- | --- | --- |
| **ML-01** | El fold externo alimenta `eval_y` y early stopping, y se predice después sobre ese mismo fold en minutos y etapa 2. La mediana de iteraciones externas también llega al fit final. [`train.py`](../../src/nba_stats/ml/train.py#L59) | Medir el efecto con un holdout intacto. Mutar labels externos puede cambiar métricas, jamás iteraciones elegidas, modelo ni predicciones. |
| **ML-02** | La rotación esperada se construye con filas anteriores, pero `played_in_game` mira minutos del juego objetivo para construir bajas propias y rivales y escoger la estrella ausente. En una copia en memoria, cambiar únicamente los minutos de un compañero en el partido objetivo a cero cambió las bajas de 3 a 4 y sus minutos acumulados de 57,44 a 90,87. [`wowy.py`](../../src/nba_stats/features/wowy.py#L54) | Una ausencia inferida en un partido histórico anterior puede describir participación pasada. Para el partido objetivo hacen falta bajas observadas y disponibles antes del cutoff, equipo correcto y estado desconocido explícito cuando falte cobertura. |
| **ML-03** | `game_date` y `prediction_cutoff` se registran, pero los SQL de jugador, rival, rotación, perfiles OUT y WOWY consultan el warehouse actual sin límite as-of. Los hit rates históricos del tablero usan la misma lógica de último log disponible hoy. En una copia en memoria, retirar los juegos desde el día objetivo cambió `min_last_game` de 44,03 a 21,33 y `min_ewma_10` de 29,08 a 25,77. [Simulador](../../src/nba_stats/simulator/what_if.py#L619), [Props Board](../../src/nba_stats/api/odds.py#L2684) | El plantel usa el último equipo/temporada y las cachés de roster y WOWY carecen de fecha. La clave de simulación incluye día pero no cutoff intradía. Probar invariancia al añadir resultados, traspasos y lesiones futuras, y separación de la caché entre cutoffs y contextos. |
| **ML-04** | EWMA de entrenamiento usa la trayectoria histórica desplazada, mientras inferencia reinicia sobre los últimos 25. Descanso SQL usa fecha objetivo menos partido anterior menos uno. Servir estima desde el último partido del equipo o usa valores fijos de descanso, partidos recientes y viaje. Etapa 2 se ajusta con `pred_min` recortado a 0–48 y en simulación de equipo recibe minutos redistribuidos. [Pipeline](../../src/nba_stats/features/pipeline.py#L141), [Simulador](../../src/nba_stats/simulator/what_if.py#L619), [Presupuesto](../../src/nba_stats/simulator/what_if.py#L1660) | Las 109 features de etapa 1 aparecen con algún valor numérico en las 51 filas archivadas. Eso no prueba igualdad semántica. Comparar valores, máscaras de nulos, fuentes y disponibilidad de cada columna con inputs idénticos. |
| **ML-05** | La feature OOF de minutos en etapa 2 se predice en bloques cuyos labels también eligieron iteraciones. El mismo helper entra en el fit final de etapa 2. [`train.py`](../../src/nba_stats/ml/train.py#L80) | Generar cada predicción OOF con selección de iteraciones exclusivamente anterior. Mutar labels del bloque no debe alterar su propia feature; puede influir en folds posteriores cuando ya está disponible. |

**Otras rutas que hay que cerrar o verificar.**

- **Dimensiones retrospectivas.** El código histórico clasifica por posición desde `players.pos_group` actual, incluso para DvP. El último equipo, ranking de defensa y estado de juego de las fuentes vivas cambian hacia adelante. Un cambio histórico de posición o de equipo puede reescribir el contexto de fechas anteriores. No se midió cuántos jugadores afecta.
- **Ventanas discretas y disponibilidad de boxscore.** Las medias SQL y EWMA habituales excluyen la fila objetivo con `1 PRECEDING` y `shift(1)`. Eso no impone `available_at`, ni impide hermanos de una misma fecha cuando se ordena por game ID. No se observan duplicidades jugador/fecha en el corte; queda probarlas, además de reprogramaciones, dobles fechas, correcciones tardías, alineación de contrincantes y hora real de cierre del partido. Los resultados y minutos reales entran solo como labels o como historial ya disponible.
- **Odds, lesiones y tablero histórico.** El Board consulta lesiones/slate vivos y líneas cacheadas según el día. La hora del snapshot de predicción y la procedencia de una captura no filtran retrospectivamente esos lectores. Usar una sola política as-of para cuotas, lesiones y tiempo restante antes del tipoff. Sin una observación exacta de ambos lados no hay baseline de precio sin margen, CLV, EV ni retorno verificable. `created_at` tardío es un motivo para auditar el pick, no prueba por sí solo de cómo se produjo.
- **Contaminación de splits y selección.** El split de fechas externas es cronológico y no encontré un scaler global ajustado sobre todo el conjunto en `train.py`. Deben revisarse futuros cambios de imputación, selección de variables o hiperparámetros, disponibilidad de labels cerca del límite y agregados de liga calculados antes de dividir. No elegir modelo, thresholds, mercados o subgrupos con el test externo. Las cohortes de jugados, cotizados y seleccionados no son intercambiables. Los DNP y el frío de menos de cinco juegos requieren cobertura y métricas propias.
- **Artefacto versus código.** La coincidencia del hash verifica los binarios archivados, no permite reconstituir qué versión del código o qué rango de datos los entrenó. El valor histórico de MAE de minutos en metadatos (4,63 frente a 5,18 de media L10) es una referencia contaminada por el diseño observado, no evidencia válida de mejora. No hay OOF por fila en el artefacto remoto disponible.

## Resultados descriptivos de picks liquidados

El cruce exacto por partido, jugador, fecha y estadística dio **676 W/L de 740 picks**. Los 676 coinciden con el valor liquidado y representan 52 juegos y seis fechas. Se excluyen 29 VOID y 35 PENDING del denominador. **95 de los 676** se registraron en una fecha local posterior a la del juego, y 705 de los 740 picks tienen procedencia de cuota `UNKNOWN`. Por selección, múltiples picks del mismo partido y falta de trazabilidad, esta tabla describe los registros guardados y no estima rendimiento fuera de muestra ni retorno.

Error firmado = proyección guardada − resultado del boxscore. El signo negativo indica proyección baja, independientemente del lado del pick.

| Estadística | n | Aciertos | Sesgo | MAE |
| --- | ---: | ---: | ---: | ---: |
| PTS | 146 | 89 | −0,42 | 4,94 |
| REB | 55 | 29 | −1,12 | 2,62 |
| AST | 39 | 27 | −0,62 | 1,72 |
| PRA | 97 | 53 | −3,60 | 6,82 |
| PR | 138 | 72 | −2,33 | 5,68 |
| PA | 85 | 47 | −2,23 | 5,45 |
| RA | 66 | 42 | −1,58 | 3,19 |
| 3PM | 48 | 28 | +0,59 | 1,32 |
| BLK | 2 | 1 | −0,58 | 0,58 |

- **Lado.** 95/150 OVER y 293/526 UNDER. El mix de mercados difiere y 526 registros son UNDER. La tasa global cambia entre jornadas, por ejemplo 86/123 el 1 de diciembre y 32/79 el 2. La sobrerrepresentación del lado y la dependencia por juego impiden inferir que convenga un lado.
- **Edge.** Es distancia firmada a la línea en unidades de cada stat, no probabilidad ni rentabilidad. En PTS hubo 67/118 para edge orientado al lado entre 1 y 3, y 22/28 para edge mayor a 3. En PR los mismos grupos dieron 41/76 y 31/62. No se ve una relación uniforme en esta muestra. No cambiar umbrales con estos cortes.
- **Jugador y equipo.** Se calcularon segmentos por jugador×stat y equipo×stat, con MAE, sesgo, aciertos y juegos. Ninguno de los 496 segmentos jugador×stat alcanza cinco filas y solo 44 de 213 segmentos equipo×stat alcanzan cinco, con pocos partidos por equipo. El JSON local contiene los agregados; se excluyen rankings y nombres individuales de picks del informe público.
- **Convicción.** No se guarda en `tracked_picks` ni en los bindings analizados. En el Board el lado proviene del hit rate L10 (edge como desempate), y la convicción pondera L10/L5, acuerdo del modelo y spread. Son heurísticas y ventanas solapadas. Reconstruirlas con los logs de hoy incluiría resultados posteriores. No se estimó calibración de convicción ni se interpretó el 0–100 como probabilidad. 3PM en Board escala el promedio por minutos, y la captura automática excluye 3PM y BLK en el código actual. Sus filas antiguas no demuestran el rendimiento actual de LightGBM en esos mercados.

## Minutos y baselines sin reentrenar

Medí reglas simples sobre **6.834 apariciones** del 20 de octubre al 2 de diciembre de 2026, 42 fechas, con mínimo cinco partidos previos tanto en el flujo normal como con un día calendario adicional de embargo. Se usó estrictamente el historial anterior al día objetivo para cada input, sin usar minutos del objetivo para pronosticar sus otros stats. Es una aproximación histórica por fecha: faltan timestamps de primera disponibilidad para comprobar correcciones y publicación real. El embargo es una sensibilidad a ese límite.

| Objetivo | Último partido MAE | Media L10 MAE | Mediana L10 MAE | EWMA10 MAE | Media L10 con embargo MAE | Tasa histórica × minutos EWMA MAE |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| MIN | 5,77 | 5,25 | 5,34 | 5,03 | 5,27 | — |
| PTS | 5,93 | 4,80 | 4,79 | 4,74 | 4,81 | 4,75 |
| REB | 2,44 | 1,95 | 1,95 | 1,92 | 1,95 | 1,93 |
| AST | 1,72 | 1,39 | 1,36 | 1,37 | 1,39 | 1,37 |
| PRA | 7,68 | 6,31 | 6,31 | 6,21 | 6,31 | 6,21 |

La EWMA de minutos tuvo MAE 6,89 y sesgo **+3,84 min** para 626 apariciones tras siete o más días de separación, frente a MAE 4,84 en las otras 6.208. Para 120 apariciones con equipo distinto al último registrado, MAE 8,13 y sesgo **+4,73 min**. Para el rol previo de 30+ minutos, MAE 3,86 frente a 5,52 en el rol debajo de 15. Son errores de la **regla EWMA**, no del modelo desplegado. Sugieren dónde instrumentar el diagnóstico de minutos. En las seis fechas liquidadas, 1.078 apariciones cumplen el criterio y EWMA da MAE 4,50 min. No se compara ese MAE con el de picks ni con el OOF de entrenamiento porque las muestras difieren.

Separar minutos condicionados a jugar de probabilidad de disponibilidad/DNP; cinco filas no positivas en el warehouse no permiten estimar DNP a partir de la ausencia de un boxscore. Hay que medir el error de minutos antes y después del presupuesto, por rol, cambio de equipo, regreso, bajas confirmadas y back-to-back. El presupuesto actual es heurístico: 190 minutos de entrada suben a 232, 250 quedan en 250, y una entrada de 43 min puede bajar a 41 durante la redistribución. El simulador individual omite el presupuesto, mientras el de equipo lo aplica aun en la base. El test de conservación deberá distinguir 240 reglamentarios, overtime y la masa que queda fuera de la rotación seleccionada. WOWY, bajas y presupuesto pueden empujar minutos dos veces; su magnitud sigue como hipótesis y se mide mediante ablaciones emparejadas. No se corrigen sumando minutos del boxscore retrospectivo.

## Orden propuesto para las 1.1–1.7

| Orden | ID | Entrega y criterio |
| --- | --- | --- |
| 1 | **1.2** | Eliminar DNP del partido objetivo como feature y separar ajuste, early stopping interno, bloques OOF y holdout externo. Agregar pruebas que muten labels y filas posteriores sin cambiar las predicciones causales. Inventariar fuentes temporalmente válidas e incompletas. |
| 2 | **1.3** y diseño de **1.4** | Fijar contrato de columnas, unidades, disponibilidad, nulos y versión. Congelar cohortes, fechas, baselines y métricas antes de estimar mejoras. Usar un cutoff explícito por evento, por ejemplo T−30 min, y hacer análisis de sensibilidad si hay suficiente cobertura. |
| 3 | **1.1** | Aplicar ese contrato a plantilla, lesiones y WOWY as-of, paridad individual/equipo y presupuesto de minutos. Probar OUT/DNP desconocido, traspasos, rotaciones nuevas, descansos, techo y overtime; medir ablaciones de cada mecanismo. |
| 4 | **1.4** | Ejecutar walk-forward agrupado por día/partido, con validación interna anterior, embargo según disponibilidad y holdout final de jornadas consecutivas. Comparar sobre **las mismas filas** con último partido, media/mediana L10, EWMA, tasa × minutos y regresión sencilla. Línea de mercado solo con fuente, lado, precio y cutoff verificables. |
| 5 | **1.5** | Versionar datos, código, configuración, columnas, cutoffs, artefactos y predicciones por fila. Reentrenamientos aislados y comparaciones offline cuando se aprueben. Promoción explícita por evidencia repetible. |
| 6 | **1.6 → 1.7** | Estimar distribuciones y probabilidad de superar línea, evaluar pinball y cobertura, calibrar por mercado con validación anterior y tamaño suficiente. Evaluar Brier, log loss y tablas de confiabilidad fuera de muestra. Tratar push por separado y comparar con mercado sin margen solo cuando ambas cuotas sean contemporáneas. |

Registrar MAE, RMSE, error mediano absoluto y sesgo por stat; para minutos, errores amplios y de cola, sumas por equipo y cobertura del universo elegible. Publicar n, días y juegos por segmento, intervalos por bloques de juego/jornada y diferencias emparejadas contra baselines. Informar OVER/UNDER, edge y convicción por bandas predefinidas cuando existan snapshots; estratificar por jugador, equipo, rol, localía y temporada según cobertura. Aciertos, P&L y calibración requieren denominadores, cuotas reales y separación train/validación/test. Evitar elegir umbrales con el holdout o promediar errores de estadísticas en unidades distintas.

## Reproducción

Con la base y el manifiesto del SHA indicado guardados fuera del checkout:

```powershell
uv run --no-sync python scripts/diagnose_phase1.py <backup.duckdb> <manifest.json> --start 2026-10-20 --end 2026-12-02 --output <ruta-privada-fuera-de-git.json>
```

Repetir con `--start 2026-11-27` para la ventana de picks liquidados. El script valida hash/tamaño, abre DuckDB en solo lectura, devuelve agregados descriptivos y calcula baselines con cutoff por fecha. Las pruebas estructurales se hicieron en tablas en memoria desde el snapshot fijado: mutar solo `min` de un compañero del partido objetivo para ML-02, excluir el 2 de diciembre del historial para ML-03 y pasar vectores sintéticos al presupuesto para ML-04. No se usó el archivo real como workspace de escritura.
