<#
.SYNOPSIS
  Turns a normally-installed MetaTrader terminal into a reusable "template" that the agent clones for every account.

.EXAMPLE
  .\prepare_terminal_template.ps1 -Platform MT5 -Broker exness -SourceDir "C:\Program Files\MetaTrader 5 EXNESS"
  .\prepare_terminal_template.ps1 -Platform MT5 -Broker deriv  -SourceDir "C:\Program Files\Deriv MT5"
  .\prepare_terminal_template.ps1 -Platform MT4 -Broker exness -SourceDir "C:\Program Files (x86)\MetaTrader 4 EXNESS"

  Install the broker's own terminal once (download it from the broker), close it, then run this script. The broker's
  terminal already knows the broker's servers; MT4 in particular needs the broker-specific build.
#>
param(
  [Parameter(Mandatory = $true)][ValidateSet("MT4", "MT5")][string]$Platform,
  [Parameter(Mandatory = $true)][string]$Broker,
  [Parameter(Mandatory = $true)][string]$SourceDir,
  [string]$InstallRoot = "C:\TradingAgent"
)
$ErrorActionPreference = "Stop"
$exe = if ($Platform -eq "MT5") { "terminal64.exe" } else { "terminal.exe" }
$mql = if ($Platform -eq "MT5") { "MQL5" } else { "MQL4" }
$editor = if ($Platform -eq "MT5") { "metaeditor64.exe" } else { "metaeditor.exe" }
$ext = if ($Platform -eq "MT5") { "mq5" } else { "mq4" }
$compiled = if ($Platform -eq "MT5") { "ex5" } else { "ex4" }

if (-not (Test-Path (Join-Path $SourceDir $exe))) { throw "$exe not found in $SourceDir" }
$dest = Join-Path $InstallRoot "templates\$($Platform)_$($Broker.ToLower())"
Write-Host "Copying terminal to $dest ..."
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Copy-Item -Path (Join-Path $SourceDir "*") -Destination $dest -Recurse -Force

$eaSrc = Join-Path $InstallRoot "ea\$($Platform.ToLower())\ForexExecutionAgent.$ext"
if (-not (Test-Path $eaSrc)) { throw "Execution agent source not found: $eaSrc (run install_vps.ps1 first)" }
$experts = Join-Path $dest "$mql\Experts"
New-Item -ItemType Directory -Force -Path $experts | Out-Null
Copy-Item $eaSrc $experts -Force

Write-Host "Compiling the Expert Advisor with MetaEditor ..."
$log = Join-Path $experts "compile.log"
Start-Process -FilePath (Join-Path $dest $editor) -ArgumentList "/portable", "/compile:`"$(Join-Path $experts "ForexExecutionAgent.$ext")`"", "/log:`"$log`"" -Wait
if (-not (Test-Path (Join-Path $experts "ForexExecutionAgent.$compiled"))) {
  Write-Host (Get-Content $log -ErrorAction SilentlyContinue | Out-String)
  throw "Compilation failed: ForexExecutionAgent.$compiled was not produced. See $log"
}
# the agent refuses an EA whose version differs from its own: make sure the freshly compiled file really is version 1.1.0
$compiledFile = Join-Path $experts "ForexExecutionAgent.$compiled"
$cb = [IO.File]::ReadAllBytes($compiledFile)
if (([Text.Encoding]::ASCII.GetString($cb) + [Text.Encoding]::Unicode.GetString($cb)) -notmatch "1\.1\.0") {
  Write-Host "WARNING: the compiled EA does not contain version 1.1.0 - it was probably compiled from an OLD source file. Check $eaSrc and run again." -ForegroundColor Yellow
} else { Write-Host "Compiled EA contains version 1.1.0." -ForegroundColor Green }

# make sure no previous account data is baked into the template (saved logins, last account/server, old journals)
foreach ($cfgDir in @("config", "Config")) {
  Remove-Item (Join-Path $dest "$cfgDir\*.ini") -Force -ErrorAction SilentlyContinue
  Remove-Item (Join-Path $dest "$cfgDir\accounts.dat") -Force -ErrorAction SilentlyContinue   # saved accounts of whoever installed the terminal
}
Remove-Item (Join-Path $dest "Logs\*") -Force -Recurse -ErrorAction SilentlyContinue
Remove-Item (Join-Path $dest "logs\*") -Force -Recurse -ErrorAction SilentlyContinue
Remove-Item (Join-Path $dest "$mql\Logs\*") -Force -Recurse -ErrorAction SilentlyContinue

# report which broker servers this terminal knows (the terminal can only log in to servers in this list)
foreach ($cfgDir in @("config", "Config")) {
  $sd = Join-Path $dest "$cfgDir\servers.dat"
  if (Test-Path $sd) {
    $b = [IO.File]::ReadAllBytes($sd); $n = $b.Length
    $text = [Text.Encoding]::ASCII.GetString($b) + "`n" + [Text.Encoding]::Unicode.GetString($b, 0, $n - ($n % 2)) + "`n" + [Text.Encoding]::Unicode.GetString($b, 1, ($n - 1) - (($n - 1) % 2))
    $names = [regex]::Matches($text, "$Broker-MT[45][A-Za-z]+[0-9]*", "IgnoreCase") | ForEach-Object { $_.Value } | Sort-Object -Unique
    Write-Host "Servers known to this terminal ($($names.Count)): $($names -join ', ')"
    if (-not ($names | Where-Object { $_ -match "Trial|Demo" })) {
      Write-Host "WARNING: no demo (Trial/Demo) servers found. Open the SOURCE terminal, choose File > Open an Account, type '$Broker', wait for the list to load, close the terminal, then run this script again." -ForegroundColor Yellow
    }
  }
}
Write-Host "Template ready: $dest" -ForegroundColor Green
Write-Host "Restart the agent so it reports the new template:  Restart-Service TradingAgent"
