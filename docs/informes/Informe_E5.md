# Informe de E5: la medición con el grabador en marcha

**Etapa:** E5 de la Fase 2 (`02` §13.2), nivel de revisión ligero. **Fecha:** 9 dic 2026.

**Revisión: APROBADO** (9 dic 2026, commit `be79d43`, a nivel ligero), con D26 conforme en su alcance provisional, D29 y D04 conformes y F2-A12 demostrado. La primera revisión, en `09b6e53`, dio APROBABLE CON CORRECCIONES, con E5-14 a E5-18, corregidos aquí.

**Qué demuestra:** F2-A14, el informe de la medición con las decisiones de D26, D29 y D04, que Claude toma por delegación (`03`, «Delegación en Claude»). También la medida de las 72 h de F2-A12 y los bytes por instrumento y día de F2-A8.

**La ventana:** 19 días UTC completos, del 18 nov al 6 dic 2026. Es más de los 7 a 14 que pide la etapa, y todos los días son seguidos. El grabador funciona desde el 17 nov a las 10:56 UTC.

**De dónde sale cada cifra:**
- **La extracción:** `tools/e5/extraer.sh` (versión `v0.2.14-medicion`), lanzada en el servidor el 7 dic entre las 23:56 y las 23:58 UTC. Hizo 209 ejecuciones, las 11 consultas de `tools/e5/` por cada día, todas de solo lectura. Juntas tardaron 153 s, y la más lenta 24,0 s (`libros_secuencias`). Las salidas ocupan 127 MB, y `tools/medir_e5.py` comprobó que estaban enteras.
- **El análisis:** `tools/medir_e5.py` en el PC, sobre esos archivos. Cada sección dice de qué consulta sale.
- **Lo añadido para este informe** (9 dic): un recuento sobre la extracción (anexo A), tres consultas de solo lectura en la base (anexo B), y lecturas del diario de systemd y del servidor (anexo C).

**Lo que no puede demostrar** (E5-01 a E5-04): el grabador guarda el último libro de cada minuto y no cada mensaje. Copia el volumen de la vela del WebSocket, no la suma de sus operaciones. Rota cada conexión a las 23,5 h y no conserva las cabeceras de REST. Lo que necesita alguna de esas cosas sigue abierto, y cada sección lo dice.

## 1. Resumen

| Punto | Lo medido | Estado |
|---|---|---|
| B1 y 87 | En 1.623.982 libros conservados, `M` nunca va después de `P`. La secuencia del libro vigente nunca retrocede en 9.726.072 pares, tampoco tras un corte | **Parcial**: la continuidad y la latencia del flujo completo siguen abiertas |
| B31 | Sesiones de hasta 23,50 h con el ping `{"id", "type": "ping"}`; ningún corte se debe al formato del ping | **Parcial**: las 24 h literales siguen abiertas |
| B2 | Los 545.411 minutos S1 del canal de mark tuvieron 60 mensajes | **Cerrado** |
| B8 | REST y la vela del WebSocket dan el mismo volumen en el 99,80 % de los minutos cruzados de Futures | **Abierto**: estos datos no pueden cerrarlo |
| H06 y H17 | Tolerancias por tramo, casi todas 0. Están en la decisión D26 | **Parcial**: son provisionales, sin la validación con pérdidas inyectadas |
| H12 | 0 de 1.094.400 minutos fuera de la tabla de 3.5 | **Cerrado** |
| H13 y 12 | Cerrar una vela con REST tarda entre 18,0 y 23,1 s de mediana diaria | **Parcial**: el consumo de REST medido sigue abierto |
| 83 (F2-A12) | 72 h seguidas sin intervención y dentro de lo gratuito | **Demostrado** |
| Bytes (F2-A8) | 472,0 MB al día en PostgreSQL y 72,4 MB en Parquet. Lo proyectado cabe en el volumen | **Medido** |
| B30 | La memoria de Oracle es la del servidor sin la caché: correlación 0,995 | **Cerrado** |

**Lo nuevo que apareció** (sección 5):
- el WebSocket de Spot estuvo caído 8,48 h en la ventana, y el de Futures 0,23 h;
- en Futures, el volumen de REST es a veces mayor que el de la vela del WebSocket: la hipótesis es que esa vela pierde las últimas operaciones del minuto;
- USD1, una moneda estable, entró en el universo de Spot.

## 2. B1 y punto 87: los tiempos y la secuencia de los libros

