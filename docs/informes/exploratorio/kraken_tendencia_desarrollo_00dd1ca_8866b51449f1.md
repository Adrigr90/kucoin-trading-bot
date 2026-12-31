Este informe no es la validación de la estrategia (D16, F8): sirve para ver si la familia merece seguir.

# «tendencia» sobre los Futures de Kraken, en el desarrollo

## La lectura

**Descartada tal como está** en Kraken: su media no es positiva.

Con los contratos con mercado, y las reglas de `02` §12.7.5, fijadas antes de ejecutar:

| Qué | Valor | Se pide |
|---|---|---|
| Operaciones | 332 | 100 o más |
| R neto medio, base | -0,093 | > 0 |
| R neto medio, escenario adverso | -0,211 | > 0 |
| Tramos positivos | 1 de 4 | 3 o más |
| Indicador con bloques de 1 semanas | -1,687 | > 0 |
| Indicador con bloques de 4 semanas | -1,568 | > 0 |
| Indicador con bloques de 13 semanas | -1,447 | > 0 |

El indicador es un criterio heurístico de estabilidad, sin ninguna confianza atribuida.

## Lo que hay que saber para leerlo

- **No es una prueba independiente:** es el mismo mercado y son las mismas fechas en que estas familias ya perdían con los datos de KuCoin.
- **Son tres familias a la vez:** que una salga bien por azar es más fácil que con una sola.
- **Sesgo de supervivencia:** los contratos son los de más volumen el 30 dic 2026, elegidos con lo que se sabía ese día.
- **Sin la financiación real,** que Kraken cobra cada hora. La supuesta es un esfuerzo, no una medida ni un tope.
- **El escenario adverso no es una cota de la ejecución** (§12.7.4). Usa el peor precio publicado de los minutos de entrada y de salida, sobre las operaciones del modelo. Quedan fuera la horquilla, la profundidad y el impacto, aunque el libro no esté vacío, y lo que habría cambiado después con otro precio de entrada.

## Versión, periodo y costes

- **Versión:** `00dd1ca74c2594e75c3d3565c7dd58256cef5d65+8866b51449f119568d5012acb47487d37d411b66fda8d615661564b144fa36d3`, con la ficha de `02` §12.3.4, aprobada.
- **Particiones consultadas:** desarrollo. La validación y la prueba no se han leído.
- **Decisiones tomadas con ellas:** ninguna: la lectura de §12.7.5 estaba fijada antes de esta ejecución.
- **Comisión** por lado, de tomador, en fracción del nocional: 0.0005.
- **Deslizamiento** por ejecución, en fracción del precio: 0.0005. Los costes dobles doblan los dos.
- **Financiación supuesta,** por hora empezada y siempre en contra: 0.0000125 del nocional de entrada.

| Ventana | Desde | Hasta | Calentamiento desde |
|---|---|---|---|
| tramo 1 | 2024-11-19T00:00:00+00:00 | 2025-03-09T00:00:00+00:00 | 2024-11-19T00:00:00+00:00 |
| tramo 2 | 2025-03-09T00:00:00+00:00 | 2025-06-27T00:00:00+00:00 | 2025-02-07T00:00:00+00:00 |
| tramo 3 | 2025-06-27T00:00:00+00:00 | 2025-10-14T00:00:00+00:00 | 2025-05-28T00:00:00+00:00 |
| tramo 4 | 2025-10-14T00:00:00+00:00 | 2026-02-01T00:00:00+00:00 | 2025-09-14T00:00:00+00:00 |

## Los contratos

Con mercado: con alguna operación en al menos el 80 % de sus minutos elegibles. Es un filtro de actividad, no una garantía de liquidez.

