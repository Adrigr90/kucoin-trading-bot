# Informe de los parámetros del riesgo: la calibración v2 (F4-E4)

**Etapa:** F4-E4 de la Fase 4 (`02` §6.11), nivel de revisión a fondo. **Fecha:** 23 dic 2026. **Revisión:** **APROBADO** en `07bee0d` (24 dic 2026). Fue la segunda revisión; la primera, en `80ed024`, dejó un hallazgo de redacción (F4E4-29), corregido.

**Qué propone:** el conjunto de parámetros **v2**, `config/riesgo/parametros_v2.json`, con la huella `a94583c7c8bf0c79e2c4dfea3dd606361ec9d6248d9270484fef4a1f5b5845bf`. Con él quedan decididas D22 y D30.

**Qué demuestra:** F4-A9, los parámetros con su informe, sus ventanas autorizadas, sus huellas y la cobertura de $b_d$. También F4-A12 (sección 11).

**Los métodos no se deciden aquí.** Son los de `02` §6.11, aprobados en `c64fe11`, y los de su enmienda F4E4-20 (§6.11.13), aprobados en `abf7572`, con su código en `f214542`. Este informe da lo que sale al aplicarlos.

## 1. Resumen

- **Entran 8 instrumentos de 40:**
  - Futures: ETHUSDTM, SOLUSDTM, XBTUSDTM, XRPUSDTM y ZECUSDTM;
  - Spot: ETH-USDT, SOL-USDT y XRP-USDT.
- **La enmienda esperaba siete** (§6.11.13), y son los siete que esperaba más ZECUSDTM, que decía que podía entrar.
- **Los otros 32 quedan fuera, y a los 32 les falta lo mismo:** sus libros no cubren la cantidad de referencia, 10.000 USDT, en más del 1 % de los minutos con libro. Con eso solo ya no tienen $s_{min}$ ni $\kappa$ (sección 5).
- **Solo la reversión a la media puede entrar en Futures.** Tendencia y breakout tienen 36 operaciones cada una en el desarrollo, menos de las 100 que pide $T_{max}$, así que sus entradas en Futures se rechazan. Las de Spot no lo necesitan (sección 9).
- **ZECUSDTM sube el estrés de toda la cuenta.** $g(\tau)$ es uno para la cuenta y toma el mayor: con ZECUSDTM vale entre un 43 % y un 67 % más que sin él (sección 4).
- **La v2 no se instala tal cual.** $T_{max}$ va unido a la identidad del código de `src/`, y ese código todavía cambia en la Fase 5. Antes de F5-E7 se vuelve a medir con el código final, en otra versión (sección 10).

## 2. De dónde sale cada cifra

| Entrada | Qué es | Cuándo |
|---|---|---|
| Las dos ventanas | Desarrollo: [19 nov 2024, 1 feb 2026). Grabador: [19 nov 2026 22:10 UTC, 20 dic 2026 00:00 UTC) | Fijadas en `02` §6.11.2 antes de leer nada |
| La extracción del grabador | 126 archivos, con las consultas del commit `f214542` ejecutadas en el servidor desde una carpeta temporal. Solo lectura, sin instalar nada | 23 dic, de 16:22 a 16:26 UTC |
| Las comisiones y los contratos | La misma captura de la v1 (`capturar_comisiones.py`) | 22 dic, de 21:18 a 21:19 UTC |
| El histórico del desarrollo | El de la F3, en el PC | Descargado en la F3 |
| La cinta de operaciones de Futures | 7.791 archivos diarios de 20 contratos (4.656.774.571 bytes y 571.356.184 operaciones), reducidos a un mapa de presencia por minuto | Descarga terminada con el código de `f214542` el 23 dic |
| La herramienta | `tools/calibrar_riesgo.py` en `f2145426704dcfdf7589c4be1ea2eba4539eb09b`, sin red | 23 dic, de 19:12 a 21:14 UTC |

- **Las huellas** de cada archivo leído están en `calibracion/registro_v2.json`. **Las cifras** de este informe salen de `calibracion/cifras_v2.json`, donde cada valor está exacto, como fracción. Las tablas las ha escrito un programa desde ese archivo, sin copiar nada a mano.
- **La repetición:** se ha ejecutado dos veces, enteras y con las mismas entradas: el 23 dic, de 19:12 a 21:14 UTC y de 21:16 a 00:07 UTC. Los tres archivos salen iguales, byte a byte.
- **Todo minuto leído** ha pasado por el lector único de §6.11.2, que se detiene si uno cae fuera de su ventana. No se ha leído ningún minuto de la validación ni de la prueba sellada.

## 3. El conjunto v2

**Por instrumento:**

| Instrumento | $g$ | $s_{min}$ | $\kappa$ | $k_{ATR}$ | $b_d$ largo | $b_d$ corto |
|---|---|---|---|---|---|---|
| ETHUSDTM | 0,006482 | 0,000429 | 3,744869 | 0,088429 | 0,000409 | 0,000652 |
| SOLUSDTM | 0,006257 | 0,000834 | 2,832901 | 0,254988 | 0,000467 | 0,000731 |
| XBTUSDTM | 0,006717 | 0,000302 | 12,673931 | 0,022291 | 0,000484 | 0,000728 |
| XRPUSDTM | 0,005976 | 0,001146 | 3,655901 | 0,303059 | 0,000422 | 0,000693 |
| ZECUSDTM | 0,011313 | 0,001333 | 2,608523 | 0,233302 | 0,000962 | 0,001376 |
| ETH-USDT | 0,006386 | 0,00226 | 15,102643 | 0,125552 | — | — |
| SOL-USDT | 0,006073 | 0,001083 | 7,962672 | 0,140777 | — | — |
| XRP-USDT | 0,006762 | 0,00218 | 10,476055 | 0,209046 | — | — |

