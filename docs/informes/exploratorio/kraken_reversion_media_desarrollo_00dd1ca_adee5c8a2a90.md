Este informe no es la validación de la estrategia (D16, F8): sirve para ver si la familia merece seguir.

# «reversion_media» sobre los Futures de Kraken, en el desarrollo

## La lectura

**Descartada tal como está** en Kraken: su media no es positiva.

Con los contratos con mercado, y las reglas de `02` §12.7.5, fijadas antes de ejecutar:

| Qué | Valor | Se pide |
|---|---|---|
| Operaciones | 516 | 100 o más |
| R neto medio, base | -0,188 | > 0 |
| R neto medio, escenario adverso | -0,374 | > 0 |
| Tramos positivos | 0 de 4 | 3 o más |
| Indicador con bloques de 1 semanas | -2,141 | > 0 |
| Indicador con bloques de 4 semanas | -2,185 | > 0 |
| Indicador con bloques de 13 semanas | -2,243 | > 0 |

El indicador es un criterio heurístico de estabilidad, sin ninguna confianza atribuida.

## Lo que hay que saber para leerlo

- **No es una prueba independiente:** es el mismo mercado y son las mismas fechas en que estas familias ya perdían con los datos de KuCoin.
- **Son tres familias a la vez:** que una salga bien por azar es más fácil que con una sola.
- **Sesgo de supervivencia:** los contratos son los de más volumen el 30 dic 2026, elegidos con lo que se sabía ese día.
- **Sin la financiación real,** que Kraken cobra cada hora. La supuesta es un esfuerzo, no una medida ni un tope.
- **El escenario adverso no es una cota de la ejecución** (§12.7.4). Usa el peor precio publicado de los minutos de entrada y de salida, sobre las operaciones del modelo. Quedan fuera la horquilla, la profundidad y el impacto, aunque el libro no esté vacío, y lo que habría cambiado después con otro precio de entrada.

## Versión, periodo y costes

- **Versión:** `00dd1ca74c2594e75c3d3565c7dd58256cef5d65+adee5c8a2a900e797bf62abbc22aef3f441de36ffd79e4425f72a7087bad63d1`, con la ficha de `02` §12.3.6, aprobada.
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
| PFADAUSD | 632.160 | 86,24 % | sí | 100,00 % | 0 | 80 | -0,347 | -27,745 |
| PFALGOUSD | 632.160 | 19,69 % | no | 100,00 % | 0 | 122 | -0,430 | -52,433 |
| PFDOGEUSD | 632.160 | 86,93 % | sí | 100,00 % | 0 | 62 | -0,050 | -3,079 |
| PFDOTUSD | 632.160 | 60,97 % | no | 100,00 % | 0 | 76 | -0,096 | -7,293 |
| PFENAUSD | 632.160 | 38,45 % | no | 100,00 % | 0 | 79 | -0,128 | -10,096 |
| PFETHUSD | 632.160 | 98,23 % | sí | 100,00 % | 0 | 52 | -0,224 | -11,639 |
| PFHYPEUSD | 536.195 | 31,02 % | no | 99,93 % | 0 | 91 | -0,314 | -28,549 |
| PFLINKUSD | 632.160 | 80,27 % | sí | 100,00 % | 0 | 72 | -0,113 | -8,120 |
| PFLTCUSD | 632.160 | 78,24 % | no | 100,00 % | 0 | 65 | -0,206 | -13,409 |
| PFNEARUSD | 632.160 | 66,32 % | no | 100,00 % | 0 | 77 | -0,165 | -12,712 |
| PFPUMPUSD | 289.773 | 38,21 % | no | 99,99 % | 0 | 35 | -0,376 | -13,158 |
| PFRIVERUSD | 124.494 | 0,15 % | no | 16,86 % | 0 | 0 | — | 0,000 |
| PFSOLUSD | 632.160 | 97,15 % | sí | 100,00 % | 0 | 63 | -0,228 | -14,367 |
| PFSTRKUSD | 632.160 | 11,27 % | no | 100,00 % | 0 | 71 | -0,360 | -25,540 |
| PFSUIUSD | 632.160 | 87,09 % | sí | 100,00 % | 0 | 51 | -0,193 | -9,861 |
| PFTAOUSD | 632.160 | 47,05 % | no | 100,00 % | 0 | 78 | -0,331 | -25,823 |
| PFUNIUSD | 632.160 | 62,04 % | no | 100,00 % | 0 | 73 | -0,294 | -21,445 |
| PFXBTUSD | 632.160 | 97,41 % | sí | 100,00 % | 0 | 70 | -0,196 | -13,719 |
| PFXRPUSD | 632.160 | 95,49 % | sí | 100,00 % | 0 | 66 | -0,129 | -8,495 |
| PFZECUSD | 632.160 | 42,80 % | no | 100,00 % | 0 | 67 | -0,138 | -9,265 |

