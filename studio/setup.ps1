$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
& .\setup.cmd
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
