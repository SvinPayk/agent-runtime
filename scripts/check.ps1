#!/usr/bin/env pwsh
# One-command quality gate: lint, format check, type check, tests.
# Usage: pwsh scripts/check.ps1  (or: powershell -ExecutionPolicy Bypass -File scripts/check.ps1)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

function Invoke-Gate {
    param([string]$Name, [string[]]$Arguments)
    Write-Host "==> $Name"
    & uv @Arguments
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Gate failed: $Name" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

Invoke-Gate -Name 'ruff check' -Arguments @('run', 'ruff', 'check', '.')
Invoke-Gate -Name 'ruff format --check' -Arguments @('run', 'ruff', 'format', '--check', '.')
Invoke-Gate -Name 'pyright' -Arguments @('run', 'pyright')
Invoke-Gate -Name 'pytest' -Arguments @('run', 'pytest')
Write-Host 'All quality gates passed.' -ForegroundColor Green
