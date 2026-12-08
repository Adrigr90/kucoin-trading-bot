# La operación del servidor en real (E4d), 4 de diciembre de 2026

**Revisión: APROBADO** (8 dic 2026, commit `570428b`, nivel ligero), sin hallazgos nuevos. El revisor da F2-A13 por satisfecho: 10.007 de 10.080 minutos buenos (99,28 %), sin ausencias y con el tramo malo más largo de 49 minutos.

**El código:** aprobado por el revisor el 4 dic en `ea8b844`, sobre el diseño aprobado en `e7234f0` (`02` §13.1, punto 83, «Implementado en E4d»). E4D-03 y E4D-04, los dos BAJOS, se corrigieron al empezar E5, en su código aprobado (`18970ff`).

**La integración en `main`:** `ed06cea`, con la etiqueta `v0.2.13-operacion`. La hizo Claude, por la delegación del propietario del 3 dic.

**La instalación:** Claude ejecutó cada orden por SSH desde el PC del propietario. El propietario hizo en la consola de Oracle los dos pasos de la guía (`docs/operacion/metricas_oracle.md`): la política `kbot-metricas` y la alarma.

**Los registros completos, en el servidor:**
- `/var/log/kbot-instalar-v0.2.13-operacion.log` (el primer intento);
- `/var/log/kbot-08_operacion-v0.2.13-operacion-sin-politica.log` (`08` antes de la política);
- `/var/log/kbot-02_codigo-v0.2.13-operacion.log`, `/var/log/kbot-08_operacion-v0.2.13-operacion.log` y `/var/log/kbot-04_verificar-v0.2.13-operacion.log`.

## Orden y resultado (UTC)

| Hora | Paso | Resultado |
|---|---|---|
| 10:56:17 | `02_codigo.sh`, lanzado con `systemd-run` | Salida 128 a las 11:03:44: «detected dubious ownership in repository at '/opt/kbot'». Git, como root en una unidad transitoria sin `SUDO_UID`, no acepta el repositorio. No cambió nada, salvo una copia previa de más |
| 11:04:36 | `02_codigo.sh`, con `sudo` por SSH | Correcto (`exit=0`) a las 11:12:07. El grabador tenía el PID 237219 antes y después: no se reinició |
| 11:12:07 | `08_operacion.sh` | Salida 1 a las 11:12:10. La muestra del consumo, correcta. La lectura de las métricas dio 404 `NotAuthorizedOrNotFound`, porque la política aún no existía. Como `kbot_upload`, `list_metrics` y `summarize` daban 404 sobre la tenancy |
| 11:13 | `systemctl enable --now kbot-consumo.timer`, a mano | El muestreo empezó mientras tanto |
| 11:20:12 | El propietario crea la política `kbot-metricas` | Según su captura de la consola |
| 11:20:56 | `08_operacion.sh`, otra vez | Correcto (`exit=0`) a las 11:21:11 |
| 11:21:11 | `04_verificar.sh` | **«All checks passed»** a las 11:21:18. El grabador seguía con el PID 237219 |

**La lección del primer intento:** `02_codigo.sh` se lanza siempre con `sudo bash` por SSH, nunca con `systemd-run`. Las instalaciones siguientes ya lo hacen así.

## La memoria sostenida y F2-A13

Cada lectura de `kbot-metricas` cubre los 10.080 minutos de los 7 días anteriores, con el criterio aprobado en E4D-01: al menos 9.576 minutos buenos (≥ 25 %), los minutos sin dato en contra y ningún tramo malo de más de 360 minutos.

| Lectura | Ventana | Buenos | Bajos | Sin dato | Tramo malo más largo | Cumple |
|---|---|---|---|---|---|---|
| 4 dic, 11:21 (la primera) | 27 nov 11:21 – 4 dic 11:21 | 10.007 | 73 | 0 | 49 min | Sí |
| 5 dic, 05:15 | 28 nov 05:15 – 5 dic 05:15 | 10.007 | 73 | 0 | 49 min | Sí |
| 6 dic, 05:15 | 29 nov 05:15 – 6 dic 05:15 | 10.007 | 73 | 0 | 49 min | Sí |
| 7 dic, 05:15 | 30 nov 05:15 – 7 dic 05:15 | 10.007 | 73 | 0 | 49 min | Sí |

