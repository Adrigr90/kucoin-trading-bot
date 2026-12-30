# Diccionario de comandos del servidor (etapa E4)

Cada comando que Claude ejecuta en el servidor por SSH (respuesta P-E4-1) aparece aquí con lo que hace, en orden de uso. El propietario puede ejecutar cualquiera de ellos por su cuenta; los que empiezan por `sudo` necesitan al administrador (`ubuntu`). **Ninguno pide ni guarda claves ni contraseñas.**

## Conexión desde el PC del propietario

| Comando (PowerShell) | Qué hace |
|---|---|
| `ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\kbot_admin" -C "kbot admin"` | Crea el par de claves del administrador. La frase de paso solo la conoce el propietario |
| `ssh-add "$env:USERPROFILE\.ssh\kbot_admin"` | Carga la clave en el agente de Windows hasta el siguiente reinicio: Claude puede conectarse sin ver la frase |
| `ssh ubuntu@<IP> 'comando'` | Ejecuta un comando en el servidor y vuelve. Es la forma en que Claude trabaja: un comando visible cada vez |
| `ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\kbot_sync" -C "kbot sync"` | La clave del usuario de sincronización del disco externo (E4c), distinta de la del administrador. Solo pasa a Claude la línea de `kbot_sync.pub` (`disco_externo.md`) |
| `ssh-add "$env:USERPROFILE\.ssh\kbot_sync"` | Carga esa clave en el agente de Windows hasta el siguiente reinicio, para que el guion del disco externo no pida la frase |
| `powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\pc\sincronizar.ps1 -Destino E:\kbot` | Desde la carpeta del repositorio: copia al disco externo lo nuevo del servidor, lo comprueba, deja los recibos y responde a los desafíos (E4c-3). La primera vez, con `-Inicializar`; con `-Completa`, comprueba también lo ya verificado. Sin el disco conectado se detiene sin escribir nada |

## E4a. Sistema

