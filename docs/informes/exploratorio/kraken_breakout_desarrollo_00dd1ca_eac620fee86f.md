Este informe no es la validación de la estrategia (D16, F8): sirve para ver si la familia merece seguir.

# «breakout» sobre los Futures de Kraken, en el desarrollo

## La lectura

**Descartada tal como está** en Kraken: su media no es positiva.

Con los contratos con mercado, y las reglas de `02` §12.7.5, fijadas antes de ejecutar:

| Qué | Valor | Se pide |
|---|---|---|
| Operaciones | 279 | 100 o más |
| R neto medio, base | -0,102 | > 0 |
| R neto medio, escenario adverso | -0,212 | > 0 |
| Tramos positivos | 1 de 4 | 3 o más |
| Indicador con bloques de 1 semanas | -1,160 | > 0 |
| Indicador con bloques de 4 semanas | -1,128 | > 0 |
| Indicador con bloques de 13 semanas | -1,232 | > 0 |

El indicador es un criterio heurístico de estabilidad, sin ninguna confianza atribuida.

## Lo que hay que saber para leerlo

- **No es una prueba independiente:** es el mismo mercado y son las mismas fechas en que estas familias ya perdían con los datos de KuCoin.
- **Son tres familias a la vez:** que una salga bien por azar es más fácil que con una sola.
- **Sesgo de supervivencia:** los contratos son los de más volumen el 30 dic 2026, elegidos con lo que se sabía ese día.
- **Sin la financiación real,** que Kraken cobra cada hora. La supuesta es un esfuerzo, no una medida ni un tope.
- **El escenario adverso no es una cota de la ejecución** (§12.7.4). Usa el peor precio publicado de los minutos de entrada y de salida, sobre las operaciones del modelo. Quedan fuera la horquilla, la profundidad y el impacto, aunque el libro no esté vacío, y lo que habría cambiado después con otro precio de entrada.

## Versión, periodo y costes

- **Versión:** `00dd1ca74c2594e75c3d3565c7dd58256cef5d65+eac620fee86fed9ae4e3f5eeee8ded14986311445ccd71843bf5597d6ae94917`, con la ficha de `02` §12.3.5, aprobada.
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
| PFADAUSD | 632.160 | 86,24 % | sí | 100,00 % | 0 | 27 | 0,038 | 1,023 |
| PFALGOUSD | 632.160 | 19,69 % | no | 100,00 % | 0 | 26 | -0,116 | -3,016 |
| PFDOGEUSD | 632.160 | 86,93 % | sí | 100,00 % | 0 | 33 | 0,049 | 1,602 |
| PFDOTUSD | 632.160 | 60,97 % | no | 100,00 % | 0 | 38 | -0,158 | -6,023 |
| PFENAUSD | 632.160 | 38,45 % | no | 100,00 % | 0 | 37 | 0,266 | 9,837 |
| PFETHUSD | 632.160 | 98,23 % | sí | 100,00 % | 0 | 28 | -0,225 | -6,286 |
| PFHYPEUSD | 536.195 | 31,02 % | no | 99,93 % | 0 | 30 | -0,107 | -3,216 |
| PFLINKUSD | 632.160 | 80,27 % | sí | 100,00 % | 0 | 33 | -0,182 | -5,992 |
| PFLTCUSD | 632.160 | 78,24 % | no | 100,00 % | 0 | 33 | 0,399 | 13,182 |
| PFNEARUSD | 632.160 | 66,32 % | no | 100,00 % | 0 | 38 | -0,259 | -9,860 |
| PFPUMPUSD | 289.773 | 38,21 % | no | 99,99 % | 0 | 17 | -0,435 | -7,393 |
| PFRIVERUSD | 124.494 | 0,15 % | no | 16,86 % | 0 | 0 | — | 0,000 |
| PFSOLUSD | 632.160 | 97,15 % | sí | 100,00 % | 0 | 44 | 0,165 | 7,268 |
| PFSTRKUSD | 632.160 | 11,27 % | no | 100,00 % | 0 | 23 | -0,374 | -8,605 |
| PFSUIUSD | 632.160 | 87,09 % | sí | 100,00 % | 0 | 39 | 0,053 | 2,069 |
| PFTAOUSD | 632.160 | 47,05 % | no | 100,00 % | 0 | 24 | -0,218 | -5,229 |
| PFUNIUSD | 632.160 | 62,04 % | no | 100,00 % | 0 | 24 | -0,122 | -2,928 |
| PFXBTUSD | 632.160 | 97,41 % | sí | 100,00 % | 0 | 37 | -0,493 | -18,256 |
| PFXRPUSD | 632.160 | 95,49 % | sí | 100,00 % | 0 | 38 | -0,260 | -9,895 |
| PFZECUSD | 632.160 | 42,80 % | no | 100,00 % | 0 | 30 | -0,029 | -0,873 |

