param(
    [Parameter(Mandatory = $true)][string]$Compiler,
    [string]$Output = (Join-Path $PSScriptRoot '../../grand_theft_walk/games/gta_v/runtime/GTW.GTAV.asi')
)
$legacyRuntime = Join-Path $PSScriptRoot '../../games/gta_v/runtime'
if (-not $PSBoundParameters.ContainsKey('Output') -and (Test-Path -LiteralPath $legacyRuntime -PathType Container)) {
    $Output = Join-Path $legacyRuntime 'GTW.GTAV.asi'
}

$ErrorActionPreference = 'Stop'
$Output = [IO.Path]::GetFullPath($Output)
New-Item -ItemType Directory -Path (Split-Path -Parent $Output) -Force | Out-Null
& $Compiler -m64 -Wall -Werror -shared (Join-Path $PSScriptRoot 'gta_v.c') -o $Output
if ($LASTEXITCODE -ne 0) { throw "GTA V bridge compilation failed." }