| Comando (en el servidor) | Qué hace |
|---|---|
| `sudo git clone --branch <etiqueta> https://github.com/Adrigr90/kucoin-trading-bot /opt/kbot` | Primera copia del repositorio en el servidor, ya en la etiqueta aprobada: `main` no tiene `deploy/` hasta que se integre E4 |
| `sudo bash /opt/kbot/deploy/install/01_sistema.sh /dev/sdb` | Endurece el sistema: comprueba y monta el volumen de datos de 110 GB (en esta instancia, `/dev/sdb`) en `/srv/kbot` (si no está conectado, se niega a seguir), paquetes de seguridad, usuarios de servicio sin shell, SSH solo con clave, `rpcbind` parado y enmascarado (la imagen lo trae escuchando en el puerto 111 y nada usa NFS), el cortafuegos de la imagen de Oracle (`iptables`) **sin cambiar sus reglas IPv4** (comprueba que siguen siendo las de la imagen y se detiene si no) e IPv6 cerrado, la guarda del servicio de metadatos como servicio propio (`kbot-metadata-guard`, cargado después del cortafuegos), `fail2ban`, actualizaciones de seguridad sin reinicio, bloqueo REST compartido y unidades de systemd. Se puede repetir |
| `sudo bash /opt/kbot/deploy/install/02_codigo.sh <etiqueta>` | Pone el código en la etiqueta aprobada, instala exactamente `uv.lock` con un `uv` 0.13.7 cuya descarga se comprueba contra `deploy/install/uv.sha256` (la huella que Claude verificó en el PC contra el archivo y el `.sha256` que publica la versión; una huella distinta aborta), sin verificar todavía las unidades (lo hace `04_verificar.sh`) |
| `sudo /opt/kbot/.venv/bin/python -m kbot.ops --report /opt/kbot/docs/operacion/comprobacion_<fecha>.md` | La comprobación automática de F2-A10: puertos, `sshd`, el cortafuegos (`iptables` e `ip6tables`), `fail2ban`, guarda de metadatos, actualizaciones, usuarios y PostgreSQL. Escribe el informe que se guarda en el repositorio |
| `sudo systemctl start kbot-netcheck@kbot_ingest` y `sudo journalctl -u kbot-netcheck@kbot_ingest` | B19 desde el contexto real de un servicio, con `IPAddressDeny=any`: el socket de PostgreSQL funciona para un usuario con rol (y se rechaza para `kbot_sync` o `kbot_restore`) y KuCoin es inalcanzable |
| `sudo systemctl start kbot-guardcheck@kbot_ingest` (y `@kbot_archive`, `@kbot_sync`, `@kbot_backup`, `@snap_daemon`) y `sudo journalctl -u kbot-guardcheck@kbot_ingest` | La guarda del servicio de metadatos (E4-D04) desde el contexto real de cada usuario y **sin ningún otro bloqueo**: solo la regla del núcleo puede rechazar la conexión. Se rechaza para todos salvo `root`, `snap_daemon`, el usuario con el que corre el agente de Oracle, y, desde E4c-2, `kbot_upload`, el de las subidas, que no tiene acceso a la base (`kbot_backup` se rechaza siempre) |
| `sudo ss -Htnp state all dst 169.254.169.254` | Quién está conectado al servicio de metadatos. Con la guarda activa, el agente de Oracle (`agent`, `updater` o `gomon`, que corren como `snap_daemon`) debe seguir apareciendo, y ningún proceso de `kbot` |
| `sudo systemctl status kbot-metadata-guard` y `sudo nft -j list table inet kbot_guard` | Estado de la guarda y la regla cargada |
| `sudo iptables -S` y `sudo ip6tables -S` | Muestran el cortafuegos: en IPv4, las reglas de la imagen (entrada nueva solo para SSH y las reglas propias de Oracle; la IP del propietario se limita en la lista de seguridad de Oracle, no aquí); en IPv6, todo cerrado. Si `fail2ban` ha bloqueado alguna dirección, aparece además su cadena `f2b-sshd` |
| `sudo iptables-restore < /etc/iptables/rules.v4`, `sudo ip6tables-restore < /etc/iptables/rules.v6` y `sudo systemctl restart fail2ban` | Recargan el cortafuegos desde sus archivos, **reemplazando** lo cargado. **Nunca `netfilter-persistent reload`**: la imagen lo configura para añadir en vez de reemplazar, y duplica las reglas (17 nov 2026) |
| *(en la consola web de Oracle, no en el servidor)* | **Cuando cambia la IP doméstica:** *Networking → Virtual cloud networks → `kbot-vcn` → Security Lists → la lista por defecto → Ingress Rules*, editar la regla de SSH y poner como origen `<IP nueva>/32` (`oracle_instancia.md` §4). Se puede hacer también desde el móvil. El servidor no guarda la IP, así que no hace falta entrar en él (decisión del propietario del 17 nov 2026) |
| `sudo systemctl status svc-ingest` | Estado del grabador |
| `sudo journalctl -u svc-ingest --since "1 hour ago"` | Registro del grabador de la última hora |
| `sudo journalctl -u svc-ingest -o cat --since today \| grep -E 'ws_disconnected\|task_ended\|stop_'` | Desconexiones y paradas del grabador de hoy, con su causa y la espera hasta el siguiente intento (desde la corrección del 18 nov 2026) |
| `sudo journalctl -u svc-ingest -o cat --since today \| grep ws_slow_pong` | Los pongs que tardaron más de 1 s: cuánto tardó KuCoin en enviarlos, cuánto desde entonces y cuántos mensajes llegaron antes |
| `systemctl show svc-ingest -p NRestarts` | Cuántas veces ha vuelto a arrancar systemd el grabador tras un fallo |
| `sudo -u postgres psql -d kbot -c "SELECT market, cause, count(DISTINCT start_at) FROM market.data_gaps WHERE start_at > now() - interval '1 day' GROUP BY 1, 2"` | Cortes de las últimas 24 h por mercado y causa (solo lectura) |
| `sudo systemctl enable --now kbot-archive-daily.timer svc-ingest` | Arranca el grabador y el archivo diario (al final de E4b, con PostgreSQL ya instalado) |
| `sudo -u kbot_archive /opt/kbot/.venv/bin/python -m kbot.archive check` | El estado del archivo diario (E4C3-33). Muestra la frescura (el último día archivado, como mucho de 5 días) y la completitud (ningún día sellado espera su generación más de 6 h); lo que falla sale en mayúsculas. También lo hace `04_verificar.sh` |
| `systemctl show -p Result kbot-archive-daily.service` y `sudo journalctl -u kbot-archive-daily -n 50` | Cómo terminó la última ejecución del archivo diario, y su registro: `NOT ARCHIVED` nombra cada día que no se pudo archivar y por qué |
| `sudo systemctl stop svc-ingest` | Para el grabador |
| `sudo reboot` | Reinicia el servidor. Solo lo decide el propietario (las actualizaciones nunca reinician solas) |

