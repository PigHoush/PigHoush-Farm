# PigHoush Farm · 新机验收（smoke test）
#
# 目的：在一台没有 Farm 的机器上，只 clone 源码能不能一路跑到能启动。
# 做法：临时目录 clone → 配置自举 → 拉 ComfyUI 源码 →（可选）建引擎 → 建环境 → 预检，
#       验完自动清理。全程不碰本机已有的 Farm 实例：端口默认 8899，进程按端口定位。
#
# 用法：
#   .\tools\smoke-new-machine.ps1                  # 轻量：clone + 配置 + 源码（约 1 分钟）
#   .\tools\smoke-new-machine.ps1 -Full            # 全量：再建引擎 + 建环境 + 预检（下载 2–3 GB，约 15 分钟）
#   .\tools\smoke-new-machine.ps1 -Proxy http://127.0.0.1:7899
#   .\tools\smoke-new-machine.ps1 -Keep            # 保留临时目录，便于排查
#
# 退出码：0 = 全过；1 = 有一步失败（失败项会列在最后）。
param(
    [int]$Port = 8899,
    [switch]$Full,
    [switch]$Keep,
    [string]$Proxy = '',
    [string]$PythonExe = '',
    [string]$Repo = 'https://github.com/PigHoush/PigHoush-Farm.git'
)

$ErrorActionPreference = 'Stop'
$script:step = 0
$script:fails = @()

function Step([string]$Text) {
    $script:step++
    Write-Output ''
    Write-Output "[$script:step] $Text"
}
function Pass([string]$Text) { Write-Output "     PASS  $Text" }
function Fail([string]$Text) { Write-Output "     FAIL  $Text"; $script:fails += $Text }
function Note([string]$Text) { Write-Output "     ..    $Text" }

# 调本机 API。请求 127.0.0.1 前必须摘掉 HTTP(S)_PROXY，否则会走代理拿到 502；
# 摘完要还原，因为后面的 git 下载仍需要它。
function Invoke-Api {
    param([string]$Path, [string]$Method = 'Get', $Body = $null, [int]$Timeout = 30)
    $savedH = $env:HTTP_PROXY
    $savedS = $env:HTTPS_PROXY
    $env:HTTP_PROXY = ''
    $env:HTTPS_PROXY = ''
    try {
        $uri = "http://127.0.0.1:$Port$Path"
        if ($Method -eq 'Post') {
            if ($null -ne $Body) {
                $json = $Body | ConvertTo-Json -Compress -Depth 6
                return Invoke-RestMethod -Uri $uri -Method Post -Body $json -ContentType 'application/json' -TimeoutSec $Timeout
            }
            return Invoke-RestMethod -Uri $uri -Method Post -TimeoutSec $Timeout
        }
        return Invoke-RestMethod -Uri $uri -TimeoutSec $Timeout
    } finally {
        $env:HTTP_PROXY = $savedH
        $env:HTTPS_PROXY = $savedS
    }
}

# 等后台任务结束。判据用 done/status，不看 state 里的派生字段——
# 物化结束的那一刻 materialized 可能已经为真，但自动装依赖和预检还没跑完。
function Wait-ApiJob {
    param([string]$Path, [int]$MaxSec = 1200)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $MaxSec) {
        Start-Sleep 2
        try { $j = Invoke-Api -Path $Path -Timeout 15 } catch { continue }
        if ($j.done -or $j.status -in @('done', 'error', 'failed')) { return $j }
    }
    return $null
}

$tmp = Join-Path $env:TEMP ("farm-smoke-" + (Get-Date -Format 'yyyyMMdd-HHmmss'))
Write-Output "PigHoush Farm · 新机验收"
Write-Output "  临时目录: $tmp"
Write-Output "  端口: $Port  模式: $(if ($Full) { '全量' } else { '轻量' })"

# ---- 1. 前置 ----
Step '前置检查'
$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git) {
    Fail '本机没有 git。脚本本身就是要验「新机能不能跑」，但 clone 得先有 git'
    Write-Output ''
    Write-Output '结论：前置不满足，未继续。'
    exit 1
}
Pass "git $(& git --version 2>&1)"
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    Fail "端口 $Port 已被占用，换一个：-Port 8898"
    exit 1
}
Pass "端口 $Port 空闲"