## Resultados de los contratos con mercado

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 301 | 477 | 304 | 279 | 279 | 474 | 25 |
| tramo 1 | 77 | 118 | 80 | 73 | 73 | 115 | 7 |
| tramo 2 | 64 | 142 | 73 | 67 | 67 | 133 | 6 |
| tramo 3 | 107 | 78 | 75 | 68 | 68 | 110 | 7 |
| tramo 4 | 53 | 139 | 76 | 71 | 71 | 116 | 5 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 0 | 474 | 25 | 0 | 0 | 0 | 0 | 0 |
| tramo 1 | 0 | 0 | 115 | 7 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 0 | 133 | 6 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 0 | 110 | 7 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 0 | 116 | 5 | 0 | 0 | 0 | 0 | 0 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 279 | 79 | -0,102 | -0,705 | -28,469 | -1,549 | 1,963 | 62,598 |
| tramo 1 | 73 | 29 | 0,273 | -0,466 | 19,899 | -1,179 | 1,963 | 8,185 |
| tramo 2 | 67 | 16 | -0,189 | -0,690 | -12,690 | -1,208 | 1,963 | 23,518 |
| tramo 3 | 68 | 18 | -0,209 | -0,851 | -14,233 | -1,549 | 1,934 | 30,838 |
| tramo 4 | 71 | 16 | -0,302 | -0,879 | -21,445 | -1,264 | 1,935 | 29,857 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 279 | 80 | 0,011 | -0,594 | 3,054 | -1,000 | 2,000 | 40,040 |
| tramo 1 | 73 | 29 | 0,360 | -0,331 | 26,294 | -1,000 | 2,000 | 7,664 |
| tramo 2 | 67 | 17 | -0,082 | -0,565 | -5,468 | -1,000 | 2,000 | 18,757 |
| tramo 3 | 68 | 18 | -0,073 | -0,749 | -4,969 | -1,000 | 2,000 | 23,475 |
| tramo 4 | 71 | 16 | -0,180 | -0,762 | -12,802 | -1,000 | 2,000 | 22,300 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 279 | 79 | -0,215 | -0,801 | -59,993 | -2,098 | 1,926 | 85,157 |
| tramo 1 | 73 | 29 | 0,185 | -0,540 | 13,505 | -1,359 | 1,926 | 8,705 |
| tramo 2 | 67 | 16 | -0,297 | -0,801 | -19,913 | -1,415 | 1,926 | 28,280 |
| tramo 3 | 68 | 18 | -0,346 | -0,957 | -23,497 | -2,098 | 1,867 | 38,201 |
| tramo 4 | 71 | 16 | -0,424 | -0,946 | -30,087 | -1,528 | 1,870 | 37,437 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 104 | 79 | 95 | 0 | 1 |
| tramo 1 | 22 | 29 | 22 | 0 | 0 |
| tramo 2 | 23 | 16 | 27 | 0 | 1 |
| tramo 3 | 27 | 18 | 23 | 0 | 0 |
| tramo 4 | 32 | 16 | 23 | 0 | 0 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 279 | -0,212 | -59,101 | 82,112 |
| tramo 1 | 73 | 0,166 | 12,088 | 9,026 |
| tramo 2 | 67 | -0,284 | -18,995 | 27,547 |
| tramo 3 | 68 | -0,323 | -21,962 | 37,011 |
| tramo 4 | 71 | -0,426 | -30,232 | 37,258 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 279 | -0,109 | -30,451 | 63,924 |
| tramo 1 | 73 | 0,267 | 19,519 | 8,225 |
| tramo 2 | 67 | -0,197 | -13,179 | 23,790 |
| tramo 3 | 68 | -0,219 | -14,879 | 31,350 |
| tramo 4 | 71 | -0,309 | -21,911 | 30,212 |