## E4b. PostgreSQL de producción

| Comando (en el servidor) | Qué hace |
|---|---|
| `sudo bash /opt/kbot/deploy/install/03_postgresql.sh` | Instala PostgreSQL 18 (PGDG, arm64), crea el clúster `18/main` con los datos en `/srv/kbot/postgresql`, aplica la configuración de producción (sin TCP, solo `peer`, sin mapa, `max_locks_per_transaction = 256`), los roles y la base de `sql/roles.sql` sentencia a sentencia (`kbot.ops.bootstrap`: lo que ya existe se salta, nada se borra) y las migraciones `0001 → 0003` como `kbot_owner`. Se puede repetir tras una interrupción en cualquier punto |
| `sudo bash /opt/kbot/deploy/install/04_verificar.sh` | **La verificación completa**, al final: unidades de systemd, endurecimiento (F2-A10), PostgreSQL contra 02 §9 y F1-A6 con los usuarios reales. Ejecuta todas aunque alguna falle y no cambia nada en el servidor |
| `sudo -u postgres /opt/kbot/.venv/bin/python -m kbot.ops.pgcheck --repo /opt/kbot` | Compara el clúster con 02 §9: huella de las funciones `SECURITY DEFINER`, atributos de los roles, ningún ajuste ligado a una base de datos, **privilegios efectivos, pertenencias y propietarios exactamente como la matriz**, `pg_hba` solo `local peer` sin mapa, `listen_addresses` vacío, bloqueos y la migración del código desplegado |
| `sudo bash /opt/kbot/deploy/install/f1a6_servidor.sh` | F1-A6 con los usuarios reales (punto 31): cada usuario de servicio conecta solo con su rol y ve su `statement_timeout`, los usuarios sin rol son rechazados, los propietarios no pueden entrar y nadie puede crear nada ni hacerse `kbot_owner`; un rechazo solo cuenta si PostgreSQL responde con el código `42501` |
| `sudo -u postgres psql -d kbot -c '\dt market.*'` | Mira las tablas del esquema de mercado |
| `sudo pg_lsclusters` | Estado del clúster |

## E4c. Copias

