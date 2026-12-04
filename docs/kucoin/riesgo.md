# Verificaciones de KuCoin para el riesgo (Fase 4, etapa F4-E1)

**Para qué sirve:** cierra o acota B9 (a), B10, B11, B27, B28 y B29 de `04`, que el cálculo del riesgo necesita (`09_Fase4_Alcance.md` §4, F4-E1; criterio F4-A1). Las reglas que salen de aquí están en `02` §6.8.

**Cómo se obtuvo:** el 4 de diciembre de 2026, leyendo las páginas oficiales de KuCoin desde el PC, y con los metadatos públicos que el cliente del bot grabó el 6 de noviembre de 2026 en `tests/fixtures/kucoin/` (etapa E1). No se usó ninguna clave ni ningún endpoint privado. El mismo día, tras la primera revisión, se corrigieron F4E1-01 y F4E1-02 con las fuentes S6 a S8, y tras la segunda, F4E1-01 y F4E1-03 con S9 a S11, y tras la tercera, F4E1-04 y F4E1-05 con S12.
- Las citas van en inglés, literales, entre comillas.
- La fecha «Last updated» es la que muestra cada página.
- Lo que no está citado literalmente lo dice expresamente.

Etiquetas: [H] hecho comprobado en la fuente oficial · [I] inferencia · [P] pendiente o no verificado.

**Fuentes:**

| Clave | Página | Última actualización que muestra |
|---|---|---|
| S1 | https://www.kucoin.com/support/26694703491737 («Liquidation and Liquidation Price», Futures Trading > Risk Management) | 01/05/2026 09:52:28 |
| S2 | https://www.kucoin.com/support/48142946141508 («Isolated Margin», Perpetual Futures) | 12/31/2025 10:12:12 |
| S3 | https://www.kucoin.com/support/26686295987353 («Funding Fee», Futures Trading) | 09/25/2026 02:15:43 |
| S4 | https://www.kucoin.com/vip/privilege/fee (tabla de comisiones VIP) | No la muestra |
| S5 | https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-all-symbols y https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-symbols | «Modified at» 2026-09-08 y 2026-01-28 |
| S6 | https://www.kucoin.com/announcement/update-to-the-isolated-margin-calculation-formula («Important: Update to the Isolated Margin Calculation Formula») | Publicado 2025/05/20 09:45:02; en vigor el 22 may 2025 |
| S7 | https://www.kucoin.com/support/48142946141635 (tabla de comisiones VIP, legible sin JavaScript) | 05/07/2026 09:20:18 |
| S8 | https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-tickers («Get All Tickers», Spot) | «Modified at» 2026-02-25 12:36:03 |
| S9 | https://www.kucoin.com/announcement/en-kucoin-s-supplemental-notice-on-the-optimization-of-the-isolated-margin-calculation-formula (suplemento a S6) | Publicado 2025/05/29 14:18:02 |
| S10 | https://www.kucoin.com/announcement/en-adjustment-to-perpetual-contract-funding-fee-settlement-times-and-payment-rules (calendario del nuevo cobro del funding) | Publicado 2025/05/23 11:36:02 |
| S11 | https://www.kucoin.com/announcement/en-kucoin-futures-to-adjust-the-max-leverage-and-risk-limits-for-the-nightusdt-and-wetusdt-perpetual-contracts-2025-12-12 (un cambio de tramos) | Publicado 2025/12/11 19:57:02 |
| S12 | https://www.kucoin.com/announcement/adjust-risk-limit-2402-en (otro cambio de tramos) | Publicado 2024/02/19 17:38:08 |

## 1. B27 (M2): el signo del funding [H, cerrada]

S3:
- «When the funding rate is positive: Long positions → pay funding fees for short positions»
- «When the funding rate is negative: Short positions → pay funding fees for long positions»
- «Funding Fee = Position Value × Funding Rate» y «Position Value = Position Size × Mark Price», al mark del instante de la liquidación.

**Conclusión:** coincide con la convención de `02` §6.2.3 ($\rho>0$: pagan los largos) y con $\varphi_k=d\,\rho_k\,X\,P^{mark}_k$. M2 queda cerrada.

