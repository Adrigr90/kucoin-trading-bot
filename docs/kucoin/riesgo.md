# Verificaciones de KuCoin para el riesgo (Fase 4, etapa F4-E1)

**Para qué sirve:** cierra o acota B9 (a), B10, B11, B27, B28 y B29 de `04`, que el cálculo del riesgo necesita (`09_Fase4_Alcance.md` §4, F4-E1; criterio F4-A1). Las reglas que salen de aquí están en `02` §6.8.

**Cómo se obtuvo:** el 4 de diciembre de 2026, leyendo las páginas oficiales de KuCoin desde el PC, y con los metadatos públicos que el cliente del bot grabó el 6 de noviembre de 2026 en `tests/fixtures/kucoin/` (etapa E1). No se usó ninguna clave ni ningún endpoint privado. El mismo día, tras la primera revisión, se corrigieron F4E1-01 y F4E1-02 con las fuentes S6 a S8.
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

**No hay tasa ni cota oficial de $LFR$ (F4E1-01).** Elegir el mayor de dos valores conocidos no demuestra que la tasa aplicable no sea mayor, y $m_{safe}$ no acota esa incertidumbre. Por eso la regla no usa $LFR$: acota **todo el requisito de mantenimiento** con datos públicos de cada contrato.

**La cota estructural [I]:**
1. [H, S6] El margen de mantenimiento es el valor al mark por $r=MMR+LFR+FR$, donde $FR$ es la tasa del funding. [H, S2] La liquidación salta cuando la equity aislada llega a ese margen.
2. [H, `classic_risk_limit.json`] Cada tramo tiene su `initialMargin` ($IMR$), el margen inicial mínimo, que es $1/$`maxLeverage` del tramo: 0,008 con 125x en el nivel 1 de XBTUSDTM.
3. [I] KuCoin deja abrir una posición al apalancamiento máximo de su tramo. Al abrirse, con el mark en la entrada, sin resultado y sin funding pagado, su equity es su margen inicial, $V\cdot IMR$. Si eso no superase $V\cdot r$, la posición nacería liquidada. Descartado eso, $MMR+LFR+FR<IMR$ en el instante de abrir.
4. Como $|FR|\le cap_{abs}$ (H15), $LFR<IMR-MMR+cap_{abs}$, y en cualquier instante posterior $r<IMR+2\,cap_{abs}$.

**Regla:** la liquidación de estrés de `02` §6.3 usa $r^{est}=IMR_{tramo}+2\,cap_{abs}$ en lugar de $MMR+LFR$:

$$P^{est}_{liq}=\frac{X\bar P-d\,(M_{act}-F^{proy})}{X\,(1-d\,r^{est})}$$

- El tramo es el de B10 (§5).
- **Es conservadora en los dos lados:** $r^{est}$ es una cota superior de $r$, y una tasa mayor acerca la liquidación a la entrada tanto en el largo como en el corto. En XBTUSDTM, $r^{est}$ = 0,008 + 0,006 = 0,014, frente a 0,0046 de $MMR+LFR$ en el ejemplo oficial.
- **Si falta** $IMR$, $MMR$ o $cap_{abs}$, o si $r^{est}\ge1$, la condición no es evaluable y cuenta como incumplida: la entrada se rechaza y la posición abierta da alerta.
- $m_{safe}$ sigue siendo el margen de §6.3, pero ya no se le atribuye cubrir la incertidumbre de $LFR$.
- La fórmula oficial sin estrés, con el 0,06 % literal del ejemplo, solo sirve para reproducir RC13.
- **F4-E2 lleva los casos que la distinguen:** un largo y un corto que cumplen con $MMR+LFR$ = 0,0046 y no cumplen con $r^{est}$, y la falta de cada dato.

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
| B9 (a) | No verificada [P]; ya no se usa | La liquidación de estrés usa la cota estructural $r^{est}=IMR_{tramo}+2\,cap_{abs}$ [I]; sin sus datos, sin entradas |
| B9 (b) | Pendiente [P], F5 | La devolución del resto sigue desactivada |
| B10 | No verificada [P] | El MMR, y el $IMR$ de $r^{est}$, del tramo del mayor valor, apertura o actual |
| B29 | Verificada por par cuando coinciden dos fuentes [H] | Solo pares con coeficientes 1 y tasa de S8 igual a la de su clase en S7; los demás, sin entradas |
| Intervalo del funding | Hecho nuevo [H] | Puede pasar a 1 hora; la regla de $n_f$, en F4-E2 |