**De dónde sale:** de las consultas `libros_tiempos` y `libros_secuencias`.

**Cuidado, la muestra está sesgada:** son los últimos libros de cada minuto, no libros cualquiera del flujo (E5-02). Un libro repetido cuenta una vez cada día. Los rangos son de los percentiles de cada día, en ms.

| Mercado | Prof. | Libros | `M` tras `P` | `P − M` p50 | `P − M` p99 | `P − M` máx. | Recepción − `P` p50 | p99 | p99,9 | máx. |
|---|---|---|---|---|---|---|---|---|---|---|
| Futures | 5 | 546.960 | 0 | 17,6 a 28,5 | 99,4 a 104,1 | 133,2 | 111,9 a 125,8 | 126,2 a 136,0 | 137,6 a 594,6 | 9.904,0 |
| Futures | 50 | 273.480 | 0 | 12,5 a 19,2 | 90,8 a 102,2 | 125,2 | 111,9 a 125,8 | 126,1 a 136,0 | 136,3 a 595,6 | 2.150,3 |
| Spot | 5 | 536.012 | 0 | 8,0 a 15,2 | 170,7 a 308,3 | 3.709,1 | 112,5 a 125,3 | 127,1 a 142,0 | 137,5 a 545,4 | 6.828,2 |
| Spot | 50 | 267.530 | 0 | 7,2 a 9,4 | 116,9 a 331,3 | 1.113,9 | 112,6 a 125,5 | 127,2 a 142,9 | 136,6 a 559,7 | 6.084,1 |

**La secuencia `C`:** cada secuencia conocida se compara con la anterior conocida del mismo canal, mirando un día hacia atrás (E5-09).

| Mercado | Prof. | Sin corte: pares, iguales, bajan | Con un corte en medio: pares, bajan |
|---|---|---|---|
| Futures | 5 | 3.277.300, 151, 0 | 1.304, 0 |
| Futures | 50 | 1.638.650, 33, 0 | 652, 0 |
| Spot | 5 | 3.204.113, 1.972, 0 | 2.901, 0 |
| Spot | 50 | 1.599.718, 1.583, 0 | 1.434, 0 |

**Los canales, minuto a minuto** (consulta `calidad_minutos`): 0 saltos de secuencia en todos los canales. Hubo 2 anomalías, las dos en las velas de Spot con el flujo en S2.

**Las reconexiones:** hubo 43 sesiones enteras en Futures y 65 en Spot, más de las 20 por mercado que pedía el diseño. Por eso no hizo falta la conexión de medición aparte desde el PC.

**Lo que se puede afirmar:**
- en los libros conservados, la hora de la operación `M` va siempre antes o a la vez que la publicación `P`;
- la secuencia del libro vigente no retrocede nunca, ni dentro de una conexión ni tras un corte.

**Lo que sigue abierto:** que no se pierdan publicaciones, cuántos libros se pierden en un corte y la latencia del flujo completo. Las tres cosas necesitan un registro por mensaje. B1 y el punto 87 siguen abiertos en esa parte, y la regla de 3.6 sigue diciendo `acotada`.

## 3. B31: las sesiones del WebSocket

**De dónde sale:** del diario del grabador (`medir_e5.py`), y el recuento de causas del anexo A.

| Mercado | Sesiones enteras | La más larga | Cómo terminaron | Cortadas por una parada o por la ventana |
|---|---|---|---|---|
| Futures | 43 | 23,50 h | `ConnectionClosedError` 27, `ProtocolViolation` 9, rotación 7 | 22 y 1 |
| Spot | 65 | 23,50 h | `ProtocolViolation` 41, `ConnectionClosedError` 20, rotación 4 | 17 y 1 |

**Las causas, en los 636 avisos de desconexión del diario** (anexo A):
- **Futures:**
  - de sesiones en marcha: 26 cierres sin trama de cierre, 7 sin pong a tiempo, 7 rotaciones y 1 cierre de KuCoin «for a service upgrade»;
  - de intentos de conexión fallidos: 16 sin confirmación de las suscripciones y 2 tiempos agotados en la apertura.
- **Spot:**
  - de sesiones en marcha: 34 sin pong a tiempo, 20 cierres sin trama de cierre y 4 rotaciones;
  - de intentos fallidos: 429 sin confirmación de las suscripciones, 70 tiempos agotados (50 de ellos en la apertura) y 20 rechazos HTTP.

