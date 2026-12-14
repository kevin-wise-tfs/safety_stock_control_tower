param(
    [Parameter(Mandatory = $true)][string]$QueryPath,
    [Parameter(Mandatory = $true)][string]$ParametersPath,
    [int]$CommandTimeoutSeconds = 120
)

$ErrorActionPreference = 'Stop'
$runner = 'C:\Users\kevin.wise\.codex\skills\DASH - Skill v0.1\scripts\Run-MssqlQuery.ps1'
& $runner `
    -ConnectionString 'Data Source=awsu1-10wp6d01p.amer.thermo.com;Initial Catalog=MIDB;Integrated Security=True;Encrypt=True;TrustServerCertificate=True;Connect Timeout=15' `
    -Query (Get-Content -LiteralPath $QueryPath -Raw) `
    -ParametersJson (Get-Content -LiteralPath $ParametersPath -Raw) `
    -CommandTimeoutSeconds $CommandTimeoutSeconds `
    -AsJson