**Otros hechos de S3 que usa el riesgo:**
- Los pares principales liquidan «once every 8 hours» y la mayoría de los demás «once every 4 hours». KuCoin puede «temporarily adjust the settlement cycle to once every 1 hour» con primas o descuentos grandes, y «The actual funding fee settlement time may be dynamically adjusted according to market conditions.» [H]
- El tope y el suelo: «Funding rate cap / floor: Varies by contract.» Los da cada contrato en sus metadatos (`fundingRateCap` y `fundingRateFloor`, 0,003 y −0,003 en XBTUSDTM [H, fixture `classic_contracts_active.json`]), como pide H15.
- **Consecuencia para F4-E2:** el intervalo puede acortarse a 1 hora sin que el calendario lo anuncie con antelación conocida. La proyección $n_f$ de `02` §6.2.3 cuenta las liquidaciones con el calendario publicado, así que el diseño de F4-E2 tiene que fijar una regla que siga siendo conservadora si el intervalo cambia (`02` §6.8).

## 2. B11: contra qué se liquida el funding [H, cerrada]

S3: «Isolated Margin Mode: Funding fees are deducted from or credited to the isolated position margin.» En margen cruzado, en cambio, van contra «the available balance of the futures account».

**Conclusión:** en margen aislado, el único que usa el bot, el funding va contra el margen de la posición. Confirma la plantilla de `02` §5.4 (contra `futures_margin`) y $M_{act}$ de §5.3 («± funding»).

## 3. B28 (M3): la liquidación de un corto [P, sigue abierta]

**La fórmula oficial, literal:**
- S1, §1.2.1 («USDT-Margined Contracts (Long / Short)»): «Liquidation Price = (Opening Value − Position Margin) / [Position Size × Contract Multiplier × (1 − side × Maintenance Margin Rate − side × Liquidation Fee Rate)]», con «Long: side = 1、Short: side = −1».
- S2, §5.2, la misma con otros nombres: «[Position Value − Position Margin] ÷ [Position Quantity × Contract Multiplier × (1 − side × Maintenance Margin Rate − side × Liquidation Fee Rate)]».

**Los ejemplos oficiales:**
- Los dos ejemplos de USDT son de un **largo**. Los dos dan 29.535,9, que es RC13 [H].
- Los dos ejemplos de un **corto** son de contratos de margen en moneda (inversos), fuera del alcance contable (D33).
- **No hay ningún ejemplo oficial de un corto en USDT.**

**La fórmula literal no sirve para un corto:**
- Con los datos de RC13 en corto ($X\bar P$ = 30.000, $M$ = 600, MMR 0,4 %, LFR 0,06 %), la fórmula literal da $29.400/1{,}0046 \approx 29.265{,}4$, **por debajo de la entrada**.
- Un corto pierde cuando el precio sube, así que su liquidación tiene que estar por encima. Las dos páginas lo dicen así: S1, «A position enters the liquidation process when the mark price reaches the estimated liquidation price»; S2, «Isolated equity ≤ maintenance margin of the corresponding level».
- **La fórmula literal aplica `side` a las tasas, pero no al margen.**

**La fórmula derivada de `02` §6.3** sale de esa misma condición de S2: la equity aislada, $M+dX(P-\bar P)$, igual al margen de mantenimiento más la comisión de liquidación, $X\,P\,(MMR+LFR)$.
- Para un largo reproduce la fórmula y el ejemplo oficiales.
- Para el corto da $30.600/1{,}0046 \approx 30.459{,}9$, por encima de la entrada.

**Conclusión:** B28 sigue [P]. Se mantiene la fórmula derivada [I], con el margen $m_{safe}$ de §6.3. Con $\lambda=1$, la liquidación de un corto queda cerca del doble de la entrada (`09` §7, P-F4-7). Se vuelve a buscar un ejemplo oficial de corto en USDT al empezar la F5.

## 4. B9: la comisión de liquidación y el resto tras liquidar

**(a) La tasa $LFR$ [P, no verificada]:**
- Ninguna de las dos páginas define «Liquidation Fee Rate», ni da su valor, ni dice si es por contrato.
- El 0,06 % solo aparece dentro de los ejemplos («− 0.06%»).
- En el mismo artículo S1, la fórmula de margen cruzado pone en ese lugar la «taker fee rate», y la `takerFeeRate` de XBTUSDTM es 0,0006 [H, fixture].
- Los metadatos del contrato no tienen ningún campo de comisión de liquidación [H: ni los de Classic ni los de UTA V2 grabados en E1; S5 tampoco lo describe].