**Para toda la cuenta:**

| Parámetro | Valor | De dónde sale |
|---|---|---|
| $g(\tau)$ | 0,011313 a 60 s; 0,01594 a 120 s; 0,025545 a 300 s; 0,045004 a 900 s; 0,089507 a 3.600 s; 0,170194 a 14.400 s | El mayor de los 8 instrumentos (sección 4) |
| $g_{val}$ | 0,011313 | $g(\tau_{max})$, con 60 s |
| $g_{cont}$ | 0,045004 | $g(\tau_{indet})$, con 900 s |
| $T_{max}$ | 18.000 s para la reversión a la media. Ninguno para tendencia ni breakout | Sección 9 |

**Las convenciones,** que no salen de datos y se razonan en §6.11.6: $m_{safe}$ = 0,01; $\tau_{fresco}$ = 10 s; $\tau_{max}$ = 60 s; $\tau_{indet}$ = 900 s; $\tau_{ejec}$ = 12 s; la caducidad de una reserva, 30 s; $W_\rho$ = 30 días; $c_{min}$ = 80 %. No cambian respecto a la v1.

**Las comisiones de Spot:** clase A 0,1 %, clase B 0,2 % y clase C 0,3 %. Los tres pares del conjunto tienen un coeficiente de 1 y pagan un 0,1 %.

## 4. El movimiento de estrés, instrumento a instrumento

$g(\tau)$ es el mayor de las dos fuentes de cada instrumento, y después el mayor de los instrumentos:

| Instrumento | 60 s | 120 s | 300 s | 900 s | 3.600 s | 14.400 s |
|---|---|---|---|---|---|---|
| ETHUSDTM | 0,006482 | 0,009305 | 0,014914 | 0,025573 | 0,052696 | 0,108930 |
| SOLUSDTM | 0,006257 | 0,008756 | 0,013970 | 0,023434 | 0,048117 | 0,093740 |
| XBTUSDTM | 0,006717 | 0,009251 | 0,014826 | 0,025421 | 0,051083 | 0,101334 |
| XRPUSDTM | 0,005976 | 0,008551 | 0,013703 | 0,024093 | 0,050023 | 0,102394 |
| ZECUSDTM | 0,011313 | 0,015939 | 0,025545 | 0,045003 | 0,089507 | 0,170193 |
| ETH-USDT | 0,006385 | 0,009165 | 0,014744 | 0,025390 | 0,052524 | 0,104607 |
| SOL-USDT | 0,006073 | 0,008615 | 0,013696 | 0,023295 | 0,047736 | 0,092277 |
| XRP-USDT | 0,006761 | 0,009732 | 0,015684 | 0,027582 | 0,058777 | 0,119168 |
| **Del conjunto (el mayor)** | **0,011313** | **0,01594** | **0,025545** | **0,045004** | **0,089507** | **0,170194** |
| El mayor sin ZECUSDTM | 0,006761 | 0,009732 | 0,015684 | 0,027582 | 0,058777 | 0,119168 |
| El de la v1 (solo ETH-USDT) | 0,006386 | 0,009164 | 0,014744 | 0,025391 | 0,051554 | 0,085407 |

- **ZECUSDTM fija los seis puntos.** Sin él, los fijaría XRP-USDT. La regla no elige: un instrumento con todas sus coberturas entra (§6.11.4), y no se puede sacar por lo que da.
- **Lo que cuesta:** un $g_{cont}$ de 0,045 en vez de 0,0276, y un $g_{val}$ de 0,0113 en vez de 0,0068, para cualquier posición de la cuenta. El riesgo se mide más alto y las entradas salen más pequeñas. Es el lado prudente.
- **Lo que no recoge el cuantil:** el percentil 99 no es una cota del movimiento posible. De las 43.070 ventanas de 4 h del grabador, unas 430 quedan por encima. Un pico breve cae en unas 240, porque las ventanas se solapan, y puede quedar entero por encima del cuantil, que no garantiza recoger su amplitud máxima. Cuántas ventanas toca no dice, por sí solo, si ese pico fija el cuantil o lo mueve. Y el cuantil depende de su población: en la sección 6, XRPUSDTM da 0,2105 con las ventanas que no usan ninguna regla y 0,0937 con todas.

## 5. Quién entra y quién no

**La matriz de coberturas,** en %. La población es la ventana entera: 43.310 minutos del grabador y 632.160 del desarrollo, menos los anteriores a la apertura de un contrato. La mínima es 80. En $g(\tau)$, la peor de los seis horizontes. En los libros, entre paréntesis, los niveles del canal. «Censurados» son los minutos cuyo libro no cubre 10.000 USDT en los dos lados, en % de los que tienen libro: por encima de 1, no hay $s_{min}$ ni $\kappa$.

