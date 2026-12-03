<#
.SYNOPSIS
    Restaura en el servidor de kbot la copia más reciente, descifrada con tu clave, en un
    clúster aislado, y espera el resultado (02 §13.1, punto 4, E4c-4a).

.DESCRIPTION
    Lo ejecuta el propietario con la tarjeta SD de las claves puesta en el PC. Entra por SFTP
    como kbot_sync, con la misma clave y el mismo known_hosts que sincronizar.ps1.

    1. Comprueba la clave y borra lo que hubiera quedado en claro de una ejecución anterior
       cortada. Solo trabaja en su propia carpeta, kbot-restauracion, dentro de -Carpeta (la
       carpeta temporal de Windows si no se indica), y solo la borra si lleva su marca. Si
       -Carpeta contiene la clave, o si ya hay una kbot-restauracion sin su marca, se detiene
       sin tocar nada.
    2. Elige en copias/ la copia caliente más reciente, la de objetos globales más reciente,
       las copias de día de los días excluidos sin generación (sin ellas solo cabe una
       restauración parcial) y la del día excluido más reciente. Cada copia de día tiene que
       ser exactamente la que fija la copia caliente.
    3. Las descarga y comprueba el SHA-256 cifrado de cada una con el registro.
    4. Las descifra con age, leyendo la clave directamente de la SD: la clave nunca se copia
       ni sale del PC.
    5. Comprueba el SHA-256 en claro con su manifiesto.
    6. Las sube a restauracion/subidas/<id>.parcial/ con el pedido, y publica el pedido de una
       vez, cambiando el nombre de esa carpeta a restauracion/subidas/<id>/.
    7. Borra del PC lo que estaba en claro, también si algo falla.
    8. Espera el resultado hasta 3 horas. Si cierras la ventana antes, el servidor termina igual.

    Funciona con Windows PowerShell 5.1 y con PowerShell 7, sin módulos externos. Se guarda en
    UTF-8 con BOM, como sincronizar.ps1.

.EXAMPLE
    .\restaurar.ps1 -Identidad F:\clave_principal.txt
    .\restaurar.ps1 -Identidad F:\clave_principal.txt -Age C:\age\age.exe -AgeKeygen C:\age\age-keygen.exe
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Identidad,
    [string]$Clave = (Join-Path (Join-Path $HOME '.ssh') 'kbot_sync'),
    [string]$Servidor = '92.5.8.202',
    [int]$Puerto = 22,
    [string]$Usuario = 'kbot_sync',
    [string]$KnownHosts = '',
    [string]$Sftp = 'sftp',
    [string]$SftpWindows = '',
    [string]$Age = 'age',
    [string]$AgeKeygen = 'age-keygen',
    [string]$Carpeta = '',
    [int]$EsperaMinutos = 180,
    [int]$IntervaloSegundos = 30
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

# The sftp (E4C3-35), as in sincronizar.ps1: the one given with -Sftp; otherwise OpenSSH of
# Windows when it exists, which talks to the agent of Windows; otherwise the PATH.
if (-not $PSBoundParameters.ContainsKey('SftpWindows') -and $env:SystemRoot) {
    $SftpWindows = Join-Path $env:SystemRoot 'System32\OpenSSH\sftp.exe'
}
if (-not $PSBoundParameters.ContainsKey('Sftp') -and $SftpWindows -and (Test-Path -LiteralPath $SftpWindows -PathType Leaf)) {
    $Sftp = $SftpWindows
}
# The work folder of the plain files on the PC (E4C4-04 and E4C4-12): always a subfolder of
# the script's own, kbot-restauracion, inside -Carpeta (the temporary folder of Windows by
# default), with a mark the script writes when it makes it. Only a folder with that mark is
# ever removed; -Carpeta itself, and anything else in it, never.
if (-not $Carpeta) { $Carpeta = [System.IO.Path]::GetTempPath() }
$Trabajo = Join-Path $Carpeta 'kbot-restauracion'
$MarcaTrabajo = '.kbot-restauracion'

$Utf8 = New-Object System.Text.UTF8Encoding($false)
$Inv = [Globalization.CultureInfo]::InvariantCulture
$Avisos = New-Object System.Collections.Generic.List[string]
$Horas = [ordered]@{}