**El primer corte por falta de pong** llegó con mensajes entrando: el 18 nov a las 12:49, tras 2.104 mensajes desde el ping. El servidor respondía a la conexión pero no al ping a tiempo (10 s). El diario anota además 9.898 pongs de más de 1 s.

**Lo que se puede afirmar** (E5-03): una conexión con ese ping aguanta hasta la rotación del cliente a las 23,5 h (84.600 s). Ningún corte se debe al formato del ping: los pongs llegan, aunque a veces tarde.

**Lo que sigue abierto:** los últimos 30 minutos de las 24 h. B31 queda abierta en su enunciado literal, y la rotación del grabador no cambia.

## 4. Las demás medidas

**B2, el canal de mark** (consulta `mark_mensajes`): los 545.411 minutos S1 de los 62 contratos que pasaron por el universo tuvieron sus 60 mensajes (E5-14). Es la misma suma que da `calidad_minutos` para el canal de mark en S1. La consulta cuenta mensajes, no las velas de mark que salen de ellos. **B2 queda cerrado:** el canal publica una vez por segundo.

**B8, la unidad del volumen de Futures** (consulta `volumen_pares`; recuento del anexo A):

| Mercado | Minutos cruzados consistentes | Volumen igual | REST mayor | REST menor | Mayor diferencia relativa |
|---|---|---|---|---|---|
| Futures | 541.047 | 539.984 | 1.060 | 3 | 0,9917 |
| Spot | 515.616 | 515.614 | 2 | 0 | 0,1442 |

REST y la vela del WebSocket usan la misma unidad, porque coinciden en casi todos los minutos. Pero eso no dice nada de la suma de las operaciones, que la base no guarda (E5-01). **B8 sigue abierta,** y con ella la prohibición de 12.1, punto 7. De los 1.060 minutos con REST mayor se habla en la sección 5.

**H12, la correspondencia de los estados** (consulta `estados_minuto`): de los 1.094.400 minutos (19 días por 40 instrumentos), ninguna combinación queda fuera de la tabla de 3.5. **H12 queda cerrado.**

**H13 y punto 12, cerrar una vela con REST** (consulta `velas_latencia`). Es la escritura de la vela menos el fin de su minuto, en s, con rangos de los valores de cada día:

| Mercado | Evidencia | Velas | p50 | p99 | máx. |
|---|---|---|---|---|---|
| Futures | cruzada consistente | 541.047 | 18,0 a 21,9 | 25,6 a 26,7 | 156,2 |
| Futures | cruzada discrepante | 1.592 | 16,2 a 23,8 | 23,1 a 29,6 | 41,0 |
| Futures | solo REST | 1.675 | 17,9 a 28,8 | 25,7 a 96,0 | 96,2 |
| Spot | cruzada consistente | 520.879 | 19,9 a 23,1 | 25,3 a 3.705,1 | 39.116,4 |
| Spot | cruzada discrepante | 15 | 19,0 a 27,1 | 19,0 a 29,4 | 29,5 |
| Spot | solo REST | 14.028 | 18,2 a 33,3 | 24,4 a 146,5 | 38.874,4 |

- **Las colas de Spot son minutos sin operaciones** (anexo B, consulta B1). 1.008 de las 534.922 velas de Spot tardaron más de 2 minutos en cerrarse. En los 12 instrumentos con más casos hay 972 de ellas, y 957 tenían volumen 0 en REST y en el WebSocket. La vela de un minuto vacío se cierra horas después, cuando hay otra operación. No es la latencia de un minuto con operaciones.
- **El consumo de REST** sigue sin medirse (E5-04): el grabador no conserva las cabeceras `gw-ratelimit-*`. La cota es la del limitador global, 1.000 de peso cada 30 s (3.1). En el diario hay 11 errores de REST: 8 respuestas HTTP 503 el 18 nov a las 09:03 y 3 tiempos agotados (18, 23 y 27 nov). Un 429 seguido de una respuesta buena no deja rastro en el diario.
- **El retraso de publicación** (la $L$ de D26) está en la sección 2 y en D26.

**Punto 83 y F2-A12, el consumo durante 72 h** (`kbot.ops.consumo resumen` sobre los archivos de E4d, del 5 dic a las 00:00 al 8 dic a las 00:00 UTC, 864 muestras):