- **Horas medias de una operación:** 10,305.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 19 | -0,309 | -0,387 |
| tendencia/compresion | 18 | 0,305 | 0,179 |
| tendencia/normal | 69 | -0,211 | -0,313 |
| tendencia/sin_etiqueta | 5 | -0,119 | -0,166 |
| rango/expansion | 5 | -0,262 | -0,327 |
| rango/compresion | 54 | 0,294 | 0,146 |
| rango/normal | 55 | 0,148 | 0,024 |
| rango/sin_etiqueta | 5 | 0,949 | 0,874 |
| transicion/expansion | 7 | -0,300 | -0,372 |
| transicion/compresion | 10 | -0,153 | -0,254 |
| transicion/normal | 27 | -0,142 | -0,256 |
| transicion/sin_etiqueta | 5 | -0,275 | -0,362 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 14 | 0,240 | 0,158 |
| tendencia/compresion | 31 | 0,131 | 0,024 |
| tendencia/normal | 36 | -0,089 | -0,194 |
| rango/expansion | 5 | 0,313 | 0,208 |
| rango/compresion | 60 | 0,054 | -0,071 |
| rango/normal | 66 | -0,003 | -0,115 |
| transicion/expansion | 7 | -0,078 | -0,163 |
| transicion/compresion | 18 | -0,388 | -0,541 |
| transicion/normal | 42 | 0,043 | -0,065 |

## Resultados de todos los contratos, sin conclusión

**Recuentos**

|  | Señales largas | Señales cortas | Decisiones | Ejecutadas | Operaciones | Caducadas | No ejecutadas |
|---|---|---|---|---|---|---|---|
| Total | 626 | 994 | 648 | 599 | 599 | 972 | 49 |
| tramo 1 | 144 | 226 | 146 | 136 | 136 | 224 | 10 |
| tramo 2 | 138 | 256 | 153 | 142 | 142 | 241 | 11 |
| tramo 3 | 231 | 174 | 179 | 162 | 162 | 226 | 17 |
| tramo 4 | 113 | 338 | 170 | 159 | 159 | 281 | 11 |

**Caducadas y no ejecutadas, por motivo**

|  | caduca_vela_no_utilizable | caduca_contexto | caduca_sin_disparo | ocupado | opuestas | fin_de_ventana | posicion_tomada | caduca_sin_minuto | no_entra |
|---|---|---|---|---|---|---|---|---|---|
| Total | 0 | 2 | 970 | 49 | 0 | 0 | 0 | 0 | 0 |
| tramo 1 | 0 | 0 | 224 | 10 | 0 | 0 | 0 | 0 | 0 |
| tramo 2 | 0 | 0 | 241 | 11 | 0 | 0 | 0 | 0 | 0 |
| tramo 3 | 0 | 1 | 225 | 17 | 0 | 0 | 0 | 0 | 0 |
| tramo 4 | 0 | 1 | 280 | 11 | 0 | 0 | 0 | 0 | 0 |

**R neto**

|  | Operaciones | Aciertos | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 599 | 169 | -0,088 | -0,695 | -52,591 | -1,549 | 1,970 | 103,553 |
| tramo 1 | 136 | 47 | 0,141 | -0,515 | 19,224 | -1,405 | 1,970 | 13,679 |
| tramo 2 | 142 | 38 | -0,104 | -0,649 | -14,716 | -1,428 | 1,963 | 41,514 |
| tramo 3 | 162 | 43 | -0,142 | -0,709 | -23,040 | -1,549 | 1,953 | 42,447 |
| tramo 4 | 159 | 41 | -0,214 | -0,894 | -34,060 | -1,264 | 1,953 | 50,426 |

**R bruto**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 599 | 170 | 0,012 | -0,593 | 7,347 | -1,000 | 2,000 | 61,021 |
| tramo 1 | 136 | 47 | 0,226 | -0,425 | 30,764 | -1,000 | 2,000 | 10,371 |
| tramo 2 | 142 | 39 | 0,000 | -0,564 | 0,009 | -1,000 | 2,000 | 32,546 |
| tramo 3 | 162 | 43 | -0,034 | -0,620 | -5,492 | -1,000 | 2,000 | 29,823 |
| tramo 4 | 159 | 41 | -0,113 | -0,801 | -17,934 | -1,000 | 2,000 | 36,534 |

**R neto con los costes dobles**

