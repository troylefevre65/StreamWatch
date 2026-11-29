# SPDX-License-Identifier: GPL-3.0-only
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$ServerPath,
    [Parameter(Mandatory)]
    [string]$ModelPath,
    [string]$MmprojPath = "",
    [string]$Alias = "streamwatch-model",
    [Parameter(Mandatory)]
    [string]$ListenHost,
    [ValidateRange(1, 65535)]
    [int]$Port = 8080,
    [ValidateRange(4096, 262144)]
    [int]$ContextSize = 32768,
    [ValidateRange(1, 16)]
    [int]$Parallel = 1,
    [string]$LogDirectory = (Join-Path $env:TEMP "streamwatch-model-host"),
    [ValidateRange(10, 600)]
    [int]$StartupTimeoutSeconds = 120
)

$ErrorActionPreference = "Stop"
$baseUrl = "http://$ListenHost`:$Port/v1"

function Get-Models {
    param([string]$Url)

    try {
        $response = Invoke-RestMethod -Uri "$Url/models" -Method Get -TimeoutSec 5 -ErrorAction Stop
        return @($response.data)
    }
    catch {
        return $null
    }
}

foreach ($requiredPath in @($ServerPath, $ModelPath)) {
    if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
        throw "Required file does not exist: $requiredPath"
    }
}
if ($MmprojPath -and -not (Test-Path -LiteralPath $MmprojPath -PathType Leaf)) {
    throw "Multimodal projector does not exist: $MmprojPath"
}

$models = Get-Models -Url $baseUrl
if ($null -ne $models) {
    $modelIds = @($models | ForEach-Object { $_.id })
    if ($modelIds -contains $Alias) {
        Write-Host "StreamWatch model host is already serving $Alias at $baseUrl."
        exit 0
    }
    throw "Port $Port is serving another model ($($modelIds -join ', ')). Stop it before starting $Alias."
}

New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
$stdoutLog = Join-Path $LogDirectory "$Alias.stdout.log"
$stderrLog = Join-Path $LogDirectory "$Alias.stderr.log"
$arguments = @(
    "--model `"$ModelPath`"",
    "--alias $Alias",
    "--ctx-size $ContextSize",
    "--n-gpu-layers 999",
    "--parallel $Parallel",
    "--flash-attn on",
    "--jinja",
    "--no-skip-chat-parsing",
    "--host $ListenHost",
    "--port $Port"
)
if ($MmprojPath) {
    $arguments += "--mmproj `"$MmprojPath`""
}

$process = Start-Process `
    -FilePath $ServerPath `
    -ArgumentList $arguments `
    -WorkingDirectory (Split-Path -Parent $ServerPath) `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -WindowStyle Hidden `
    -PassThru

$deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    $models = Get-Models -Url $baseUrl
    $modelIds = @($models | ForEach-Object { $_.id })
    if ($modelIds -contains $Alias) {
        Write-Host "Started PID $($process.Id): $Alias is serving at $baseUrl."
        Write-Host "Logs: $stdoutLog and $stderrLog"
        exit 0
    }

    $process.Refresh()
    if ($process.HasExited) {
        $stderr = if (Test-Path -LiteralPath $stderrLog) { Get-Content -LiteralPath $stderrLog -Tail 40 } else { @() }
        throw "llama-server exited with code $($process.ExitCode).`n$($stderr -join [Environment]::NewLine)"
    }
}

throw "Timed out waiting for $Alias at $baseUrl. Check $stdoutLog and $stderrLog."