| Mercado | Instrumento | Dentro | $g$ grab. | $g$ desarr. | $g(\tau)$ grab., el peor | $g(\tau)$ desarr., el peor | Libros | Censurados | $k_{ATR}$ | $b_d$ |
|---|---|---|---|---|---|---|---|---|---|---|
| Futures | APTUSDTM | No | 3,3 | 0,0 | 2,7 | 0,0 | 3,3 (5) | 79,22 | 0,9 | 2,6 |
| Futures | ARBUSDTM | No | 33,2 | 0,0 | 31,2 | 0,0 | 33,2 (5) | 100,00 | 26,6 | 32,6 |
| Futures | CLOUSDTM | No | 13,3 | 0,0 | 11,7 | 0,0 | 13,3 (5) | 99,98 | 10,2 | 13,0 |
| Futures | EDENUSDTM | No | 33,2 | 0,0 | 32,3 | 0,0 | 33,2 (5) | 100,00 | 32,8 | 33,1 |
| Futures | ENAUSDTM | No | 56,8 | 79,6 | 53,7 | 21,3 | 56,7 (5) | 99,85 | 53,7 | 56,3 |
| Futures | ETHUSDTM | **Sí** | 100,0 | 90,2 | 100,0 | 90,1 | 99,9 (50) | 0,00 | 94,1 | 99,2 |
| Futures | FFUSDTM | No | 66,5 | 0,0 | 65,8 | 0,0 | 66,4 (5) | 99,69 | 60,0 | 65,7 |
| Futures | FILUSDTM | No | 20,2 | 0,0 | 18,6 | 0,0 | 20,2 (5) | 87,16 | 19,3 | 20,0 |
| Futures | HBARUSDTM | No | 26,6 | 0,0 | 25,1 | 0,0 | 26,5 (5) | 95,50 | 23,1 | 26,1 |
| Futures | HYPEUSDTM | No | 100,0 | 97,1 | 100,0 | 97,0 | 99,9 (5) | 99,91 | 89,5 | 98,8 |
| Futures | JASMYUSDTM | No | 6,6 | 0,0 | 6,1 | 0,0 | 6,6 (5) | 99,79 | 4,0 | 6,2 |
| Futures | LTCUSDTM | No | 3,3 | 0,0 | 2,8 | 0,0 | 3,3 (5) | 96,18 | 1,9 | 3,2 |
| Futures | NEARUSDTM | No | 83,1 | 0,0 | 80,8 | 0,0 | 83,0 (5) | 20,82 | 79,2 | 82,5 |
| Futures | PEPEUSDTM | No | 100,0 | 90,2 | 100,0 | 89,7 | 99,9 (5) | 99,33 | 96,2 | 99,3 |
| Futures | SOLUSDTM | **Sí** | 100,0 | 90,2 | 100,0 | 90,2 | 99,9 (50) | 0,00 | 92,0 | 99,0 |
| Futures | TAOUSDTM | No | 29,9 | 0,0 | 27,9 | 0,0 | 29,9 (5) | 98,98 | 26,5 | 29,5 |
| Futures | XBTUSDTM | **Sí** | 100,0 | 90,2 | 100,0 | 89,9 | 99,9 (50) | 0,00 | 88,0 | 98,7 |
| Futures | XMRUSDTM | No | 79,8 | 0,0 | 78,0 | 0,0 | 79,7 (5) | >99,99 | 65,0 | 77,9 |
| Futures | XRPUSDTM | **Sí** | 100,0 | 90,2 | 100,0 | 90,0 | 96,6 (50) | 0,00 | 88,5 | 98,9 |
| Futures | ZECUSDTM | **Sí** | 100,0 | 90,0 | 100,0 | 89,1 | 99,9 (50) | 0,08 | 93,7 | 99,2 |
| Spot | ARB-USDT | No | 19,9 | 0,0 | 18,4 | 0,0 | 19,4 (5) | 33,79 | 10,8 | — |
| Spot | ASTER-USDT | No | 76,7 | 29,5 | 74,4 | 29,5 | 75,7 (5) | 93,46 | 64,6 | — |
| Spot | BNB-USDT | No | 100,0 | 100,0 | 100,0 | 100,0 | 99,0 (5) | 99,75 | 92,9 | — |
| Spot | BTC-USDT | No | 100,0 | 100,0 | 100,0 | 100,0 | 99,0 (50) | 10,25 | 98,9 | — |
| Spot | DOGE-USDT | No | 89,8 | 100,0 | 88,6 | 100,0 | 89,0 (5) | 18,59 | 76,3 | — |
| Spot | DOT-USDT | No | >99,9 | 100,0 | 97,8 | 100,0 | 99,0 (5) | 97,33 | 77,6 | — |
| Spot | ELSA-USDT | No | 53,2 | 0,0 | 50,7 | 0,0 | 52,9 (5) | 100,00 | 31,7 | — |
| Spot | ETH-USDT | **Sí** | >99,9 | 100,0 | 99,4 | 100,0 | 99,0 (50) | 0,74 | 98,6 | — |
| Spot | GEN-USDT | No | 13,3 | 0,0 | 12,8 | 0,0 | 13,3 (5) | 99,98 | 12,7 | — |
| Spot | LTC-USDT | No | 99,9 | 100,0 | 96,0 | 100,0 | 99,0 (5) | 18,18 | 81,9 | — |
| Spot | METAX-USDT | No | 2,7 | 0,0 | 1,5 | 0,0 | 3,3 (5) | 100,00 | 0,1 | — |
| Spot | NEAR-USDT | No | 100,0 | 100,0 | 100,0 | 100,0 | 99,0 (5) | >99,99 | 98,7 | — |
| Spot | PEPE-USDT | No | 100,0 | 100,0 | 100,0 | 100,0 | 99,0 (5) | 47,43 | 97,7 | — |
| Spot | PREDICT-USDT | No | 23,3 | 0,0 | 22,8 | 0,0 | 23,3 (5) | 100,00 | 20,5 | — |
| Spot | SOL-USDT | **Sí** | >99,9 | 100,0 | 99,4 | 100,0 | 99,0 (50) | 0,01 | 94,1 | — |
| Spot | SUI-USDT | No | 80,0 | 100,0 | 78,3 | 100,0 | 79,0 (5) | 58,56 | 66,4 | — |
| Spot | TAO-USDT | No | 96,7 | 100,0 | 96,1 | 100,0 | 95,6 (5) | 99,87 | 95,3 | — |
| Spot | UNI-USDT | No | 53,4 | 100,0 | 51,5 | 100,0 | 52,5 (5) | 99,95 | 45,8 | — |
| Spot | WIF-USDT | No | 26,6 | 0,0 | 24,5 | 0,0 | 26,3 (5) | 16,32 | 15,7 | — |
| Spot | XRP-USDT | **Sí** | >99,9 | 100,0 | 98,9 | 100,0 | 99,0 (50) | 0,47 | 94,8 | — |