| Comando (en el servidor) | Qué hace |
|---|---|
| `sudo bash /opt/kbot/deploy/install/05_copias.sh` | Instala las claves públicas de las copias (nunca una privada), los directorios y las unidades; hace una primera copia de cada clase como comprobación y activa los temporizadores (cada hora en el minuto 40 y los domingos a las 03:40 UTC). Desde E4c-2, además: crea el usuario `kbot_upload`, pasa las copias al grupo que las sube, prepara `/srv/kbot/subidas` con su contador de peticiones, carga el guardián de metadatos que deja pasar a `kbot_upload`, lo comprueba desde cada usuario, y hace una primera subida al cubo como comprobación (necesita el cubo, el grupo dinámico y la política de `copias_object_storage.md`). No se lanza entre los minutos 40 y 50. Se puede repetir |
| `sudo systemctl start kbot-backup.service` | Hace ahora una copia (la de los días sellados que falten y la caliente) y aplica la retención |
| `sudo systemctl list-timers 'kbot-backup*' kbot-upload.timer` | Cuándo tocan las próximas copias y la próxima subida |
| `sudo journalctl -u kbot-backup -n 20` | Registro de las últimas copias |
| `sudo ls -l /srv/kbot/backups` | Las copias que hay en el servidor; cada una es un directorio con `volcado.age` (cifrado) y `manifiesto.json` |
| `sudo systemctl start kbot-upload.service` | Hace ahora un ciclo de subida al cubo (E4c-2): lista el cubo, sube lo que falta, lo relee y aplica la retención |
| `sudo journalctl -u kbot-upload -n 30` | Registro de las últimas subidas, con sus errores |
| `sudo cat /srv/kbot/subidas/estado.json` | El estado de las subidas: el último listado, las copias verificadas fuera, lo que ocupa el cubo, las peticiones de los últimos 32 días y la hora de la última subida completa (el RPO frente a la pérdida del servidor) |
| `sudo systemctl start kbot-guardcheck@kbot_upload` | Comprueba que `kbot_upload` llega a los metadatos de la instancia (y con `@kbot_backup`, que `kbot_backup` no) |
| `sudo systemctl start kbot-backup-previa.service` | La copia autocontenida previa a una actualización; `02_codigo.sh` la hace sola desde E4c-2 |
| `sudo bash /opt/kbot/deploy/install/06_externo.sh` | E4c-3, el disco externo: instala la clave pública de `kbot_sync` (nunca una privada; se detiene si el archivo no es exactamente una clave pública), le deja leer las copias y el archivo, monta su chroot de solo lectura con la carpeta de recibos de 256 MiB, activa su bloque de `sshd` solo si `sshd -t` acepta toda la configuración (si no, deja la anterior y no recarga nada), lo comprueba desde su propia identidad y arranca la verificación cada 15 minutos. Se puede repetir |
| `sudo systemctl start kbot-archive-externo.service` | Hace ahora una verificación del disco externo: publica el índice de generaciones, lee los recibos y las respuestas del PC e inserta `replicado_fuera` y `verificado_fuera` (nunca la elegibilidad) |
| `sudo journalctl -u kbot-archive-externo -n 30` | Registro de las últimas verificaciones, con lo rechazado y por qué |
| `sudo cat /srv/kbot/externo/privado/estado.json` | El estado de la verificación: por disco, la última visita, la última sincronización sin errores y el punto recuperable (el RPO de la copia externa); por generación y disco, el último recibo y el desafío pendiente |
| `sudo -u kbot_archive /opt/kbot/.venv/bin/python -m kbot.archive.externo retirar-disco <identificador>` | Retira un disco externo, con el permiso del propietario, para admitir otro (como mucho 2). Espera a que termine la verificación en curso |
| `python -m tools.simular_copias --subida-caliente-cada 6` | En el PC, no en el servidor: la simulación del presupuesto del cubo (120 días por defecto) |
| `sudo bash /opt/kbot/deploy/install/07_restauracion.sh` | E4c-4a, la restauración: prepara `/srv/kbot/restore`, `/srv/kbot/ensayo` y la imagen de 4 GiB de `restauracion/` del chroot, instala las unidades, comprueba lo que puede hacer cada usuario y el aislamiento de `kbot_restore` desde su propia unidad, y hace un primer ensayo. Se puede repetir |
| `sudo systemctl start kbot-ensayo.service` | Hace ahora el ensayo de la restauración, con claves de prueba y por muestra (normalmente lo hace el temporizador, el día 5 de cada mes a las 04:05 UTC). Termina bien solo si el resultado es `parcial`, lo esperado de una muestra |
| `sudo /opt/kbot/.venv/bin/python -m kbot.restore comprobar` | Comprueba que el último ensayo terminó `parcial` hace menos de 35 días (también lo hace `04_verificar.sh`) |
| `sudo ls /srv/kbot/restore/resultados` y `sudo cat /srv/kbot/restore/resultados/<id>.json` | Los resultados confirmados de cada restauración (`<id>` de un pedido del PC o `ensayo-…`): el estado, cada paso, cada día y los tiempos |
| `sudo journalctl -u kbot-restaurar -u 'kbot-restaurar-ejecutar@*' -u kbot-ensayo -n 50` | El registro de los pedidos, de las restauraciones y de los ensayos |
| `sudo systemctl start kbot-restaurar-ejecutar@sonda.service` | Comprueba desde la unidad real que `kbot_restore` no ve producción, no tiene red y solo lee sus entradas. Necesita antes `tomados/sonda/prueba`, como en `04_verificar.sh` |
| `powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\pc\restaurar.ps1 -Identidad F:\kbot_claves\age_principal.txt` | En el PC, con la tarjeta SD puesta: la restauración integral con la clave del propietario (`restauracion.md`) |

