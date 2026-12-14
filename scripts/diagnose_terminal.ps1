<#
.SYNOPSIS
  READ-ONLY diagnostics for MetaTrader login problems on this VPS. Changes nothing, prints findings.

.EXAMPLE
  .\diagnose_terminal.ps1
  .\diagnose_terminal.ps1 -Server Exness-MT5Trial9 -BrokerPattern 'Exness-MT[45][A-Za-z]+[0-9]*'

  Run in PowerShell on the VPS. Safe to paste the output to the administrator: passwords never appear in any of these files.
#>
param(
  [string]$Root = "C:\TradingAgent",
  [string]$Server = "",
  [string]$BrokerPattern = "Exness-MT[45][A-Za-z]+[0-9]*"
)
$ErrorActionPreference = "Continue"

function Get-ServerNames([string]$path) {
  $b = [IO.File]::ReadAllBytes($path); $n = $b.Length
  $text = [Text.Encoding]::ASCII.GetString($b) + "`n" +
          [Text.Encoding]::Unicode.GetString($b, 0, $n - ($n % 2)) + "`n" +
          [Text.Encoding]::Unicode.GetString($b, 1, ($n - 1) - (($n - 1) % 2))
  [regex]::Matches($text, $BrokerPattern) | ForEach-Object { $_.Value } | Sort-Object -Unique
}

Write-Host "== 1. How the agent is started ==" -ForegroundColor Cyan
Get-ScheduledTask -TaskName "TradingAgent*" -ErrorAction SilentlyContinue | ForEach-Object {
  "{0}: state={1} runAs={2} logonType={3}" -f $_.TaskName, $_.State, $_.Principal.UserId, $_.Principal.LogonType }
Get-Service TradingAgent -ErrorAction SilentlyContinue | ForEach-Object { "service TradingAgent: $($_.Status)" }
"Current user: $(whoami)   Interactive session: $([Environment]::UserInteractive)"

Write-Host "`n== 2. Terminal templates and their broker SERVER LIST ==" -ForegroundColor Cyan
$templates = Get-ChildItem "$Root\templates" -Directory -ErrorAction SilentlyContinue
if (-not $templates) { Write-Host "No templates found in $Root\templates" -ForegroundColor Yellow }
foreach ($t in $templates) {
  Write-Host "`nTemplate: $($t.Name)" -ForegroundColor White
  foreach ($dir in @("Config", "config")) {
    $cfg = Join-Path $t.FullName $dir
    if (Test-Path $cfg) {
      Get-ChildItem $cfg -File | Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize | Out-String | Write-Host
      if (Test-Path (Join-Path $cfg "accounts.dat")) { Write-Host "WARNING: accounts.dat exists (saved logins from whoever prepared this template). prepare_terminal_template.ps1 now removes it." -ForegroundColor Yellow }
      $sd = Join-Path $cfg "servers.dat"
      if (Test-Path $sd) {
        $names = @(Get-ServerNames $sd)
        Write-Host "servers.dat lists $($names.Count) server name(s) matching '$BrokerPattern':"
        $names | ForEach-Object { "   $_" }
        if ($Server) {
          if ($names -contains $Server) { Write-Host "OK: '$Server' IS in this terminal's server list." -ForegroundColor Green }
          else { Write-Host "PROBLEM: '$Server' is NOT in this terminal's server list. The terminal cannot resolve it, so login can never succeed." -ForegroundColor Red }
        }
        if (-not ($names | Where-Object { $_ -match "Trial" })) { Write-Host "NOTE: no Trial/demo servers listed. Demo accounts will fail until the list is refreshed (docs/TROUBLESHOOTING.md)." -ForegroundColor Yellow }
      } else { Write-Host "No servers.dat found in $cfg" -ForegroundColor Yellow }
    }
  }
}

