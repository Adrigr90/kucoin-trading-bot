# Instalación de E4c-4a, la restauración, 3 de diciembre de 2026

**Revisión: APROBADO** (4 dic 2026, commit `e0e9ee5`). E4C4-15, menor: este informe atribuía a `07_restauracion.sh` la creación del usuario `kbot_restore`, que da de alta `01_sistema.sh`; corregido al integrar.

**El código:** aprobado por el revisor el 3 dic en `b2b0903`, sobre el diseño aprobado en `b659329` (`02` §13.1, punto 4, «Implementado en E4c-4a»).

**La integración en `main`:** `ed99d22`, con su CI en verde. La hizo Claude con la delegación del propietario del 3 dic, que cubre las integraciones tras el APROBADO del revisor, las etiquetas y las instalaciones.

**La instalación:** con la etiqueta `v0.2.12-restauracion`. Claude ejecutó cada orden por SSH desde el PC del propietario.

**Los registros completos, en el servidor:**
- `/var/log/kbot-02_codigo-v0.2.12-restauracion.log`
- `/var/log/kbot-07_restauracion-v0.2.12-restauracion.log`
- `/var/log/kbot-04_verificar-v0.2.12-restauracion.log`

Cada cifra de este informe sale de esos registros, del diario de systemd, del resultado del ensayo (`/srv/kbot/restore/resultados/ensayo-20261203T210900Z.json`) o de lecturas hechas en el servidor para este informe, entre las 23:47 y las 23:57 UTC del 3 dic.

## Orden y resultado

| Paso | Resultado |
|---|---|
| `02_codigo.sh v0.2.12-restauracion` | Correcto (`exit=0`), de 20:58 a 21:08 UTC. Hizo su copia previa (`previa-20261203T205817Z`) y solo reinstaló el propio proyecto |
| `07_restauracion.sh` | Correcto (`exit=0`), de 21:08 a 22:09 UTC. Comprobó el usuario `kbot_restore`, que ya existía (lo da de alta `01_sistema.sh`), creó la zona de restauración y la imagen, instaló las unidades, comprobó lo que no pueden hacer `kbot_sync` y `kbot_restore`, la sonda de aislamiento y un primer ensayo |
| `04_verificar.sh` | **«All checks passed.»**, a las 22:09 UTC, con las tres comprobaciones nuevas de E4c-4a en verde |

**El grabador no se reinició:** `svc-ingest` sigue con el mismo proceso (PID 210946), arrancado a las 06:18:22 UTC del 3 dic, antes de la instalación, y con 0 reinicios. Entre las 20:55 y las 22:15 UTC no tuvo ningún corte ni parada, y 4 pongs de más de 1 s. En las casi 2 horas anteriores, de 19:00 a 20:55, fueron 0 cortes y 3 pongs lentos.

**Las tareas de cada hora siguieron** durante la instalación y el ensayo, todas terminadas bien según systemd:
- la copia de las 21:40, de 21:40 a 21:47;
- la subida al cubo de las 21:55;
- la verificación del disco externo, cada 15 minutos.

## La sonda de aislamiento

La ejecución como `kbot_restore`, desde su propia unidad, escribió en su diario a las 21:08:58 y otra vez a las 22:09:48, con `04_verificar.sh`:

```
OK   kbot_restore, from its own unit: isolated, and it reads its inputs
```

Esta línea no salió en la pantalla ni en los registros de `07` y `04`: véase la observación 1. Las dos comprobaciones pasaron por el código de salida de la unidad, y la línea se leyó después en el diario.

`07_restauracion.sh` comprobó además, desde fuera de esa unidad, que `kbot_restore` no lee las copias, el archivo, la base de producción ni el directorio del ensayo, no escribe en `entrada/` y no se conecta a PostgreSQL. También que `kbot_sync` no lee `tomados/` y no escribe en `restauracion/` ni en `resultados/`. Cada una de esas órdenes se rechazó, como se exige: `07` habría parado con error si alguna hubiera funcionado.

## La imagen de `restauracion/`

| Medida | Valor |
|---|---|
| Tamaño aparente del fichero (`du --apparent-size`) | 4,0 GiB |
| Tamaño reservado en el disco (`du`) | 4,0 GiB: no es dispersa |
| Montaje | `/srv/kbot/sftp/restauracion`, `/dev/loop6`, `ext4`, `nodev`, `nosuid`, `noexec` |
| Usado y libre dentro, a las 23:47 | 36.864 bytes usados y 3.912.118.272 libres, de 4.143.677.440 |

## El primer ensayo: `ensayo-20261203T210900Z`

**Resultado: `parcial`**, sin error, que es lo esperado: el ensayo restaura siempre por muestra.

**La copia del ensayo:**
- La hizo `kbot-ensayo-copia.service`, como `kbot_backup`, de 21:09:00 a 21:17:32 UTC, con 7 min 42 s de CPU.
- Va cifrada solo para las dos claves de prueba del ensayo, que solo existieron en `/run/kbot-ensayo`.
- Su instantánea es de las 21:10:41 UTC.
- Excluye 41 días sellados, del 19 oct al 28 nov. El 28 nov va además en su copia de día, `dia-2026-11-28`.

**La restauración**, en `kbot-restaurar-ejecutar@ensayo-20261203T210900Z.service`, de 21:18:11 a 22:09:06 UTC, con 48 min 59 s de CPU.

| Tiempo | Segundos |
|---|---|
| Espera al candado | 0 |
| Preparación: en el ensayo, también su copia (de 21:09:00 a 21:18:11) | 551 |
| Restauración (los diez pasos) | 3.054 |
| **Total**, desde el inicio del ensayo hasta la confirmación | **3.606**, una hora |

