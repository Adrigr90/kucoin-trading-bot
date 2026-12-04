# Guía: las métricas de Oracle y su alarma (E4d)

Para el propietario. Son dos pasos en la consola de Oracle, **una sola vez**, que se hacen antes de instalar E4d (02 §13.1, punto 5).

**Para qué sirven:**
- Oracle puede recuperar una instancia gratuita que considere inactiva: si durante 7 días la CPU, la red y la memoria están las tres por debajo del 20 % (B30).
- **El servidor leerá cada día las métricas que ve Oracle** de los últimos 7 días, minuto a minuto, y su comprobación avisa si la memoria no se mantuvo al menos al 25 %. Un minuto sin dato cuenta en contra, así que también ve si el servidor estuvo parado. Para eso necesita un permiso de solo lectura, que es el paso 1.
- **La alarma** te escribe un correo si la memoria baja del 25 % durante una hora seguida. Es el paso 2. **No avisa si el servidor se para**: entonces no hay datos, y la falta de datos no es un valor bajo.

Nada de esto cuesta dinero: las lecturas y los correos están dentro de lo gratuito de Oracle.

## 1. El permiso de leer las métricas

1. Menú ☰ → **Identity & Security** (identidad y seguridad) → **Policies** (políticas). Como en la guía de las copias, la entrada buena es la del bloque **Identity**, justo debajo de **Domains**.
2. En **Compartment** (compartimento), el raíz.
3. Pulsa **Create Policy** (crear política) y rellena:
   - **Name** (nombre): `kbot-metricas`;
   - **Description** (descripción): `El servidor del bot lee sus métricas`;
   - **Compartment**: el raíz.
4. Activa **Show manual editor** (editor manual). Según la versión de la consola, se llama **Customize (Advanced)** o **Advanced**. Pega esta línea tal cual:

   ```
   Allow dynamic-group 'Default'/'kbot-servidor' to read metrics in tenancy where target.metrics.namespace='oci_computeagent'
   ```

   **Qué significa:** el servidor puede leer las métricas de las instancias de Compute, y nada más. No puede cambiar nada, ni leer otras métricas.
5. Pulsa **Create** (crear). Si la consola da un error de sintaxis, no cambies nada por tu cuenta: hazme una captura y lo revisamos.

## 2. La alarma por correo

1. Menú ☰ → **Observability & Management** (observabilidad y gestión) → **Monitoring** → **Alarm Definitions** (definiciones de alarmas).
2. Pulsa **Create Alarm** (crear alarma) y rellena:
   - **Alarm name** (nombre): `kbot-memoria-baja`;
   - **Alarm severity** (gravedad): **Critical** (crítica);
   - **Alarm body** (texto): `La memoria del servidor del bot está por debajo del 25 %. Avisa a Claude.`
3. En **Metric description** (la métrica):
   - **Compartment**: el raíz;
   - **Metric namespace** (espacio de la métrica): `oci_computeagent`;
   - **Metric name** (métrica): `MemoryUtilization`;
   - **Interval** (intervalo): `1h`;
   - **Statistic** (estadística): **Mean** (media).
4. En **Trigger rule** (regla de disparo):
   - **Operator** (operador): **less than** (menor que);
   - **Value** (valor): `25`;
   - **Trigger delay minutes** (retraso): `60`, el máximo que admite una alarma.
5. En **Define alarm notifications** (avisos), **Destination service**: **Notifications**. Pulsa **Create a topic** (crear un tema):
   - **Topic name** (nombre del tema): `kbot-avisos`;
   - **Subscription protocol** (protocolo): **Email** (correo);
   - **Subscription email** (correo): el tuyo.
6. Pulsa **Save alarm** (guardar la alarma).
7. **Te llegará un correo de Oracle para confirmar la suscripción.** Abre el enlace del correo: sin confirmarla, la alarma no te escribe.

## Cuando termines

Dime que están hechos los dos pasos. Yo instalo E4d, y la primera lectura dirá si el permiso funciona: si falta, la instalación se para y lo dice.

**Lo que no hace falta:** mirar las métricas en la consola. Las lee el servidor cada día, y si algo baja de lo debido te aviso.
