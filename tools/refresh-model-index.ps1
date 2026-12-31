<#
.SYNOPSIS
    刷新 Farm 的 Comfy-Org 官方模型索引（app\data\model_urls.json）。

.DESCRIPTION
    Farm 给「缺失模型」配下载地址时，第二级靠这份表：按文件名在 Comfy-Org
    官方组织里完全相等地找权重文件。官方会持续上新仓，隔段时间跑一次这个脚本。

    优先用引擎自带 python；找不到就退回系统 python。

.PARAMETER Proxy
    代理地址，如 http://127.0.0.1:7899。默认读 Fly 的 runtime\config.yaml 里的
    mixed-port（读不到则 127.0.0.1:7899）。huggingface.co 国内必须走代理。

.PARAMETER NoProxy
    强制直连（在墙外或已有透明代理时用）。

.EXAMPLE
    .\tools\refresh-model-index.ps1

.EXAMPLE
    .\tools\refresh-model-index.ps1 -NoProxy
#>
[CmdletBinding()]
param(
    [string]$Proxy = '',
    [switch]$NoProxy
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $PSScriptRoot 'refresh-model-index.py'
if (-not (Test-Path -LiteralPath $script)) { throw "找不到 $script" }

# 1) 找 python：引擎优先
$py = ''
$enginePy = Get-ChildItem -LiteralPath (Join-Path $root 'engines') -Directory -ErrorAction SilentlyContinue |
    ForEach-Object { Join-Path $_.FullName 'python\python.exe' } |
    Where-Object { Test-Path -LiteralPath $_ } |
    Select-Object -First 1
if ($enginePy) { $py = $enginePy }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = (Get-Command python).Source }
else { throw '找不到 python：既没有 engines\*\python\python.exe，PATH 里也没有 python' }

# 2) 定代理
if (-not $NoProxy -and -not $Proxy) {
    $flyRoot = Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'PigHoush Fly'
    $flyCfg = if ($env:PIG_HOUSH_FLY_CFG) { $env:PIG_HOUSH_FLY_CFG } else { Join-Path $flyRoot 'runtime\config.yaml' }
    $port = 7899
    if (Test-Path -LiteralPath $flyCfg) {
        $m = Select-String -LiteralPath $flyCfg -Pattern '^\s*mixed-port:\s*(\d+)' | Select-Object -First 1
        if ($m) { $port = [int]$m.Matches[0].Groups[1].Value }
    }
    if ($env:PIG_HOUSH_PROXY_PORT) { $port = [int]$env:PIG_HOUSH_PROXY_PORT }
    $Proxy = "http://127.0.0.1:$port"
}

$pyArgs = @($script)
if ($NoProxy) { $pyArgs += @('--proxy', '') }
elseif ($Proxy) { $pyArgs += @('--proxy', $Proxy) }

Write-Host "python : $py"
Write-Host "proxy  : $(if ($NoProxy) { '直连' } else { $Proxy })"
Write-Host ''

& $py @pyArgs
$code = $LASTEXITCODE
if ($code -ne 0) { Write-Host "`n刷新失败（退出码 $code）" -ForegroundColor Red; exit $code }

# 3) 提示重启：索引是进程内懒加载的，改了文件要重启管理界面才生效
Write-Host ''
Write-Host '索引已更新。Farm 进程内做了缓存，重启管理界面后生效：' -ForegroundColor Yellow
Write-Host '  .\tools\restart-farm.ps1 -Force -NoBrowser'
exit 0