| Contrato | Minutos elegibles | Con operaciones | Con mercado | Velas presentes | Días no válidos | Operaciones | R neto medio | R neto sumado |
|---|---|---|---|---|---|---|---|---|
| PFADAUSD | 632.160 | 86,24 % | sí | 100,00 % | 0 | 40 | 0,084 | 3,349 |
| PFALGOUSD | 632.160 | 19,69 % | no | 100,00 % | 0 | 45 | -0,226 | -10,191 |
| PFDOGEUSD | 632.160 | 86,93 % | sí | 100,00 % | 0 | 41 | 0,236 | 9,676 |
| PFDOTUSD | 632.160 | 60,97 % | no | 100,00 % | 0 | 47 | -0,458 | -21,510 |
| PFENAUSD | 632.160 | 38,45 % | no | 100,00 % | 0 | 50 | -0,163 | -8,172 |
| PFETHUSD | 632.160 | 98,23 % | sí | 100,00 % | 0 | 48 | -0,054 | -2,610 |
| PFHYPEUSD | 536.195 | 31,02 % | no | 99,93 % | 0 | 37 | -0,531 | -19,633 |
| PFLINKUSD | 632.160 | 80,27 % | sí | 100,00 % | 0 | 43 | -0,033 | -1,407 |
| PFLTCUSD | 632.160 | 78,24 % | no | 100,00 % | 0 | 37 | -0,632 | -23,392 |
| PFNEARUSD | 632.160 | 66,32 % | no | 100,00 % | 0 | 42 | -0,524 | -22,008 |
| PFPUMPUSD | 289.773 | 38,21 % | no | 99,99 % | 0 | 25 | 0,008 | 0,189 |
| PFRIVERUSD | 124.494 | 0,15 % | no | 16,86 % | 0 | 0 | — | 0,000 |
| PFSOLUSD | 632.160 | 97,15 % | sí | 100,00 % | 0 | 50 | -0,394 | -19,690 |
| PFSTRKUSD | 632.160 | 11,27 % | no | 100,00 % | 0 | 38 | 0,169 | 6,413 |
| PFSUIUSD | 632.160 | 87,09 % | sí | 100,00 % | 0 | 30 | 0,458 | 13,743 |
| PFTAOUSD | 632.160 | 47,05 % | no | 100,00 % | 0 | 46 | -0,271 | -12,468 |
| PFUNIUSD | 632.160 | 62,04 % | no | 100,00 % | 0 | 39 | 0,260 | 10,152 |
| PFXBTUSD | 632.160 | 97,41 % | sí | 100,00 % | 0 | 41 | -0,601 | -24,657 |
| PFXRPUSD | 632.160 | 95,49 % | sí | 100,00 % | 0 | 39 | -0,239 | -9,338 |
| PFZECUSD | 632.160 | 42,80 % | no | 100,00 % | 0 | 40 | -0,309 | -12,346 |

