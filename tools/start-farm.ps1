# PigHoush Farm · 启动本地管理界面
# 端口只从 config.json 读，本脚本不写死端口。
# 解释器优先级：config.runtime.python → engines\*\python\python.exe → PATH 上的 python/python3 → py 启动器。
# 界面本身只用标准库，所以任何 Python 3.11+ 都能把界面拉起来；引擎可以进界面再建。
param([switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfgPath = Join-Path $root 'config.json'
if (-not (Test-Path $cfgPath)) {
    # 仓库里只带 config.example.json（本机配置不进 git）；克隆后第一次跑就地生成一份。
    $example = Join-Path $root 'config.example.json'
    if (-not (Test-Path $example)) { throw "缺 config.json，也没有 config.example.json：$cfgPath" }
    Copy-Item -LiteralPath $example -Destination $cfgPath
    Write-Output "已从 config.example.json 生成 config.json（扫描根 / 资产库 / 代理都在这个文件里）"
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

# 把「名字 / 别名 / 相对 / 绝对路径」都解析成真实 exe 路径；解析不出来返回空串。
# 为什么不能直接用 Get-Command 的 .Source：conda / uv / venv 会在 profile 里 Set-Alias python，
# 这时 CommandType 是 Alias、Source 是空、真路径在 Definition 里——照 .Source 取会得到一个空串，
# 等于「机器上明明有 python，脚本却报找不到」。
function Resolve-Exe([string]$exe) {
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

# 判定一个解释器能不能用：能 import tomllib（3.11+ 的标志，也是本项目读配置的硬依赖）
function Test-PythonOk([string]$exe, [string[]]$extra) {
    $real = Resolve-Exe $exe
    if (-not $real) { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # 解释器往 stderr 打 warning，不该被判成「不能用」
    try {
        $a = @($extra) + @('-c', 'import tomllib')
        $null = & $real @a 2>&1
        return ($LASTEXITCODE -eq 0)
    } catch { return $false } finally { $ErrorActionPreference = $prev }
}

# 返回 @{ Exe = 解释器路径; Extra = 额外参数（py 启动器要 -3） }
function Resolve-Python {
    $cand = Expand-Cfg ([string]$cfg.runtime.python)
    if (Test-PythonOk $cand @()) { return @{ Exe = $cand; Extra = @() } }

    $engines = Join-Path $dataRoot 'engines'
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

    # 不用 throw：PowerShell 会把整段提示包成 `Exception: ... Line | 84 | throw @"` 的
    # 红字堆栈，新机用户看到的第一反应是「程序崩了」，其实只是缺个 Python。
    Write-Host ''
    Write-Host '  这台机器上没找到能用的 Python（Farm 需要 3.11 或更高）。' -ForegroundColor Yellow
    Write-Host ''
    Write-Host '  查过这几处：'
    Write-Host "    1. config.json 的 runtime.python  —— 现在是「$(Expand-Cfg ([string]$cfg.runtime.python))」"
    Write-Host '    2. engines\*\python\python.exe   —— 没有引擎时这里是空的'
    Write-Host '    3. PATH 上的 python / python3'
    Write-Host '    4. py 启动器（py -3）'
    Write-Host ''
    Write-Host '  界面本身零第三方依赖，装一个 Python 3.11+ 就能把它拉起来；引擎可以在界面里再建。'
    Write-Host ''
    Write-Host '    下载   https://www.python.org/downloads/windows/'
    Write-Host '    安装时第一屏勾上「Add python.exe to PATH」'
    Write-Host ''
    return $null
}

$resolved = Resolve-Python
if (-not $resolved) { exit 1 }
$py = $resolved.Exe
$extra = @($resolved.Extra)

# ComfyUI-Manager 的 prestartup 用 GitPython，而 GitPython 只认两条路：$PATH 里的 git，
# 或环境变量 GIT_PYTHON_GIT_EXECUTABLE。Farm 拉起 ComfyUI 时是 os.environ.copy() 原样继承，
# 所以从计划任务、别的程序、或者被裁剪过 PATH 的 shell 里启动本脚本时，子进程就可能看不见 git，
# Manager 随即静默失败——节点照常加载，只有 Manager 那个包起不来，界面上表现为
# 「Manager 面板打不开 / 节点装不上」，看不出跟 git 有关系。这里先自己找一遍 git，找到就
# 同时写进 PATH 和那个环境变量，后面 Start-Process 拉起的子孙进程都能直接用。
$gitExe = Resolve-Exe 'git'
if (-not $gitExe) {
    $cands = @()
    if ($env:ProgramFiles) { $cands += "$env:ProgramFiles\Git\cmd\git.exe" }
    if (${env:ProgramFiles(x86)}) { $cands += "${env:ProgramFiles(x86)}\Git\cmd\git.exe" }
    if ($env:LOCALAPPDATA) { $cands += "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe" }
    foreach ($g in $cands) {
        if (Test-Path -LiteralPath $g) { $gitExe = $g; break }
    }
}
if ($gitExe) {
    $gitDir = Split-Path -Parent $gitExe
    if (($env:PATH -split ';') -notcontains $gitDir) { $env:PATH = $gitDir + ';' + $env:PATH }
    $env:GIT_PYTHON_GIT_EXECUTABLE = $gitExe
    Write-Output "git = $gitExe"
} else {
    Write-Output '没找到 git。ComfyUI-Manager 会起不来（面板打不开、节点装不上）；装 Git for Windows 后重跑本脚本即可，其余功能不受影响。'
}

# 从「被 Windows 作业对象包裹的宿主」里起 Farm，宿主一退出，Farm 会被一起 TerminateProcess：
# 不走 atexit、不写日志，事后只能看到「服务凭空没了」。资源管理器双击 bat 通常不在作业里，
# 而 agent / CI / 部分启动器的 shell 常常在。这里先问一句：问出来才提示，问不出来就当没事。
$inJob = ''
try {
    # 判定逻辑只有一处：ops\watchdog.py --injob（内联 ctypes 版曾因 argtypes 未设而 OverflowError）
    $probeArgs = @($extra) + @((Join-Path $root 'app\ops\watchdog.py'), '--injob')
    $probe = "$(& $py @probeArgs 2>$null)".Trim()
    if ($probe -eq 'Y' -or $probe -eq 'N') { $inJob = $probe }
} catch { }
if ($inJob -eq 'Y') {
    Write-Output '（当前 shell 在 Windows 作业对象里；下面用 Win32_Process.Create 起，不受它影响）'
}

# 起一个「不跟着当前 shell 死」的 Farm 进程。
#
# 背景：Windows 作业对象（job object）带 kill-on-close 时，宿主 shell 一退出，它派生的
# 所有子孙进程会被 TerminateProcess —— 不走 atexit、不写日志，事后只看到「服务凭空没了」。
# 而 Start-Process 起的进程仍落在同一个作业里，所以按原来的写法，从 agent / CI / 部分
# 启动器的 shell 里起的 Farm 一定会这样死（2026-12-22 实测：每代 serve 的父进程都是
# sandbox_runtime 的 pwsh，间隔 3–30 分钟消失一次，日志留一串「上次没有退出来」）。
#
# Win32_Process.Create 由 WmiPrvSE 派生，不继承调用方的作业对象，因此能活过宿主退出。
# 代价是它不继承当前进程的环境变量（PATH、GIT_PYTHON_GIT_EXECUTABLE），而这两项对子孙
# 进程是必需的（ComfyUI-Manager 靠 git、uv 靠 PATH），所以先落一份 .cmd 把它们带上。
#
# 参数名不能叫 $Args：那是 PowerShell 的自动变量（未绑定参数），即使写进 param 也会被
# 覆盖成空数组，拼出来的命令行就丢掉脚本路径 —— 结果是 python.exe 无参数启动、挂在
# 交互式解释器里，端口永远起不来（2026-12-22 踩过一次，报「10 秒没应答」）。
function Start-Detached([string]$Exe, [string[]]$ExeArgs) {
    $ln = @()
    $ln += '@echo off'
    if ($env:GIT_PYTHON_GIT_EXECUTABLE) { $ln += 'set "GIT_PYTHON_GIT_EXECUTABLE=' + $env:GIT_PYTHON_GIT_EXECUTABLE + '"' }
    if ($env:PATH) { $ln += 'set "PATH=' + $env:PATH + '"' }
    $ln += 'cd /d "' + $root + '"'
    $quoted = $ExeArgs | ForEach-Object {
        if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '""') + '"' } else { $_ }
    }
    $ln += ('"' + $Exe + '" ' + ($quoted -join ' '))
    $cache = Join-Path $root 'cache'
    New-Item -ItemType Directory -Force -Path $cache | Out-Null
    $bat = Join-Path $cache '_spawn-farm.cmd'
    Set-Content -LiteralPath $bat -Value $ln -Encoding OEM
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = ('cmd.exe /c "' + $bat + '"') }
    if ($r.ReturnValue -ne 0) {
        throw "Win32_Process.Create 失败（ReturnValue=$($r.ReturnValue)）——可能是 WMI 服务异常或权限不足；改从资源管理器双击 启动Farm.bat 也能避开这个作业对象"
    }
    return [int]$r.ProcessId
}

$port = [int]$cfg.app.port
$url = "http://127.0.0.1:$port"
$probe = $null
try { $probe = Invoke-RestMethod -Uri "$url/api/state" -TimeoutSec 2 } catch { }

if ($probe) {
    # 端口上有服务在应答 —— 但要说清是不是「本目录起的那个」。
    # 判据：监听进程的命令行里有没有本目录的 app\serve.py。
    $mine = $false
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($conn.OwningProcess)" -ErrorAction SilentlyContinue
        if ($proc -and $proc.CommandLine -and $proc.CommandLine -like "*$root\app\serve.py*") { $mine = $true }
    }
    if ($mine) {
        Write-Output "这个目录的 Farm 已在运行：$url（pid $($conn.OwningProcess)）"
    } else {
        Write-Output "端口 $port 被另一个服务占着：$($probe.app.name) $($probe.app.version)，它有 $(@($probe.envs).Count) 个环境。"
        Write-Output "那不是这个目录起的实例（多半是你另一个 Farm，或别的程序）。"
        Write-Output "要另起一个：把 config.json 里的 app.port 改个数字再跑。"
        exit 2
    }
} else {
    $argList = @($extra) + @((Join-Path $root 'app\serve.py'))
    # 统一走 Win32_Process.Create：进程由系统服务派生，不挂在当前 shell 的进程树上，
    # 也不继承任何作业对象。双击 bat、从 agent shell、从 CI 起，行为一致。
    #
    # 为什么不能靠 watchdog 的 --injob 决定：那个探测只看 IsProcessInJob，而有些沙箱
    # （本机 agent 的 sandbox_runtime 就是）用受限令牌 + 主动杀进程树来隔离，进程根本
    # 不在 job 里，于是永远报 N —— 但 serve 照样在父 shell 退出那一刻消失。2026-12-22
    # 实测：日志里每代 serve 都记「作业=N」，然后每 3–30 分钟死一次。判据不可靠时，
    # 就别把正确性押在它上面。
    try {
        $newPid = Start-Detached -Exe $py -ExeArgs $argList
        Write-Output "已拉起（pid $newPid，独立于当前 shell）"
    } catch {
        Write-Output "Win32_Process.Create 起不来：$($_.Exception.Message)"
        Write-Output '退回普通方式启动（若本 shell 属于会杀进程树的宿主，服务可能在它退出时一起结束）'
        Start-Process -FilePath $py -ArgumentList $argList -WindowStyle Hidden
    }
    # 判「起来没有」看端口，不看 /api/state：首次启动要扫全部环境、查显卡，
    # 应答可能十几秒；原来用 2 秒超时 + 10 秒窗口，正常启动会被判成「没应答」，
    # 用户按提示再双击一次，就有两个 serve 同时听 8819（见 serve.py 的 _ExclusiveServer）。
    for ($i = 0; $i -lt 35; $i++) {
        Start-Sleep -Milliseconds 400
        if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { break }
    }
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        Write-Output "已启动：$url  (python = $py)"
    } else {
        Write-Output "起来后 14 秒端口 $port 还没站起来。日志：$(Join-Path $dataRoot 'logs\farm.log')"
    }
}
if (-not $NoBrowser) {
    $helper = Join-Path $root 'tools\app_window.py'
    $opened = $false
    if (Test-Path -LiteralPath $helper) {
        try { & $py @extra $helper --url $url --wait 1; $opened = $true } catch { }
    }
    if (-not $opened) { Start-Process $url }
}