- S6, el anuncio de 2025, da la forma del margen de mantenimiento, pero no la tasa: «Maintenance Margin = Position Maintenance Margin + Liquidation Fee + Estimated Funding Fee» y «= Mark Price × Position Size × Contract Multiplier × (Maintenance Margin Rate + Liquidation Fee Rate + Funding Rate)». También dice «Liquidation fee will be calculated in real time and only charged when liquidation occurs.» Ningún valor ni rango.
- La página del modo cobertura (https://www.kucoin.com/support/48142946141325, Last updated 10/15/2025 10:16:00) solo la define: «Liquidation Fee Rate:» «Additional fee charged upon liquidation».

- **S9, el suplemento del 29 may 2025** (https://www.kucoin.com/announcement/en-kucoin-s-supplemental-notice-on-the-optimization-of-the-isolated-margin-calculation-formula, publicado 2025/05/29 14:18:02) retira el funding del mantenimiento (F4E1-03): «Please note that after the adjustments to funding fee, the isolated margin formula will no longer include funding fees» «in the maintenance margin calculation.The expected funding fee will be zero.»
  - El cambio llega con el nuevo cobro del funding de cada contrato, según S10 (https://www.kucoin.com/announcement/en-adjustment-to-perpetual-contract-funding-fee-settlement-times-and-payment-rules, publicado 2025/05/23 11:36:02).
  - XBTUSDTM, ETHUSDTM y SOLUSDTM están en su fase III: «Update Time: June 17, 2025 at 04:10 (UTC)».
  - **Desde entonces, el mantenimiento vigente es $V\,(MMR+LFR)$**, sin el funding. La fórmula de S6 con «Funding Rate» es la histórica.
- **S11, un cambio de tramos** (https://www.kucoin.com/announcement/en-kucoin-futures-to-adjust-the-max-leverage-and-risk-limits-for-the-nightusdt-and-wetusdt-perpetual-contracts-2025-12-12, publicado 2025/12/11 19:57:02): «Please note that this adjustment will not affect your existing positions.» y «The new tiered rules will apply only to positions opened after the adjustment takes effect.»
  - **Lo acredita para ese ajuste, no como regla general** (F4E1-05). Otro anuncio, S12, dice para otro ajuste que la liquidación de las posiciones existentes se basa en su nivel de riesgo actual y que «the liquidation price will also change according to the changes in the maintenance margin rate».
  - **Convención del modelo**, no un hecho general de KuCoin: a una posición la rige la tabla de tramos vigente cuando se abrió. La comparten la puerta, el simulador de la F5 y los informes.

**No hay tasa ni cota oficial de $LFR$, y no se puede deducir una (F4E1-01).**
- La primera regla, el mayor de dos valores conocidos, no demostraba que la tasa aplicable no fuera mayor.
- La segunda, la cota $IMR+2\,cap_{abs}$ de la segunda versión de este documento, **se retira**, por tres motivos:
  - suponía que KuCoin admite cualquier posición al apalancamiento máximo de su tramo, lo que ninguna fuente acredita;
  - usaba el $IMR$ de la tabla actual, que no rige las posiciones abiertas antes de un cambio (S11);
  - igualaba `initialMargin` con $1/$`maxLeverage`, y no siempre coinciden: SOLUSDTM tiene `initialMargin` 0,014 con `maxLeverage` 75.

**La regla: un modelo de liquidación declarado, el mismo en la puerta y en el simulador [P frente a KuCoin].**
- **Qué se calcula:** la liquidación que usa la condición de `02` §6.3 es la del **modelo de la simulación**. No es una cota de la liquidación real de KuCoin. Con dinero ficticio, la liquidación que ocurre es la que simula la F5, con este mismo modelo.
- **Qué demuestra la condición, y qué no** (F4E1-04):
  - Demuestra una **separación de precios bajo el estrés de esa evaluación**: la peor salida del stop ($b_d$, $g$ y $s_x^{est}$) queda del lado seguro de la liquidación de estrés del modelo, con el margen $m_{safe}$.
  - **No garantiza el orden de los sucesos** ni que el stop se ejecute entero. La F5 comprueba la liquidación con el mark antes que el stop, con gaps, latencia y ejecuciones parciales (`02` §7). Un gap del mark que salta los dos precios liquida antes de que el stop pueda ejecutarse, y no se inventa una ejecución que no ocurrió.
  - **Ejemplo del revisor** (sintético): corto con entrada 100, exposición 0,1, margen 10, $\lambda=1$, $MMR$ 0,004 y $LFR^{mod}$ 0,0012; stop 105, estrés del 3 %, $m_{safe}$ 1 % y funding proyectado 0,0105. La peor salida, 108,15, cumple frente a la barrera 196,87231, pero un mark de 210 anterior al last de 210 liquida antes del stop.
- **Dos liquidaciones distintas:**
  - $P_{liq}(M_{act})$, la del simulador de la F5, con el margen real de la posición;
  - $P^{est}_{liq}(M_{act}-F^{proy})$, la del riesgo, con el colchón del funding proyectado.
  Las dos usan $r^{mod}$.
- **El modelo:** la fórmula oficial de S1 con $r^{mod}=MMR+LFR^{mod}$.
  - El $MMR$ es el del tramo de B10, en la **versión de la tabla de tramos vigente al abrir la posición**, por la convención del modelo de S11. Para una entrada, la vigente en `at`.
  - Sin funding en el mantenimiento (S9).
  - $LFR^{mod}=\max\big(0{,}0006,\ (1+1/\lambda)\cdot takerFeeRate\big)$, que con $\lambda=1$ es el doble de la comisión de tomador: 0,0012 en XBTUSDTM. Recoge los dos únicos números oficiales: el 0,06 % de los ejemplos (S1, S2) y la «Bankruptcy Fee» de la fórmula anterior a mayo de 2025 (S6, «(1 + 1/Leverage) × Taker Fee Rate»). **Es una elección del modelo, no un hecho de KuCoin.**
- **El colchón propio:** la liquidación de estrés resta del margen el funding proyectado, $M_{act}-F^{proy}$. Es un colchón del modelo, aparte del mantenimiento y del funding ya liquidado (B11), que reduce $M_{act}$ al contabilizarse.
- **Sin dato, sin entrada:** sin la versión de la tabla que rige la posición, sin su tramo o sin `takerFeeRate`, la condición no es evaluable y cuenta como incumplida. La entrada se rechaza y la posición abierta da alerta.
- **Lo que queda abierto:** B9 (a) sigue [P]. Antes de cualquier paso a dinero real (DM §11, «validación de controles de riesgo»), hay que verificar la liquidación real o no operar Futures con dinero real. Cada informe del simulador declara este modelo.
- **F4-E2 lleva los casos:** un largo y un corto en los que la condición cambia entre la tasa del ejemplo oficial (0,0046) y la del modelo ($0{,}004+0{,}0012=0{,}0052$); una posición abierta con una tabla de tramos anterior; la falta de cada dato; y el ejemplo de F4E1-04, en el que la condición se cumple. **La F5 lleva la traza del orden:** ese mismo ejemplo liquidado por un gap del mark antes del stop, y casos sin gap en los que el stop se ejecuta primero.

**(b) El resto tras liquidar [P, F5]:** no se encontró. S1 solo dice que, si hace falta, «The Insurance Fund assumes the position at the bankruptcy price.» La devolución sigue desactivada (`02` §5.4).

## 5. B10: qué valor fija el tramo [P, regla conservadora]

Las fuentes no coinciden:
- S1, §1: «The applicable maintenance margin rate is determined based on the position’s opening value and corresponding risk limit tier.»
- S2, §5.1: «Risk limits are calculated based on the opening price. The system will not automatically adjust levels.», pero también «The maintenance margin rate is determined according to your position value and the corresponding risk level.» S2 dice además que todos los contratos empiezan en el nivel 1.
- Los metadatos de los contratos traen campos sin documentar (`k`, `m`, `f`, `mmrLimit` y `mmrLevConstant` [H, fixture]). Ni S5 ni la página de tramos de UTA los describen. No se usan.

**Regla [I]:**
- El MMR que usa el riesgo es el del tramo que corresponde al **mayor** de dos valores: el de apertura y el actual al mark. Una posición que crece de valor nunca usa un MMR menor del que le tocaría.
- Se reevalúa en cada evaluación (`09`, F4-AL-03).
- La tabla de tramos sale de `GET /api/v1/contracts/risk-limit/{symbol}` de Classic [H, fixture `classic_risk_limit.json`].
- El tamaño sigue limitado al nivel 1 por $N_3$ (`02` §6.2.5).

## 6. B29: comisiones de Spot como tomador [P, regla conservadora]

**Las fuentes literales:**
- **S7, la tabla VIP** (https://www.kucoin.com/support/48142946141635, Last updated 05/07/2026 09:20:18), legible sin JavaScript. Fila «VIP 0»: clase A «0.1%/0.1%», clase B «0.2%/0.2%», clase C «0.3%/0.3%», y Futures «0.02%/0.06%» (creador / tomador). No define las clases ni menciona ningún coeficiente.
- **S8, «Get All Tickers»** de Spot (https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-tickers, «Modified at 2026-02-25 12:36:03»): `GET https://api.kucoin.com/api/v1/market/allTickers`, «api-channel:Public», sin parámetros. Da por par `takerFeeRate`, `makerFeeRate`, `takerCoefficient` y `makerCoefficient`. Solo aparecen en el JSON de ejemplo («"takerFeeRate": "0.001"», «"takerCoefficient": "1"»): la página no los describe ni dice cómo se combinan.
- **La clase de cada par** en los metadatos públicos del instrumento [H, fixture `v2_instrument_spot.json`]: `feeCategory` (`"classA"` en BTC-USDT), `makerFeeCoefficient` y `takerFeeCoefficient` (`"1.00"`). S5 tampoco los describe.
- **Advertencia de S4,** la única frase que devuelve su lectura directa: «Note: Actual fees may vary for certain coins. Refer to transaction results for the actual fees charged.»
- Los anuncios de KuCoin cambian pares de clase, por ejemplo de la C a la B («KuCoin Will Adjust the Spot Trading Fee Rates for…», en kucoin.com/announcement).

**Ninguna fuente dice qué hace el coeficiente (F4E1-02).** Por eso la regla no lo interpreta: solo admite los pares en los que no hace falta interpretarlo y en los que dos fuentes oficiales coinciden en la tasa.

**Regla:** un par de Spot tiene comisión de tomador solo si se cumple todo esto:
1. `takerCoefficient` (S8) y `takerFeeCoefficient` (metadatos) valen exactamente 1;
2. la clase de `feeCategory` es A, B o C;
3. la `takerFeeRate` básica del par (S8) es igual a la tasa de tomador de VIP 0 de esa clase en S7.

Entonces $f_e=f_x$ es esa tasa, en la que coinciden dos fuentes oficiales para ese par.
- En cualquier otro caso el par no tiene comisión y no admite entradas: un coeficiente menor o mayor que 1, un dato que falta o no es válido, una clase desconocida, o una tasa que no coincide con la tabla.
- F4-E2 lleva un caso de cada uno.
- La tabla de VIP 0 y las tasas por par entran en la tabla de comisiones versionada de F4-E4, con su fuente y su fecha. Se leen desde el PC, sin claves; en la F5 las actualiza `svc-ingest` dentro de su presupuesto (E4-D06).
- El descuento por pagar en KCS nunca se aplica (D33).

**Futures:** la `takerFeeRate` de cada contrato, de sus metadatos [H], como ya decía `02` §6.2.1.

## 7. Resumen

| Punto | Estado | Regla |
|---|---|---|
| B27 (M2) | **Cerrada** [H] | $\rho>0$: pagan los largos, como en §6.2.3 |
| B11 | **Cerrada** [H] | Funding contra el margen aislado, como en §5.4 |
| B28 (M3) | Abierta [P] | La fórmula literal falla para cortos; se mantiene la derivada, con $m_{safe}$ |
| B9 (a) | No verificada [P], sin cota posible | Modelo de liquidación de la simulación, común a la puerta y a la F5: $MMR$ de la tabla vigente al abrir más $LFR^{mod}=\max(0{,}0006,\ (1+1/\lambda)\,takerFeeRate)$; verificar antes de dinero real |
| B9 (b) | Pendiente [P], F5 | La devolución del resto sigue desactivada |
| B10 | No verificada [P] | El MMR del tramo del mayor valor, apertura o actual, en la tabla vigente al abrir, como convención del modelo |
| B29 | Verificada por par cuando coinciden dos fuentes [H] | Solo pares con coeficientes 1 y tasa de S8 igual a la de su clase en S7; los demás, sin entradas |
| Intervalo del funding | Hecho nuevo [H] | Puede pasar a 1 hora; la regla de $n_f$, en F4-E2 |
| Funding en el mantenimiento | Hecho [H] (S9, S10) | Retirado desde la nueva liquidación del funding de cada contrato (17 jun 2025 en XBTUSDTM, ETHUSDTM y SOLUSDTM) |