Las copias solo se descifran con las claves privadas del propietario, que nunca están en el servidor. El ensayo mensual usa claves de prueba que crea y borra él mismo.

## E4d. Operación y medición

| Comando | Qué hace |
|---|---|
| `sudo bash /opt/kbot/deploy/install/08_operacion.sh` | E4d: instala las unidades del consumo y de las métricas de Oracle, hace una muestra y una lectura, y activa sus temporizadores. Necesita antes el permiso de leer las métricas (`metricas_oracle.md`). Se puede repetir |
| `sudo /opt/kbot/.venv/bin/python -m kbot.ops.consumo resumen --desde 2026-12-05T00:00 --hasta 2026-12-06T00:00` | El consumo de un periodo (UTC), por servicio y de la máquina: la CPU media y máxima, la memoria máxima y su pico, y la presión. Lee `/var/log/kbot/consumo-AAAA-MM-DD.csv` |
| `sudo /opt/kbot/.venv/bin/python -m kbot.ops.consumo comprobar` | Comprueba que la última muestra del consumo tiene menos de 15 minutos y que no hay archivos de más de 35 días (también lo hace `04_verificar.sh`) |
| `sudo systemctl start kbot-metricas.service` y `sudo journalctl -u kbot-metricas -n 20` | Lee ahora las métricas de Oracle de los últimos 7 días (normalmente lo hace el temporizador, cada día a las 05:15 UTC), y su registro |
| `sudo cat /var/lib/kbot-metricas/$(date -u +%F).json` | La lectura de hoy: de cada métrica, los minutos, el percentil 95, la media, el mínimo y el máximo; y de la memoria, minuto a minuto, los buenos, los bajos, los sin dato y el tramo malo más largo |
| `sudo /opt/kbot/.venv/bin/python -m kbot.ops.metricas comprobar` | Comprueba que la última lectura tiene menos de 36 horas y que la memoria se mantuvo: al menos el 95 % de los minutos de los 7 días al 25 % o más, los minutos sin dato en contra, y ningún tramo malo de más de 6 horas (también lo hace `04_verificar.sh`) |
| `sudo systemd-run --wait --pipe --quiet -p DynamicUser=yes -p WorkingDirectory=/opt/kbot -p ProtectSystem=strict -p ProtectHome=yes -p PrivateTmp=yes -p NoNewPrivileges=yes -p "IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 fc00::/7 fe80::/10" /opt/kbot/.venv/bin/python -m tools.kucoin_latency` | La latencia de red a KuCoin desde el servidor: 100 conexiones TCP y saludos TLS a cada host, sin peticiones a la API. Tarda unos dos minutos |
| `uv run python -m tools.kucoin_latency` | La misma medida, en el PC, desde la carpeta del repositorio |