function Get-Stamp {
    return [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'+00:00'", $Inv)
}
$Horas['inicio'] = Get-Stamp
$EmpiezaPc = [DateTime]::UtcNow

function Add-Aviso([string]$Text) {
    # Shown at once, and again in the summary: a wait cut short must not hide it.
    Write-Host "AVISO: $Text"
    $Avisos.Add($Text)
}

function Read-Json([string]$Path) {
    return ([System.IO.File]::ReadAllText($Path, $Utf8) | ConvertFrom-Json)
}

function Has-Property($Object, [string]$Name) {
    # By the indexer: under StrictMode, '.Name' of an object without properties fails.
    return ($null -ne $Object) -and ($null -ne $Object.PSObject.Properties[$Name])
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

function Invoke-Native([string]$Program, [string[]]$Arguments) {
    # Windows PowerShell 5.1 turns any line of a native program on stderr into a terminating
    # error under 'Stop': only the exit code decides here.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Program @Arguments 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    return @{ codigo = $code; salida = (($output | ForEach-Object { "$_" }) -join "`n").Trim() }
}

function Invoke-Sftp([string[]]$Commands, [switch]$Listing) {
    $batch = Join-Path ([System.IO.Path]::GetTempPath()) ('kbot-lote-' + [guid]::NewGuid().ToString('N') + '.txt')
    [System.IO.File]::WriteAllText($batch, (($Commands -join "`n") + "`n"), $Utf8)
    $arguments = @('-b', $batch, '-i', $Clave, '-P', "$Puerto",
        '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes')
    if ($KnownHosts) { $arguments += @('-o', "UserKnownHostsFile=$KnownHosts") }
    $arguments += "$Usuario@$Servidor"
    try {
        $done = Invoke-Native $Sftp $arguments
    } finally {
        Remove-Item -LiteralPath $batch -Force -ErrorAction SilentlyContinue
    }
    if ($done.codigo -ne 0) { throw "sftp falló (código $($done.codigo)): $($done.salida)" }
    if ($Listing) {
        return @($done.salida -split "`n" | Where-Object { $_ -notmatch '^sftp>' -and $_.Trim() -ne '' } |
            ForEach-Object { ($_.Trim() -split '/')[-1] } | Where-Object { $_ -match '^[A-Za-z0-9._~-]+$' })
    }
}

function Quote([string]$Path) { return '"' + $Path.Replace('\', '/') + '"' }

function Read-Register([string]$Path) {
    # Every entry by the name of its copy: a day copy made again has two.
    $entries = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $entries }
    foreach ($line in [System.IO.File]::ReadAllLines($Path, $Utf8)) {
        if ($line.Trim() -eq '') { continue }
        try { $entry = $line | ConvertFrom-Json } catch { continue }
        if (-not (Has-Property $entry 'copia')) { continue }
        if (-not $entries.ContainsKey($entry.copia)) { $entries[$entry.copia] = New-Object System.Collections.Generic.List[object] }
        $entries[$entry.copia].Add($entry)
    }
    return $entries
}

function Test-Dentro([string]$Path, [string]$Folder) {
    # Whether $Path is $Folder or anything inside it, by full paths. Without telling apart
    # upper and lower case: on doubt, it refuses more, never less.
    $full = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $base = [System.IO.Path]::GetFullPath($Folder).TrimEnd('\', '/')
    return $full.Equals($base, [StringComparison]::OrdinalIgnoreCase) -or
        $full.StartsWith($base + [System.IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -or
        $full.StartsWith($base + '/', [StringComparison]::OrdinalIgnoreCase)
}

function Test-Nuestra([string]$Folder) {
    # A folder of this script: a real folder (not a link) with the mark the script wrote.
    $item = Get-Item -LiteralPath $Folder -Force
    $link = ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
    return $item.PSIsContainer -and -not $link -and (Test-Path -LiteralPath (Join-Path $Folder $MarcaTrabajo) -PathType Leaf)
}

# --- 1. the key on the SD, and what a cut run left in plain --------------------------------------
# Nothing is removed before the key and the folders are checked (E4C4-12).
if (-not (Test-Path -LiteralPath $Identidad -PathType Leaf)) {
    throw "No encuentro la clave $Identidad. ¿Está puesta la tarjeta SD?"
}
if (Test-Dentro $Identidad $Carpeta) {
    throw "La carpeta de trabajo ($Carpeta) contiene la clave. Usa otra -Carpeta, fuera de la tarjeta SD: no toco nada."
}
if (Test-Path -LiteralPath $Trabajo) {
    if (-not (Test-Nuestra $Trabajo)) {
        throw "$Trabajo ya existe y no es de este guion (le falta su marca $MarcaTrabajo): no lo toco. Usa otra -Carpeta."
    }
    Remove-Item -LiteralPath $Trabajo -Recurse -Force
    Write-Host "Había restos de una restauración anterior cortada en $Trabajo, con copias en claro: borrados."
}
$leida = Invoke-Native $AgeKeygen @('-y', $Identidad)
$Publica = $leida.salida
if ($leida.codigo -ne 0 -or $Publica -notmatch '^age1[0-9a-z]{58}$') {
    throw "age-keygen no pudo leer la clave ${Identidad}: $Publica"
}

$bytesId = New-Object byte[] 4
[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytesId)
$Pedido = [DateTime]::UtcNow.ToString("yyyyMMdd'T'HHmmss'Z'", $Inv) + '-' + (($bytesId | ForEach-Object { $_.ToString('x2') }) -join '')
$Remota = "restauracion/subidas/$Pedido"
$CopiasDia = New-Object System.Collections.Generic.List[string]

New-Item -ItemType Directory -Path $Trabajo -Force | Out-Null
[System.IO.File]::WriteAllText((Join-Path $Trabajo $MarcaTrabajo), "kbot restaurar.ps1`n", $Utf8)
try {
    # --- 2. which copies --------------------------------------------------------------------------
    $meta = Join-Path $Trabajo 'meta'
    $cifradas = Join-Path $Trabajo 'cifradas'
    $subir = Join-Path $Trabajo 'subir'
    foreach ($d in @($meta, $cifradas, $subir)) { New-Item -ItemType Directory -Path $d | Out-Null }
    Invoke-Sftp @(
        "get copias/registro.jsonl $(Quote $meta)/registro.jsonl",
        "get copias/globales/registro.jsonl $(Quote $meta)/registro_globales.jsonl"
    )
    $registro = Read-Register (Join-Path $meta 'registro.jsonl')
    $registroGlobales = Read-Register (Join-Path $meta 'registro_globales.jsonl')
    $listaCopias = @(Invoke-Sftp @('ls -1 copias') -Listing)
    $listaGlobales = @(Invoke-Sftp @('ls -1 copias/globales') -Listing)
    $calientes = @($listaCopias | Where-Object { $_ -like 'caliente-*' -and $registro.ContainsKey($_) } | Sort-Object)
    if ($calientes.Count -eq 0) { throw 'El servidor no tiene ninguna copia caliente registrada.' }
    $globalesTodas = @($listaGlobales | Where-Object { $_ -like 'globales-*' -and $registroGlobales.ContainsKey($_) } | Sort-Object)
    if ($globalesTodas.Count -eq 0) { throw 'El servidor no tiene ninguna copia de los objetos globales registrada.' }
    $Caliente = $calientes[-1]
    $Globales = $globalesTodas[-1]

    # Each copy to download: its remote folder, its name and the entry of the register.
    $elegidas = New-Object System.Collections.Generic.List[object]
    $elegidas.Add(@('copias', $Caliente, $registro[$Caliente][-1]))
    $elegidas.Add(@('copias/globales', $Globales, $registroGlobales[$Globales][-1]))

    # The manifest of the hot copy first: it says which day copies the restore needs.
    $manifiestoCaliente = Join-Path $cifradas "$Caliente.manifiesto.json"
    Invoke-Sftp @("get copias/$Caliente/manifiesto.json $(Quote $manifiestoCaliente)")
    if ((Get-Sha256 $manifiestoCaliente) -ne $registro[$Caliente][-1].sha256_manifiesto) {
        throw "El manifiesto de $Caliente no es el registrado."
    }
    $manifiesto = Read-Json $manifiestoCaliente
    $excluidos = @()
    if (Has-Property $manifiesto 'dias_excluidos') { $excluidos = @($manifiesto.dias_excluidos | Sort-Object { $_.dia }) }
    $Parcial = $false
    for ($i = 0; $i -lt $excluidos.Count; $i++) {
        $e = $excluidos[$i]
        $sinGeneracion = -not ((Has-Property $e 'generacion') -and $e.generacion)
        $masReciente = ($i -eq $excluidos.Count - 1)
        if (-not ($sinGeneracion -or $masReciente)) { continue }
        $fijada = $e.copia_de_dia
        $nombre = [string]$fijada.copia
        $entrada = $null
        if ($registro.ContainsKey($nombre) -and ($listaCopias -contains $nombre)) {
            $entrada = @($registro[$nombre] | Where-Object {
                    $_.sha256_cifrado -eq $fijada.sha256 -and $_.sha256_manifiesto -eq $fijada.sha256_manifiesto })
        }
        if ($null -eq $entrada -or $entrada.Count -eq 0) {
            if ($sinGeneracion) {
                $Parcial = $true
                Add-Aviso ("falta la copia de día $nombre que fija la copia caliente, y su día no tiene generación: la restauración solo podrá ser parcial")
            } else {
                Add-Aviso ("no está la copia de día $nombre que fija la copia caliente: ese día vendrá de su Parquet")
            }
            continue
        }
        $elegidas.Add(@('copias', $nombre, $entrada[-1]))
        $CopiasDia.Add($nombre)
    }

    # --- 3. download, and the encrypted SHA-256 of each file with the register -------------------
    $comandos = @()
    foreach ($c in $elegidas) {
        $folder, $nombre, $entrada = $c
        $comandos += "get -p $folder/$nombre/volcado.age $(Quote (Join-Path $cifradas "$nombre.age"))"
        if ($nombre -ne $Caliente) {
            $comandos += "get -p $folder/$nombre/manifiesto.json $(Quote (Join-Path $cifradas "$nombre.manifiesto.json"))"
        }
    }
    Write-Host "Descargando $($elegidas.Count) copias cifradas..."
    Invoke-Sftp $comandos
    foreach ($c in $elegidas) {
        $folder, $nombre, $entrada = $c
        if ((Get-Sha256 (Join-Path $cifradas "$nombre.age")) -ne $entrada.sha256_cifrado) {
            throw "La copia cifrada $nombre no coincide con su SHA-256: no se usa."
        }
        if ((Get-Sha256 (Join-Path $cifradas "$nombre.manifiesto.json")) -ne $entrada.sha256_manifiesto) {
            throw "El manifiesto de $nombre no es el registrado."
        }
    }
    $Horas['descargado'] = Get-Stamp

    # --- 4 and 5. decrypt with the key of the SD, and the plain SHA-256 with the manifest ---------
    Write-Host 'Descifrando con tu clave...'
    $archivos = [ordered]@{}
    foreach ($c in $elegidas) {
        $folder, $nombre, $entrada = $c
        $claro = Join-Path $subir "$nombre.volcado"
        $hecho = Invoke-Native $Age @('--decrypt', '-i', $Identidad, '-o', $claro, (Join-Path $cifradas "$nombre.age"))
        if ($hecho.codigo -ne 0) { throw "age no pudo descifrar ${nombre}: $($hecho.salida)" }
        $suyo = Read-Json (Join-Path $cifradas "$nombre.manifiesto.json")
        $sha = Get-Sha256 $claro
        if ($sha -ne $suyo.volcado.sha256_claro) { throw "$nombre descifrada no coincide con su manifiesto." }
        Copy-Item -LiteralPath (Join-Path $cifradas "$nombre.manifiesto.json") -Destination (Join-Path $subir "$nombre.manifiesto.json")
        Remove-Item -LiteralPath (Join-Path $cifradas "$nombre.age") -Force
        $archivos["$nombre.volcado"] = $sha
        $archivos["$nombre.manifiesto.json"] = Get-Sha256 (Join-Path $subir "$nombre.manifiesto.json")
    }
    $Horas['descifrado'] = Get-Stamp

    # --- 6. upload, then publish the request at once ------------------------------------------
    $Horas['subida'] = Get-Stamp
    $pedidoJson = [ordered]@{
        formato       = 'kbot-pedido-1'
        id            = $Pedido
        caliente      = $Caliente
        globales      = $Globales
        copias_de_dia = $CopiasDia.ToArray()
        archivos      = [pscustomobject]$archivos
        identidad     = $Publica
        horas         = [pscustomobject]$Horas
    }
    $local = Join-Path $subir 'pedido.json'
    [System.IO.File]::WriteAllText($local, (ConvertTo-Json $pedidoJson -Depth 4), $Utf8)
    $comandos = @("mkdir $Remota.parcial")
    foreach ($nombre in $archivos.Keys) { $comandos += "put $(Quote (Join-Path $subir $nombre)) $Remota.parcial/$nombre" }
    $comandos += "put $(Quote $local) $Remota.parcial/pedido.json"
    $comandos += "rename $Remota.parcial $Remota"
    Write-Host "Subiendo el pedido $Pedido..."
    Invoke-Sftp $comandos
} finally {
    # --- 7. nothing in plain stays on the PC, whatever happened -------------------------------------
    # Only the work folder, and only while it carries the mark of this script (E4C4-12).
    if ((Test-Path -LiteralPath $Trabajo) -and (Test-Nuestra $Trabajo)) {
        Remove-Item -LiteralPath $Trabajo -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $Trabajo) {
        Write-Host "AVISO: no pude borrar $Trabajo; bórrala a mano, tiene copias en claro."
    } else {
        Write-Host 'Borrado del PC todo lo que estaba en claro.'
    }
}

# --- 8. wait for the result --------------------------------------------------------------------
Write-Host "Pedido publicado. El servidor lo restaura en un clúster aislado; puede tardar hasta 3 horas."
Write-Host 'Si cierras esta ventana, el servidor termina igual y deja el resultado en restauracion/resultados/.'
$archivoResultado = Join-Path ([System.IO.Path]::GetTempPath()) "kbot-resultado-$Pedido.json"
$limite = [DateTime]::UtcNow.AddMinutes($EsperaMinutos)
while ($true) {
    Invoke-Sftp @("-get restauracion/resultados/$Pedido.json $(Quote $archivoResultado)")
    if (Test-Path -LiteralPath $archivoResultado) { break }
    if ([DateTime]::UtcNow -gt $limite) {
        Write-Host "ERROR: sin resultado tras $EsperaMinutos minutos. El servidor sigue; vuelve a mirar más tarde o avisa a Claude."
        exit 1
    }
    Write-Host ("Esperando el resultado... {0:N0} min" -f ([DateTime]::UtcNow - $EmpiezaPc).TotalMinutes)
    Start-Sleep -Seconds $IntervaloSegundos
}
$resultado = Read-Json $archivoResultado
Remove-Item -LiteralPath $archivoResultado -Force

$estadoFinal = [string]$resultado.estado
Write-Host "== kbot: restauración $Pedido"
Write-Host "Resultado: $estadoFinal"
if ((Has-Property $resultado 'copia') -and (Has-Property $resultado.copia 'nombre')) {
    Write-Host "Copia restaurada: $($resultado.copia.nombre)"
    if ((Has-Property $resultado.copia 'instantanea') -and $resultado.copia.instantanea) {
        # PowerShell 7 already turns an ISO date of a JSON into a DateTime; 5.1 leaves the text.
        $valor = $resultado.copia.instantanea
        if ($valor -is [DateTime]) {
            $instantanea = $valor.ToUniversalTime()
        } else {
            $instantanea = [DateTime]::Parse([string]$valor, $Inv, [Globalization.DateTimeStyles]::AdjustToUniversal)
        }
        $edad = $EmpiezaPc - $instantanea
        Write-Host ("Antigüedad de la copia al empezar: {0:N0} h {1} min (los datos que se habrían perdido)." -f [math]::Floor($edad.TotalHours), $edad.Minutes)
    }
}
if ((Has-Property $resultado 'tiempos') -and (Has-Property $resultado.tiempos 'total_segundos')) {
    $total = [TimeSpan]::FromSeconds([double]$resultado.tiempos.total_segundos)
    Write-Host ("Tiempo total de recuperación: {0:N0} h {1} min." -f [math]::Floor($total.TotalHours), $total.Minutes)
}
if (Has-Property $resultado 'dias') {
    $cuenta = @{}
    foreach ($p in $resultado.dias.PSObject.Properties) {
        $estadoDia = [string]$p.Value.estado
        if (-not $cuenta.ContainsKey($estadoDia)) { $cuenta[$estadoDia] = 0 }
        $cuenta[$estadoDia] += 1
    }
    foreach ($k in ($cuenta.Keys | Sort-Object)) { Write-Host "Días ${k}: $($cuenta[$k])" }
}
if ((Has-Property $resultado 'error') -and $resultado.error) {
    Write-Host "Error en el paso $($resultado.error.paso): $($resultado.error.mensaje)"
}
foreach ($a in $Avisos) { Write-Host "AVISO: $a" }
switch ($estadoFinal) {
    'completa' { Write-Host 'Restauración integral completa: queda demostrada.'; exit 0 }
    'parcial' { Write-Host 'Restauración parcial: demuestra tu clave y los días cargados, pero no la integral. Avisa a Claude.'; exit 2 }
    default { Write-Host 'La restauración no salió bien. Avisa a Claude.'; exit 1 }
}
