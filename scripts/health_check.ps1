<# Quick health report for this VPS (run in PowerShell as Administrator). #>
$cfg = "C:\ProgramData\TradingAgent"
Write-Host "== Service ==" -ForegroundColor Cyan
Get-Service TradingAgent -ErrorAction SilentlyContinue | Format-Table Name, Status, StartType -AutoSize
Write-Host "== Resources ==" -ForegroundColor Cyan
$os = Get-CimInstance Win32_OperatingSystem
"{0:N0}% RAM used, {1:N1} GB free on C:" -f ((1 - $os.FreePhysicalMemory / $os.TotalVisibleMemorySize) * 100), ((Get-PSDrive C).Free / 1GB)
"CPU load: {0}%" -f (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
Write-Host "== MetaTrader terminals running ==" -ForegroundColor Cyan
Get-Process terminal, terminal64 -ErrorAction SilentlyContinue | Select-Object Id, ProcessName, @{n = "MemMB"; e = { [int]($_.WorkingSet64 / 1MB) } }, StartTime | Format-Table -AutoSize
Write-Host "== Templates ==" -ForegroundColor Cyan
Get-ChildItem "C:\TradingAgent\templates" -Directory -ErrorAction SilentlyContinue | Select-Object Name
Write-Host "== Last agent log lines ==" -ForegroundColor Cyan
Get-Content "$cfg\logs\agent.log" -Tail 15 -ErrorAction SilentlyContinue
Write-Host "== Backend connectivity ==" -ForegroundColor Cyan
$env:AGENT_HOME = $cfg; $env:PYTHONPATH = "C:\TradingAgent\agent"
& "C:\TradingAgent\venv\Scripts\python.exe" -m agent check