**Por qué quedan fuera los 32:**
- **A todos les falla la profundidad de los libros.** 31 se graban con 5 niveles. BTC-USDT se graba con 50, y aun así no cubre 10.000 USDT en el 10,25 % de sus minutos.
- **A diez solo les falla eso, o eso y la cobertura de $k_{ATR}$:** HYPEUSDTM, PEPEUSDTM, BNB-USDT, BTC-USDT, DOGE-USDT, DOT-USDT, LTC-USDT, NEAR-USDT, PEPE-USDT y TAO-USDT.
- **SUI-USDT y UNI-USDT** estuvieron en el universo del grabador menos del 80 % de la ventana en algún horizonte.
- **NEARUSDTM** no tiene velas del desarrollo: la F3 no lo descargó.
- **A los otros 19** les falta además cobertura en las dos fuentes. Estuvieron menos del 80 % de la ventana en el universo del grabador, y la F3 no los descargó, salvo a ENAUSDTM, al que no se aplica la regla B (sección 7), y a ASTER-USDT, que solo tiene velas desde el 24 sep 2025.
- **Ninguno queda fuera por una contradicción** entre fuentes: no hay ninguna.

**Para que entren más** haría falta grabar 50 niveles de más instrumentos y esperar otra ventana de 30 días. Cambia el grabador y su consumo de disco, así que se decide aparte (§6.11.13).

## 6. Cuánto pesan las reglas de la enmienda

A es un minuto sin operaciones del grabador; B, uno del desarrollo de Futures acreditado por la cinta; C, uno `discrepante` del grabador. Una ventana puede incluir más de una. Aquí, el primer horizonte y el último; los otros cuatro están en las cifras.