|  | Operaciones | R > 0 | R medio | Mediana | Suma | Peor | Mejor | Caída máxima |
|---|---|---|---|---|---|---|---|---|
| Total | 599 | 169 | -0,188 | -0,794 | -112,530 | -2,098 | 1,940 | 146,237 |
| tramo 1 | 136 | 47 | 0,057 | -0,601 | 7,685 | -1,809 | 1,940 | 16,987 |
| tramo 2 | 142 | 38 | -0,207 | -0,728 | -29,441 | -1,856 | 1,926 | 50,511 |
| tramo 3 | 162 | 43 | -0,251 | -0,804 | -40,587 | -2,098 | 1,907 | 56,276 |
| tramo 4 | 159 | 41 | -0,316 | -1,006 | -50,187 | -1,528 | 1,906 | 64,380 |

**Salidas, por motivo**

|  | stop | objetivo | invalidacion | tiempo | liquidacion_fin_de_ventana |
|---|---|---|---|---|---|
| Total | 203 | 168 | 226 | 0 | 2 |
| tramo 1 | 39 | 47 | 50 | 0 | 0 |
| tramo 2 | 44 | 38 | 59 | 0 | 1 |
| tramo 3 | 50 | 42 | 69 | 0 | 1 |
| tramo 4 | 70 | 41 | 48 | 0 | 0 |

**R neto en el escenario adverso de precios publicados**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 599 | -0,215 | -129,028 | 158,054 |
| tramo 1 | 136 | 0,001 | 0,163 | 19,677 |
| tramo 2 | 142 | -0,240 | -34,139 | 54,327 |
| tramo 3 | 162 | -0,266 | -43,055 | 58,312 |
| tramo 4 | 159 | -0,327 | -51,998 | 65,904 |

**R neto con la financiación supuesta**

|  | Operaciones | R medio | Suma | Caída máxima |
|---|---|---|---|---|
| Total | 599 | -0,094 | -56,400 | 106,207 |
| tramo 1 | 136 | 0,136 | 18,557 | 13,868 |
| tramo 2 | 142 | -0,110 | -15,666 | 42,045 |
| tramo 3 | 162 | -0,150 | -24,229 | 43,416 |
| tramo 4 | 159 | -0,221 | -35,062 | 51,250 |

- **Horas medias de una operación:** 10,865.
- **Minutos sin vela de la marca,** en que el escenario usa solo la de las operaciones: 0.

**Por régimen de la vela de contexto** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 42 | -0,316 | -0,384 |
| tendencia/compresion | 38 | 0,117 | -0,002 |
| tendencia/normal | 121 | -0,197 | -0,289 |
| tendencia/sin_etiqueta | 9 | -0,406 | -0,466 |
| rango/expansion | 11 | -0,325 | -0,394 |
| rango/compresion | 126 | 0,083 | -0,045 |
| rango/normal | 121 | 0,129 | 0,026 |
| rango/sin_etiqueta | 7 | 0,861 | 0,785 |
| transicion/expansion | 21 | -0,052 | -0,124 |
| transicion/compresion | 32 | 0,319 | 0,226 |
| transicion/normal | 63 | 0,152 | 0,057 |
| transicion/sin_etiqueta | 8 | -0,432 | -0,506 |

**Por régimen de la vela de señal** (dirección/volatilidad, §12.3.2)

| Régimen | Operaciones | R bruto medio | R neto medio |
|---|---|---|---|
| tendencia/expansion | 28 | 0,208 | 0,138 |
| tendencia/compresion | 66 | -0,032 | -0,126 |
| tendencia/normal | 88 | 0,127 | 0,027 |
| rango/expansion | 13 | -0,008 | -0,091 |
| rango/compresion | 134 | -0,099 | -0,211 |
| rango/normal | 147 | 0,079 | -0,021 |
| transicion/expansion | 24 | -0,054 | -0,129 |
| transicion/compresion | 28 | -0,039 | -0,168 |
| transicion/normal | 71 | -0,048 | -0,144 |

El registro completo está en `C:/kbot_historico_kraken/informes/breakout_desarrollo_00dd1ca_eac620fee86f`, fuera del repositorio.

Las respuestas de Kraken con las comisiones, enteras y con su índice, están en `C:/kbot_historico_kraken/informes/capturas/4dd5128b3ef3`, y sus SHA-256, en el JSON.