# ---- 2. clone ----
Step 'clone 公开仓（--depth 1）'
$cloneArgs = @()
if ($Proxy) { $cloneArgs += @('-c', "http.proxy=$Proxy") }
$cloneArgs += @('clone', '--depth', '1', $Repo, $tmp)
& git @cloneArgs 2>&1 | ForEach-Object { "     $_" }
if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $tmp 'app\serve.py'))) {
    Fail 'clone 失败'
    Write-Output ''
    Write-Output '结论：clone 未通过。'
    exit 1
}
$bytes = (Get-ChildItem $tmp -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
Pass ("clone 完成，{0:N1} MB" -f ($bytes / 1MB))

# ---- 3. 配置自举 ----
Step '配置自举（config.example.json → config.json）'
$cfgPath = Join-Path $tmp 'config.json'
$example = Join-Path $tmp 'config.example.json'
if (-not (Test-Path $example)) {
    Fail '仓库里没有 config.example.json'
    exit 1
}
$cfg = Get-Content $example -Raw -Encoding UTF8 | ConvertFrom-Json
$cfg.app.port = $Port
if ($Proxy) {
    if (-not $cfg.net) { $cfg | Add-Member -NotePropertyName net -NotePropertyValue ([pscustomobject]@{}) -Force }
    $cfg.net | Add-Member -NotePropertyName proxy -NotePropertyValue $Proxy -Force
}
if ($PythonExe) {
    if (-not $cfg.runtime) { $cfg | Add-Member -NotePropertyName runtime -NotePropertyValue ([pscustomobject]@{}) -Force }
    $cfg.runtime | Add-Member -NotePropertyName python -NotePropertyValue $PythonExe -Force
}
$cfg | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $cfgPath -Encoding UTF8
Pass "config.json 已生成（port=$Port$(if ($Proxy) { "，net.proxy=$Proxy" })）"

# ---- 4. 起服务 ----
# 走仓库自带的 start-farm.ps1，而不是在这里重写一遍解释器探测：
# 探测链（config.runtime.python → engines\*\python\python.exe → PATH → py 启动器）本身就是
# 新机最容易断的一环，验它才有意义。本机验证时用 -PythonExe 指定解释器即可。
Step '拉起本地服务（仓库自带 tools\start-farm.ps1）'
$startScript = Join-Path $tmp 'tools\start-farm.ps1'
$launched = $true
try {
    & $startScript -NoBrowser 2>&1 | ForEach-Object { "     $_" }
} catch {
    Fail "启动脚本失败：$($_.Exception.Message)"
    $launched = $false
}
$ready = $false
$st = $null
for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    try { $st = Invoke-Api -Path '/api/state' -Timeout 3; $ready = $true; break } catch { }
}
if (-not $ready) {
    if ($launched) { Fail "服务 20 秒没应答，日志：$(Join-Path $tmp 'logs\farm.log')" }
    Write-Output ''
    Write-Output '结论：服务没起来。'
    exit 1
}
Pass "服务已就绪：$($st.app.name) v$($st.app.version)，环境 $(@($st.envs).Count) 个"
if (@($st.envs).Count -ne 0) { Note '全新 clone 应该是 0 个环境，这里有值说明不是干净树' }

# ---- 5. 拉 ComfyUI 源码 ----
Step '拉 ComfyUI 源码快照'
$ref = ''
try {
    $cv = Invoke-Api -Path '/api/comfyver' -Timeout 60
    if ($cv.tags -and @($cv.tags).Count -gt 0) { $ref = [string](@($cv.tags)[0].tag) }
} catch {
    Note "读远端 tag 失败：$($_.Exception.Message)"
}
if (-not $ref) { $ref = 'v0.49.3'; Note "远端读不到，回落到已知可用版本 $ref" }
Note "目标版本：$ref"
try {
    # ref 走 JSON body；走 query 也行，两者接口都认
    $null = Invoke-Api -Path '/api/comfyver/pull' -Method Post -Body @{ ref = $ref } -Timeout 60
} catch {
    Fail "拉源码接口报错：$($_.Exception.Message)"
}
$sw = [Diagnostics.Stopwatch]::StartNew()
$snaps = $null
while ($sw.Elapsed.TotalSeconds -lt 600) {
    Start-Sleep 3
    $snaps = Get-ChildItem (Join-Path $tmp 'sources\wt') -Directory -ErrorAction SilentlyContinue
    if ($snaps -and @($snaps).Count -gt 0) { break }
}
if ($snaps -and @($snaps).Count -gt 0) {
    Pass "快照落地 $(@($snaps).Count) 个：$(@($snaps).Name -join ', ')（$([int]$sw.Elapsed.TotalSeconds) 秒）"
} else {
    Fail '没有快照目录，源码没拉下来'
}