## Resultados de los contratos con mercado

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 327 | 523 | 405 | 332 | 332 | 445 | 73 |
| tramo 1 | 62 | 132 | 100 | 78 | 78 | 94 | 22 |
| tramo 2 | 91 | 142 | 98 | 84 | 84 | 134 | 14 |
| tramo 3 | 134 | 64 | 103 | 85 | 85 | 96 | 18 |
| tramo 4 | 40 | 185 | 104 | 85 | 85 | 121 | 19 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 3 | 442 | 73 | 0 | 0 | 0 | 0 | 0 |
| tramo 1 | 0 | 1 | 93 | 22 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 0 | 134 | 14 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 2 | 94 | 18 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 0 | 121 | 19 | 0 | 0 | 0 | 0 | 0 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 332 | 94 | -0,093 | -0,929 | -30,934 | -1,331 | 9,170 | 62,609 |
| tramo 1 | 78 | 16 | -0,398 | -0,932 | -31,037 | -1,233 | 3,585 | 33,309 |
| tramo 2 | 84 | 22 | -0,179 | -1,043 | -15,031 | -1,270 | 9,170 | 29,299 |
| tramo 3 | 85 | 26 | -0,019 | -0,783 | -1,591 | -1,331 | 8,505 | 31,282 |
| tramo 4 | 85 | 30 | 0,197 | -0,746 | 16,724 | -1,264 | 6,779 | 16,878 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 332 | 100 | 0,002 | -0,818 | 0,718 | -1,000 | 9,293 | 49,944 |
| tramo 1 | 78 | 18 | -0,323 | -0,876 | -25,172 | -1,000 | 3,682 | 27,604 |
| tramo 2 | 84 | 22 | -0,088 | -0,996 | -7,432 | -1,000 | 9,293 | 22,339 |
| tramo 3 | 85 | 28 | 0,093 | -0,694 | 7,906 | -1,000 | 8,619 | 23,590 |
| tramo 4 | 85 | 32 | 0,299 | -0,605 | 25,416 | -1,000 | 6,851 | 14,358 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 332 | 86 | -0,189 | -1,006 | -62,587 | -1,661 | 9,047 | 75,308 |
| tramo 1 | 78 | 15 | -0,473 | -0,988 | -36,903 | -1,474 | 3,487 | 39,014 |
| tramo 2 | 84 | 19 | -0,269 | -1,103 | -22,630 | -1,541 | 9,047 | 36,294 |
| tramo 3 | 85 | 24 | -0,130 | -0,878 | -11,087 | -1,661 | 8,391 | 38,974 |
| tramo 4 | 85 | 28 | 0,095 | -0,809 | 8,033 | -1,528 | 6,707 | 21,443 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 331 | 0 | 0 | 0 | 1 |
| tramo 1 | 78 | 0 | 0 | 0 | 0 |
| tramo 2 | 84 | 0 | 0 | 0 | 0 |
| tramo 3 | 85 | 0 | 0 | 0 | 0 |
| tramo 4 | 84 | 0 | 0 | 0 | 1 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 332 | -0,211 | -69,986 | 81,239 |
| tramo 1 | 78 | -0,508 | -39,599 | 41,194 |
| tramo 2 | 84 | -0,312 | -26,206 | 40,045 |
| tramo 3 | 85 | -0,129 | -10,984 | 38,880 |
| tramo 4 | 85 | 0,080 | 6,804 | 22,359 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 332 | -0,106 | -35,119 | 64,047 |
| tramo 1 | 78 | -0,407 | -31,745 | 33,979 |
| tramo 2 | 84 | -0,190 | -15,983 | 30,068 |
| tramo 3 | 85 | -0,033 | -2,777 | 32,077 |
| tramo 4 | 85 | 0,181 | 15,387 | 17,416 |

- **Horas medias de una operación:** 22,636.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 86 | 0,067 | -0,005 |
| tendencia/compresion | 58 | 0,159 | 0,043 |
| tendencia/normal | 179 | -0,070 | -0,172 |
| tendencia/sin_etiqueta | 9 | -0,190 | -0,244 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 39 | -0,417 | -0,506 |
| tendencia/compresion | 21 | 0,341 | 0,253 |
| tendencia/normal | 41 | 0,004 | -0,092 |
| rango/expansion | 10 | 0,550 | 0,466 |
| rango/compresion | 70 | 0,005 | -0,102 |
| rango/normal | 80 | 0,015 | -0,079 |
| transicion/expansion | 12 | -0,571 | -0,648 |
| transicion/compresion | 21 | -0,050 | -0,153 |
| transicion/normal | 38 | 0,277 | 0,184 |