- **Las cuatro coinciden** porque los 73 minutos bajos caen dentro de las cuatro ventanas: según la serie al minuto que guarda la lectura del 7 dic, van del 1 dic a las 06:18 al 4 dic a las 07:41. El mínimo es 6,39 %, el 1 dic a las 06:19.
- **F2-A13 queda demostrado** con la primera lectura, y `04_verificar.sh` lo comprueba cada día.
- **La primera lectura,** además, dio: `CpuUtilization` con percentil 95 de 61,72 %, media de 16,34 % y mínimo de 5,85 %; `MemoryUtilization` con percentil 95 de 35,97 %, media de 34,74 % y mínimo de 6,39 %. Son 10.081 minutos, porque Monitoring devuelve los dos extremos de la ventana; el criterio cuenta 10.080.
- **La red:** `NetworksBytesIn` y `NetworksBytesOut` dan cientos de GB por minuto (percentiles 95 de 748.415.635.277 y 50.298.345.899 bytes). Son contadores acumulados, no bytes por minuto: quien los use debe tomar la diferencia entre minutos. Se pasó a E5.

## La latencia hasta KuCoin

`tools/kucoin_latency.py`, 100 rondas por host, solo TCP y TLS, sin ninguna petición HTTP. Tiempos en milisegundos:

| Desde | Cuándo | Host | Por | TCP p50 / p90 / p99 / máx. | TLS p50 / p90 / p99 / máx. | Errores |
|---|---|---|---|---|---|---|
| El servidor (Frankfurt) | 4 dic, 11:21:33–11:23:19 | `api.kucoin.com` | IPv4 172.64.154.148 | 1,08 / 1,39 / 2,17 / 2,31 | 6,83 / 9,35 / 13,46 / 23,34 | 0 |
| El servidor (Frankfurt) | ídem | `api-futures.kucoin.com` | IPv4 172.64.154.148 | 1,07 / 1,30 / 1,51 / 1,51 | 7,11 / 9,59 / 13,55 / 22,01 | 0 |
| El PC (Madrid) | 4 dic, 10:27:52–10:29:43 | `api.kucoin.com` | IPv6 | 12,28 / — / 34,54 / 35,51 | 22,27 / — / 30,93 / 55,43 | 0 |
| El PC (Madrid) | ídem | `api-futures.kucoin.com` | IPv6 | 12,13 / — / 32,97 / 33,67 | 21,17 / — / 30,52 / 42,92 | 0 |

Los dos hosts resuelven, desde el servidor, a la misma dirección de Cloudflare. Los JSON completos se guardaron en el PC de Claude.

## B14 a desde el servidor

Lo que el grabador lee de cada ruta, contado en la base con consultas de solo lectura como `postgres`, el 4 dic a las 11:26 UTC:

| Ruta del grabador | Qué alimenta | Lo que hay (17 nov – 4 dic) |
|---|---|---|
| `uta.v2.kline` | `market.candles`, serie `last` | 940.873 velas cruzadas y consistentes, 1.431 cruzadas y discrepantes, 24.252 solo de REST |
| `futures.index` | las velas del índice | 1.802 reconstruidas (`reconstruida_classic`), hasta el 4 dic 09:33 |
| `uta.v2.funding` | `funding_rates`, la tasa prevista | 49.060 filas |
| `uta.v2.funding_history` | `funding_rates`, la liquidada | 1.959 filas |
| `uta.v2.instrument` | `instruments`, en Spot y en Futures | 36 símbolos de Spot y 58 de Futures |
| `futures.contracts` | el símbolo del índice de cada contrato | Un contrato sin él queda fuera del universo, con su aviso |
| `futures.risk_limit` | `risk_tiers` | 472 filas, de 58 símbolos |
| `uta.v2.ticker` | `universe_snapshots`, con las dos anteriores | 18 evaluaciones por mercado (del 17 nov al 4 dic a las 00:00): 14.577 filas de Spot y 12.931 de Futures |

- **Las filas de `instruments` salen de `uta.v2.instrument`** en los dos mercados: el grabador la pide con `tradeType` de cada uno (`src/kbot/ingest/service.py`, `_listings`). De `futures.contracts` solo toma el símbolo del índice (`_reference`).
- **Los errores de REST,** en el diario del grabador desde el 17 nov a las 10:56: 11 `rest_error`, todos de `uta.v2.kline`:
  - 8 HTTP 503 «Service Unavailable», el 18 nov entre las 09:03:25 y las 09:03:28;
  - 3 `ReadTimeout`: el 18 nov a las 23:33, el 23 nov a las 09:07 y el 27 nov a las 17:17.
  - Ningún `RestBudgetInUse`.