| Paso | Estado | Segundos |
|---|---|---|
| 0, el clúster | bien | 1,1 |
| 1, los roles | bien | 0,1 |
| 2, el volcado | bien | 1.264,4 |
| 3, los días | bien | 1.193,5 |
| 4, el catálogo | bien | 1,0 |
| 5, las huellas | bien | 489,5 |
| 6, la conciliación | bien | 103,6 |
| 7, los permisos | bien | 0,1 |
| 8, el Parquet | bien | 0,0 |
| 9, los servicios | no aplica | — |

**Los días.** De los 41 excluidos, 5 quedaron cargados y comprobados, y 36 en `solo_archivos`.

| Día | Formato del Parquet | Cargado desde |
|---|---|---|
| 15 nov | 1 | el Parquet |
| 17 nov | 2 | el Parquet |
| 19 nov | 2 | el Parquet |
| 27 nov | 3 | el Parquet |
| 28 nov | 3 | su copia de día |

Así el ensayo cargó los tres formatos del Parquet y una copia de día.

**El espacio.**

| Medida | Bytes |
|---|---|
| Libre en `/srv/kbot` al admitir | 92.802.715.648 |
| Estimación de la preparación | 1.685.904.992 |
| Estimación de la restauración por muestra | 11.369.171.907 |
| Estimación de la restauración completa de esa copia | 16.789.531.227 |
| **El clúster restaurado, medido** | **4.512.244.728** |
| Parquet cargado | 205.401.885 |
| Volcados | 382.369.853 |

**La limpieza,** comprobada a las 23:47 UTC:
- Vacíos: `aislado/`, `entrada/`, `/srv/kbot/ensayo` y, en la imagen, `subidas/`, `tomados/` y `resultados/`.
- `/run/kbot-ensayo` ya no existe.
- En `pedidos/` quedan solo el estado y el resultado privado del ensayo, y en `resultados/` el resultado ofrecido, de 6.892 bytes.

## Lo que podrá restaurar el propietario

La copia caliente de las 21:40, `caliente-20261203T214001Z`, es la primera hecha con el código nuevo:
- Su manifiesto lleva `formato_catalogo: 2`.
- Excluye 42 días sellados, del 19 oct al 29 nov, todos con su generación del archivo.
- Las de las 22:40 y las 23:40 también llevan el formato 2.

La anterior, `caliente-20261203T004138Z`, no lleva `formato_catalogo`. El paso 4 rechaza esas copias, como fija el diseño. `restaurar.ps1` toma siempre la más reciente.

El próximo ensayo mensual será el **5 dic a las 04:05 UTC**, según `systemctl list-timers`. El temporizador lo lanza el día 5 de cada mes, no 30 días después de la instalación.

## Observaciones

1. **El filtro del diario no mostraba nada.**
   - **Qué pasaba:** `07_restauracion.sh` y `04_verificar.sh` filtraban el diario por `_SYSTEMD_INVOCATION_ID`, que leían con `systemctl show -p InvocationID` después de que la unidad terminara.
   - **Medido para este informe:** `systemctl show` da vacío el `InvocationID` de `kbot-restaurar-ejecutar@sonda.service`, y no el de `kbot-ensayo.service`. systemd descarga una unidad inactiva que nada referencia (`CollectMode=`, en `systemd.unit(5)`), y con ella su `InvocationID`. La instancia de la sonda queda así; `kbot-ensayo.service` la referencia su temporizador.
   - **El efecto:** el filtro de la sonda no encontraba nada, y su línea faltó en las dos salidas. El del ensayo sí mostró su línea final en la de `07`.
   - **Las comprobaciones no cambian:** las dos usaban ya el código de salida.
   - **Corregido en esta rama:** las tres lecturas del diario, la de la sonda en `07` y en `04` y la del ensayo en `07`, usan ahora la propia unidad (`_SYSTEMD_UNIT=`) desde el segundo en que la arrancan (`--since "@$since"`). La del ensayo funcionaba, pero cambia igual para no depender de que algo referencie la unidad.
   - **Comprobado en el servidor,** con los mismos filtros sobre las ejecuciones del 3 dic: el de la sonda da su línea `OK`, y el del ensayo, su línea final con `parcial`.
   - **Una prueba en la CI** (`tests/ci/test_deploy_restore.py`) impide volver al filtro anterior.
2. **«Tarda minutos» era falso.** `07_restauracion.sh` anunciaba el primer ensayo con «it takes minutes», y tardó una hora. El texto dice ahora lo medido.
3. **La estimación por muestra, frente a lo medido.** Para el ensayo se estimaron 11,37 GB, y el clúster restaurado ocupó 4,51 GB, 2,5 veces menos. Es una sola medida y no cambia los factores de la estimación (12 veces el Parquet y 15 los volcados).
4. **La duración de la restauración integral no se deduce de aquí.**
   - Hace los mismos pasos y además carga los otros días, así que tardará más que el ensayo. Cuánto, lo medirá ella misma.
   - `restaurar.ps1` espera 3 horas por defecto. La guía (`docs/operacion/restauracion.md`) explica ahora cómo esperar más con `-EsperaMinutos`, y que el servidor termina aunque el PC deje de esperar.

## Lo que falta

- **La restauración integral con la clave del propietario** (F2-A11), con `tools/pc/restaurar.ps1` y la tarjeta SD de las claves. Solo su resultado `completa` demuestra F2-A11 y mide el RPO.
- **E4c-4b,** la elegibilidad, que necesita ese resultado.
