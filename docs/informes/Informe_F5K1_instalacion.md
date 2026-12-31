# F5-K1: instalación del grabador de Kraken en el servidor

**31 dic 2026. Instalación terminada a las 03:14:54 UTC con `v0.3.1-kraken` (`964ffe0`).** Las cifras salen del diario de la unidad `kbot-instala-kraken` y de `systemctl show`, salvo las consultas posteriores, que se dicen en su sitio y se reúnen en §6.

## 1. La ventana de `k1` (§7.12.6)

- **`G = 2026-12-31T00:00:00Z`.** Anotado el 31 dic a las 00:10 UTC, antes de leer ningún dato para la calibración, y aceptado en `dictamen_f5k1d_codigo_r1.md`. No se mueve.
- **Ventana: [31 dic 2026, 14 ene 2027), 20.160 minutos.** La ampliación, solo si la pide la regla, acaba el 30 ene 2027.
- «Instalar el grabador» es aquí el comienzo de la grabación efectiva con el código aprobado y sus comprobaciones de datos, no el fin de la copia y los temporizadores.
- **Comienzo efectivo:** `svc-ingest-kraken`, activo desde el 30 dic a las 23:07:03 UTC, con `v0.3.0-kraken` (`ede645a`).
- **Hueco del cambio de versión:** el reinicio con `v0.3.1-kraken`, el 31 dic: orden de parar a las 02:51:30,569; parada anotada a las 02:51:35,666; arranque a las 02:51:37,054; conexión a las 02:51:59,845. **29,3 s de la orden de parar a la conexión.** Cuenta contra el denominador completo.

## 2. Primer intento: `v0.3.0-kraken`, 30 dic

| Paso | Empieza (UTC) | Resultado |
|---|---|---|
| 1. El servidor está como debe | 21:52:39 | bien |
| 2. Copia de la base de KuCoin y de sus objetos globales | 21:52:41 | bien |
| 3. El clon en la etiqueta | 22:06:10 | bien |
| 4. El clúster `18/kraken` | 22:06:42 | bien |
| 5. Los directorios | 22:06:50 | bien |
| 6. Las unidades y las particiones | 22:06:50 | bien |
| 7. Los niveles del libro que no cubre la suma | 22:06:54 | «iguales», 10 contratos, 0 distintos |
| 8. El grabador | 23:07:02 | 34 % de un núcleo en 901 s; 122 MB como máximo |
| 9. Copia, subida y ensayo de la restauración | 23:22:04 | **parado: F5K1-13** |

**F5K1-13:** la huella de la copia no admitía `Infinity`, el techo del último tramo de margen de Kraken (20 valores en `market.risk_tiers.max_risk_limit`). Desde entonces y hasta el segundo intento, la base de Kraken no tuvo copia y sus temporizadores no estuvieron activos.

El 31 dic a las 00:07 UTC, el grabador seguía activo, sin reinicios, con 181 MB (`MemoryCurrent`) y ninguna línea `ws_disconnected` en su diario. El de KuCoin seguía activo.

## 3. Segundo intento: `v0.3.1-kraken`, 31 dic

| Paso | Empieza (UTC) | Resultado |
|---|---|---|
| 1. El servidor está como debe | 01:35:22 | bien |
| 2. Copia de la base de KuCoin y de sus objetos globales | 01:35:26 | bien |
| 3. El clon en la etiqueta | 01:51:11 | bien |
| 4. El clúster `18/kraken` | 01:51:16 | bien |
| 5. Los directorios | 01:51:21 | bien |
| 6. Las unidades y las particiones | 01:51:21 | bien |
| 7. Los niveles del libro que no cubre la suma | 01:51:22 | «iguales», 10 contratos, 0 distintos |
| 8. El grabador | 02:51:30 | diez minutos seguidos completos hasta las 03:03; 33 % de un núcleo en 900 s; 125 MB como máximo |
| 9. Copia, subida y ensayo de la restauración | 03:06:37 | `caliente-20261231T030641Z` y dos copias globales verificadas en el almacén; ensayo `parcial`, sin error |
| 10. Los temporizadores, y KuCoin como estaba | 03:07:41 | seis temporizadores activos; catálogo de KuCoin igual; ningún minuto perdido por su grabador desde las 01:35:22 |
| Fin | 03:14:54 | `== done` |

El ensayo `parcial` es el resultado que el paso exige: restaura con claves de prueba y por muestra, no la base entera.