- **Las otras dos rutas,** `uta.v2.trades` y `futures.mark_price`, siguen comprobadas solo desde el PC: el grabador no las usa. Las comprobará el primer servicio que las use en el servidor (`02` §13.1).

## Las primeras 24 horas de consumo

`python -m kbot.ops.consumo resumen --desde 2026-12-04T11:12:00+00:00 --hasta 2026-12-05T11:12:00+00:00`, en el servidor, el 7 dic:

| Ámbito | Muestras | CPU media y máxima (% de un núcleo; la máquina, % del total) | Memoria máxima | Pico |
|---|---|---|---|---|
| máquina | 290 | 19,4 y 99,1 | 5.435 MiB | — |
| `svc-ingest` | 290 | 20,9 y 29,3 | 343 MiB | 461 MiB |
| `postgresql` | 290 | 2,6 y 28,6 | 9.894 MiB | 10.049 MiB |
| `kbot-backup` | 48 | 93,9 y 95,5 | 208 MiB | 263 MiB |
| `kbot-backup-previa` | 1 | — | 125 MiB | 135 MiB |
| `kbot-upload` | 24 | — | 11 MiB | 11 MiB |
| `kbot-archive-daily` | 5 | 89,4 y 92,6 | 165 MiB | 184 MiB |
| `kbot-restaurar-ejecutar` | 290 | 2,3 y 105,5 | 2.052 MiB | 2.052 MiB |
| `kbot-ensayo` | 9 | 0,1 y 1,1 | 455 MiB | 1.311 MiB |
| `kbot-ensayo-copia` | 1 | — | 198 MiB | 252 MiB |
| `kbot-metricas` | 1 | — | 5 MiB | 5 MiB |
| `oracle-cloud-agent` | 290 | 0,1 y 0,5 | 45 MiB | 57 MiB |

- **La presión máxima** (media de 60 s): CPU 19,84 %, E/S 35,45 % y memoria 0,42 %.
- **Lo ocupado creció** 601 MiB en `/srv/kbot` y 132 MiB en `/`.
- **El ensayo mensual de la restauración** cayó dentro de la ventana: `kbot-ensayo` empezó el 5 dic a las 04:05 y terminó a las 04:46:28, con resultado `parcial`, como el del 3 dic. La copia del ensayo terminó a las 04:12:12. Durante la restauración, la memoria de `kbot-restaurar-ejecutar` (un *slice*, por eso tiene muestras todo el día) estuvo entre 2.114.396.160 y 2.151.182.336 bytes, de las 04:15 a las 04:45. Fuera del ensayo, unos 4 MB.
- **La memoria de un ámbito** es la de su cgroup, que incluye la caché de archivos: la de `postgresql` no es solo la del proceso.
- **El CSV de un día completo** ocupa entre 768.216 y 778.423 bytes (5, 6 y 7 dic; el del 7 hasta las 23:40). La estimación del diseño era de 1 MB al día. El del 4 dic, desde las 11:12, ocupa 417.505 bytes.

## Observaciones

1. **El grabador se reinició el 3 y el 4 dic por actualizaciones del sistema,** no por E4d. El 4 dic, `unattended-upgrades` actualizó `libssl3t64`, `openssl` y `util-linux` entre las 06:51:41 y las 06:53:06. Systemd paró `svc-ingest` a las 06:52:19, con `stop_recorded` sin huecos y un error `AdminShutdown` de PostgreSQL, reiniciado a la vez. Lo arrancó a las 06:53:18. Lo mismo pasó el 3 dic a las 06:18, con `python3.12`.
   - El 1 dic, `unattended-upgrade` corrió de las 06:16:47 a las 06:17:36 (`/var/log/apt/history.log`), y systemd arrancó el grabador a las 06:17:41 y a las 06:18:54. El primer minuto bajo de memoria es el de las 06:18 de ese día. El informe no atribuye los demás minutos bajos, hasta el 4 dic a las 07:41: la correlación con `/proc/meminfo` es de E5.
2. **E4D-02 sigue en pendientes:** la alarma de memoria no ve un servidor parado, porque la falta de datos no es un valor bajo.
3. **F2-A12** se evalúa en E5.
