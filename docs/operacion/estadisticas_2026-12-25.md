# Las estadísticas de las tablas partidas (E4D-05) en el servidor, 25 de diciembre de 2026

**Revisión:** pendiente (nivel ligero).

**El código:** aprobado por el revisor el 23 dic en `396c173` (`02` §13.1, «Las estadísticas de las tablas partidas»), con la etiqueta `v0.2.19-estadisticas` (commit `d2ae01a`).

**La instalación:** Claude ejecutó cada orden por SSH desde el PC del propietario, con su permiso expreso.

**Los registros completos, en el servidor:** `/var/log/kbot-02_codigo-v0.2.19-estadisticas.log`, `/var/log/kbot-08_operacion-v0.2.19-estadisticas.log` y `/var/log/kbot-04_verificar-v0.2.19-estadisticas.log`.

## Orden y resultado (UTC, 25 de diciembre)

| Hora | Paso | Resultado |
|---|---|---|
| 02:56:11 | `02_codigo.sh` | Correcto (`exit=0`) a las 03:06:32 |
| 03:06:32 | `08_operacion.sh`, que lanza la primera pasada y activa el temporizador | Correcto (`exit=0`) a las 03:07:07 |
| 03:07:07 | `04_verificar.sh` | **«All checks passed»** a las 03:07:14, con la comprobación nueva: todas las tablas partidas analizadas hace menos de 48 h |
| 05:20:04 | la primera pasada programada (`kbot-estadisticas.timer`) | Correcta a las 05:20:19 |

El grabador no se reinició: el proceso es el mismo desde el 24 de diciembre a las 06:35:57, y systemd cuenta 0 reinicios.

## Las dos pasadas

| | A mano, 03:06:33 | Programada, 05:20:04 |
|---|---|---|
| Duración, del inicio al final de la unidad | 22 s | 15 s |
| Tablas | 12 | 12 |
| La más lenta | `market.depth_slot_status`, 6,0 s | `market.depth_snapshots`, 8,0 s |
| Procesador del proceso de Python | no se midió | 0,29 s |
| Memoria máxima de la unidad | no se midió | 21 MB |

El procesador y la memoria son solo los de la unidad: el `ANALYZE` lo hace PostgreSQL y no se ha medido aparte.

**Después de la pasada programada,** las 12 tablas partidas de la base tienen su `last_analyze` entre las 05:20:05 y las 05:20:19. Once tienen estadísticas de todas sus columnas. La otra, `market.trading_seen_late`, está vacía, y una tabla sin filas no las tiene.

## Lo que esto no demuestra

- **Que el grabador arranque antes.** No se ha reiniciado desde la instalación, así que el fallo del 22 de diciembre no se ha vuelto a provocar. **La mejora del arranque sigue pendiente de verificar.** `tests/db/test_estadisticas.py` prueba que las estadísticas se crean y su antigüedad, que el fallo de una tabla no para las demás, la pérdida de la conexión y el autocommit. No arranca el grabador ni mide cuánto tarda.
- **Que la pasada tarde siempre lo mismo.** Son dos medidas.