| Ámbito | CPU media y máxima | Memoria máxima y pico |
|---|---|---|
| Máquina | 17,6 % y 99,1 % del total | 5.435 MiB usados de 12 GB |
| `svc-ingest` | 19,6 % y 27,1 % de un núcleo | 344 MiB y 463 MiB |
| `postgresql` | 2,6 % y 15,2 % de un núcleo | 9.894 MiB y 10.095 MiB: la de su cgroup, que cuenta su caché de archivos |
| `kbot-backup` (144 muestras) | 94,4 % y 95,3 % de un núcleo en sus muestras | 209 MiB y 264 MiB |
| `kbot-archive-daily` (17 muestras) | 89,3 % y 94,5 % de un núcleo en sus muestras | 474 MiB y 571 MiB |
| `kbot-restaurar-ejecutar` | 0,8 % y 105,5 % de un núcleo | 2.052 MiB y 2.052 MiB |
| `oracle-cloud-agent` | 0,1 % y 0,7 % | 47 MiB y 57 MiB |

- **`kbot-restaurar-ejecutar`** (E5-18) es el ejecutor de las restauraciones, aparte de los orquestadores `kbot-restaurar` y `kbot-ensayo`. Sus 864 muestras dicen que su cgroup existió todo el tiempo, no que hubiera una restauración en marcha durante las 72 h.
- **La presión máxima** (media de 60 s): CPU 20,01 %, E/S 30,40 % y memoria 0,42 %.
- **El disco:** el volumen de datos creció 1.760 MiB en las 72 h, y la raíz 12 MiB.
- **Las ejecuciones cortas** (anexo C; el diario da la CPU de cada ejecución, y aquí va la última): `kbot-backup` corrió 72 veces (la última, 6 min 14,8 s de CPU), `kbot-upload` 72 (2,4 s), `kbot-archive-daily` 3 (26 min 38,8 s), `kbot-metricas` 3 (2,8 s), `kbot-ensayo-copia` 1 (6 min 35,8 s), `kbot-ensayo` 1 (3,9 s) y `kbot-restaurar` 1 (3,5 s).
- **Sin intervención:** el servidor no se reinició en todo ese tiempo (anexo C, un solo arranque desde el 16 nov), y `svc-ingest` no se reinició entre el 4 dic a las 06:53 y el 8 dic a las 06:31. Esos reinicios del 8 y el 9 dic, por la mañana, coinciden con las actualizaciones automáticas, y quedan fuera de las 72 h.
- **Frente a lo gratuito:** la instancia tiene 2 OCPU y 12 GB, y el volumen de datos 110 GB. Nada pasó de esos límites. **F2-A12 queda demostrado.**

**Los bytes por instrumento y día, y la proyección** (consultas `bytes_particiones` y `archivo_dia`):
- **PostgreSQL:** 472,0 MB al día de media en los 19 días. La profundidad son 362,0 MB: `depth_slot_status` 141,3, `depth_metrics` 140,5 y `depth_snapshots` 80,2. Después van `candles` 43,8, `data_quality_minute` 42,3, `ws_candles` 11,6, `minute_status` 9,2 y el resto menos de 3 MB.
- **Por instrumento, día y profundidad** (E5-17; `filas_instrumento` y `bytes_particiones`, repartidos con el guion del anexo A). Cada día hay 40 canales de profundidad 5, uno por instrumento, y 20 de profundidad 50, de los instrumentos que tienen los dos. El tamaño de cada día de cada una de las tres tablas de profundidad se reparte según las filas de cada canal:

  | Mercado | Profundidad | Canal-días | MB por canal y día: media, mínimo y máximo | Un año, con la media |
  |---|---|---|---|---|
  | Futures | 5 | 380 | 6,074; 6,045; 6,116 | 2,22 GB |
  | Futures | 50 | 190 | 6,074; 6,045; 6,116 | 2,22 GB |
  | Spot | 5 | 380 | 5,995; 3,622; 6,114 | 2,19 GB |
  | Spot | 50 | 190 | 5,988; 3,622; 6,114 | 2,19 GB |

  - **Por instrumento,** un instrumento con los dos canales escribe el doble que uno con solo el de profundidad 5. El 6 dic, ETHUSDTM, con los dos, salió a 12,1085 MB, y BNBUSDTM, con uno, a 6,0540 MB. En los 760 instrumento-días, de 5,77 a 12,23 MB, y 9,05 MB de media.
  - **Es una aproximación** (E5-05): repartir por filas da el mismo tamaño a una fila de 5 niveles que a una de 50, y no es así. Por eso las dos profundidades salen iguales. Los totales y la proyección no dependen de este reparto.
  - **Un año** es la media por 365 días. PostgreSQL guarda solo 90 días; el resto va al Parquet, que ocupa otra cosa.
