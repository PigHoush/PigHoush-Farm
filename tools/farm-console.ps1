# PigHoush Farm · 控制台（命令行菜单）
#
# 为什么要有它：GUI 是给自己用的，但「启一下/停一下/看看状态/翻日志」这几件小事不该双击三层。
# 这份脚本只做四件事，全部走 config.json 里的端口与路径，不写死任何盘符或端口。
#   - 启动 Farm（后台，可顺带开浏览器）
#   - 停止 Farm（只停监听该端口的那个进程，不动引擎、不动 ComfyUI）
#   - 看状态（版本、环境清单、谁在跑、显卡占用）
#   - 看日志尾部（farm.log）
# 不改任何配置、不删任何文件。想改端口请改 config.json。

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfgPath = Join-Path $root 'config.json'
if (-not (Test-Path $cfgPath)) {
    # 同 start-farm.ps1：仓库只带模板，第一次跑就地生成
    $example = Join-Path $root 'config.example.json'
    if (-not (Test-Path $example)) { throw "缺 config.json，也没有 config.example.json：$cfgPath" }
    Copy-Item -LiteralPath $example -Destination $cfgPath
    Write-Output "已从 config.example.json 生成 config.json"
}

function Get-Cfg {
    Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
}

# 配置里的路径是 token（<ROOT>/<DATA>），搬目录不改配置
function Get-DataRoot {
    $raw = [string](Get-Cfg).data_root
    $v = $raw.Replace('<ROOT>', $root).Replace('/', '\')
    if (-not $v) { return $root }
    return $v
}

function Expand-Cfg([string]$v) {
    if (-not $v) { return $v }
    return $v.Replace('<ROOT>', $root).Replace('<DATA>', (Get-DataRoot)).Replace('/', '\')
}

function Get-Port { [int](Get-Cfg).app.port }

function Get-Url { "http://127.0.0.1:$(Get-Port)" }

function Test-Farm {
    try { $null = Invoke-RestMethod -Uri "$(Get-Url)/api/state" -TimeoutSec 5; return $true } catch { return $false }
}

function Test-FarmPort {
    # 「起没起来」只看端口在不在听：bind 发生在扫环境、查显卡之前，比 /api/state 早得多。
    # 之前拿 /api/state 判（2 秒超时、总共只等 8 秒），6 个环境首次扫描根本来不及，
    # 于是正常启动被判成「没起来」→ 再起一个 → 两个实例抢同一个端口。
    $c = Get-NetTCPConnection -LocalPort (Get-Port) -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    return [bool]$c
}

function Get-FarmPid {
    $c = Get-NetTCPConnection -LocalPort (Get-Port) -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return [int]$c.OwningProcess }
    return 0
}

function Resolve-Exe([string]$exe) {
    # 把名字 / 别名 / 相对 / 绝对路径都解析成真实 exe；解析不出返回空串。
    # conda / uv / venv 会在 profile 里 Set-Alias python，那时 CommandType=Alias、Source 为空、
    # 真路径在 Definition 里——直接取 .Source 会得到空串，等于「有 python 却报找不到」。
    if (-not $exe) { return '' }
    if (Test-Path -LiteralPath $exe) { return $exe }
    $cmd = Get-Command -Name $exe -ErrorAction SilentlyContinue
    if (-not $cmd) { return '' }
    if ($cmd.CommandType -eq 'Alias') {
        $d = [string]$cmd.Definition
        if (Test-Path -LiteralPath $d) { return $d }
        $cmd = Get-Command -Name $d -ErrorAction SilentlyContinue
        if (-not $cmd) { return '' }
    }
    if ($cmd.Path) { return [string]$cmd.Path }
    if ($cmd.Source) { return [string]$cmd.Source }
    if ($cmd.Definition -and (Test-Path -LiteralPath ([string]$cmd.Definition))) { return [string]$cmd.Definition }
    return ''
}

function Test-PythonOk([string]$exe, [string[]]$extra) {
    # 能 import tomllib 才算可用（3.11+ 的标志，也是本项目读配置的硬依赖）
    $real = Resolve-Exe $exe
    if (-not $real) { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # 解释器往 stderr 打 warning，不该判成「不能用」
    try {
        $a = @($extra) + @('-c', 'import tomllib')
        $null = & $real @a 2>&1
        return ($LASTEXITCODE -eq 0)
    } catch { return $false } finally { $ErrorActionPreference = $prev }
}

function Resolve-Python {
    # 返回 @{ Exe = 解释器; Extra = 额外参数（py 启动器要 -3） }
    # 顺序：配置指定 → 引擎里的 → PATH 的 python/python3 → py 启动器。
    # 界面只用标准库，所以系统装了 Python 3.11+ 就够起界面，引擎可以进界面再建。
    $cfg = Get-Cfg
    $py = Expand-Cfg ([string]$cfg.runtime.python)
    if (Test-PythonOk $py @()) { return @{ Exe = $py; Extra = @() } }

    $engines = Join-Path (Get-DataRoot) 'engines'
    if (Test-Path -LiteralPath $engines) {
        foreach ($d in (Get-ChildItem -Path $engines -Directory -ErrorAction SilentlyContinue)) {
            $p = Join-Path $d.FullName 'python\python.exe'
            if (Test-PythonOk $p @()) { return @{ Exe = $p; Extra = @() } }
        }
    }

    foreach ($name in @('python', 'python3')) {
        $real = Resolve-Exe $name
        if ($real -and (Test-PythonOk $real @())) { return @{ Exe = $real; Extra = @() } }
    }

    $l = Resolve-Exe 'py'
    if ($l -and (Test-PythonOk $l @('-3'))) { return @{ Exe = $l; Extra = @('-3') } }

    throw @"
找不到可用的 Python（需要 3.11 或更高）。查过：config.json 的 runtime.python、
engines\*\python\python.exe、PATH 上的 python/python3、py 启动器，都没有。
界面零第三方依赖，装一个 Python 3.11+ 就能起来（装时勾 Add python.exe to PATH）：
  https://www.python.org/downloads/windows/
"@
}

function Open-FarmWindow {
    $url = Get-Url
    $helper = Join-Path $root 'tools\app_window.py'
    if (Test-Path -LiteralPath $helper) {
        try {
            $r = Resolve-Python
            $a = @($r.Extra) + @($helper, '--url', $url, '--wait', '1')
            & $r.Exe @a
            return
        } catch { }
    }
    Start-Process $url
}

function Start-Farm([switch]$Open) {
    if (Test-Farm) {
        # 端口有应答，但要说清是不是本目录起的（新机上 8819 可能被别的 Farm 或程序占着）
        $p0 = Get-FarmPid
        $mine = $false
        if ($p0) {
            $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$p0" -ErrorAction SilentlyContinue
            if ($proc -and $proc.CommandLine -and $proc.CommandLine -like "*$root\app\serve.py*") { $mine = $true }
        }
        if ($mine) {
            Write-Host "这个目录的 Farm 已经在跑：$(Get-Url)（pid $p0）" -ForegroundColor Yellow
        } else {
            Write-Host "端口 $(Get-Port) 被另一个服务占着（pid $p0），不是这个目录起的实例。" -ForegroundColor Red
            Write-Host "要另起一个：把 config.json 的 app.port 改个数字再试。" -ForegroundColor Red
            return
        }
    } else {
        $r = Resolve-Python
        $py = $r.Exe
        $argList = @($r.Extra) + @((Join-Path $root 'app\serve.py'))
        Start-Process -FilePath $py -ArgumentList $argList -WindowStyle Hidden
        # 判据是「端口在听」，不是「/api/state 答得上来」——首次启动要扫环境、查显卡，
        # 应答可能好几秒；拿它当判据会把正常启动判成失败，然后重复起实例。
        for ($i = 0; $i -lt 35; $i++) {
            Start-Sleep -Milliseconds 400
            if (Test-FarmPort) { break }
        }
        if (-not (Test-FarmPort)) {
            Write-Host "启动后 14 秒端口 $(Get-Port) 还没站起来，先看日志：$(Join-Path (Get-DataRoot) 'logs\farm.log')" -ForegroundColor Red
            return
        }
        Write-Host "已启动：$(Get-Url)   python = $py" -ForegroundColor Green
        if (-not (Test-Farm)) {
            Write-Host "端口已通，但 /api/state 还在加载（环境多时要十几秒），稍等刷新即可。" -ForegroundColor Yellow
        }
    }
    if ($Open) { Open-FarmWindow }
}

function Stop-Farm {
    $pid0 = Get-FarmPid
    if (-not $pid0) { Write-Host "没在跑（端口 $(Get-Port) 没人监听）" -ForegroundColor Yellow; return }
    # 只停监听 Farm 端口的那个进程；引擎与 ComfyUI 是另外的进程，不在这里动
    Stop-Process -Id $pid0 -ErrorAction Stop
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Milliseconds 300
        if (-not (Test-Farm)) { break }
    }
    if (Test-Farm) { Write-Host "停不掉：pid $pid0 仍在应答" -ForegroundColor Red }
    else { Write-Host "已停止（pid $pid0）" -ForegroundColor Green }
}

function Pad([string]$s, [int]$w) {
    # 中文按两格算，否则表头永远错位（PowerShell 的 -f 只数字符数）
    $len = 0
    foreach ($ch in $s.ToCharArray()) { if ([int]$ch -gt 0x2E7F) { $len += 2 } else { $len += 1 } }
    return $s + (' ' * [Math]::Max(0, $w - $len))
}

function Show-Status {
    $cfg = Get-Cfg
    Write-Host ""
    Write-Host "PigHoush Farm $($cfg.app.version)   端口 $(Get-Port)   数据根 $(Get-DataRoot)" -ForegroundColor Cyan
    if (-not (Test-Farm)) {
        Write-Host "服务：没在跑（选 1 或 2 启动）" -ForegroundColor Yellow
        Write-Host ""
        return
    }
    $s = Invoke-RestMethod -Uri "$(Get-Url)/api/state"
    $gpu = if ($s.gpu -and $s.gpu.name) {
        $used = [math]::Round($s.gpu.used / 1024, 1)
        $total = [math]::Round($s.gpu.total / 1024, 1)
        "$($s.gpu.name)  $used/$total GB  占用 $($s.gpu.util)%"
    } else { "—" }
    Write-Host "服务：在跑  pid $(Get-FarmPid)" -ForegroundColor Green
    Write-Host "显卡：$gpu"
    Write-Host ""
    Write-Host (Pad '环境' 16) (Pad '端口' 8) (Pad '状态' 16) (Pad '引擎' 36) '节点 链接/私有'
    Write-Host ('-' * 76)
    foreach ($e in $s.envs) {
        $run = if ($e.running) { "跑着 · pid $($e.pid)" } else { "停着" }
        Write-Host (Pad $e.name 16) (Pad $e.port 8) (Pad $run 16) (Pad $e.engine 36) "$($e.nodes_shared) / $($e.nodes_private)"
    }
    Write-Host ""
}

function Show-Log {
    $log = Join-Path (Get-DataRoot) 'logs\farm.log'
    Write-Host ""
    if (-not (Test-Path $log)) { Write-Host "还没有日志：$log" -ForegroundColor Yellow; Write-Host ""; return }
    Write-Host "最近 25 行 · $log" -ForegroundColor Cyan
    Get-Content $log -Tail 25 -Encoding UTF8
    Write-Host ""
}

function Invoke-Relink {
    Write-Host ""
    Write-Host "重挂链接：把引擎 python 与 base\custom_nodes 的 junction 按当前盘上的池子重接。" -ForegroundColor Cyan
    Write-Host "用在整个文件夹被拷到别的盘/别的机器之后（junction 存的是绝对路径，拷走必断）。"
    if (Test-Farm) {
        Write-Host "Farm 服务正在跑，先停：很多链接正被 python 占着。" -ForegroundColor Yellow
        Stop-Farm
    }
    $r = Resolve-Python
    $extra = @($r.Extra)
    & $r.Exe @extra (Join-Path $root 'app\cli.py') relink
    Write-Host ""
}

function Show-Menu {
    Write-Host ""
    Write-Host "  PigHoush Farm · 控制台" -ForegroundColor Cyan
    Write-Host "  ----------------------------------------"
    Write-Host "   1  启动并打开界面"
    Write-Host "   2  只启动（不弹浏览器）"
    Write-Host "   3  打开界面（不启动）"
    Write-Host "   4  状态：环境清单 / 谁在跑 / 显卡"
    Write-Host "   5  停止 Farm"
    Write-Host "   6  看日志尾部"
    Write-Host "   7  重挂链接（整个文件夹搬过位置之后跑这个）"
    Write-Host "   0  退出"
    Write-Host ""
}

# -Once 供 bat 直启：启动 + 开界面 + 打印状态，然后结束（不留在菜单里）
if ($args -contains '-Once') {
    Start-Farm -Open
    Show-Status
    exit 0
}

while ($true) {
    Show-Menu
    $pick = Read-Host "  选一个"
    switch ($pick.Trim()) {
        '1' { Start-Farm -Open }
        '2' { Start-Farm }
        '3' { if (Test-Farm) { Open-FarmWindow } else { Write-Host "还没启动，先选 1 或 2" -ForegroundColor Yellow } }
        '4' { Show-Status }
        '5' { Stop-Farm }
        '6' { Show-Log }
        '7' { Invoke-Relink }
        '0' { exit 0 }
        default { Write-Host "没有这个选项：$pick" -ForegroundColor Yellow }
    }
}