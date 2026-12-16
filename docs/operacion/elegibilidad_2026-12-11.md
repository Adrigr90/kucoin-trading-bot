# La elegibilidad y la retirada (E4c-4b) en el servidor, 10 a 15 de diciembre de 2026

**Revisión: APROBADO en `1a42500` (nivel ligero), con las observaciones E4C4-39 y E4C4-40 corregidas al integrarlo.**

El código de E4c-4b lo aprobó el revisor en `78197d1` y se integró en `main` el 10 dic (`81fd721`). Se instaló tres veces, con la delegación del propietario:
- `v0.2.16-elegibilidad`, que se paró en una comprobación (E4C4-37);
- `v0.2.17-permisos`, con su corrección, aprobada e integrada en `287f932`;
- `v0.2.18-claves`, con la corrección E4C4-38 (aprobada en `939fb4c`, integrada en `539ecc6`).

Claude ejecutó cada orden por SSH desde el PC del propietario. Cada cifra de abajo sale de una medida hecha para este informe, con la hora en que se tomó. Los registros completos están en el servidor, en `/var/log/kbot-{02_codigo,09_elegibilidad,04_verificar}-v0.2.1{6,7,8}-*.log`.

## Antes de instalar

**El cubo** (leído el 10 dic a las 17:23:16 UTC del estado de la subida, cuyo listado del cubo es de las 16:55:02 UTC; antes de que terminara la instalación de `v0.2.16`, a las 18:05, y de la primera acreditación):
- ocupado: 8.003.880.424 bytes (`Bucket.used`, todas las versiones que no son marcas de borrado);
- 63 copias verificadas, 49 de ellas de día, de `dia-2026-10-19` a `dia-2026-12-06`.

## Orden y resultado

| Paso | Hora (UTC) | Resultado |
|---|---|---|
| `02_codigo.sh v0.2.16-elegibilidad` | 10 dic, fin 18:05:32 | Correcto (`exit=0`): copia previa, `uv` 0.13.7 comprobado contra `uv.sha256`, solo se reinstaló el propio proyecto |
| `09_elegibilidad.sh` (`v0.2.16`) | 10 dic, fin 18:05:39 | **Parado** (`exit=2`) en «what each identity can and cannot do»: `ls: cannot open directory '/srv/kbot/archive': Permission denied`. Ya había aplicado los roles (`kbot_retire`, `kbot_upload`), la `0005`, la copia de globales `globales-20261210T180537Z`, el usuario y las unidades. No se acreditó ni se borró nada |
| Corrección E4C4-37 | 10 dic | `kbot_retire` recibe, solo en su unidad, los grupos `kbot_archive` y `kbot_sync`. Aprobada e integrada en `287f932` |
| `02_codigo.sh v0.2.17-permisos` | 10 dic, fin 19:05:37 | Correcto (`exit=0`) |
| `09_elegibilidad.sh` (`v0.2.17`) | 10 dic, fin 19:05:43 | Correcto (`exit=0`). Repite sin cambios lo ya hecho (los roles, «skipped (exists)»), comprueba PostgreSQL contra `02` §9, hace la copia de globales `globales-20261210T190541Z`, pasa las comprobaciones de identidades y siembra la copia externa vigente desde el estado del verificador (17 días `f`, 32 `t`). Temporizadores: `kbot-archive-daily` el 11 dic a las 00:24:03 y `kbot-retirar` a las 05:10:00 |
| `04_verificar.sh` (`v0.2.17`) | 10 dic, fin 19:05:49 | «All checks passed.» |

## La primera acreditación y el incidente E4C4-38

- **01:01:32 UTC del 11 dic.** `kbot-archive-daily` terminó bien: archivó el día 2026-12-07 en 32 min 41 s de CPU, con 184,8 MB de memoria como máximo. Su `OnSuccess`, `kbot-archive-elegibilidad`, falló con `UnicodeDecodeError`: leía como ASCII `/etc/kbot/age-recipients.txt`, cuyo primer comentario tiene un «§». No acreditó nada y no hubo ningún borrado.
- **La corrección E4C4-38:** leer el archivo como UTF-8, con las claves en ASCII. La aprobó el revisor en `939fb4c` y se integró en `539ecc6`.
- **La instalación de `v0.2.18-claves`:** `02_codigo.sh` terminó a las 02:04:26 UTC, `09_elegibilidad.sh` a las 02:04:33 y `04_verificar.sh` a las 02:04:41, los tres correctos. El grabador siguió con el mismo PID.
- **`kbot-archive-elegibilidad` a mano**, terminado a las 02:05:49 UTC: `Result=success`.
  - Hizo elegibles **32 generaciones**, las de los días 2026-10-19 a 2026-11-19, con pruebas registradas a las 02:05:49.05–02:05:49.10 UTC.
  - Usó el resultado de la restauración integral del 8 dic, `20261208T173936Z-99a186c3`.
  - Ignoró tres resultados que no son una restauración integral `completa`: `20261207T235422Z-688e038a.json` y dos ensayos.