| Instrumento | Fuente | $\tau$ | Ventanas con muestra | Con A | Con B | Con C | Sin ninguna | $q_{0,99}$ de todas | $q_{0,99}$ solo sin ninguna |
|---|---|---|---|---|---|---|---|---|---|
| ETHUSDTM | grabador | 60 s | 43.309 | 22 | 0 | 353 | 42.936 | 0,006482 | 0,006518 |
| ETHUSDTM | grabador | 14.400 s | 43.070 | 2.238 | 0 | 20.677 | 22.258 | 0,108930 | 0,137326 |
| ETHUSDTM | desarrollo | 60 s | 570.204 | 0 | 2.215 | 0 | 567.989 | 0,005023 | 0,005031 |
| ETHUSDTM | desarrollo | 14.400 s | 569.439 | 0 | 73.286 | 0 | 496.153 | 0,082792 | 0,085677 |
| SOLUSDTM | grabador | 60 s | 43.309 | 87 | 0 | 420 | 42.806 | 0,006257 | 0,006273 |
| SOLUSDTM | grabador | 14.400 s | 43.070 | 5.747 | 0 | 23.530 | 18.910 | 0,092546 | 0,184970 |
| SOLUSDTM | desarrollo | 60 s | 570.208 | 0 | 737 | 0 | 569.471 | 0,005773 | 0,005774 |
| SOLUSDTM | desarrollo | 14.400 s | 569.730 | 0 | 35.299 | 0 | 534.431 | 0,093740 | 0,095456 |
| XBTUSDTM | grabador | 60 s | 43.309 | 76 | 0 | 715 | 42.523 | 0,006717 | 0,006741 |
| XBTUSDTM | grabador | 14.400 s | 43.070 | 2.752 | 0 | 28.630 | 14.327 | 0,101334 | 0,103672 |
| XBTUSDTM | desarrollo | 60 s | 570.024 | 0 | 6.594 | 0 | 563.430 | 0,003090 | 0,003101 |
| XBTUSDTM | desarrollo | 14.400 s | 567.846 | 0 | 166.161 | 0 | 401.685 | 0,050546 | 0,054937 |
| XRPUSDTM | grabador | 60 s | 43.309 | 167 | 0 | 399 | 42.749 | 0,005638 | 0,005680 |
| XRPUSDTM | grabador | 14.400 s | 43.070 | 9.354 | 0 | 25.083 | 16.101 | 0,093657 | 0,210503 |
| XRPUSDTM | desarrollo | 60 s | 570.200 | 0 | 3.676 | 0 | 566.524 | 0,005976 | 0,005988 |
| XRPUSDTM | desarrollo | 14.400 s | 569.005 | 0 | 118.813 | 0 | 450.192 | 0,102394 | 0,105783 |
| ZECUSDTM | grabador | 60 s | 43.309 | 12 | 0 | 359 | 42.938 | 0,010967 | 0,011012 |
| ZECUSDTM | grabador | 14.400 s | 43.070 | 1.013 | 0 | 22.962 | 20.000 | 0,157571 | 0,229923 |
| ZECUSDTM | desarrollo | 60 s | 569.087 | 0 | 208.768 | 0 | 360.319 | 0,011313 | 0,013012 |
| ZECUSDTM | desarrollo | 14.400 s | 562.745 | 0 | 408.881 | 0 | 153.864 | 0,170193 | 0,252954 |
| ETH-USDT | grabador | 60 s | 43.307 | 15 | 0 | 4 | 43.288 | 0,006385 | 0,006385 |
| ETH-USDT | grabador | 14.400 s | 42.829 | 1.181 | 0 | 482 | 41.166 | 0,104607 | 0,085406 |
| SOL-USDT | grabador | 60 s | 43.307 | 314 | 0 | 0 | 42.993 | 0,006073 | 0,006092 |
| SOL-USDT | grabador | 14.400 s | 42.829 | 16.106 | 0 | 0 | 26.723 | 0,092276 | 0,106833 |
| XRP-USDT | grabador | 60 s | 43.305 | 300 | 0 | 0 | 43.005 | 0,005498 | 0,005505 |
| XRP-USDT | grabador | 14.400 s | 42.588 | 10.566 | 0 | 0 | 32.022 | 0,093514 | 0,096411 |

- **Las ventanas sin ninguna regla no son una muestra mejor** (§6.11.13). Excluyen los ratos con poca actividad, y por eso su cuantil es casi siempre mayor.
- **La excepción es ETH-USDT a 4 h:** 0,1046 con todas y 0,0854 sin ellas. Las ventanas que la v1 no podía medir eran allí más movidas.
- **ZECUSDTM es el que más depende de B.** El 37 % de sus ventanas de 60 s del desarrollo, y el 73 % de las de 4 h, incluyen algún minuto acreditado por la cinta. A 60 s da 0,0113 con ellas y 0,0130 sin ellas. Es el valor que fija $g(\tau)$ de la cuenta.

## 7. La cinta y las interrupciones comunes

**La cinta,** en los contratos con algún minuto `ausente` en el desarrollo. Un minuto puede contar en más de un motivo:

| Contrato | Días con algún `ausente` | De ellos, no valen | `ausente` | Acreditados | En día que no vale | Con operaciones | Cerca de una interrupción | En racha de más de 60 min | Racha acreditada más larga | Regla B |
|---|---|---|---|---|---|---|---|---|---|---|
| ENAUSDTM | 369 | 6 (6 `vela_sin_operaciones`) | 39.001 | 0 | 1.661 | 0 | 94 | 0 | 0 min | **No se aplica**: dias_no_validos |
| ETHUSDTM | 136 | 0 | 1.202 | 1.170 | 0 | 0 | 32 | 0 | 5 min | Se aplica |
| HYPEUSDTM | 309 | 0 | 31.125 | 31.068 | 0 | 2 | 55 | 0 | 18 min | Se aplica |
| PEPEUSDTM | 237 | 2 (2 `vela_sin_operaciones`) | 1.934 | 1.862 | 31 | 0 | 41 | 0 | 3 min | Se aplica |
| SOLUSDTM | 77 | 0 | 408 | 379 | 0 | 0 | 29 | 0 | 3 min | Se aplica |
| XBTUSDTM | 252 | 1 (1 `vela_sin_operaciones`) | 3.610 | 3.478 | 66 | 0 | 66 | 0 | 5 min | Se aplica |
| XRPUSDTM | 193 | 1 (1 `fila_ilegible`) | 1.933 | 1.899 | 2 | 0 | 32 | 0 | 4 min | Se aplica |
| ZECUSDTM | 324 | 2 (2 `vela_sin_operaciones`) | 161.924 | 160.877 | 60 | 3 | 128 | 857 | 59 min | Se aplica |

- **ENAUSDTM pasa del 1 % de días que no valen** (6 de 369), así que la regla B no se le aplica, como estaba fijado. No cambia quién entra: también le fallan los libros y la cobertura del grabador.
- **Tres días no se pudieron leer enteros:** el 2 ene 2026 en PEPEUSDTM, SOLUSDTM y XRPUSDTM. Cada uno tiene una sola fila con una cantidad negativa, las tres en el mismo milisegundo (−10.301, −2.941 y −8.085 contratos). La regla rechaza el día entero. Cuesta 2 minutos `ausente` de XRPUSDTM y ninguno de los otros dos.
- **Los días sin operaciones en un minuto con vela** (`vela_sin_operaciones`) son 11 en cuatro contratos, y no acreditan nada.

