<#
.SYNOPSIS  Re-register this VPS with a NEW enrollment token (e.g. after the config was lost). Existing terminals keep running.
.EXAMPLE   .\register_vps.ps1 -BackendUrl https://your-app.onrender.com -Token ENR-xxxx
#>
param([Parameter(Mandatory = $true)][string]$BackendUrl, [Parameter(Mandatory = $true)][string]$Token)
$ErrorActionPreference = "Stop"
$cfg = "C:\ProgramData\TradingAgent"
if (Test-Path "$cfg\config.json") { Copy-Item "$cfg\config.json" "$cfg\config.json.bak" -Force; Remove-Item "$cfg\config.json" -Force }
$env:AGENT_HOME = $cfg; $env:PYTHONPATH = "C:\TradingAgent\agent"
& "C:\TradingAgent\venv\Scripts\python.exe" -m agent enroll --backend $BackendUrl --token $Token
if ($LASTEXITCODE -ne 0) { Move-Item "$cfg\config.json.bak" "$cfg\config.json" -Force; throw "Enrollment failed; previous config restored." }
Restart-Service TradingAgent -ErrorAction SilentlyContinue
Write-Host "Registered. Approve the server in Telegram (/servers)." -ForegroundColor Green