## Resultados de los contratos con mercado

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 1017 | 932 | 537 | 516 | 516 | 1412 | 21 |
| tramo 1 | 284 | 226 | 153 | 149 | 149 | 357 | 4 |
| tramo 2 | 247 | 226 | 142 | 136 | 136 | 331 | 6 |
| tramo 3 | 221 | 238 | 112 | 110 | 110 | 347 | 2 |
| tramo 4 | 265 | 242 | 130 | 121 | 121 | 377 | 9 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 483 | 929 | 21 | 0 | 0 | 0 | 0 | 0 |
| tramo 1 | 0 | 125 | 232 | 4 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 116 | 215 | 6 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 117 | 230 | 2 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 125 | 252 | 9 | 0 | 0 | 0 | 0 | 0 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 516 | 201 | -0,188 | -0,257 | -97,025 | -2,890 | 4,786 | 98,053 |
| tramo 1 | 149 | 54 | -0,230 | -0,269 | -34,307 | -1,533 | 4,786 | 34,307 |
| tramo 2 | 136 | 52 | -0,127 | -0,289 | -17,310 | -1,498 | 2,523 | 25,958 |
| tramo 3 | 110 | 35 | -0,327 | -0,454 | -35,997 | -1,620 | 1,931 | 38,520 |
| tramo 4 | 121 | 60 | -0,078 | -0,064 | -9,411 | -2,890 | 2,123 | 12,264 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 516 | 252 | 0,070 | -0,025 | 36,306 | -1,000 | 6,039 | 16,532 |
| tramo 1 | 149 | 69 | -0,016 | -0,048 | -2,400 | -1,000 | 6,039 | 16,532 |
| tramo 2 | 136 | 67 | 0,114 | -0,049 | 15,468 | -1,000 | 2,678 | 7,352 |
| tramo 3 | 110 | 45 | -0,033 | -0,150 | -3,641 | -1,000 | 2,356 | 9,606 |
| tramo 4 | 121 | 71 | 0,222 | 0,249 | 26,879 | -1,000 | 2,336 | 5,293 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 516 | 158 | -0,446 | -0,476 | -230,356 | -4,781 | 3,534 | 230,356 |
| tramo 1 | 149 | 40 | -0,444 | -0,488 | -66,214 | -2,067 | 3,534 | 66,214 |
| tramo 2 | 136 | 42 | -0,368 | -0,457 | -50,088 | -1,997 | 2,368 | 53,246 |
| tramo 3 | 110 | 28 | -0,621 | -0,716 | -68,353 | -2,240 | 1,505 | 69,222 |
| tramo 4 | 121 | 48 | -0,378 | -0,313 | -45,701 | -4,781 | 1,911 | 46,367 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 134 | 148 | 126 | 108 | 0 |
| tramo 1 | 43 | 30 | 40 | 36 | 0 |
| tramo 2 | 32 | 46 | 30 | 28 | 0 |
| tramo 3 | 33 | 27 | 32 | 18 | 0 |
| tramo 4 | 26 | 45 | 24 | 26 | 0 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 516 | -0,374 | -192,930 | 192,930 |
| tramo 1 | 149 | -0,386 | -57,492 | 57,492 |
| tramo 2 | 136 | -0,295 | -40,109 | 42,962 |
| tramo 3 | 110 | -0,505 | -55,581 | 57,397 |
| tramo 4 | 121 | -0,328 | -39,748 | 40,668 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 516 | -0,192 | -99,008 | 99,605 |
| tramo 1 | 149 | -0,234 | -34,837 | 34,837 |
| tramo 2 | 136 | -0,131 | -17,808 | 26,260 |
| tramo 3 | 110 | -0,331 | -36,427 | 38,925 |
| tramo 4 | 121 | -0,082 | -9,936 | 12,340 |

- **Horas medias de una operación:** 2,444.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| rango/expansion | 41 | -0,168 | -0,331 |
| rango/compresion | 185 | 0,035 | -0,275 |
| rango/normal | 288 | 0,133 | -0,107 |
| rango/sin_etiqueta | 2 | -0,784 | -1,000 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 90 | 0,205 | -0,007 |
| tendencia/compresion | 11 | -0,004 | -0,488 |
| tendencia/normal | 227 | 0,091 | -0,171 |
| rango/expansion | 11 | 0,066 | -0,120 |
| rango/compresion | 2 | 0,000 | -1,201 |
| rango/normal | 43 | -0,105 | -0,381 |
| transicion/expansion | 28 | -0,073 | -0,263 |
| transicion/compresion | 1 | -1,000 | -1,171 |
| transicion/normal | 103 | 0,040 | -0,229 |