**Las interrupciones comunes,** que salen de XBTUSDTM:

| Desde (UTC) | Hasta (UTC) | Minutos | Motivo |
|---|---|---|---|
| 19 nov 2024 00:00 | 31 dic 2024 23:59 | 61.920 | El histórico de Futures no llega antes de 2025: no descargado, y en el borde de la ventana |
| 15 abr 2025 07:41 | 15 abr 2025 08:11 | 31 | Más de 5 minutos |
| 28 sep 2025 04:49 | 28 sep 2025 04:54 | 6 | Más de 5 minutos |

La primera es la razón de que la cobertura del desarrollo de Futures no pase del 90 %: 43 de sus 439 días no existen en el histórico.

## 8. Los libros

| Instrumento | Canal | Cobertura del canal | Días por debajo del 80 % | Minutos con libro | De ellos, no cubren $X_{ref}$ | % |
|---|---|---|---|---|---|---|
| APTUSDTM | 5 | 3,3 % | 30 de 31 | 1.439 | 1.140 | 79,22 |
| ARBUSDTM | 5 | 33,2 % | 21 de 31 | 14.396 | 14.396 | 100,00 |
| CLOUSDTM | 5 | 13,3 % | 27 de 31 | 5.759 | 5.758 | 99,98 |
| EDENUSDTM | 5 | 33,2 % | 21 de 31 | 14.388 | 14.388 | 100,00 |
| ENAUSDTM | 5 | 56,8 % | 13 de 31 | 24.552 | 24.516 | 99,85 |
| ETHUSDTM | 50 | 100,0 % | 0 de 31 | 43.265 | 0 | 0,00 |
| FFUSDTM | 5 | 66,5 % | 11 de 31 | 28.759 | 28.670 | 99,69 |
| FILUSDTM | 5 | 20,2 % | 24 de 31 | 8.730 | 7.609 | 87,16 |
| HBARUSDTM | 5 | 26,6 % | 23 de 31 | 11.492 | 10.975 | 95,50 |
| HYPEUSDTM | 5 | 100,0 % | 0 de 31 | 43.265 | 43.224 | 99,91 |
| JASMYUSDTM | 5 | 6,6 % | 29 de 31 | 2.879 | 2.873 | 99,79 |
| LTCUSDTM | 5 | 3,3 % | 30 de 31 | 1.439 | 1.384 | 96,18 |
| NEARUSDTM | 5 | 83,1 % | 6 de 31 | 35.961 | 7.486 | 20,82 |
| PEPEUSDTM | 5 | 100,0 % | 0 de 31 | 43.264 | 42.974 | 99,33 |
| SOLUSDTM | 50 | 100,0 % | 0 de 31 | 43.265 | 0 | 0,00 |
| TAOUSDTM | 5 | 29,9 % | 22 de 31 | 12.952 | 12.820 | 98,98 |
| XBTUSDTM | 50 | 100,0 % | 0 de 31 | 43.265 | 0 | 0,00 |
| XMRUSDTM | 5 | 79,8 % | 7 de 31 | 34.519 | 34.518 | >99,99 |
| XRPUSDTM | 50 | 96,7 % | 1 de 31 | 41.825 | 0 | 0,00 |
| ZECUSDTM | 50 | 100,0 % | 0 de 31 | 43.265 | 33 | 0,08 |
| ARB-USDT | 5 | 19,9 % | 25 de 31 | 8.419 | 2.845 | 33,79 |
| ASTER-USDT | 5 | 76,7 % | 7 de 31 | 32.781 | 30.636 | 93,46 |
| BNB-USDT | 5 | 100,0 % | 0 de 31 | 42.857 | 42.750 | 99,75 |
| BTC-USDT | 50 | 100,0 % | 0 de 31 | 42.857 | 4.394 | 10,25 |
| DOGE-USDT | 5 | 89,8 % | 4 de 31 | 38.530 | 7.164 | 18,59 |
| DOT-USDT | 5 | 100,0 % | 0 de 31 | 42.857 | 41.713 | 97,33 |
| ELSA-USDT | 5 | 53,2 % | 15 de 31 | 22.907 | 22.907 | 100,00 |
| ETH-USDT | 50 | 100,0 % | 0 de 31 | 42.857 | 319 | 0,74 |
| GEN-USDT | 5 | 13,3 % | 27 de 31 | 5.756 | 5.755 | 99,98 |
| LTC-USDT | 5 | 100,0 % | 0 de 31 | 42.857 | 7.791 | 18,18 |
| METAX-USDT | 5 | 3,3 % | 30 de 31 | 1.439 | 1.439 | 100,00 |
| NEAR-USDT | 5 | 100,0 % | 0 de 31 | 42.857 | 42.855 | >99,99 |
| PEPE-USDT | 5 | 100,0 % | 0 de 31 | 42.857 | 20.325 | 47,43 |
| PREDICT-USDT | 5 | 23,3 % | 24 de 31 | 10.073 | 10.073 | 100,00 |
| SOL-USDT | 50 | 100,0 % | 0 de 31 | 42.857 | 3 | 0,01 |
| SUI-USDT | 5 | 80,1 % | 6 de 31 | 34.223 | 20.042 | 58,56 |
| TAO-USDT | 5 | 96,7 % | 1 de 31 | 41.419 | 41.365 | 99,87 |
| UNI-USDT | 5 | 53,5 % | 14 de 31 | 22.742 | 22.730 | 99,95 |
| WIF-USDT | 5 | 26,6 % | 23 de 31 | 11.401 | 1.861 | 16,32 |
| XRP-USDT | 50 | 100,0 % | 0 de 31 | 42.857 | 201 | 0,47 |

