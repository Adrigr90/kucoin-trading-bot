<#
.SYNOPSIS
    Copia al disco externo las copias y el archivo del servidor de kbot, comprueba cada
    archivo y responde a los desafíos del servidor (02 §13.1, punto 4, E4c-3).

.DESCRIPTION
    Lo ejecuta el propietario cuando quiere, con el disco conectado, al menos una vez por
    semana. Entra por SFTP como kbot_sync con su propia clave; el PC no tiene ninguna
    credencial de Oracle y el servidor ninguna del PC.

    Funciona con Windows PowerShell 5.1 y con PowerShell 7, sin módulos externos. Se guarda
    en UTF-8 con BOM, porque PowerShell 5.1 lee un guion sin BOM con la página de códigos de
    Windows y estropea los acentos de sus mensajes (E4C3-34).

    Sin -Sftp, usa el sftp de OpenSSH de Windows si existe (-SftpWindows), que habla con el
    agente de Windows donde está cargada la clave; el de Git, si va delante en el PATH, no
    puede usarla (E4C3-35).

.EXAMPLE
    .\sincronizar.ps1 -Destino E:\kbot -Inicializar     # la primera vez, con un disco vacío
    .\sincronizar.ps1 -Destino E:\kbot                  # las siguientes
    .\sincronizar.ps1 -Destino E:\kbot -Completa        # comprueba también lo ya verificado
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Destino,
    [string]$Clave = (Join-Path (Join-Path $HOME '.ssh') 'kbot_sync'),
    [string]$Servidor = '92.5.8.202',
    [int]$Puerto = 22,
    [string]$Usuario = 'kbot_sync',
    [string]$KnownHosts = '',
    [string]$Sftp = 'sftp',
    [string]$SftpWindows = '',
    [switch]$Inicializar,
    [switch]$Completa
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

# The sftp (E4C3-35): the one given with -Sftp; otherwise OpenSSH of Windows when it exists,
# which talks to the agent of Windows; otherwise whatever the PATH finds.
if (-not $PSBoundParameters.ContainsKey('SftpWindows') -and $env:SystemRoot) {
    $SftpWindows = Join-Path $env:SystemRoot 'System32\OpenSSH\sftp.exe'
}
if (-not $PSBoundParameters.ContainsKey('Sftp') -and $SftpWindows -and (Test-Path -LiteralPath $SftpWindows -PathType Leaf)) {
    $Sftp = $SftpWindows
}

$Utf8 = New-Object System.Text.UTF8Encoding($false)
$Errores = New-Object System.Collections.Generic.List[string]
$Avisos = New-Object System.Collections.Generic.List[string]
$Descargados = New-Object System.Collections.Generic.List[string]

function Write-Utf8([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, $Utf8)
}