## Resultados de todos los contratos, sin conclusión

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 818 | 1142 | 915 | 778 | 778 | 1045 | 137 |
| tramo 1 | 144 | 282 | 209 | 175 | 175 | 217 | 34 |
| tramo 2 | 202 | 313 | 245 | 215 | 215 | 269 | 30 |
| tramo 3 | 318 | 155 | 227 | 189 | 189 | 247 | 38 |
| tramo 4 | 154 | 392 | 234 | 199 | 199 | 312 | 35 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 6 | 1039 | 137 | 0 | 0 | 0 | 0 | 0 |
| tramo 1 | 0 | 2 | 215 | 34 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 0 | 269 | 30 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 3 | 244 | 38 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 1 | 311 | 35 | 0 | 0 | 0 | 0 | 0 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 778 | 195 | -0,185 | -0,983 | -143,899 | -1,331 | 15,342 | 182,495 |
| tramo 1 | 175 | 35 | -0,436 | -1,029 | -76,216 | -1,233 | 7,686 | 80,490 |
| tramo 2 | 215 | 44 | -0,366 | -1,047 | -78,656 | -1,270 | 9,606 | 101,893 |
| tramo 3 | 189 | 54 | -0,066 | -0,854 | -12,499 | -1,331 | 13,857 | 57,633 |
| tramo 4 | 199 | 62 | 0,118 | -0,757 | 23,472 | -1,264 | 15,342 | 38,098 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 778 | 210 | -0,100 | -0,905 | -77,877 | -1,000 | 15,479 | 153,449 |
| tramo 1 | 175 | 40 | -0,364 | -0,986 | -63,715 | -1,000 | 7,756 | 69,654 |
| tramo 2 | 215 | 47 | -0,281 | -1,000 | -60,507 | -1,000 | 9,737 | 84,744 |
| tramo 3 | 189 | 56 | 0,031 | -0,777 | 5,844 | -1,000 | 13,945 | 43,253 |
| tramo 4 | 199 | 67 | 0,204 | -0,713 | 40,500 | -1,000 | 15,479 | 30,380 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 778 | 180 | -0,270 | -1,048 | -209,921 | -1,661 | 15,205 | 245,666 |
| tramo 1 | 175 | 33 | -0,507 | -1,059 | -88,717 | -1,474 | 7,616 | 92,227 |
| tramo 2 | 215 | 38 | -0,450 | -1,097 | -96,806 | -1,541 | 9,474 | 119,177 |
| tramo 3 | 189 | 52 | -0,163 | -0,924 | -30,842 | -1,661 | 13,770 | 72,012 |
| tramo 4 | 199 | 57 | 0,032 | -0,886 | 6,443 | -1,528 | 15,205 | 45,839 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 772 | 0 | 0 | 0 | 6 |
| tramo 1 | 174 | 0 | 0 | 0 | 1 |
| tramo 2 | 215 | 0 | 0 | 0 | 0 |
| tramo 3 | 188 | 0 | 0 | 0 | 1 |
| tramo 4 | 195 | 0 | 0 | 0 | 4 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 778 | -0,343 | -266,818 | 299,467 |
| tramo 1 | 175 | -0,592 | -103,658 | 105,544 |
| tramo 2 | 215 | -0,539 | -115,853 | 138,147 |
| tramo 3 | 189 | -0,203 | -38,454 | 78,989 |
| tramo 4 | 199 | -0,044 | -8,853 | 57,018 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 778 | -0,195 | -151,716 | 189,822 |
| tramo 1 | 175 | -0,443 | -77,495 | 81,663 |
| tramo 2 | 215 | -0,375 | -80,613 | 103,577 |
| tramo 3 | 189 | -0,078 | -14,694 | 59,141 |
| tramo 4 | 199 | 0,106 | 21,085 | 38,903 |

- **Horas medias de una operación:** 20,243.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 207 | -0,122 | -0,184 |
| tendencia/compresion | 145 | 0,160 | 0,056 |
| tendencia/normal | 396 | -0,191 | -0,284 |
| tendencia/sin_etiqueta | 30 | -0,002 | -0,054 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 82 | -0,348 | -0,422 |
| tendencia/compresion | 52 | 0,027 | -0,055 |
| tendencia/normal | 97 | -0,079 | -0,168 |
| rango/expansion | 40 | -0,056 | -0,126 |
| rango/compresion | 174 | -0,064 | -0,161 |
| rango/normal | 175 | -0,057 | -0,142 |
| transicion/expansion | 37 | -0,430 | -0,496 |
| transicion/compresion | 39 | -0,140 | -0,229 |
| transicion/normal | 82 | 0,020 | -0,059 |

El registro completo está en `C:/kbot_historico_kraken/informes/tendencia_desarrollo_00dd1ca_8866b51449f1`, fuera del repositorio.

Las respuestas de Kraken con las comisiones, enteras y con su índice, están en `C:/kbot_historico_kraken/informes/capturas/4dd5128b3ef3`, y sus SHA-256, en el JSON.