- **Parquet:** 72,4 MB al día de media en los 16 días archivados.
- **La proyección:** 42,48 GB con 90 días en PostgreSQL y 26,42 GB de Parquet en un año. Con lo medido el 7 dic, las copias locales ocupan 4,29 GB y la imagen de la restauración 4,30 GB. Todo suma 77,49 GB, y el volumen tiene 115,66 GB. **Cabe**, con unos 38 GB para lo que crezcan las copias locales al llenarse los 90 días, que aquí no se proyecta.
- **Frente al tope gratuito:** los discos suman 160 GB, de los 200 GB gratuitos.

**B30, la memoria de Oracle** (`medir_e5.py`, de las lecturas de E4d del 4 al 7 dic): en 794 pares de minutos, la `MemoryUtilization` de Oracle y la memoria del servidor sin la caché difieren 0,05 puntos de media, con una correlación de 0,995. Con la caché, la diferencia media es de 64,63 puntos. **Oracle no cuenta la caché.** Es lo que supone el criterio de E4D-01, y F2-A13 ya quedó demostrado el 4 dic.

## 5. Lo nuevo que apareció

**E5-N1, los cortes del WebSocket de Spot** (anexo A):
- **Lo medido:** el WebSocket de Spot estuvo caído 8,48 h en los 19 días, y el de Futures 0,23 h. Los cortes más largos de Spot:
  - 106,2 min (1 dic, 13:07);
  - 86,1 min (24 nov, 14:34);
  - 72,0 min (20 nov, 18:59);
  - 48,9 min (21 nov, 20:14).
- **Qué los alarga:** 429 intentos de volver a conectar que KuCoin aceptó, pero en los que no confirmó las suscripciones en 10 s (`ACK_TIMEOUT_SECONDS`). Algunos dejaron sin confirmar solo de 3 a 6 suscripciones, así que otras sí se confirmaron.
- **En la base:** Spot tiene 107.159 intervalos de profundidad `desconectado`, el 2,18 % de 4.924.799. Futures tiene 6.776, el 0,14 % (anexo B, consulta B2).
- **Lo que no se sabe:** si las confirmaciones llegan más tarde de 10 s o no llegan, y si el WebSocket Classic de Spot iría mejor.
- **Queda pendiente para una etapa propia,** con su revisión: medir cuánto tardan las confirmaciones, y decidir con ello el plazo o el WebSocket de Spot. No cambia ningún dato guardado: los intervalos caídos ya cuentan como `desconectado`.

**E5-N2, una hipótesis: la vela del WebSocket de Futures pierde las últimas operaciones** (anexo A):
- **Lo medido:** en 1.060 de los 541.047 minutos cruzados consistentes, el volumen de REST es mayor que el del WebSocket; al revés, solo en 3. En los 1.592 discrepantes, REST es mayor en 1.253.
- **Qué indica:** que la vela del WebSocket con la que se compara, la última por `P` a los 15 s, no siempre lleva las últimas operaciones del minuto. Sería coherente con el reenvío de la vela de cierre de Futures junto a la primera operación del minuto siguiente (3.5), cuando esa operación no llega en esos 15 s. **No está demostrado,** y tampoco que la vela REST sea ya la definitiva: REST 100 y WebSocket 90 también caben con un volumen final de 110 y las dos fuentes incompletas (E5-16).
- **El efecto:** Spot, sin esas diferencias, pasa la prueba de sesgo en todos sus tramos; Futures falla en 72 (D26).
- **Queda pendiente,** junto a la etapa que aplique las tolerancias.

**E5-N3, USD1 en el universo de Spot** (anexo A): `USD1-USDT` pasó por el universo de Spot y dejó 45 minutos de calibración por tramo. USD1 es una moneda estable, y la lista de exclusión de la decisión «excluir estables» (USDC, USDE, FDUSD, DAI, TUSD y PYUSD) no la tiene. **Decisión** (Claude, por delegación, dentro de esa decisión del propietario): se añade USD1 a la lista. Lo aplicará la próxima etapa que toque el universo, con una nueva versión de los criterios.

## 6. Las decisiones

