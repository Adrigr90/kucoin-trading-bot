# La restauración integral con la clave del propietario, 7 y 8 de diciembre de 2026

**Revisión: APROBADO** (9 dic 2026, commit `d19b993`, a nivel ligero; F2-A11 demostrado). E4C4-16, menor: la tabla atribuía al candado los 0,632 s que van de la publicación del pedido a su toma, y esa medida incluye más que el candado; corregido al integrar.

**Qué demuestra:** F2-A11, la restauración integral `completa` con la clave principal del propietario y el RPO medido. El propietario la lanzó desde su PC con `tools/pc/restaurar.ps1` y la tarjeta SD de las claves (`docs/operacion/restauracion.md`). Su clave privada no salió de la SD: `age` la lee de allí y al servidor solo llega lo descifrado.

**De dónde sale cada cifra:**
- de los dos resultados que el servidor deja al PC: `/srv/kbot/sftp/restauracion/resultados/20261207T235422Z-688e038a.json` y `20261208T173936Z-99a186c3.json`;
- del diario de systemd de `kbot-restaurar-ejecutar@20261208T173936Z-99a186c3.service`;
- de `/etc/kbot/age-recipients.txt` y de los registros de la instalación `v0.2.15-globales`;
- de lecturas hechas en el servidor para este informe, entre las 20:10 y las 20:59 UTC del 9 dic.

## El primer intento, 7 dic: `fallida` en el paso 1

- **El pedido:** `20261207T235422Z-688e038a`, con la copia caliente `caliente-20261207T234000Z`. Empezó a las 23:56:43 UTC y terminó a las 23:56:45.
- **Los pasos:** el 0 (`cluster`) acabó bien; el 1 (`roles`) falló con `permission denied to grant privileges as role "postgres"`, en la línea 112 de la copia de los objetos globales `globales-20261206T034000Z`.
- **La causa:** esa copia concede `pg_read_all_data` a `kbot_backup` en nombre de `postgres`. En el clúster aislado, el superusuario de arranque es `kbot_restore`, y `postgres` no tiene la opción ADMIN que PostgreSQL 16 y posteriores exigen al concedente. La clave del propietario y las copias funcionaron.
- **La corrección:** `kbot.restore.steps` quita el concedente al cargar los objetos globales en el clúster aislado, con una prueba con PostgreSQL real en la CI. El revisor la aprobó a fondo en `aa7019e`, sin hallazgos. Integrada en `main` en `a662690`.
- **Su instalación:** el 8 dic con `v0.2.15-globales`. Los registros `/var/log/kbot-02_codigo-v0.2.15-globales.log` y `/var/log/kbot-04_verificar-v0.2.15-globales.log`, de las 15:20 UTC, terminan con `exit=0`, y el segundo con `All checks passed.`

## El segundo intento, 8 dic: `completa`

**El pedido:** `20261208T173936Z-99a186c3`, tipo `integral`, modo `completa`.

**La copia:** `caliente-20261208T164000Z`, con su instantánea a las 16:40:00,42 UTC. Iba cifrada para las dos claves públicas de `/etc/kbot/age-recipients.txt`, la principal y la de recuperación, y se descifró con la **principal** (`age1qtkayg…`), la de la SD.

**Los tiempos**, en UTC:

| Momento | Hora |
|---|---|
| El PC empieza | 17:39:34 |
| El PC termina de descargar | 17:40:40 |
| El PC termina de descifrar y empieza a subir | 17:40:43 |
| El servidor publica el pedido | 17:45:28,10 |
| El servicio lo toma, 0,632 s después de publicarlo | 17:45:28,73 |
| Empieza la restauración, tras 61,8 s de preparación | 17:46:31,12 |
| Termina | 19:39:35,63 |
| El servidor confirma el resultado | 19:39:36,01 |

**Los diez pasos**, todos bien salvo el último, que no aplica:

| Paso | Segundos |
|---|---|
| 0, `cluster` | 1,0 |
| 1, `roles` | 0,1 |
| 2, `volcado` | 439,2 |
| 3, `dias` | 5.861,4 |
| 4, `catalogo` | 1,0 |
| 5, `huellas` | 378,8 |
| 6, `conciliacion` | 102,7 |
| 7, `permisos` | 0,1 |
| 8, `parquet` | 0,0 |
| 9, `servicios` | no aplica |

La restauración duró 6.785,4 s (1 h 53 min) y la unidad consumió 1 h 54 min 57 s de CPU. El paso 3, la carga de los días, fue el 86 % del tiempo.

**Los días cargados:** 47, del 19 oct al 4 dic, todos `cargado`:
- 46 desde su generación Parquet del archivo: 28 en el formato 1 (19 oct a 15 nov), 4 en el formato 2 (16 a 19 nov) y 14 en el formato 3 (20 nov a 3 dic);
- el 4 dic, desde su copia de día, en el formato 3.

**El espacio:**
- el clúster restaurado ocupó 9.478.513.656 bytes (9,48 GB), con 89,42 GB libres al admitir el pedido;
- la admisión había estimado 19,11 GB, 2,0 veces más de lo medido;
- se cargaron 1,20 GB de Parquet y 0,31 GB de volcados.

## El RPO y el tiempo de recuperación

- **RPO frente a un fallo de la base de datos:** **59 min 33,6 s**, de la instantánea de la copia (16:40:00,42) a la hora en que el PC empezó (17:39:34), que hace de hora del fallo. La copia restaurada era la última copia horaria en ese momento: la siguiente se toma a las 17:40. El objetivo es 1 h (`02` §10.1).
- **Tiempo total de recuperación:** **7.202,0 s (2 h 0 min 2 s)**, desde que el PC empezó hasta que el servidor confirmó. El objetivo es de 2 a 4 h (`02` §10.1).
- **Frente a la pérdida del servidor,** el RPO es la antigüedad de la última subida completa al cubo, que este ensayo no mide. Como lectura para este informe: a las 20:51 UTC del 9 dic, el estado del servicio de subida daba la última subida completa a las 18:40:00, con 9.279.972.821 bytes en el cubo.

## Lo que queda en el servidor

Leído a las 20:58 UTC del 9 dic:
- `/srv/kbot/restore/aislado`, `/srv/kbot/restore/entrada` y `/srv/kbot/sftp/restauracion/tomados` están vacíos;
- en `/srv/kbot/restore/pedidos` solo quedan los pedidos y sus resultados, sin datos;
- ningún proceso corre como `kbot_restore`.

## Observaciones

1. **El ensayo mensual del 5 dic** (`ensayo-20261205T040500Z`), por muestra, terminó `parcial`, lo esperado, en 2.010,9 s.
2. **La estimación de espacio** sale el doble de lo medido. Con el ensayo del 3 dic, que la sobrestimó 2,5 veces, son dos medidas y no cambian los factores de la estimación.
3. **La duración crece con los días cargados,** porque el paso 3 es casi todo el tiempo. Hoy cabe en las 3 horas que espera `restaurar.ps1` por defecto, y la guía explica cómo esperar más.

## Lo que falta

- **E4c-4b,** la elegibilidad de las copias para el borrado, que necesitaba este resultado.