- **Los nueve con 50 niveles** los tuvieron en toda la ventana, salvo XRPUSDTM, al que le falta un día, el 29 de noviembre. Tiene el 96,7 % y se mide con ese canal, por la regla D de la enmienda. En la v1 se midió con el de 5 niveles y quedó fuera.
- **ETH-USDT y XRP-USDT están cerca del límite:** el 0,74 % y el 0,47 % de sus libros no cubren 10.000 USDT, y el máximo es 1 %. En una ventana con menos liquidez podrían quedar fuera.

## 9. $T_{max}$, el horizonte del funding

| Familia | Operaciones de Futures en el desarrollo | Censuradas | $T_{max}$ |
|---|---|---|---|
| Reversión a la media | 203 | 0 | 5 h (18.000 s) |
| Tendencia | 36 | 0 | Ninguno: menos de 100 |
| Breakout | 36 | 0 | Ninguno: menos de 100 |

- **La consecuencia:** hasta que haya más muestra, tendencia y breakout solo operan en Spot, y ahí el conjunto tiene tres pares.
- **No se baja el mínimo de 100** para que entren: con 36, el percentil 99 es la mayor de las 36, y no dice nada del 1 % peor.

## 10. La v1 y la v2

| Instrumento | Dentro en v1 | Dentro en v2 | Lo que le faltaba en v1 |
|---|---|---|---|
| ETHUSDTM | No | Sí | g_tau grabador 14400 s: cobertura insuficiente; g_tau desarrollo 14400 s: cobertura insuficiente |
| SOLUSDTM | No | Sí | g_tau grabador 3600 s: cobertura insuficiente; g_tau grabador 14400 s: cobertura insuficiente |
| XBTUSDTM | No | Sí | g_tau grabador 3600 s: cobertura insuficiente; g_tau desarrollo 3600 s: cobertura insuficiente; g_tau grabador 14400 s: cobertura insuficiente; g_tau desarrollo 14400 s: cobertura insuficiente |
| XRPUSDTM | No | Sí | g_tau grabador 3600 s: cobertura insuficiente; g_tau grabador 14400 s: cobertura insuficiente; g_tau desarrollo 14400 s: cobertura insuficiente; s_min grabador: cuantil_en_censurada; kappa grabador: cuantil_en_censurada; k_atr grabador: cuantil_en_censurada |
| ZECUSDTM | No | Sí | g desarrollo 60 s: cobertura insuficiente; g_tau desarrollo 60 s: cobertura insuficiente; g_tau desarrollo 120 s: cobertura insuficiente; g_tau desarrollo 300 s: cobertura insuficiente; g_tau desarrollo 900 s: cobertura insuficiente; g_tau grabador 3600 s: cobertura insuficiente; g_tau desarrollo 3600 s: cobertura insuficiente; g_tau grabador 14400 s: cobertura insuficiente; g_tau desarrollo 14400 s: cobertura insuficiente |
| ETH-USDT | Sí | Sí | — |
| SOL-USDT | No | Sí | g_tau grabador 14400 s: cobertura insuficiente |
| XRP-USDT | No | Sí | g_tau grabador 14400 s: cobertura insuficiente |

**Qué cambia en los valores** de los que ya se podían medir en las dos, a 60 s y a 4 h:

