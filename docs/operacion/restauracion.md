# Guía: la restauración integral con tu clave (E4c-4a)

Para el propietario. Estos pasos se hacen en el PC, en una ventana de PowerShell, con la **tarjeta SD de las claves** puesta. Demuestran que una copia real de la base, cifrada para tus claves, se puede descifrar con tu clave y restaurar entera (02 §13.1, punto 4, E4c-4a).

**Qué pasa:**
- El PC descarga la copia más reciente del servidor, la descifra con tu clave y la vuelve a subir, ya descifrada, a una carpeta del servidor que solo sirve para esto.
- El servidor la comprueba con su registro y la restaura en un **clúster aislado**: otra base de datos, sin red y sin acceso a la de producción.
- Al terminar lo borra todo, deja el resultado y el PC te lo enseña.

**Tu clave nunca sale del PC:** `age` la lee directamente de la SD. Al servidor solo llega lo descifrado, y se borra al terminar, también en el PC.

## Lo que necesitas

- **La tarjeta SD** con `age_principal.txt` (la creaste en E4c-1, `docs/operacion/copias_claves_age.md`).
- **`age` instalado en el PC.** Lo instalaste entonces con `winget`. Para comprobarlo: `age --version`.
- **La clave de `kbot_sync`** cargada en el agente de Windows, como para el disco externo (`docs/operacion/disco_externo.md`, paso 4.1).
- **Tiempo.** El guion espera el resultado hasta 3 horas, o lo que digas con `-EsperaMinutos`, por ejemplo `-EsperaMinutos 600` para 10 horas. Puedes cerrar la ventana antes: el servidor termina igual y el resultado queda allí.
  - El ensayo del 3 dic, por muestra, tardó **1 hora** y cargó 5 de los 41 días.
  - La completa hace lo mismo y además carga los otros días, así que tardará más. Cuánto, lo medirá esta primera vez.
  - Evita la mañana del día 5 de cada mes: el ensayo mensual empieza a las 04:05 UTC y tu restauración esperaría a que termine.

## Los pasos

1. Si has reiniciado el PC desde la última vez, carga la clave de `kbot_sync`:

   ```
   ssh-add "$env:USERPROFILE\.ssh\kbot_sync"
   ```

2. **Mete la tarjeta SD** y mira qué letra le da Windows (Explorador de archivos → **Este equipo**), por ejemplo `F:`.
3. Ve a la carpeta del repositorio:

   ```
   cd "$env:USERPROFILE\Desktop\KuCoin_Trading_Bot\kucoin-trading-bot"
   ```

4. Ejecuta el guion, cambiando `F:` por la letra de la SD:

   ```
   powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\pc\restaurar.ps1 -Identidad F:\kbot_claves\age_principal.txt
   ```

5. Espera al resumen final. Mientras tanto verás «Esperando el resultado… N min».
6. **Saca la SD** y guárdala donde estaba.
7. **Pásame el resumen** del final.

Si `age` no está en el `PATH`, añade su ruta: `-Age C:\ruta\age.exe -AgeKeygen C:\ruta\age-keygen.exe`.

## Qué dice el resumen

| Línea | Qué significa |
|---|---|
| `Había restos de una restauración anterior cortada…: borrados` | Una vez anterior se cortó y dejó copias en claro en el PC. El guion las borra antes de empezar |
| `AVISO: falta la copia de día … solo podrá ser parcial` | Al servidor le falta una pieza que necesita una restauración completa. Sigue, pero solo podrá ser parcial |
| `Borrado del PC todo lo que estaba en claro` | Lo descifrado ya no está en tu PC. Sale siempre, también si algo falla |
| `Resultado: completa` | **La restauración integral está demostrada**: todo restaurado y comprobado paso a paso |
| `Resultado: parcial` | Tu clave funciona y los días cargados están bien, pero no se pudo cargar todo. **No cuenta como integral**: avísame |
| `Resultado: fallida`, `rechazada` o `cortada` | No salió bien. Debajo dice en qué paso. Avísame |
| `Antigüedad de la copia al empezar` | Los datos que se habrían perdido si la base hubiera fallado justo al empezar |
| `Tiempo total de recuperación` | Desde que empezaste hasta que el servidor confirmó, con la espera si la hubo. El objetivo es de 2 a 4 horas |
| `Días cargado: N` | Cuántos días sellados se restauraron y comprobaron |
| `Días retirado: N` | Días de más de 90 días que ya salieron de la base del servidor y están solo en su archivo Parquet (desde E4c-4b). Es normal: la copia ya no los lleva |

## Cada cuánto (desde E4c-4b)

Solo una restauración integral `completa` permite al servidor dejar de copiar los días antiguos y borrar las copias que ya no hacen falta. Sin ella, la base y el cubo siguen creciendo. Por eso, cuando ejecutas `sincronizar.ps1` con el disco externo, el guion te dice la fecha de la última integral completa, y te avisa si no hay ninguna o si han pasado más de 30 días:

`AVISO: la última restauración integral completa terminó hace N días: haz una restauración integral con la SD`

Cuando lo veas, repite estos pasos con la SD. No hace falta hacerlo ese mismo día: esperar no pierde datos, solo hace que las copias ocupen más.

## El ensayo mensual (no tienes que hacer nada)

El día 5 de cada mes, a las 04:05 UTC, el servidor hace solo un **ensayo**:
- crea dos claves de prueba que solo existen durante el ensayo;
- hace una copia nueva cifrada solo para ellas;
- la restaura por muestra en el clúster aislado;
- y lo borra todo.

**No toca tus claves ni tus copias.** Comprueba cada mes que todo el camino funciona con el código instalado. Su resultado normal es `parcial`, porque es por muestra. Si un ensayo falla, sale en la comprobación del servidor y te aviso.

## Lo que no se hace nunca

- Copiar `age_principal.txt` fuera de la SD: ni al PC, ni al pen drive, ni a ningún sitio.
- Subir tu clave privada a ningún sitio, ni pasármela por un mensaje. Al servidor solo va la parte pública, que el guion calcula.
- Ejecutar el guion con una clave que no sea la tuya. Si alguna vez quieres probar la de recuperación, es lo mismo con `-Identidad F:\kbot_claves\age_recuperacion.txt`, y el resultado dice cuál se usó.

## Si se pierde el servidor entero (procedimiento de desastre, sin probar)

Esto **no se ha ensayado**. Es el plan para un servidor nuevo, y lo hago yo con tu ayuda para lo físico y las claves:

1. Una instancia nueva de Oracle, instalada con los guiones `01` a `04` en la versión aprobada.
2. Las copias desde el cubo de Oracle (`copias/`) o desde el disco externo (`E:\kbot\copias`):
   - la copia caliente completa más reciente;
   - las copias de día que fija;
   - la última de objetos globales. Tiene que ser posterior a la instalación de la versión con la que se hizo la copia caliente, porque esa versión puede traer roles nuevos. Si es anterior, el paso 1 lo dice y para (E4C4-31). Una copia caliente de una versión anterior se restaura con los roles y permisos de su versión, que el repositorio guarda en `sql/historico/`.

   El archivo de Parquet viene del disco externo (`E:\kbot\archivo`).
3. Sin el servidor no hay registro. Cada copia se comprueba con su manifiesto, que lleva el mismo SHA-256 en claro que tenía el registro, y con el SHA-256 cifrado del cubo o del disco.
4. Tú descifras en el PC con la SD, como en esta guía, y el servidor nuevo restaura por fases con las mismas comprobaciones, esta vez en la base de producción.

Lo que se perdería: lo posterior a la copia más reciente que haya en el cubo o en el disco.
