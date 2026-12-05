$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$auditPython = Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'

$steps = @(
    @{ Name = 'Ruff'; Args = @('-m', 'ruff', 'check', '.') },
    @{ Name = 'Pyright'; Args = @('-m', 'pyright') },
    @{ Name = 'Bandit'; Args = @('-m', 'bandit', '-r', '.', '-x', './.venv', '-ll') },
    @{ Name = 'pytest'; Args = @('-m', 'pytest', '-q') }
)

$failed = $false
foreach ($step in $steps) {
    Write-Host "`n--- $($step.Name) ---"
    $stepArgs = $step.Args
    & $auditPython @stepArgs
    if ($LASTEXITCODE -ne 0) { $failed = $true }
}
if ($failed) { exit 1 }