# ---- 6. uv ----
Step 'uv 可用性'
$uv = Invoke-Api -Path '/api/uvboot'
if ($uv.ok) {
    Pass "uv 就绪：$($uv.version)"
} else {
    Note "本机没有 uv：$($uv.msg)"
    Note '建引擎与装环境会在这一步被拦，界面提供「下载 uv」按钮（约 15 MB）'
    if ($Full) { Fail '全量模式下需要 uv' }
}

if (-not $Full) {
    Write-Output ''
    Write-Output '轻量模式结束（clone / 配置自举 / 源码 / uv 四项已验）。加 -Full 继续建引擎与建环境。'
} else {
    # ---- 7. 建引擎 ----
    Step '建引擎（真下 torch，2–3 GB）'
    $presets = Invoke-Api -Path '/api/engine/presets'
    if (-not $presets.presets -or @($presets.presets).Count -eq 0) {
        Fail '没有可用的引擎组合推荐'
    } else {
        $p = @($presets.presets)[0]
        $engId = "smoke-" + (Get-Date -Format 'HHmmss')
        $spec = @{
            id          = $engId
            python      = $p.python
            torch       = $p.torch
            torchvision = $p.torchvision
            torchaudio  = $p.torchaudio
            index       = $p.index
        }
        Note "组合：python $($p.python) / torch $($p.torch)"
        try {
            $null = Invoke-Api -Path '/api/engine/build' -Method Post -Body $spec -Timeout 60
        } catch {
            Fail "建引擎接口报错：$($_.Exception.Message)"
        }
        $ej = Wait-ApiJob -Path '/api/engine/job' -MaxSec 1800
        if ($ej -and $ej.status -eq 'done') { Pass "引擎 $engId 建成" } else { Fail "引擎没建成：$($ej.status)$($ej.msg)" }

        # ---- 8. 建环境 + 物化 ----
        if ($ej -and $ej.status -eq 'done') {
            Step '建环境（空白新建）+ 物化'
            $snap = ($snaps | Select-Object -First 1).Name
            $envName = 'smoke-test'
            try {
                $null = Invoke-Api -Path ("/api/create?name=$envName&source=$snap&engine=$engId") -Method Post -Timeout 60
                $null = Wait-ApiJob -Path "/api/job?name=$envName" -MaxSec 600
                $null = Invoke-Api -Path ("/api/materialize?name=$envName&package=$snap") -Method Post -Timeout 60
                $mj = Wait-ApiJob -Path "/api/job?name=$envName" -MaxSec 1800
                if ($mj -and $mj.done) { Pass '物化完成' } else { Fail "物化未完成：$($mj.status)$($mj.msg)" }
            } catch {
                Fail "建环境报错：$($_.Exception.Message)"
            }

            # ---- 9. 预检 ----
            Step '预检'
            try {
                $pf = Invoke-Api -Path "/api/preflight?name=$envName" -Timeout 300
                $block = @($pf.rows | Where-Object { $_.level -eq 'block' }).Count
                if ($block -eq 0) { Pass "预检 $($pf.ok)/$(@($pf.rows).Count)，block 0" } else { Fail "预检有 $block 条 block" }
            } catch {
                Fail "预检报错：$($_.Exception.Message)"
            }
        }
    }
}

# ---- 清理 ----
Write-Output ''
Step '清理'
$conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($conn) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
    Start-Sleep 1
    Pass "已停服务（pid $($conn.OwningProcess)）"
}
if ($Keep) {
    Note "保留临时目录：$tmp"
} else {
    try {
        Add-Type -AssemblyName Microsoft.VisualBasic
        [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($tmp, 'OnlyErrorDialogs', 'SendToRecycleBin')
        Pass '临时目录已送回收站'
    } catch {
        Note "自动清理失败，请手动删除：$tmp"
    }
}

# ---- 汇总 ----
Write-Output ''
if ($script:fails.Count -eq 0) {
    Write-Output "全部通过（$script:step 步）。"
    exit 0
}
Write-Output "有 $($script:fails.Count) 项失败："
$script:fails | ForEach-Object { "  - $_" }
exit 1