## F5-K2d. La cuenta simulada de Kraken

La instalación va por fases (02 §7.8.8 y §7.12.8), cada una detrás de la anterior. Cada fase se puede repetir: mira lo que hay y hace lo que falta. Todas exigen el código del mismo commit y paran en el primer fallo, diciendo cuál es.

| Comando (en el servidor) | Qué hace |
|---|---|
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh comprobar <tag> <tag anterior>` | No cambia nada. Comprueba que el código es el del tag aprobado y que existe el anterior (el del grabador en uso), la configuración, que la última copia caliente está verificada en el bucket y tiene menos de 13 horas, el espacio, que no hay ninguna copia ni archivo en marcha y la hora |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh base` | Para los temporizadores de Kraken (su grabador sigue, y lo de KuCoin no se toca), hace la copia previa, crea los roles nuevos, aplica las migraciones que faltan y pasa `pgcheck` |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh grabador` | Reinicia el grabador con el código nuevo, espera a ver lo que graba y vuelve a arrancar los temporizadores. Si no graba, lo devuelve solo al tag anterior. No se ejecuta entre las 23:00 y la 01:00 UTC |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh copias` | Hace una copia caliente de la base nueva y ensaya su restauración, con claves de prueba. Si el ensayo no termina bien, no hay cuenta |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh servicios` | Crea los usuarios `kbot_risk`, `kbot_broker`, `kbot_watchdog` y `kbot_strategy`, instala sus unidades sin arrancarlas y comprueba lo que cada uno puede y no puede hacer |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh cuenta` | Abre la cuenta `simulada-1` con 10 000 USD, **pausada**, y arranca los cuatro servicios. Si alguno no trabaja, para los cuatro; la cuenta sigue pausada y sin operaciones |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh entradas ['<explicación>']` | Dos horas después como pronto: quita la pausa de apertura. Con alguna alerta desde que se abrió la cuenta, la enseña y exige una explicación |
| `sudo bash /opt/kbot-kraken/deploy/install/12_simulado_kraken.sh identidades` | Vuelve a comprobar lo que cada usuario puede y no puede hacer (al final de la ventana de 72 h) |
| `systemctl status svc-risk-kraken svc-broker-kraken svc-watchdog-kraken svc-strategy-kraken` | El estado de los cuatro servicios |
| `sudo journalctl -u svc-risk-kraken -u svc-broker-kraken -u svc-watchdog-kraken -u svc-strategy-kraken --since "1 hour ago"` | Su registro de la última hora |

Lo que solo puede hacer el propietario va con una herramienta aparte. Antes de hacer nada enseña la cuenta y lo que va a pedir, y espera a que se escriba el nombre que indica:

| Comando (en el servidor, desde `/opt/kbot-kraken`) | Qué hace |
|---|---|
| `sudo -u postgres env KBOT_INSTANCIA=kraken .venv/bin/python -m kbot.propietario estado simulada-1` | Solo lee: el estado de la cuenta |
| `sudo -u postgres env KBOT_INSTANCIA=kraken .venv/bin/python -m kbot.propietario pausar simulada-1 --causa '<por qué>'` | Deja la cuenta sin entradas nuevas. Las posiciones abiertas se siguen vigilando y cerrando |
| `sudo -u postgres env KBOT_INSTANCIA=kraken .venv/bin/python -m kbot.propietario quitar-pausa simulada-1 --causa '<por qué>'` | Vuelve a permitir las entradas |

## Lo que nunca se ejecuta

- Nada que cree claves de API de Oracle, de KuCoin o de otro servicio.
- Nada que pase la cuenta de Oracle a pago ni cree recursos fuera de Always Free (D01).
- Nada que borre particiones de producción antes de la prueba integral de restauración (02 §3.9).
