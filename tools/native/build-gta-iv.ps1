param(
    [Parameter(Mandatory = $true)][string]$Zig,
    [string]$Output = (Join-Path $PSScriptRoot '../../grand_theft_walk/games/gta_iv/runtime/GTW.GTAIV.asi')
)
$legacyRuntime = Join-Path $PSScriptRoot '../../games/gta_iv/runtime'
if (-not $PSBoundParameters.ContainsKey('Output') -and (Test-Path -LiteralPath $legacyRuntime -PathType Container)) {
    $Output = Join-Path $legacyRuntime 'GTW.GTAIV.asi'
}

$ErrorActionPreference = 'Stop'
$Output = [IO.Path]::GetFullPath($Output)
New-Item -ItemType Directory -Path (Split-Path -Parent $Output) -Force | Out-Null
& $Zig cc -target x86-windows-gnu -O2 -Wall -Wextra -Werror -shared (Join-Path $PSScriptRoot 'gta_iv.c') -o $Output
if ($LASTEXITCODE -ne 0) { throw 'GTA IV bridge compilation failed.' }