## Resultados de todos los contratos, sin conclusión

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 2815 | 2590 | 1387 | 1350 | 1350 | 4018 | 37 |
| tramo 1 | 757 | 590 | 380 | 369 | 369 | 967 | 11 |
| tramo 2 | 700 | 697 | 335 | 327 | 327 | 1062 | 8 |
| tramo 3 | 590 | 652 | 310 | 305 | 305 | 932 | 5 |
| tramo 4 | 768 | 651 | 362 | 349 | 349 | 1057 | 13 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 1172 | 2846 | 35 | 0 | 0 | 0 | 0 | 2 |
| tramo 1 | 0 | 281 | 686 | 11 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 287 | 775 | 8 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 280 | 652 | 5 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 324 | 733 | 11 | 0 | 0 | 0 | 0 | 2 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 1350 | 494 | -0,235 | -0,349 | -316,747 | -2,890 | 4,786 | 322,848 |
| tramo 1 | 369 | 134 | -0,205 | -0,355 | -75,585 | -1,775 | 4,786 | 81,488 |
| tramo 2 | 327 | 117 | -0,197 | -0,316 | -64,452 | -1,615 | 2,534 | 79,304 |
| tramo 3 | 305 | 105 | -0,306 | -0,446 | -93,395 | -2,170 | 3,916 | 96,697 |
| tramo 4 | 349 | 138 | -0,239 | -0,288 | -83,314 | -2,890 | 3,700 | 84,763 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 1350 | 590 | 0,018 | -0,136 | 23,950 | -1,000 | 6,039 | 47,511 |
| tramo 1 | 369 | 154 | -0,005 | -0,202 | -1,691 | -1,000 | 6,039 | 40,201 |
| tramo 2 | 327 | 145 | 0,041 | -0,111 | 13,408 | -1,000 | 2,931 | 20,574 |
| tramo 3 | 305 | 127 | -0,006 | -0,170 | -1,832 | -1,000 | 4,363 | 14,676 |
| tramo 4 | 349 | 164 | 0,040 | -0,069 | 14,066 | -1,000 | 4,251 | 20,588 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 1350 | 423 | -0,487 | -0,578 | -657,443 | -4,781 | 3,534 | 658,506 |
| tramo 1 | 369 | 115 | -0,405 | -0,541 | -149,479 | -2,759 | 3,534 | 150,858 |
| tramo 2 | 327 | 97 | -0,435 | -0,573 | -142,312 | -2,229 | 2,368 | 152,489 |
| tramo 3 | 305 | 91 | -0,606 | -0,642 | -184,958 | -3,339 | 3,468 | 186,868 |
| tramo 4 | 349 | 120 | -0,518 | -0,515 | -180,693 | -4,781 | 3,150 | 181,176 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 467 | 379 | 296 | 207 | 1 |
| tramo 1 | 134 | 90 | 79 | 65 | 1 |
| tramo 2 | 105 | 94 | 72 | 56 | 0 |
| tramo 3 | 109 | 87 | 70 | 39 | 0 |
| tramo 4 | 119 | 108 | 75 | 47 | 0 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 1350 | -0,517 | -697,317 | 698,640 |
| tramo 1 | 369 | -0,455 | -167,780 | 169,458 |
| tramo 2 | 327 | -0,480 | -156,870 | 166,117 |
| tramo 3 | 305 | -0,591 | -180,131 | 182,277 |
| tramo 4 | 349 | -0,552 | -192,537 | 193,134 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 1350 | -0,238 | -321,236 | 327,224 |
| tramo 1 | 369 | -0,208 | -76,646 | 82,481 |
| tramo 2 | 327 | -0,200 | -65,528 | 80,279 |
| tramo 3 | 305 | -0,310 | -94,525 | 97,811 |
| tramo 4 | 349 | -0,242 | -84,536 | 85,934 |

- **Horas medias de una operación:** 2,177.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| rango/expansion | 131 | -0,137 | -0,292 |
| rango/compresion | 442 | 0,003 | -0,307 |
| rango/normal | 766 | 0,050 | -0,187 |
| rango/sin_etiqueta | 11 | 0,202 | 0,051 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 226 | 0,142 | -0,054 |
| tendencia/compresion | 36 | -0,066 | -0,476 |
| tendencia/normal | 587 | -0,024 | -0,281 |
| rango/expansion | 29 | 0,024 | -0,132 |
| rango/compresion | 13 | -0,344 | -0,857 |
| rango/normal | 121 | -0,025 | -0,292 |
| transicion/expansion | 64 | 0,035 | -0,147 |
| transicion/compresion | 9 | 0,575 | 0,162 |
| transicion/normal | 265 | 0,028 | -0,242 |

El registro completo está en `C:/kbot_historico_kraken/informes/reversion_media_desarrollo_00dd1ca_adee5c8a2a90`, fuera del repositorio.

Las respuestas de Kraken con las comisiones, enteras y con su índice, están en `C:/kbot_historico_kraken/informes/capturas/4dd5128b3ef3`, y sus SHA-256, en el JSON.