**D26, los parámetros de calibración** (Claude, por delegación):

| Parámetro | Valor | Por qué | Límite |
|---|---|---|---|
| $L$, el retraso de publicación | **2 s, se confirma** | Ninguna mediana diaria pasa de 125,8 ms, ningún p99 de 142,9 ms y ningún p99,9 de 595,6 ms. Solo 6 de 820.440 libros de Futures y 4 de 803.542 de Spot llegaron más de 2 s después de `P` (anexo B, consulta B3). Fuera de plazo quedaron 739 de 4.924.796 intervalos de Futures y 296 de 4.924.799 de Spot (consulta B2) | Muestra sesgada (E5-02). Con 1 s habrían llegado tarde 44 libros, 34 más |
| $\delta$, el margen de los intervalos | **4 s, provisional** | Cubre el mayor `P − M` medido, 3.709,1 ms en Spot. Un $\delta$ mayor solo hace que más casos queden `acotada`, el lado seguro | **Hoy no actúa:** 3.6 exige antes las condiciones 1 y 2, que no se cumplen (B1 abierta) |
| $H$, $k$ y $S$ | **Sin valor** | `02` los nombra en 3.6 pero no los define, y estos datos no bastan | Siguen provisionales, como pide el diseño |
| $\varepsilon_{volumen}$ y $\varepsilon_{turnover}$ | **Versión 1: la tabla de tolerancias por instrumento y tramo de `medir_e5.py`**, con las reglas de abajo | La calibración de 3.4 con 12 días, validada con los 7 siguientes | **Provisionales:** sin la validación con pérdidas inyectadas (E5-01). Las aplicará una etapa posterior |
| El tope por tramo | **1 % del volumen mediano del tramo** | Por encima quedan 10 tramos de Futures (CLOU, HBAR, KCS, WLFI, XBT y XMR). Con el tope, un 5 % de pérdida sigue pareciendo consistente como mucho en el 2,06 % de los minutos de un tramo, un 20 % en el 0,62 % y un 50 % en el 0,36 % | Es sensibilidad, no validación |
| La tasa máxima de falsas consistencias (3.4, punto 5) | **1 % con pérdidas del 20 %** | La sensibilidad da un 0,62 % | Se comprobará cuando haya pérdidas inyectadas |
| La muestra mínima | **100 minutos de calibración por tramo**, con los dos volúmenes positivos | Con menos, el cuantil 0,99 es casi el máximo de la muestra. Solo afecta a los 8 tramos de `USD1-USDT`, de 45 minutos | — |
| El margen de estabilización | **15 s, como convención provisional** (E5-16) | Estos datos no miden cuándo se estabiliza la vela REST: la latencia de escritura no lo dice, y REST mayor que el WebSocket no prueba que REST sea definitiva | Confirmarlo pide volver a pedir la misma vela REST más tarde y compararla; queda para la etapa que aplique las tolerancias |

**Las reglas de la versión 1 de las tolerancias:** un tramo tiene tolerancia solo si:
- pasa la prueba de sesgo;
- tiene la muestra mínima;
- no pasa del tope;
- y su cobertura en la validación llega a la nominal (0,99).

El resto queda `calidad_*_insuficiente`, o sin tolerancia hasta la próxima calibración mensual (3.4, punto 8). El instrumento no se usa en las estrategias de volumen mientras no tenga tolerancia. Con la ventana medida (anexo A):

| Mercado y magnitud | Tramos con tolerancia | Sesgo | Tope | Cobertura baja | Muestra | Sin días de validación | Instrumentos sin calibración |
|---|---|---|---|---|---|---|---|
| Futures, volumen | 68 | 35 | 6 | 9 | 0 | 66 | 16 |
| Futures, turnover | 69 | 37 | 4 | 7 | 0 | 67 | 16 |
| Spot, volumen | 92 | 0 | 0 | 0 | 4 | 28 | 6 |
| Spot, turnover | 92 | 0 | 0 | 0 | 4 | 28 | 6 |

