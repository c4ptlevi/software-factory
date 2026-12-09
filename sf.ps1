#!/usr/bin/env pwsh
& python (Join-Path $PSScriptRoot "sf.py") @args
exit $LASTEXITCODE