| Instrumento | Fuente | $\tau$ | Cobertura v1 | Cobertura v2 | Valor v1 | Valor v2 |
|---|---|---|---|---|---|---|
| ETHUSDTM | grabador | 60 s | 99,1 | 100,0 | 0,006518 | 0,006482 |
| ETHUSDTM | grabador | 14.400 s | 51,7 | 100,0 | 0,137326 | 0,108930 |
| ETHUSDTM | desarrollo | 60 s | 89,8 | 90,2 | 0,005031 | 0,005023 |
| ETHUSDTM | desarrollo | 14.400 s | 78,5 | 90,1 | 0,085677 | 0,082792 |
| SOLUSDTM | grabador | 60 s | 98,8 | 100,0 | 0,006273 | 0,006257 |
| SOLUSDTM | grabador | 14.400 s | 43,9 | 100,0 | 0,184970 | 0,092546 |
| SOLUSDTM | desarrollo | 60 s | 90,1 | 90,2 | 0,005774 | 0,005773 |
| SOLUSDTM | desarrollo | 14.400 s | 84,6 | 90,2 | 0,095456 | 0,093740 |
| XBTUSDTM | grabador | 60 s | 98,2 | 100,0 | 0,006741 | 0,006717 |
| XBTUSDTM | grabador | 14.400 s | 33,3 | 100,0 | 0,103672 | 0,101334 |
| XBTUSDTM | desarrollo | 60 s | 89,1 | 90,2 | 0,003101 | 0,003090 |
| XBTUSDTM | desarrollo | 14.400 s | 63,6 | 89,9 | 0,054937 | 0,050546 |
| XRPUSDTM | grabador | 60 s | 98,7 | 100,0 | 0,005680 | 0,005638 |
| XRPUSDTM | grabador | 14.400 s | 37,4 | 100,0 | 0,210503 | 0,093657 |
| XRPUSDTM | desarrollo | 60 s | 89,6 | 90,2 | 0,005988 | 0,005976 |
| XRPUSDTM | desarrollo | 14.400 s | 71,2 | 90,0 | 0,105783 | 0,102394 |
| ZECUSDTM | grabador | 60 s | 99,1 | 100,0 | 0,011012 | 0,010967 |
| ZECUSDTM | grabador | 14.400 s | 46,4 | 100,0 | 0,229923 | 0,157571 |
| ZECUSDTM | desarrollo | 60 s | 57,0 | 90,0 | 0,013012 | 0,011313 |
| ZECUSDTM | desarrollo | 14.400 s | 24,3 | 89,1 | 0,252954 | 0,170193 |
| ETH-USDT | grabador | 60 s | >99,9 | >99,9 | 0,006385 | 0,006385 |
| ETH-USDT | grabador | 14.400 s | 95,6 | 99,4 | 0,085406 | 0,104607 |
| SOL-USDT | grabador | 60 s | 99,3 | >99,9 | 0,006092 | 0,006073 |
| SOL-USDT | grabador | 14.400 s | 62,0 | 99,4 | 0,106833 | 0,092276 |
| XRP-USDT | grabador | 60 s | 99,3 | >99,9 | 0,005505 | 0,005498 |
| XRP-USDT | grabador | 14.400 s | 74,3 | 98,9 | 0,096411 | 0,093514 |

- **Los valores bajan en casi todos,** sobre todo a 4 h. La muestra de la v2 contiene entera la de la v1: ninguna ventana movida sale. Bajan porque entran las que tienen algún minuto sin operaciones o `discrepante`, que suelen ser más tranquilas.
- **La enmienda se escribió después de ver las coberturas de la v1.** Sus valores para los instrumentos que quedaban fuera estaban en las mismas cifras, aunque ninguna regla se eligió por ellos.
- **No es una validación independiente.** Es la misma ventana, que ya se había usado para la v1 y para escribir la enmienda. Lo grabado desde el 20 de diciembre no se ha tocado.
- **La v1 queda como ensayo** (anexo A). Su conjunto no se publica.

**La versión que se instale será otra.** $T_{max}$ se guarda con la identidad de `src/`, `pyproject.toml` y `uv.lock` (§6.11.12), y la Fase 5 todavía los cambia. En F5-E7, con el código final:
- se repite la calibración con las mismas entradas, como versión nueva. Lo único que puede cambiar es $T_{max}$ y su clave;
- si las comisiones o los instrumentos cambian antes, también es una versión nueva, con su captura.

## 11. Lo que no demuestra

- **No es una garantía sobre el futuro.** Son estadísticos de 31 días del grabador y 439 del desarrollo. Un movimiento, un coste o una base mayores que los medidos son posibles.
- **La cinta es otra publicación de la misma bolsa.** Si KuCoin perdió a la vez las velas y las operaciones durante 60 minutos o menos, lejos de una interrupción común, se cuenta como un silencio. No se da ninguna cota de lo que cambiaría (F4E4-23 y F4E4-25).
- **El coste de salida es condicional** a los minutos con libro, y supone que se cruza el libro que se ve.
- **La liquidación** usa el modelo declarado de §6.8. $m_{safe}$ no cubre su error frente a KuCoin, y B9 (a) sigue abierta.

**El coste (F4-A12):** la Fase 4 no añade servicios ni dependencias. `pyproject.toml` y `uv.lock` no cambian desde el 26 de noviembre, antes de empezarla. La extracción se hizo en el servidor gratuito, la calibración en el PC, y la cinta y las comisiones son datos públicos sin clave.

## Anexo A. La v1, como ensayo

- `calibracion/cifras_v1.json` y `calibracion/registro_v1.json`: las cifras y el registro de la primera calibración (22 y 23 dic), con el código anterior a la enmienda.
- Su conjunto, con la huella `39b0e6c6…52f`, solo cubría ETH-USDT. No está en el repositorio.

## Anexo B. Cómo se repite

```
python -m tools.calibrar_riesgo --version v2 --extraccion <extracción> --captura <captura> \
  --historico <histórico> --cinta <resumen de la cinta> \
  --commit-extraccion f2145426704dcfdf7589c4be1ea2eba4539eb09b
```

En un checkout limpio de `f214542`, con los archivos cuyas huellas están en `calibracion/registro_v2.json`. No usa la red ni la hora del sistema.

| Archivo | SHA-256 |
|---|---|
| `config/riesgo/parametros_v2.json` | `a94583c7c8bf0c79e2c4dfea3dd606361ec9d6248d9270484fef4a1f5b5845bf` |
| `calibracion/cifras_v2.json` | `f773177d18d0f932e0e0d4df4266456057e686a148e57b4d5c415082da9c9d3a` |
| `calibracion/registro_v2.json` | `7ad29bcaf05682c618c88dcc966d3bdcd275f9944e2ee30bee43906a328f8171` |