- **Las de Spot son todas 0.** Cualquier diferencia entre REST y el WebSocket es una discrepancia.
- **Cobertura baja** tienen 16 tramos de Futures (CAKE, CLOU, ENA, H, LINK, PIEVERSE y XRP), con coberturas de 0,978 a poco menos de 0,990.
- **Sin días de validación** quedan los tramos sin ningún minuto en los 7 días de validación, del 30 nov al 6 dic. Se validarán cuando los tengan.
- **Sin calibración** (E5-15) quedan 44 casos de instrumento y magnitud, de 22 instrumentos: los que tuvieron menos de 8 minutos de calibración con los dos volúmenes positivos, así que `medir_e5.py` no les hace tramos. Son 16 contratos de Futures (`4USDTM`, ADA, APE, BNB, FIGHT, HEMI, LIGHT, MEME, MYX, RESOLV, RIVER, SOMI, SUI, TWT, VET y XAN) y 6 pares de Spot (ENA, HYPE, KCS, MUON, NVDAON y RITUAL). **Tampoco reciben tolerancia.** Son distintos de los tramos sin validación y de los 8 de USD1.

**D29, las velas con solo REST** (Claude, por delegación): **se incluyen en la serie consistente y se informa de su porcentaje,** como recomendaba `03`.
- **Lo medido:** el 0,31 % de las velas de Futures (1.675 de 544.314) y el 2,62 % de las de Spot (14.028 de 534.922). La parte de Spot sale sobre todo de sus 8,48 h de cortes (E5-N1).
- **Por qué:** la vela de REST es la oficial de KuCoin, y la evidencia de cada vela queda guardada aparte. Así cualquier resultado puede repetirse sin ellas.
- **La F8 puede revisarlo** con más datos.

**D04, UTA V2 más Classic** (Claude, por delegación): **se confirma con 19 días de uso.**
- **REST V2** dio 11 errores en el diario, todos pasajeros.
- **El canal de mark** del WebSocket UTA dio sus 60 mensajes en los 545.411 minutos S1.
- **El WebSocket UTA de Futures** solo estuvo caído 0,23 h.
- **El punto débil es el WebSocket de Spot** (E5-N1). Su alternativa, el Classic, no está medida, así que no es motivo para cambiar D04 todavía: queda como pendiente con su propia medida.

## Anexo A: el recuento sobre la extracción (9 dic)

Con Python sobre los archivos de la extracción, sin tocar el servidor:
- **El diario del grabador** (`diario_grabador.jsonl`, 10.709 líneas):
  - los avisos `ws_disconnected`, por mercado, por si era un intento fallido (`failed_attempts` mayor que 0) y por su causa;
  - los cortes, de `down_since` al siguiente `ws_connected` del mismo mercado, sin contar los que cruzan una parada del grabador;
  - los errores `rest_error`, por día y causa.
- **`volumen_pares`:** por mercado y evidencia, los minutos con los dos volúmenes, cuántos son iguales, mayores o menores en REST, y la mayor diferencia relativa.
- **Los tramos:** con `tools/medir_e5.py` (`tolerances`), cada tramo según las reglas de D26, y su muestra de calibración. También los instrumentos sin calibración (E5-15).
- **El reparto de la profundidad** (E5-17): para cada día, el tamaño de `depth_slot_status`, `depth_metrics` y `depth_snapshots` de `bytes_particiones`, repartido según las filas de cada canal en `filas_instrumento`.

## Anexo B: las consultas a la base (9 dic, de 21:49 a 21:53 UTC)

Las tres fueron de solo lectura (`BEGIN READ ONLY`, con `statement_timeout`), como `postgres`, y tardaron unos segundos. Cayeron dentro de los minutos :40 a :55, que el diseño reserva para la copia.

- **B1:** las velas `last` de Spot de la ventana que tardaron más de 120 s en escribirse. Por instrumento, cuántas, la menor y la mayor latencia, y cuántas con volumen 0 en REST y en el WebSocket. También el total de velas.
- **B2:** los intervalos de `depth_slot_status` de la ventana, por mercado y estado.
- **B3:** de los libros únicos de `depth_snapshots` de la ventana (por mercado, símbolo, profundidad y secuencia), cuántos llegaron más de 1, 2 y 5 s después de `P`.

## Anexo C: las lecturas del servidor (9 dic)

- **`journalctl --list-boots`:** un solo arranque, desde el 16 nov a las 21:53 UTC.
- **`journalctl -u svc-ingest`,** del 4 dic a las 07:00 al 9 dic a las 06:00: arranques el 8 dic a las 06:31, 06:33 y 06:35. `systemctl show`: activo desde el 9 dic a las 06:47.
- **`journalctl`,** del 5 dic a las 00:00 al 8 dic a las 00:00: las líneas «Consumed … CPU time» de cada servicio `kbot-*`.