function Write-Utf8Durable([string]$Path, [string]$Text) {
    # A temporary file next to it, flushed to the disk, then a replacement: a cut or an
    # unplugged disk leaves the old file or the new one, never half of one (E4C3-11).
    $tmp = $Path + '.tmp'
    $bytes = $Utf8.GetBytes($Text)
    $stream = New-Object System.IO.FileStream($tmp, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    if (Test-Path -LiteralPath $Path) {
        [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
    } else {
        [System.IO.File]::Move($tmp, $Path)
    }
}

function Read-Optional([string]$Path) {
    # The JSON of a file of the disk's own, or $null when it is missing; $false when it is
    # there and cannot be read (cut, empty, or not an object): its data are not trusted.
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    try { $value = Read-Json $Path } catch { return $false }
    if ($null -eq $value -or $value -isnot [System.Management.Automation.PSCustomObject]) { return $false }
    return $value
}

function Read-Json([string]$Path) {
    return ([System.IO.File]::ReadAllText($Path, $Utf8) | ConvertFrom-Json)
}

function Get-Lines([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    return @([System.IO.File]::ReadAllLines($Path, $Utf8) | Where-Object { $_.Trim() -ne '' })
}

function Has-Property($Object, [string]$Name) {
    # By the indexer: under StrictMode, '.Name' of an object without properties fails.
    return ($null -ne $Object) -and ($null -ne $Object.PSObject.Properties[$Name])
}

# --- the right disk: a marker with a random identifier, written once (R-E4-05) ----------------
if (-not (Test-Path -LiteralPath $Destino)) {
    if ($Inicializar) {
        New-Item -ItemType Directory -Path $Destino | Out-Null
    } else {
        throw "No encuentro $Destino. ¿Está conectado el disco externo?"
    }
}
$Marca = Join-Path $Destino '.kbot-disco'
$MarcaNueva = $false   # a disk initialized in this visit: nothing of it was ever accepted
if (-not (Test-Path -LiteralPath $Marca)) {
    if (-not $Inicializar) {
        throw "$Destino no es el disco de kbot (falta .kbot-disco). Si es un disco nuevo, usa -Inicializar."
    }
    $MarcaNueva = $true
    $bytes = New-Object byte[] 16
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Write-Utf8Durable $Marca ((($bytes | ForEach-Object { $_.ToString('x2') }) -join '') + "`n")
}
$Disco = ([System.IO.File]::ReadAllText($Marca, $Utf8)).Trim()
if ($Disco -notmatch '^[0-9a-f]{32}$') { throw "$Marca no tiene un identificador válido." }

$Temporal = Join-Path $Destino '.kbot-tmp'
if (Test-Path -LiteralPath $Temporal) { Remove-Item -LiteralPath $Temporal -Recurse -Force }
New-Item -ItemType Directory -Path $Temporal | Out-Null
$Salida = Join-Path $Temporal 'salida'
New-Item -ItemType Directory -Path $Salida | Out-Null
$EstadoDisco = Join-Path $Destino '.kbot-estado.json'
$CacheHuellas = Join-Path $Destino '.kbot-huellas.json'

# --- SFTP ---------------------------------------------------------------------------------------
function Invoke-Sftp([string[]]$Commands, [switch]$Listing) {
    $batch = Join-Path $Temporal ('lote-' + [guid]::NewGuid().ToString('N') + '.txt')
    Write-Utf8 $batch (($Commands -join "`n") + "`n")
    $arguments = @('-b', $batch, '-i', $Clave, '-P', "$Puerto",
        '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes')
    if ($KnownHosts) { $arguments += @('-o', "UserKnownHostsFile=$KnownHosts") }
    $arguments += "$Usuario@$Servidor"
    # Windows PowerShell 5.1 turns any line of a native program on stderr into a terminating
    # error under 'Stop': only the exit code decides here.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Sftp @arguments 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    Remove-Item -LiteralPath $batch -Force
    if ($code -ne 0) {
        throw "sftp falló (código $code): $(($output | Out-String).Trim())"
    }
    if ($Listing) {
        return @($output | ForEach-Object { "$_" } | Where-Object { $_ -notmatch '^sftp>' -and $_.Trim() -ne '' } |
            ForEach-Object { ($_.Trim() -split '/')[-1] } | Where-Object { $_ -match '^[A-Za-z0-9._~-]+$' })
    }
}

function Quote([string]$Path) { return '"' + $Path.Replace('\', '/') + '"' }

# --- the fingerprints of the disk, with a cache by size and time (a full check ignores it) ------
# A cache or a state that cannot be read is discarded, and this visit checks everything
# (E4C3-11): nothing of what it said is trusted.
$Ilegible = $false
$Huellas = @{}
$cached = Read-Optional $CacheHuellas
if ($cached -is [bool]) {
    $Ilegible = $true
    $Avisos.Add('la caché de huellas del disco (.kbot-huellas.json) no se puede leer: se descarta y esta visita lo comprueba todo')
} elseif ($null -ne $cached) {
    foreach ($p in $cached.PSObject.Properties) {
        if ((Has-Property $p.Value 'sello') -and (Has-Property $p.Value 'sha256')) { $Huellas[$p.Name] = $p.Value }
    }
}
$Estado = Read-Optional $EstadoDisco
if ($Estado -is [bool]) {
    $Ilegible = $true
    $Estado = $null
    $Avisos.Add('el estado del disco (.kbot-estado.json) no se puede leer: se descarta y esta visita lo comprueba todo')
}
$UltimaCompleta = $null
if ((Has-Property $Estado 'ultima_completa') -and $Estado.ultima_completa) {
    $UltimaCompleta = [datetime]::Parse($Estado.ultima_completa, [Globalization.CultureInfo]::InvariantCulture)
}
$Ahora = [datetime]::UtcNow
# A full check, once begun, is repeated until it ends with its fingerprints saved (E4C3-32):
# one cut or failed before that would otherwise leave a recent date next to the older cache,
# and the next visit would trust a fingerprint the full check had just disproved.
$CompletaPendiente = (Has-Property $Estado 'completa_pendiente') -and [bool]$Estado.completa_pendiente
if ($CompletaPendiente) {
    $Avisos.Add('la última comprobación completa no terminó de guardar sus huellas: esta visita lo comprueba todo otra vez')
}
$TodoEntero = $Completa -or $Ilegible -or $CompletaPendiente -or ($null -eq $UltimaCompleta) -or (($Ahora - $UltimaCompleta).TotalDays -ge 30)
if ($TodoEntero -and -not $CompletaPendiente) {
    # Recorded before anything else of the visit, and cleared only after the cache.
    $marca = [ordered]@{}
    if ($null -ne $Estado) { foreach ($p in $Estado.PSObject.Properties) { $marca[$p.Name] = $p.Value } }
    $marca['completa_pendiente'] = $true
    Write-Utf8Durable $EstadoDisco (ConvertTo-Json $marca -Depth 4)
}
# What this disk last sent to recibos/, name by name, and the number of its last observation.
$Subidos = @{}
if ((Has-Property $Estado 'subidos') -and $null -ne $Estado.subidos) {
    foreach ($p in $Estado.subidos.PSObject.Properties) { $Subidos[$p.Name] = [string]$p.Value }
}
$SecuenciaLocal = [int64]0
if ((Has-Property $Estado 'secuencia') -and $Estado.secuencia) { $SecuenciaLocal = [int64]$Estado.secuencia }

$EnEstaVisita = @{}   # what was hashed again in this visit: never twice
function Get-Sha256([string]$Path, [switch]$Fresh) {
    # -Fresh: computed on the disk at least once in this visit; otherwise the cache by size
    # and time may answer, except in a full check.
    $item = Get-Item -LiteralPath $Path
    $key = $item.FullName.Substring((Get-Item -LiteralPath $Destino).FullName.Length).TrimStart('\', '/').Replace('\', '/')
    $stamp = "$($item.Length):$($item.LastWriteTimeUtc.Ticks)"
    $known = $Huellas.ContainsKey($key) -and $Huellas[$key].sello -eq $stamp
    if ($known -and $EnEstaVisita.ContainsKey($key)) { return $Huellas[$key].sha256 }
    if ($known -and -not $Fresh -and -not $TodoEntero) { return $Huellas[$key].sha256 }
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
    $Huellas[$key] = [ordered]@{ sello = $stamp; sha256 = $hash }
    $EnEstaVisita[$key] = $true
    return $hash
}

# --- 1. what the server publishes -------------------------------------------------------------
$meta = Join-Path $Temporal 'meta'
$desafiosLocal = Join-Path $meta 'desafios'
New-Item -ItemType Directory -Path $desafiosLocal -Force | Out-Null
Invoke-Sftp @(
    "get desafios/generaciones.json $(Quote $meta)/",
    "get desafios/procesados.json $(Quote $meta)/",
    "-get desafios/discos.json $(Quote $meta)/",
    "-get desafios/avisos.json $(Quote $meta)/",
    "-get recibos/recibo_punto_$Disco.json $(Quote $meta)/ultima_observacion.json",
    "-get recibos/resincronizar_$Disco.json $(Quote $meta)/ultima_resincronizacion.json",
    "-get desafios/desafio_*.json $(Quote $desafiosLocal)/",
    "get copias/registro.jsonl $(Quote $meta)/registro.jsonl",
    "-get copias/globales/registro.jsonl $(Quote $meta)/registro_globales.jsonl"
)
$indice = @(Read-Json (Join-Path $meta 'generaciones.json'))
# The daily archive of the server (E4C3-33, DC-03), in UTC dates. Every day is sealed and
# archived, also the empty ones, 4 or 5 days after it ends. Two checks: the freshness (the
# newest archived day is at most 6 days old) and the completeness (every day from the first
# of the index to today minus 5 has its generation, so a day that fails in the middle is
# seen even while the later ones are archived). An empty index is not taken as good.
$Inv = [Globalization.CultureInfo]::InvariantCulture
$hoy = $Ahora.Date
if ($indice.Count -eq 0) {
    $Avisos.Add('el servidor aún no tiene ningún día archivado. Avisa a Claude')
} else {
    $diasArchivados = @{}
    foreach ($g in $indice) { $diasArchivados[[string]$g.dia] = $true }
    $ordenados = @($diasArchivados.Keys | Sort-Object)
    $primero = [datetime]::ParseExact($ordenados[0], 'yyyy-MM-dd', $Inv)
    $ultimo = [datetime]::ParseExact($ordenados[-1], 'yyyy-MM-dd', $Inv)
    $edadArchivo = [int][math]::Floor(($hoy - $ultimo).TotalDays)
    if ($edadArchivo -gt 6) {
        $Avisos.Add("el archivo diario del servidor no avanza: su último día archivado es el $($ordenados[-1]), de hace $edadArchivo días. Avisa a Claude")
    }
    $faltan = New-Object System.Collections.Generic.List[string]
    # (Variables of PowerShell ignore case: none of these names may be one of the parameters.)
    for ($diaHorizonte = $primero; $diaHorizonte -le $hoy.AddDays(-5); $diaHorizonte = $diaHorizonte.AddDays(1)) {
        $diaEsperado = $diaHorizonte.ToString('yyyy-MM-dd', $Inv)
        if (-not $diasArchivados.ContainsKey($diaEsperado)) { $faltan.Add($diaEsperado) }
    }
    if ($faltan.Count -gt 0) {
        $muestra = @($faltan | Select-Object -First 10) -join ', '
        $resto = if ($faltan.Count -gt 10) { " y $($faltan.Count - 10) más" } else { '' }
        $Avisos.Add("al archivo del servidor le faltan $($faltan.Count) días que ya debería tener: $muestra$resto. Avisa a Claude")
    }
}
$procesados = Read-Json (Join-Path $meta 'procesados.json')
# The number of this visit's observation of the recoverable point (E4C3-10 and E4C3-16),
# never from the clock: above the last one the server accepted for this disk (discos.json),
# above the last one this disk kept, and above the last one this disk sent, read back from
# its own file in recibos/, which is replaced in every visit and never deleted. So it is
# never used twice, even when the disk lost its state while discos.json was behind.
$PuntoNombre = "recibo_punto_$Disco.json"
$observada = [int64]0
$aceptada = $null
$discosServidor = Read-Optional (Join-Path $meta 'discos.json')
if ($discosServidor -and (Has-Property $discosServidor $Disco)) {
    if (Has-Property $discosServidor.$Disco 'observacion') { $observada = [int64]$discosServidor.$Disco.observacion }
    if (Has-Property $discosServidor.$Disco 'sha256') { $aceptada = $discosServidor.$Disco.sha256 }
}
$enviada = [int64]0
$shaEnviada = $null
$remotaFiable = $false
$ultimaEnviada = Join-Path $meta 'ultima_observacion.json'
if (Test-Path -LiteralPath $ultimaEnviada) {
    $shaEnviada = (Get-FileHash -Algorithm SHA256 -LiteralPath $ultimaEnviada).Hash.ToLowerInvariant()
    $ultima = Read-Optional $ultimaEnviada
    if ($ultima -and (Has-Property $ultima 'disco') -and $ultima.disco -eq $Disco -and (Has-Property $ultima 'secuencia')) {
        $enviada = [int64]$ultima.secuencia
        $remotaFiable = $true
    }
}
# A reliable number needs one of these: the number this disk kept (it keeps one only when it
# was reliable), its last observation read back whole from recibos/, a disk initialized in
# this very visit (nothing of it can have been accepted), or a resynchronization the server
# has confirmed. discos.json alone is not enough: it can be behind.
$Pendiente = $null   # the nonce of this disk's request of resynchronization, if any
if ((Has-Property $Estado 'resincronizar') -and $Estado.resincronizar) {
    $Pendiente = [string]$Estado.resincronizar
} else {
    $peticion = Read-Optional (Join-Path $meta 'ultima_resincronizacion.json')
    if ($peticion -and (Has-Property $peticion 'disco') -and $peticion.disco -eq $Disco -and (Has-Property $peticion 'nonce')) {
        $Pendiente = [string]$peticion.nonce
    }
}
$Resincronizado = $false
if ($Pendiente -and $discosServidor -and (Has-Property $discosServidor $Disco) -and
    (Has-Property $discosServidor.$Disco 'resincronizacion') -and [string]$discosServidor.$Disco.resincronizacion -eq $Pendiente) {
    # The server answered this very request, from its saved state, after every observation
    # this disk had sent: the counter in this discos.json is the current one.
    $Resincronizado = $true
}
$ContadorFiable = ($SecuenciaLocal -gt 0) -or $remotaFiable -or $MarcaNueva -or $Resincronizado
if ($ContadorFiable) {
    $Pendiente = $null
} elseif (-not $Pendiente) {
    $bytes = New-Object byte[] 16
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $Pendiente = (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
}
$Secuencia = [Math]::Max([Math]::Max($observada, $SecuenciaLocal), $enviada) + 1
# The last observation this disk sent, already processed by the server but not the accepted
# one: it was refused, and this visit sends a newer one in its place.
if ($shaEnviada -and (Has-Property $procesados $PuntoNombre) -and
    [string]$procesados.$PuntoNombre -eq $shaEnviada -and $aceptada -ne $shaEnviada) {
    $Avisos.Add('el servidor no aceptó la observación anterior de este disco; esta visita envía una nueva, con un número mayor')
}
$listaCopias = @(Invoke-Sftp @('ls -1 copias') -Listing)
$listaGlobales = @(Invoke-Sftp @('-ls -1 copias/globales') -Listing)

function Read-Register([string]$Path) {
    $entries = @{}
    foreach ($line in (Get-Lines $Path)) {
        try { $entry = $line | ConvertFrom-Json } catch { continue }
        if (Has-Property $entry 'copia') { $entries[$entry.copia] = $entry }
    }
    return $entries
}
$registro = Read-Register (Join-Path $meta 'registro.jsonl')
$registroGlobales = Read-Register (Join-Path $meta 'registro_globales.jsonl')

# --- 2. what is wrong or missing on the disk ------------------------------------------------------
$archivoDisco = Join-Path $Destino 'archivo'
$pendientes = @()   # generations this disk must prove in this visit
foreach ($g in $indice) {
    $verificada = @($g.verificada_en_discos) -contains $Disco
    if ($TodoEntero -or -not $verificada) { $pendientes += $g }
}
# Each download: remote, local final, expected SHA, and the folder of its copy (none for Parquet).
$aBajar = New-Object System.Collections.Generic.List[object]
foreach ($g in $indice) {
    foreach ($f in $g.archivos) {
        $local = Join-Path $archivoDisco $f.ruta
        $mal = $true
        if (Test-Path -LiteralPath $local) {
            $comprobar = ($pendientes -contains $g)
            $mal = $comprobar -and ((Get-Sha256 $local -Fresh:$comprobar) -ne $f.sha256)
            if ((Get-Item -LiteralPath $local).Length -ne $f.bytes) { $mal = $true }
        }
        if ($mal) { $aBajar.Add(@("archivo/$($f.ruta)", $local, $f.sha256, $null)) }
    }
}

function Find-Copy([string]$Folder, [string]$Name, [string]$DumpSha, [string]$ManifestSha) {
    # A copy of that name already on the disk with exactly that identity, if any.
    if (-not (Test-Path -LiteralPath $Folder)) { return $null }
    foreach ($dir in @(Get-ChildItem -LiteralPath $Folder -Directory | Where-Object { $_.Name -eq $Name -or $_.Name -like "$Name~*" })) {
        $dump = Join-Path $dir.FullName 'volcado.age'
        $manifest = Join-Path $dir.FullName 'manifiesto.json'
        if ((Test-Path -LiteralPath $dump) -and (Test-Path -LiteralPath $manifest) -and
            (Get-Sha256 $dump) -eq $DumpSha -and (Get-Sha256 $manifest) -eq $ManifestSha) {
            return $dir.FullName
        }
    }
    return $null
}

function Add-Copy([string]$RemoteFolder, [string]$LocalFolder, [string]$Name, $Entry) {
    if (Find-Copy $LocalFolder $Name $Entry.sha256_cifrado $Entry.sha256_manifiesto) { return }
    $target = Join-Path $LocalFolder $Name
    $n = 1
    while (Test-Path -LiteralPath $target) {
        # Another copy with the same name and another identity: nothing is overwritten.
        $suffix = '~' + $Entry.sha256_cifrado.Substring(0, 8) + $(if ($n -gt 1) { "-$n" } else { '' })
        $target = Join-Path $LocalFolder ($Name + $suffix)
        $n += 1
    }
    $aBajar.Add(@("$RemoteFolder/$Name/volcado.age", (Join-Path $target 'volcado.age'), $Entry.sha256_cifrado, $target))
    $aBajar.Add(@("$RemoteFolder/$Name/manifiesto.json", (Join-Path $target 'manifiesto.json'), $Entry.sha256_manifiesto, $target))
}

$copiasDisco = Join-Path $Destino 'copias'
$globalesDisco = Join-Path $copiasDisco 'globales'
foreach ($name in $listaCopias) {
    if ($name -like 'dia-*' -and $registro.ContainsKey($name)) { Add-Copy 'copias' $copiasDisco $name $registro[$name] }
}
foreach ($name in $listaGlobales) {
    if ($name -like 'globales-*' -and $registroGlobales.ContainsKey($name)) { Add-Copy 'copias/globales' $globalesDisco $name $registroGlobales[$name] }
}
# The last daily hot copy: the first of the most recent UTC day the server has.
$calientes = @($listaCopias | Where-Object { $_ -like 'caliente-*' -and $registro.ContainsKey($_) } | Sort-Object)
if ($calientes.Count -gt 0) {
    $ultimoDia = $calientes[-1].Substring(9, 8)
    $diaria = @($calientes | Where-Object { $_.Substring(9, 8) -eq $ultimoDia })[0]
    Add-Copy 'copias' $copiasDisco $diaria $registro[$diaria]
}

# --- 3. download into the disk, check, and only then move into place ----------------------------
if ($aBajar.Count -gt 0) {
    $bajada = Join-Path $Temporal 'bajada'
    New-Item -ItemType Directory -Path $bajada | Out-Null
    $comandos = @()
    for ($i = 0; $i -lt $aBajar.Count; $i++) {
        # "-get": a file that cannot be downloaded is reported below, and the rest go on.
        $comandos += "-get -p $($aBajar[$i][0]) $(Quote (Join-Path $bajada "$i"))"
    }
    Invoke-Sftp $comandos
    $copiasMalas = @{}   # a copy with any file missing or wrong: none of its files is kept
    for ($i = 0; $i -lt $aBajar.Count; $i++) {
        $remote, $final, $expected, $copia = $aBajar[$i]
        $file = Join-Path $bajada "$i"
        if (-not (Test-Path -LiteralPath $file)) {
            $Errores.Add("$remote no se pudo descargar")
            if ($copia) { $copiasMalas[$copia] = $true }
            continue
        }
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant() -ne $expected) {
            Remove-Item -LiteralPath $file -Force
            $Errores.Add("$remote no coincide con su SHA-256: no se guarda")
            if ($copia) { $copiasMalas[$copia] = $true }
        }
    }
    # A Parquet file goes into place on its own. A copy is assembled whole in the temporary
    # folder of the same disk and moved into place in one step, so that the disk never holds
    # half a copy.
    $montadas = [ordered]@{}   # final folder of the copy -> its folder in the temporary area
    $remotas = @{}             # final folder of the copy -> what was downloaded for it
    for ($i = 0; $i -lt $aBajar.Count; $i++) {
        $remote, $final, $expected, $copia = $aBajar[$i]
        $file = Join-Path $bajada "$i"
        if (-not (Test-Path -LiteralPath $file)) { continue }
        if (-not $copia) {
            New-Item -ItemType Directory -Path (Split-Path -Parent $final) -Force | Out-Null
            Move-Item -LiteralPath $file -Destination $final -Force
            $null = Get-Sha256 $final -Fresh
            $Descargados.Add($remote)
            continue
        }
        if ($copiasMalas.ContainsKey($copia)) {
            Remove-Item -LiteralPath $file -Force
            continue
        }
        if (-not $montadas.Contains($copia)) {
            $montadas[$copia] = Join-Path $Temporal ('copia-' + $montadas.Count)
            New-Item -ItemType Directory -Path $montadas[$copia] | Out-Null
            $remotas[$copia] = New-Object System.Collections.Generic.List[string]
        }
        Move-Item -LiteralPath $file -Destination (Join-Path $montadas[$copia] (Split-Path -Leaf $final))
        $remotas[$copia].Add($remote)
    }
    foreach ($copia in @($montadas.Keys)) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $copia) -Force | Out-Null
        Move-Item -LiteralPath $montadas[$copia] -Destination $copia
        foreach ($name in @('volcado.age', 'manifiesto.json')) { $null = Get-Sha256 (Join-Path $copia $name) -Fresh }
        foreach ($remote in $remotas[$copia]) { $Descargados.Add($remote) }
    }
}

# --- 4. the receipts of the generations, computed again on the disk -----------------------------
$enteras = @{}   # generations that pass, entire, the check of this visit
$recibosEscritos = 0
foreach ($g in $pendientes) {
    $archivos = @()
    $entera = $true
    foreach ($f in $g.archivos) {
        $local = Join-Path $archivoDisco $f.ruta
        if (-not (Test-Path -LiteralPath $local)) { $entera = $false; continue }
        $sha = Get-Sha256 $local -Fresh
        $bytes = (Get-Item -LiteralPath $local).Length
        if ($sha -ne $f.sha256 -or $bytes -ne $f.bytes) { $entera = $false }
        $archivos += [ordered]@{ ruta = $f.ruta; bytes = $bytes; filas = $f.filas; sha256 = $sha }
    }
    if ($archivos.Count -eq 0) { continue }
    $recibo = [ordered]@{ tipo = 'generacion'; generacion = $g.generacion; dia = $g.dia; disco = $Disco; archivos = $archivos }
    Write-Utf8 (Join-Path $Salida "recibo_$($g.generacion).json") (ConvertTo-Json $recibo -Depth 6 -Compress)
    $recibosEscritos += 1
    if ($entera) { $enteras[$g.generacion] = $g } else { $Errores.Add("generación $($g.generacion): no está entera en el disco") }
}

# --- 5. the challenges of this disk, answered from the disk only (E4C3-01) -----------------------
$respondidos = 0
foreach ($file in @(Get-ChildItem -LiteralPath $desafiosLocal -Filter 'desafio_*.json')) {
    $d = Read-Json $file.FullName
    if ($d.disco -ne $Disco) { continue }
    if (-not $enteras.ContainsKey($d.generacion)) {
        $Avisos.Add("desafío $($d.id): su generación no pasó entera la comprobación de esta visita; no se responde")
        continue
    }
    $hashes = @()
    foreach ($p in $d.pruebas) {
        $stream = [System.IO.File]::OpenRead((Join-Path $archivoDisco $p.ruta))
        try {
            $buffer = New-Object byte[] $p.bytes
            $null = $stream.Seek([int64]$p.desde, [System.IO.SeekOrigin]::Begin)
            $read = 0
            while ($read -lt $p.bytes) {
                $n = $stream.Read($buffer, $read, $p.bytes - $read)
                if ($n -le 0) { throw "el archivo $($p.ruta) es más corto de lo que pide el desafío" }
                $read += $n
            }
        } finally { $stream.Dispose() }
        $nonce = New-Object byte[] ($p.nonce.Length / 2)
        for ($i = 0; $i -lt $nonce.Length; $i++) { $nonce[$i] = [Convert]::ToByte($p.nonce.Substring(2 * $i, 2), 16) }
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $digest = $sha.ComputeHash([byte[]]($nonce + $buffer))
        $hashes += (($digest | ForEach-Object { $_.ToString('x2') }) -join '')
    }
    $respuesta = [ordered]@{ tipo = 'respuesta'; desafio = $d.id; generacion = $d.generacion; disco = $Disco; sha256 = $hashes }
    Write-Utf8 (Join-Path $Salida "respuesta_$($d.id).json") (ConvertTo-Json $respuesta -Depth 4 -Compress)
    $respondidos += 1
}

# --- 6. the recoverable point: the newest hot copy whose exact dependencies are on the disk ------
$punto = $null
if (Test-Path -LiteralPath $copiasDisco) {
    $candidatas = @(Get-ChildItem -LiteralPath $copiasDisco -Directory | Where-Object { $_.Name -like 'caliente-*' } | Sort-Object Name -Descending)
    foreach ($dir in $candidatas) {
        $name = ($dir.Name -split '~')[0]
        if (-not $registro.ContainsKey($name)) { continue }
        $dump = Join-Path $dir.FullName 'volcado.age'
        $manifest = Join-Path $dir.FullName 'manifiesto.json'
        if (-not ((Test-Path -LiteralPath $dump) -and (Test-Path -LiteralPath $manifest))) { continue }
        if ((Get-Sha256 $dump) -ne $registro[$name].sha256_cifrado -or (Get-Sha256 $manifest) -ne $registro[$name].sha256_manifiesto) { continue }
        $m = Read-Json $manifest
        $dependencias = @()
        $falta = $null
        foreach ($item in @($m.dias_excluidos)) {
            if ($null -eq $item -or $null -eq $item.copia_de_dia) { continue }
            $dep = $item.copia_de_dia
            if (-not (Find-Copy $copiasDisco $dep.copia $dep.sha256 $dep.sha256_manifiesto)) { $falta = $dep.copia; break }
            $dependencias += [ordered]@{ copia = $dep.copia; sha256 = $dep.sha256; sha256_manifiesto = $dep.sha256_manifiesto }
        }
        if ($falta) {
            $Avisos.Add("$name no es recuperable desde el disco: falta $falta con la identidad que fija (E4C3-02)")
            continue
        }
        $punto = [ordered]@{
            tipo = 'punto'; disco = $Disco; secuencia = $Secuencia; copia = $name
            sha256 = $registro[$name].sha256_cifrado; sha256_manifiesto = $registro[$name].sha256_manifiesto
            manifiesto_base64 = [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($manifest))
            dependencias = $dependencias; sin_errores = ($Errores.Count -eq 0)
        }
        break
    }
}
# The observation is sent in every visit, also when no hot copy is complete on the disk, so
# that the server never keeps a point the disk has lost (E4C3-10).
$observacion = $punto
if (-not $observacion) {
    $observacion = [ordered]@{ tipo = 'punto'; disco = $Disco; secuencia = $Secuencia; copia = $null; sin_errores = ($Errores.Count -eq 0) }
}
if ($ContadorFiable) {
    Write-Utf8 (Join-Path $Salida $PuntoNombre) (ConvertTo-Json $observacion -Depth 6 -Compress)
    # Every observation goes up after closing the request of resynchronization of this disk,
    # whether this visit knows of one or not (its download may have failed): a nonce answered
    # before is never trusted again, even read back by a disk that loses its state later. The
    # closing is the first file of the batch, and if it fails the batch stops before the
    # observation (residual of E4C3-16).
    $cierre = [ordered]@{ tipo = 'resincronizar'; disco = $Disco; nonce = $null }
    Write-Utf8 (Join-Path $Salida "resincronizar_$Disco.json") (ConvertTo-Json $cierre -Compress)
} else {
    # Without a reliable number, no observation is sent (residual of E4C3-16): one with a used
    # number would be refused and the server would keep a point this disk may have lost.
    # Instead, a request of resynchronization with a fresh nonce, the same until answered.
    $peticion = [ordered]@{ tipo = 'resincronizar'; disco = $Disco; nonce = $Pendiente }
    Write-Utf8 (Join-Path $Salida "resincronizar_$Disco.json") (ConvertTo-Json $peticion -Compress)
    $Errores.Add('no se sabe con seguridad el número de la última observación de este disco, así que esta vez no se envía y se pide al servidor que lo confirme. Vuelve a ejecutar el guion dentro de 15 minutos; si se repite, avisa a Claude')
}

# --- 7. delete what the server already processed, then upload ----------------------------------
$salientes = @{}   # name -> SHA-256 of what this visit sends
foreach ($file in @(Get-ChildItem -LiteralPath $Salida -File)) {
    $salientes[$file.Name] = (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash.ToLowerInvariant()
}
# What a cut visit left half sent is removed first; it never had its final name.
$comandos = @('-rm recibos/.subiendo-*')
foreach ($p in $procesados.PSObject.Properties) {
    # Only a file the server processed exactly as this disk last sent it (E4C3-09); one that
    # is sent again now is simply replaced. It is forgotten only once the listing of
    # recibos/ after the upload shows it gone (E4C3-17).
    # The disk's own observation file is never deleted: it is the reference of its number.
    if ($Subidos.ContainsKey($p.Name) -and $Subidos[$p.Name] -eq [string]$p.Value -and -not $salientes.ContainsKey($p.Name) -and $p.Name -ne $PuntoNombre) {
        $comandos += "-rm recibos/$($p.Name)"
    }
}
# The request of resynchronization goes first: a closed request is in place before the
# observation that follows it.
foreach ($file in @(Get-ChildItem -LiteralPath $Salida -File | Sort-Object { -not $_.Name.StartsWith('resincronizar_') }, Name)) {
    # put empties its target before writing, so each file goes up under a temporary name
    # that the server never reads, and a rename puts it in place whole: a cut connection
    # leaves the previous file, never an empty one (residual of E4C3-16).
    $comandos += "put $(Quote $file.FullName) recibos/.subiendo-$($file.Name)"
    $comandos += "rename recibos/.subiendo-$($file.Name) recibos/$($file.Name)"
}
foreach ($name in @($salientes.Keys)) { $Subidos[$name] = $salientes[$name] }

function Save-State([bool]$Done) {
    $estado = [ordered]@{
        ultima_visita = $(if ($Done) { $Ahora.ToString('o') } elseif ((Has-Property $Estado 'ultima_visita')) { $Estado.ultima_visita } else { $null })
        ultima_completa = $(if ($Done -and $TodoEntero) { $Ahora.ToString('o') } elseif ($UltimaCompleta) { $UltimaCompleta.ToString('o') } else { $null })
        # A number is kept only when it is reliable; otherwise the pending request is kept,
        # and the next visit waits for its answer (residual of E4C3-16).
        secuencia = $(if ($ContadorFiable) { $Secuencia } else { $null })
        resincronizar = $Pendiente
        subidos = [pscustomobject]$Subidos
        # Pending while a full check has not saved its fingerprints (E4C3-32).
        completa_pendiente = $(if ($Done) { $false } else { [bool]$TodoEntero })
    }
    Write-Utf8Durable $EstadoDisco (ConvertTo-Json $estado -Depth 4)
}
# The number of the observation, and what is still to be deleted, are kept before sending:
# a cut connection forgets neither (E4C3-16 and E4C3-17).
Save-State $false
Invoke-Sftp $comandos
# What this disk keeps track of in recibos/ is what is really there now: what was deleted,
# or never arrived, is forgotten; what is still there waits for the server and the next visit.
$presentes = @{}
foreach ($name in @(Invoke-Sftp @('ls -1 recibos') -Listing)) { $presentes[$name] = $true }
foreach ($name in @($Subidos.Keys)) { if (-not $presentes.ContainsKey($name)) { $Subidos.Remove($name) } }

# --- 7b. the reminder of the integral restore («E4c-4b», point 8) ----------------------------
# Only an integral restore credits the new days: without one, the base and the bucket grow,
# because no new day leaves the copies nor is retired. Every result is read, and the newest
# integral that ended completa counts, by its end: a later rehearsal or failed integral does
# not hide it (E4C4-22).
$IntegralFin = $null
try {
    $carpetaResultados = Join-Path $Temporal 'resultados'
    New-Item -ItemType Directory -Path $carpetaResultados -Force | Out-Null
    $resultados = @(Invoke-Sftp @('ls -1 restauracion/resultados') -Listing | Where-Object { $_ -match '^[A-Za-z0-9-]+\.json$' })
    if ($resultados.Count -gt 0) {
        Invoke-Sftp @($resultados | ForEach-Object { "-get restauracion/resultados/$_ $(Quote (Join-Path $carpetaResultados $_))" })
    }
    foreach ($archivo in @(Get-ChildItem -LiteralPath $carpetaResultados -Filter '*.json')) {
        try { $r = Read-Json $archivo.FullName } catch { continue }
        if (-not ((Has-Property $r 'tipo') -and (Has-Property $r 'estado') -and (Has-Property $r 'tiempos'))) { continue }
        if ($r.tipo -ne 'integral' -or $r.estado -ne 'completa' -or -not (Has-Property $r.tiempos 'confirmado')) { continue }
        $valor = $r.tiempos.confirmado
        # PowerShell 7 already turns an ISO date into a DateTime; 5.1 leaves the text.
        if ($valor -is [datetime]) {
            $fin = $valor.ToUniversalTime()
        } else {
            try {
                $fin = [datetime]::Parse([string]$valor, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal)
            } catch { continue }
        }
        if ($null -eq $IntegralFin -or $fin -gt $IntegralFin) { $IntegralFin = $fin }
    }
    if ($null -eq $IntegralFin) {
        $Avisos.Add('no hay ninguna restauración integral completa: haz una restauración integral con la SD')
    } elseif (($Ahora - $IntegralFin).TotalDays -gt 30) {
        $Avisos.Add(("la última restauración integral completa terminó hace {0:N0} días: haz una restauración integral con la SD" -f [math]::Floor(($Ahora - $IntegralFin).TotalDays)))
    }
} catch {
    $Avisos.Add("no se pudieron leer los resultados de las restauraciones ($($_.Exception.Message)): haz una restauración integral con la SD si hace más de 30 días de la última")
}

# --- 7c. the retired days without a current external copy (E4C4-34) ---------------------------
# Only the Parquet of the server holds such a day. The server says it in every run while it
# lasts (avisos.json); the index shows its generation not verified on this disk, so this visit
# copies it and sends its receipt again, and the server checks it in the next run.
# A file that is missing, that cannot be read, or that has not that shape says nothing: the
# owner is told it is not known (E4C4-34). Since E4c-4b the server publishes it in every run.
$avisosServidor = Read-Optional (Join-Path $meta 'avisos.json')
$retiradosSinCopia = $null
if ($avisosServidor -isnot [bool] -and $null -ne $avisosServidor -and (Has-Property $avisosServidor 'retirados_sin_copia_vigente')) {
    $lista = $avisosServidor.retirados_sin_copia_vigente
    if ($lista -is [System.Array]) {
        $retiradosSinCopia = @($lista)
        foreach ($r in $retiradosSinCopia) {
            if (-not ((Has-Property $r 'dia') -and (Has-Property $r 'generacion') -and $r.dia -is [string] -and $r.generacion -is [string])) {
                $retiradosSinCopia = $null
                break
            }
        }
    }
}
if ($null -eq $retiradosSinCopia) {
    $Avisos.Add('avisos.json del servidor falta, no se puede leer o no tiene la forma esperada: no se sabe si queda algún día retirado sin copia externa vigente')
} else {
    foreach ($r in $retiradosSinCopia) {
        $Avisos.Add(("generación {0} sin copia externa vigente de un día retirado ({1}): solo la tiene el servidor; esta visita la vuelve a copiar y a enviar a verificar" -f $r.generacion, $r.dia))
    }
}

# --- 8. the cache of fingerprints, then the state of the disk, and the summary -----------------
# A full check keeps in the cache only what it computed: no fingerprint from before it is
# trusted after it, also of a file it did not need to look at (E4C3-32). The state goes last:
# only then is the full check no longer pending.
$Guardar = $Huellas
if ($TodoEntero) {
    $Guardar = @{}
    foreach ($key in @($EnEstaVisita.Keys)) { $Guardar[$key] = $Huellas[$key] }
}
Write-Utf8Durable $CacheHuellas (ConvertTo-Json ([pscustomobject]$Guardar) -Depth 4)
Save-State $true
Remove-Item -LiteralPath $Temporal -Recurse -Force

$libre = $null
try { $libre = [System.IO.DriveInfo]::new((Get-Item -LiteralPath $Destino).FullName).AvailableFreeSpace } catch { }
Write-Host "== kbot: sincronización del disco $Disco"
Write-Host "Descargado y comprobado: $($Descargados.Count) archivos."
Write-Host "Recibos enviados: $recibosEscritos de generación$(if ($ContadorFiable) { " y el del punto recuperable (observación $Secuencia)" } else { ', sin el del punto recuperable' })."
Write-Host "Desafíos respondidos: $respondidos."
if ($null -ne $IntegralFin) { Write-Host ("Última restauración integral completa: {0:yyyy-MM-dd HH:mm} UTC." -f $IntegralFin) }
if ($punto) {
    $hora = [datetime]::ParseExact($punto.copia.Substring(9), 'yyyyMMddTHHmmssZ', [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal)
    $edad = $Ahora - $hora
    Write-Host ("Punto recuperable del disco: {0} (hace {1:N0} h {2} min)." -f $punto.copia, [math]::Floor($edad.TotalHours), $edad.Minutes)
    if ($edad.TotalDays -gt 7) { $Avisos.Add('el punto recuperable del disco tiene más de 7 días') }
} else {
    $Avisos.Add('el disco aún no tiene ninguna copia caliente completa')
}
if ($null -ne $libre) { Write-Host ("Espacio libre en el disco: {0:N1} GB." -f ($libre / 1GB)) }
foreach ($a in $Avisos) { Write-Host "AVISO: $a" }
foreach ($e in $Errores) { Write-Host "ERROR: $e" }
if ($Errores.Count -gt 0) { exit 1 }
exit 0
