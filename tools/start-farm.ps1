# PigHoush Farm · 启动本地管理界面（8819）
# 端口只从 config.json 读，本脚本不写死端口；解释器优先用 config.json 的 runtime.python，
# 没有就按顺序探 engines\*\python\python.exe（借用型引擎目录本来就是 junction）。
param([switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfgPath = Join-Path $root 'config.json'
if (-not (Test-Path $cfgPath)) {
    # 仓库里只带 config.example.json（本机配置不进 git）；克隆后第一次跑就地生成一份。
    $example = Join-Path $root 'config.example.json'
    if (-not (Test-Path $example)) { throw "缺 config.json，也没有 config.example.json：$cfgPath" }
    Copy-Item -LiteralPath $example -Destination $cfgPath
    Write-Output "已从 config.example.json 生成 config.json（改扫描根/资产库/代理都在这个文件里）"
}
$cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json

# 配置里的路径一律是 token（<ROOT>/<DATA>），搬目录不用改配置
$dataRoot = [string]$cfg.data_root
$dataRoot = $dataRoot.Replace('<ROOT>', $root).Replace('/', '\')
if (-not $dataRoot) { $dataRoot = $root }
function Expand-Cfg([string]$v) {
    if (-not $v) { return $v }
    return $v.Replace('<ROOT>', $root).Replace('<DATA>', $dataRoot).Replace('/', '\')
}

$py = Expand-Cfg ([string]$cfg.runtime.python)
if (-not $py -or -not (Test-Path $py)) {
    $cand = Get-ChildItem -Path (Join-Path $dataRoot 'engines') -Directory -ErrorAction SilentlyContinue |
            ForEach-Object { Join-Path $_.FullName 'python\python.exe' } |
            Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $cand) { throw "找不到可用的 python：config.json 的 runtime.python 没配，engines\ 里也没有" }
    $py = $cand
}

$port = [int]$cfg.app.port
$url = "http://127.0.0.1:$port"
$busy = $false
try { $null = Invoke-RestMethod -Uri "$url/api/state" -TimeoutSec 2; $busy = $true } catch { }

if ($busy) {
    Write-Output "Farm 已在运行：$url"
} else {
    Start-Process -FilePath $py -ArgumentList (Join-Path $root 'app\serve.py') -WindowStyle Hidden
    Start-Sleep -Seconds 2
    Write-Output "已启动：$url  (python = $py)"
}
if (-not $NoBrowser) { Start-Process $url }