## Los borrados

Medidos el 11 dic a las 03:13:41 y a las 05:16:02 UTC:

| Dónde | Días | Intención | Fin |
|---|---|---|---|
| Servidor | 32 (2026-10-19 a 2026-11-19) | 02:45:41,99 UTC | 02:45:44,87 UTC, «borrada» |
| Cubo | 32 (los mismos) | 02:55:43,07 UTC | 03:55:02,89 UTC, «borrada» |

El borrado del servidor fue tras la copia caliente de las 02:40. El del cubo lo hizo la subida: la intención, en la de las 02:55, y el fin, en la de las 03:55. Tras la primera medida (03:13:41), el estado de la subida decía:
- ocupado: 12.113.219.537 bytes;
- 32 copias verificadas;
- 18 copias de día, de `dia-2026-11-20` a `dia-2026-12-07`.

## El cubo por versiones

Medido el 11 dic, de 03:14 a 03:15 UTC: 236 entradas en el listado, 150 versiones con datos y 86 marcas de borrado. Lo ocupado son 12.113.219.537 bytes:
- versiones actuales: 6.792.298.519 bytes;
- versiones anteriores: 5.320.921.018 bytes.

| Prefijo | Actuales | Anteriores |
|---|---|---|
| `caliente` | 20 objetos, 2.626.461.852 B | 10 objetos, 1.227.048.526 B |
| `dia` | 36 objetos, 1.157.870.188 B | 64 objetos, 153.677.006 B (las 32 copias borradas, volcado y manifiesto) |
| `globales` | 4 objetos, 9.706 B | 6 objetos, 13.597 B |
| `previa` | 4 objetos, 3.007.956.773 B | 6 objetos, 3.940.181.889 B (las copias previas de las instalaciones del 10 y 11 dic) |

La subida de 8,0 a 12,1 GB desde el 10 dic son **versiones anteriores**, sobre todo las 3,94 GB de `previa`, que esperan al ciclo de vida del cubo. No son copias actuales. La versión anterior más antigua lo era desde el 10 dic a las 00:55:10 UTC, y ninguna tenía más de 3 días.

**Después del ciclo de vida** (medido el 15 dic a las 15:21:35 UTC; el informe preveía medirlo el 13 dic, y no se hizo hasta el 15): 104 entradas en el listado, 88 versiones con datos y 16 marcas de borrado. Lo ocupado son 8.801.570.155 bytes:
- versiones actuales: 6.939.707.854 bytes;
- versiones anteriores: 1.861.862.301 bytes.

| Prefijo | Actuales | Anteriores |
|---|---|---|
| `caliente` | 20 objetos, 2.520.149.947 B | 16 objetos, 1.861.862.301 B |
| `dia` | 44 objetos, 1.411.591.428 B | 0 objetos |
| `globales` | 4 objetos, 9.706 B | 0 objetos |
| `previa` | 4 objetos, 3.007.956.773 B | 0 objetos |

**Las 64 versiones anteriores de día (153.677.006 bytes) ya no están**, ni las de `previa` y `globales`. Solo quedan versiones anteriores de `caliente`, la rotación normal de la copia cada 6 h: la más antigua lo es desde el 14 dic a las 00:55:10 UTC, y ninguna tiene más de 3 días. Los 8 objetos actuales de día más que el 11 dic son los días 2026-12-08 a 2026-12-11, archivados después (volcado y manifiesto de cada uno).

**Las ejecuciones de cada noche** hasta el 15 dic, según el registro del servidor (medido a las 15:22:07 UTC): `kbot-archive-daily` terminó bien cada día; `kbot-archive-elegibilidad`, también, con «generations made eligible: none» el 14 y el 15 dic (no hay generaciones nuevas con su copia externa y su restauración); y `kbot-retirar`, con «days retired: 0» del 12 al 15 dic.

## La retirada

- **Antes** (11 dic, 03:15 UTC): `pg_database_size('kbot')` daba 11.256.518.335 bytes. El esquema `market` tenía 844 tablas y 11.213.160.448 bytes, de `candles_p20261018` a `ws_candles_p20261225`. `kbot-retirar.timer` nunca había corrido.
- **La primera ejecución** (11 dic, 05:10:00 UTC): `Result=success`, «days retired: 0». Lo esperado: solo retira de la base los días archivados con más de 90 días, y el más antiguo, el 2026-10-19, tenía 53. Según `02`, el primer día admisible por edad será el 18 ene 2027.
- **Después** (11 dic, 05:16:02 UTC): `pg_database_size('kbot')` daba 11.295.741.631 bytes. El esquema `market` tenía 844 tablas y 11.252.383.744 bytes. Las particiones de los días borrados de las copias (2026-10-19 a 2026-11-19) siguen en la base, 384 tablas: ninguna tiene aún 90 días.
- **El disco** `/srv/kbot`, a las 05:16:02 UTC: 22.187.896.832 bytes usados de 115.658.190.848 (21 %).

## Lo que queda

- **18 ene 2027:** la primera retirada real de la base, con su medida.
