<# 停止 PigHoush Farm：只结束监听 config.json 里 app.port 的那个进程。
   不扫目录、不动 engines / nodepacks / sources，也不打断已启动的 ComfyUI——
   关闭 Farm 只停服务，这是既定口径。 #>
param([switch]$DryRun)

$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$rootNorm = $root.TrimEnd('\') + '\'

function Close-AppWindow {
  $profileDir = Join-Path $root 'data\app-window'
  try {
    $wins = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
      ($_.Name -eq 'msedge.exe' -or $_.Name -eq 'chrome.exe') -and $_.CommandLine -and $_.CommandLine -like "*$profileDir*"
    })
    foreach ($w in $wins) {
      try { Stop-Process -Id $w.ProcessId -Force -ErrorAction SilentlyContinue } catch { }
    }
    if ($wins.Count -gt 0) {
      Write-Host ("关闭独立窗口（进程 " + (($wins | ForEach-Object { $_.ProcessId }) -join ',') + "）")
    }
  } catch { }
}

Write-Host "== 停止 PigHoush Farm ==" -ForegroundColor Cyan
Write-Host "  目录：$root"

$port = 0
$cfgPath = Join-Path $root 'config.json'
if (Test-Path -LiteralPath $cfgPath) {
  try {
    $cfg = Get-Content -Raw -LiteralPath $cfgPath -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.app -and $cfg.app.port) { $port = [int]$cfg.app.port }
    elseif ($cfg.port) { $port = [int]$cfg.port }
  } catch { }
}
if ($port -le 0) {
  Write-Host "  config.json 里读不到 app.port，无法定位 Farm 服务，未做任何操作。" -ForegroundColor Red
  exit 1
}
Write-Host "  端口：$port（来自 config.json）"

$conns = @(Get-NetTCPConnection -LocalPort $port -State Listen)
if ($conns.Count -eq 0) {
  Close-AppWindow
  Write-Host "  Farm 没有在跑：$port 端口无监听。" -ForegroundColor Green
  exit 0
}

$targets = @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
Write-Host "  监听进程：$($targets -join ', ')"
if ($DryRun) {
  Write-Host "  [DryRun] 只列不动。" -ForegroundColor Yellow
  exit 0
}

foreach ($id in $targets) {
  $p = Get-CimInstance Win32_Process -Filter "ProcessId=$id"
  if (-not $p) { continue }
  $exe = [string]$p.ExecutablePath
  if ($exe -and -not $exe.StartsWith($rootNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
    Write-Host "  PID $id 的可执行文件不在 Farm 目录下（$exe），跳过，避免误杀。" -ForegroundColor Yellow
    continue
  }
  Write-Host ("  停止 PID {0}  {1}" -f $id, (Split-Path -Leaf $exe))
  Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

if (@(Get-NetTCPConnection -LocalPort $port -State Listen).Count -gt 0) {
  Write-Host "  $port 仍在监听，停止未完成。" -ForegroundColor Red
  exit 1
}
Close-AppWindow
Write-Host "  已停止，端口 $port 已释放（引擎与 ComfyUI 未动）。" -ForegroundColor Green
exit 0