Write-Host "`n== 3. Running/last terminals: journal evidence ==" -ForegroundColor Cyan
foreach ($d in (Get-ChildItem "$Root\terminals" -Directory -ErrorAction SilentlyContinue)) {
  Write-Host "`nTerminal $($d.Name)" -ForegroundColor White
  $ini = Join-Path $d.FullName "startup.ini"
  if (Test-Path $ini) { "startup.ini still present (login not finished). Server requested: " + ((Get-Content $ini | Where-Object { $_ -like 'Server=*' }) -join "") }
  foreach ($logDir in @("Logs", "logs")) {
    $p = Join-Path $d.FullName $logDir
    $f = Get-ChildItem $p -Filter *.log -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
    if ($f) {
      Write-Host "Journal: $($f.FullName)"
      Get-Content $f.FullName -Tail 400 | Where-Object { $_ -match "authoriz|login|connect|network|invalid|access point|server" } | Select-Object -Last 15
    }
  }
}

Write-Host "`n== 4. Agent log (launches and failures) ==" -ForegroundColor Cyan
Get-Content "C:\ProgramData\TradingAgent\logs\agent.log" -Tail 400 -ErrorAction SilentlyContinue |
  Where-Object { $_ -match "launching terminal|login failed|worker|sync failed" } | Select-Object -Last 12

Write-Host "`n== 5. Expert Advisor files, live EA status and Windows sessions ==" -ForegroundColor Cyan
foreach ($tpl in $templates) {
  foreach ($f in (Get-ChildItem (Join-Path $tpl.FullName "MQL*\Experts") -Filter "ForexExecutionAgent.ex*" -ErrorAction SilentlyContinue)) {
    $bytes = [IO.File]::ReadAllBytes($f.FullName)
    $txt = [Text.Encoding]::ASCII.GetString($bytes) + [Text.Encoding]::Unicode.GetString($bytes)
    $ok = $txt -match "1\.1\.0"
    "{0}: {1} bytes, built {2:u}, EA version 1.1.0 inside: {3}" -f $f.FullName, $f.Length, $f.LastWriteTime, $ok
    if (-not $ok -and $f.Extension -like ".ex*") { Write-Host "PROBLEM: this compiled EA is OLD. Re-run prepare_terminal_template.ps1 to recompile it (the agent rejects it)." -ForegroundColor Red }
  }
}
foreach ($d in (Get-ChildItem "$Root\terminals" -Directory -ErrorAction SilentlyContinue)) {
  $st = Get-ChildItem (Join-Path $d.FullName "MQL*\Files\bridge") -Filter status.txt -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($st) { Write-Host "Terminal $($d.Name): EA status file age $([int]((Get-Date) - $st.LastWriteTime).TotalSeconds)s"; Get-Content $st.FullName | Select-Object -First 6 }
  else { Write-Host "Terminal $($d.Name): NO EA status file => the Expert Advisor never started in this terminal" -ForegroundColor Yellow }
}
Write-Host "Windows sessions (SessionId 0 = non-interactive services session; MetaTrader charts/EAs may not start there):"
Get-Process terminal64, terminal, python -ErrorAction SilentlyContinue | Select-Object Name, Id, SessionId | Format-Table -AutoSize | Out-String | Write-Host

Write-Host "`n== 6. Preserved failure bundles (scrubbed, contain NO credentials) ==" -ForegroundColor Cyan
$bundles = Get-ChildItem "$Root\diagnostics" -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 3
if (-not $bundles) { "none yet" }
foreach ($b in $bundles) {
  Write-Host $b.FullName -ForegroundColor White
  $r = Join-Path $b.FullName "report.json"
  if (Test-Path $r) {
    $j = Get-Content $r -Raw | ConvertFrom-Json
    "  class=$($j.error_class)  server=$($j.requested_server)  terminal_session=$($j.process.terminal_session)  exit_code=$($j.process.exit_code)"
    foreach ($a in $j.attempts) { "  attempt $($a.attempt): chart=$($a.chart_symbol) outcome=$($a.outcome) ea_loaded=$($a.ea_loaded) journal=$($a.journal_class)" }
  }
}

Write-Host "`nDone. Nothing was changed." -ForegroundColor Green
