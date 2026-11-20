# Live view of dictate.log next to this script. Safe to close.
Get-Content -Wait -Tail 40 (Join-Path $PSScriptRoot 'dictate.log')