## 4. Lo que hay grabado

Dos consultas de solo lectura a la base de Kraken (§6): los minutos, con `deploy/install/kraken_minutos.sql` a las 03:25 UTC; los huecos, con otra distinta sobre `market.data_gaps`, agrupada por causa y minuto, a las 03:35.

- **Desde las 23:07 del 30 dic: 255 minutos, de las 23:08 a las 03:22: los 20 contratos con su vela cerrada en todos, y 0 discrepantes.** Incluye el minuto del reinicio.
- Esto mide las velas. No mide la cobertura del libro ni de los demás canales en los segundos del reinicio: eso lo dirán los minutos S2 y S3 al calibrar. No se ha leído ningún dato para la calibración.
- **`market.data_gaps` tenía 360 filas, 90 por cada uno de cuatro sucesos:**

| Minuto (UTC) | Causa anotada | Duración máxima |
|---|---|---|
| 30 dic 23:07 | primera conexión | 3,4 s |
| 31 dic 00:26 | `no pong in 10 s` | 12,4 s |
| 31 dic 01:00 | `no pong in 10 s` | 12,6 s |
| 31 dic 02:51 | proceso detenido (cambio de versión) | 59,8 s |

El último hueco se anota desde el principio del minuto, por eso es mayor que los 29,3 s sin conexión. Los tres últimos caen dentro de la ventana de `k1`.

| | v0.3.0 | v0.3.1 |
|---|---|---|
| Activo (UTC) | 30 dic 23:07:03 a 31 dic 02:51:36 | desde el 31 dic 02:51:37 |
| Reinicios por sí solo | 0 | 0, a las 03:34 |
| Memoria máxima | 202,1 MB | 125 MB en los primeros 15 min |
| CPU | 1 h 28 min 40 s | 33 % de un núcleo en 900 s |

Con `du` y `df` en el servidor (§6): a las 03:34 UTC el clúster de Kraken ocupaba 206 MB y sus copias locales 9,9 MB; `/srv/kbot` tenía 69 GB libres.

## 5. Lo que hay que saber

- **Todavía no llega ningún aviso si falla una unidad de Kraken,** el grabador incluido. Está previsto así en §7.11: su `OnFailure` nombra `kbot-alerta@`, que se instala con el simulado. Hasta entonces hay que mirar `systemctl --failed` en cada revisión del servidor.
- **La copia de KuCoin de las 01:40 falló** con «another backup is running in /srv/kbot/backups»: coincidió con la del paso 2. Se apartó sin tocar nada, y la siguiente (02:40:04 a 02:50:20) acabó bien. Una instalación lanzada poco antes del minuto 40 lo repetirá.
- **En las 24 h anteriores al segundo intento, el grabador de KuCoin había perdido 63 minutos.** El total lo da el diario del instalador; el reparto por horas, una consulta posterior con `kucoin_minutos.sql` (§6). Entre ellos están los del primer intento: 15 cayeron entre las 22:00 y las 23:00, cuando corrían sus pasos 2 a 7. Que los causara el primer intento no se ha demostrado ni descartado; 18 cayeron entre las 11:00 y las 12:00, antes de instalar nada.
- **Sin comprobar todavía:** la primera ejecución por su temporizador de la copia (06:10), la subida (06:05), el archivo diario (1 ene) y la copia global semanal (3 ene).

## 6. Lo que no sale de los diarios

Mediciones del autor en el servidor, de solo lectura, hechas entre las 03:25 y las 03:35 UTC del 31 dic. Sus salidas no se adjuntan al informe.

| Qué | De dónde |
|---|---|
| Los 255 minutos completos | `kraken_minutos.sql`, con `desde` = 30 dic 23:07 UTC |
| Las 360 filas de huecos, sus cuatro causas y sus duraciones | consulta sobre `market.data_gaps`: `cause`, `detail`, minuto de `start_at`, `count(*)` y `max(end_at - start_at)` |
| Los minutos perdidos por KuCoin, por horas | `kucoin_minutos.sql`, del 30 dic 01:35:22 al 31 dic 01:35:22 UTC, agrupado por hora |
| 206 MB del clúster y 9,9 MB de copias locales | `du -sh` de sus dos carpetas |
| 69 GB libres en `/srv/kbot` | `df -h` |
| Memoria y reinicios a las 00:07 y a las 03:34 | `systemctl show svc-ingest-kraken` |
