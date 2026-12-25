# Informe de la Fase 4: el riesgo

**Fecha:** 25 dic 2026. **Código:** `main` en `d3d65b7`. **Alcance:** `09_Fase4_Alcance.md`, aprobado el 4 dic 2026. **Especificación:** `02` §6.8 a §6.11. **Revisión:** **APROBADO** en `38f937b`, 25 dic 2026, segunda revisión (F4INF-01, cerrado).

## 1. Resumen

- **Las doce pruebas de aceptación, F4-A1 a F4-A12, se cumplen.** Una parte de F4-A4, la traza del gap, es por su propio texto una aceptación de la Fase 5 (sección 3).
- **Las cuatro etapas están aprobadas e integradas en `main`:** las verificaciones de KuCoin, el cálculo del riesgo, la puerta con sus estados, y los parámetros con sus comisiones.
- **La Fase 4 es una biblioteca.** No tiene proceso, ni tablas, ni servicio instalado. En el servidor no se ha instalado nada de ella.
- **La v2 de los parámetros no es la que se instalará.** $T_{max}$ se vuelve a medir con el código final de la Fase 5, antes de F5-E7 (sección 5).

## 2. Qué se ha construido

| Etapa | Qué es | Dónde | Aprobado |
|---|---|---|---|
| F4-E1 | Las verificaciones oficiales de KuCoin y el modelo de liquidación declarado de la simulación | `02` §6.8; `docs/kucoin/riesgo.md` | `4e189cd`, cuarta revisión |
| F4-E2 | El cálculo: cantidad, costes, funding, liquidación, valoración, exposición, referencias y cierres | `02` §6.9; `src/kbot/risk/` | Diseño en `22a0558`; código en `33dd2c4` |
| F4-E3 | La puerta, los estados de riesgo, los bloqueos y sus efectos | `02` §6.10; `src/kbot/risk/gate.py`, `states.py` | Diseño en `5162a44`; código en `53d94fb` |
| F4-E4 | La herramienta de calibración, las comisiones y el conjunto v2 | `02` §6.11; `tools/calibrar_riesgo.py`, `tools/calibracion/`; `config/riesgo/parametros_v2.json` | Diseño en `c64fe11` y código en `56bcc54`; enmienda F4E4-20 en `abf7572` y `f214542`; la v2 y su informe en `07bee0d` |

## 3. Resultado de las pruebas de aceptación

El detalle de cada revisión está en [`Trazabilidad_aceptacion.md`](Trazabilidad_aceptacion.md). Las pruebas citadas están en `tests/unit/risk/`, salvo que se diga otra cosa.

| # | Qué pide | Resultado | Evidencia |
|---|---|---|---|
| F4-A1 | Las verificaciones de KuCoin, con cita oficial o con su regla conservadora | **Se cumple** | `02` §6.8. B27 (M2) y B11 están cerradas. B10, B28 y B29 siguen con sus reglas. B9 (a) no tiene dato ni cota posible: usa el modelo declarado |
| F4-A2 | Los límites salen de `config.risk_limits`, con su huella | **Se cumple** | `test_purity_and_properties.py` |
| F4-A3 | El tamaño de las entradas y sus bordes | **Se cumple** | `test_reference_cases.py`, `test_purity_and_properties.py`, `test_missing_data_and_borders.py` |
| F4-A4 | El stop frente a la liquidación, reevaluado en cada evaluación | **Se cumple** en su parte de la Fase 4 | `test_reference_cases.py` (RC13), `test_gate_fault_model.py` (G13). La traza del gap queda para la Fase 5 |
| F4-A5 | Riesgo y valoración, sin inventar y sin doble conteo | **Se cumple** | `test_reference_cases.py` (RC10, RC11 y RC12), `test_valuation_and_exposure.py` |
| F4-A6 | Los límites del 2 % y del 10 % en su frontera, y sus efectos | **Se cumple** | `test_gate_and_states.py`, `test_gate_fault_model.py` |
| F4-A7 | Cada motivo de rechazo, y rechazo de entradas cuando falta un dato necesario para autorizarlas | **Se cumple** | `test_gate_and_states.py`, `test_gate_fault_model.py` |
| F4-A8 | El modelo de averías y sus mutantes | **Se cumple** | `test_gate_fault_model.py`, `tools/mutantes_riesgo.py` (sección 4) |
| F4-A9 | Los parámetros de D22 y D30, con su informe | **Se cumple** | [`Informe_F4_parametros.md`](Informe_F4_parametros.md), `test_parametros_f4e4.py` y `tests/unit/test_calibra*.py` |
| F4-A10 | Biblioteca sin base, sin red y sin reloj | **Se cumple** | `test_purity_and_properties.py` |
| F4-A11 | El contrato con la Fase 5, las cuantizaciones y la forma canónica | **Se cumple** | `test_quantize_and_form.py`; G11 en `test_gate_fault_model.py` |
| F4-A12 | Coste 0 € | **Se cumple** | [`Informe_F4_parametros.md`](Informe_F4_parametros.md), sección 11 |

**Sobre la traza del gap (F4-A4).** El simulador ya tiene un caso en que el mark liquida antes de que se ejecute el stop y otro en que el stop se ejecuta antes (`tests/unit/sim/test_motor.py`). El caso que pide la aceptación une las dos piezas: una entrada que la puerta admite y que el simulador liquida. Se cierra en la Fase 5.

## 4. Medido para este informe

- **Las pruebas del riesgo**, en el PC, con el código de `d3d65b7`: 278, todas pasan.
- **La integración continua** de ese mismo commit: ejecución 51597501852, en verde.
- **Los mutantes de la puerta y de los estados** (`tools/mutantes_riesgo.py`), en el PC, con ese código: 22. **Las pruebas fijas cazan los 22,** cada uno por su regla. Las pruebas al azar, dos veces por mutante, son una segunda red: de esas 44 veces, 30 lo cazan por su regla, 8 por otra y 6 no lo notan. Esas 6 son de cuatro mutantes: el presupuesto de $Cap_{B2}$ (1 de 2), el cierre válido con la cuenta detenida por el drawdown (2 de 2), el levantamiento de esa detención en el corte (1 de 2) y el pico con precios antiguos (2 de 2).

## 5. Qué queda para la Fase 5

- **Guardar lo que la biblioteca decide:** la autorización atómica, las reservas, los estados y los bloqueos en la base. La base y la primera parte de la capa que la usa ya están en `main` (F5-E5a y F5-E5b, parte 1). Falta el resto de F5-E5b y los procesos (F5-E6).
- **$T_{max}$, otra vez.** Va unido a la identidad del código de `src/`, y ese código todavía cambia. Se mide antes de F5-E7 y da otra versión del conjunto.
- **La traza del gap** de F4-A4.

## 6. Límites conocidos

- **Con la v2, 32 de los 40 instrumentos no pueden abrir operaciones.** Entran 5 de Futures y 3 de Spot. A los demás les falta profundidad de libro para la cantidad de referencia.
- **En Futures solo puede entrar la reversión a la media.** Las otras dos estrategias no llegan a las operaciones que pide $T_{max}$.
- **La liquidación es la de un modelo declarado,** no la de KuCoin. Habría que verificarla antes de cualquier operación con dinero real.
- **Los parámetros describen el periodo medido.** No garantizan que un movimiento o un coste futuro no sea mayor.
- **No se ha validado ninguna estrategia con este riesgo.** Es la Fase 8.
