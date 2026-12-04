# Verificaciones de KuCoin para el riesgo (Fase 4, etapa F4-E1)

**Para qué sirve:** cierra o acota B9 (a), B10, B11, B27, B28 y B29 de `04`, que el cálculo del riesgo necesita (`09_Fase4_Alcance.md` §4, F4-E1; criterio F4-A1). Las reglas que salen de aquí están en `02` §6.8.

**Cómo se obtuvo:** el 4 de diciembre de 2026, leyendo las páginas oficiales de KuCoin desde el PC, y con los metadatos públicos que el cliente del bot grabó el 6 de noviembre de 2026 en `tests/fixtures/kucoin/` (etapa E1). No se usó ninguna clave ni ningún endpoint privado.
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

**Regla [I]:** $LFR=\max(takerFeeRate_{contrato},\ 0{,}0006)$.
- Es conservadora en los dos lados: una $LFR$ mayor acerca la liquidación a la entrada.
- La incertidumbre restante la cubre $m_{safe}$.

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

**La tabla por clases:**
- S4 no se puede leer sin JavaScript: la lectura directa del 4 dic 2026 solo devolvió la nota «Note: Actual fees may vary for certain coins. Refer to transaction results for the actual fees charged.»
- La tabla aparece en el índice del buscador para esa misma página, consultado el mismo día: VIP 0, clase A 0,1 % / 0,1 %, clase B 0,2 % / 0,2 % y clase C 0,3 % / 0,3 % (creador / tomador). **No es una lectura literal de la página.**
- La página de KuCoin EU (https://www.kucoin.com/en-eu/support/48142946141092, Last updated 09/16/2026) da para LV0 «0.100% / 0.100%», sin clases.
- Los anuncios de KuCoin cambian pares de clase, por ejemplo de la C a la B («KuCoin Will Adjust the Spot Trading Fee Rates for…», en kucoin.com/announcement).

**La clase de cada par** la dan los metadatos públicos del instrumento [H, fixture `v2_instrument_spot.json`]: `feeCategory` (`"classA"` en BTC-USDT), `makerFeeCoefficient` y `takerFeeCoefficient` (`"1.00"`). S5 no describe estos campos ni cómo se calcula la comisión con ellos.

**Regla [I]:**
- $f_{Spot}=tasa_{VIP0}(clase)\times\max(1,\ takerFeeCoefficient)$, con la clase y el coeficiente de los metadatos de cada actualización del universo.
- Un coeficiente menor que 1, que sería un descuento, no se aplica.
- Si la clase no es A, B o C, o falta el coeficiente, el par no admite entradas.
- La tabla de tasas por clase entra en la tabla de comisiones versionada (F4-E4), con su fuente y su fecha. El descuento por pagar en KCS nunca se aplica (D33).

**Futures:** la `takerFeeRate` de cada contrato, de sus metadatos [H], como ya decía `02` §6.2.1.

## 7. Resumen

| Punto | Estado | Regla |
|---|---|---|
| B27 (M2) | **Cerrada** [H] | $\rho>0$: pagan los largos, como en §6.2.3 |
| B11 | **Cerrada** [H] | Funding contra el margen aislado, como en §5.4 |
| B28 (M3) | Abierta [P] | La fórmula literal falla para cortos; se mantiene la derivada, con $m_{safe}$ |
| B9 (a) | No verificada [P] | $LFR=\max(takerFeeRate,\ 0{,}0006)$ |
| B9 (b) | Pendiente [P], F5 | La devolución del resto sigue desactivada |
| B10 | No verificada [P] | El MMR del tramo del mayor valor, apertura o actual |
| B29 | No verificada literalmente [P] | Tasa VIP 0 de la clase × $\max(1, coef.)$; sin clase conocida, sin entradas |
| Intervalo del funding | Hecho nuevo [H] | Puede pasar a 1 hora; la regla de $n_f$, en F4-E2 |
