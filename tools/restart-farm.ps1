# PigHoush Farm · 重启管理界面（带体检）
# 只重启监听 app.port 的那个 serve.py；不动环境里的 ComfyUI 进程，也不动引擎。
# 体检内容：先问 /api/state 有没有环境正在跑，有就默认不重启（-Force 才继续，且只重启界面）。
param(
    [switch]$NoBrowser,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfgPath = Join-Path $root 'config.json'
if (-not (Test-Path -LiteralPath $cfgPath)) { throw "缺 config.json：$cfgPath" }
$cfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$port = [int]$cfg.app.port
$url = "http://127.0.0.1:$port"

function Get-FarmPid0 {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess }
    return 0
}

function Test-Port([int]$p) {
    $t = New-Object System.Net.Sockets.TcpClient
    try {
        $ok = $t.ConnectAsync('127.0.0.1', $p).Wait(600)
        return $ok -and $t.Connected
    } catch { return $false } finally { $t.Dispose() }
}

# ---- 体检 1：有没有环境正在跑 ----
$busy = @()
if (Test-Port $port) {
    try {
        $st = Invoke-RestMethod -Uri "$url/api/state" -NoProxy -TimeoutSec 6
        $busy = @($st.envs | Where-Object { $_.running } | ForEach-Object { $_.name })
    } catch { }
}
if ($busy.Count -and -not $Force) {
    Write-Output ("有环境正在跑：" + ($busy -join '、') + "。没重启。要先处理它，或者加 -Force（只重启管理界面，环境进程不受影响）")
    exit 2
}

# ---- 体检 2：这个端口是不是本目录的 serve.py ----
$pid0 = Get-FarmPid0
if ($pid0) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$pid0" -ErrorAction SilentlyContinue
    $mine = $proc -and $proc.CommandLine -and $proc.CommandLine -like "*$root\app\serve.py*"
    if (-not $mine) {
        Write-Output "端口 $port 被别的程序占着（pid $pid0），不是这个目录的 Farm。没动它。"
        exit 3
    }
    Write-Output "停止旧实例 pid $pid0"
    Stop-Process -Id $pid0 -ErrorAction Stop
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 300
        if (-not (Test-Port $port)) { break }
    }
    if (Test-Port $port) { Write-Output "停不掉：pid $pid0 仍在监听 $port"; exit 4 }
}

# ---- 启动 ----
$start = Join-Path $PSScriptRoot 'start-farm.ps1'
$argsList = @{}
if ($NoBrowser) { $argsList['NoBrowser'] = $true }
& $start @argsList

for ($i = 0; $i -lt 25; $i++) {
    Start-Sleep -Milliseconds 400
    if (Test-Port $port) { break }
}
if (Test-Port $port) {
    $ver = ''
    try { $ver = (Invoke-RestMethod -Uri "$url/api/state" -NoProxy -TimeoutSec 6).app.version } catch { }
    Write-Output "已重启：$url  $ver"
    exit 0
}
Write-Output "起来后 10 秒没应答，看日志：$(Join-Path $root 'logs\farm.log')"
exit 5