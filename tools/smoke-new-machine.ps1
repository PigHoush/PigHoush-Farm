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
#   .\tools\smoke-new-machine.ps1 -Work D:\smoke   # 换工作根（默认 <仓库>\cache\smoke）
#
# 工作根默认在仓库所在盘，不落 %TEMP%：一次全量验收要占 13~14 GB，
# 放系统盘会平白吃掉 C 盘一节。uv / pip 的包缓存也一并钉到这里。
#
# 退出码：0 = 全过；1 = 有一步失败（失败项会列在最后）。
param(
    [int]$Port = 8899,
    [switch]$Full,
    [switch]$Keep,
    [string]$Proxy = '',
    [string]$PythonExe = '',
    [string]$Repo = 'https://github.com/PigHoush/PigHoush-Farm.git',
    [string]$Work = ''      # 工作根，默认 <仓库>\cache\smoke；别留给 %TEMP%，见下方注释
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

# Windows PowerShell 5.1 下，原生命令只要往 stderr 写一句话（`git clone` 的
# "Cloning into ..." 就够），配上 `2>&1` 和本脚本的 $ErrorActionPreference='Stop'，
# 会抛 NativeCommandError 把整个验收脚本当场掐断——而真正的新机恰恰是 5.1。
# 统一走这个包装：调用期间把偏好降成 Continue，退出码单独存 $script:lastRc，
# 输出按行转成字符串再返回（免得 ErrorRecord 对象混进字符串流）。
function Invoke-Native {
    param([scriptblock]$Block)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $Block 2>&1 | ForEach-Object { "$_" })
    } finally {
        $script:lastRc = $LASTEXITCODE
        $ErrorActionPreference = $prev
    }
    return $lines
}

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

# 4xx/5xx 时 Invoke-RestMethod 只把状态行放进 Exception.Message，服务端真正说的那句
# {"ok":false,"msg":"…"} 在 ErrorDetails.Message 里。不读它，400 就只剩一句「Bad Request」，
# 等于把唯一有用的信息扔了——本机第一次跑全量就是因此卡在「建环境报错：400」查不下去。
function Err-Text {
    param($Err)
    $head = $Err.Exception.Message
    $body = $null
    if ($Err.ErrorDetails -and $Err.ErrorDetails.Message) { $body = $Err.ErrorDetails.Message }
    if (-not $body) { return $head }
    try {
        $o = $body | ConvertFrom-Json
        if ($o.msg) { return "$head｜服务端：$($o.msg)" }
    } catch { }
    return "$head｜$body"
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

# 工作根：默认放在仓库所在盘的 cache\smoke，而不是 %TEMP%。
# 一次全量验收会当场产出 13~14 GB（torch 引擎 + 物化环境 + uv/pip 包缓存），
# 落在系统盘上就是白吃 C 盘一节，而这些字节没有任何理由待在系统盘。
# uv 与 pip 的缓存默认也在 %LOCALAPPDATA%，同样在系统盘，一并钉到工作根下。
if (-not $Work) { $Work = Join-Path (Split-Path $PSScriptRoot -Parent) 'cache\smoke' }
$Work = [IO.Path]::GetFullPath($Work)
New-Item -ItemType Directory -Force -Path $Work | Out-Null
$env:UV_CACHE_DIR = Join-Path $Work '_uvcache'
$env:PIP_CACHE_DIR = Join-Path $Work '_pipcache'
$tmp = Join-Path $Work ("farm-smoke-" + (Get-Date -Format 'yyyyMMdd-HHmmss'))

$workDrive = (Get-Item -LiteralPath $Work).PSDrive
Write-Output "PigHoush Farm · 新机验收"
if ($workDrive) {
    Write-Output "  工作根: $Work  （$($workDrive.Name): 可用 $([math]::Round($workDrive.Free / 1GB, 1)) GB）"
} else {
    Write-Output "  工作根: $Work"
}
Write-Output "  临时目录: $tmp"
Write-Output "  端口: $Port  模式: $(if ($Full) { '全量' } else { '轻量' })"
if ($Full -and $workDrive -and $workDrive.Free -lt 20GB) {
    Write-Output "  !! 警告：该盘可用不足 20 GB，一次全量验收约需 14 GB，可能中途写满"
}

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
Invoke-Native { & git @cloneArgs } | ForEach-Object { "     $_" }
if ($script:lastRc -ne 0 -or -not (Test-Path (Join-Path $tmp 'app\serve.py'))) {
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
# 别用 Set-Content -Encoding UTF8：Windows PowerShell 5.1 会写 BOM，
    # 而 Farm 读 config.json 的是 json.load —— 带 BOM 直接抛
    # 「Unexpected UTF-8 BOM」。5.1 是本脚本的主场，所以这里显式写无 BOM。
    $json = $cfg | ConvertTo-Json -Depth 8
    [IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
Pass "config.json 已生成（port=$Port$(if ($Proxy) { "，net.proxy=$Proxy" })）"

# ---- 4. 起服务 ----
# 走仓库自带的 start-farm.ps1，而不是在这里重写一遍解释器探测：
# 探测链（config.runtime.python → engines\*\python\python.exe → PATH → py 启动器）本身就是
# 新机最容易断的一环，验它才有意义。本机验证时用 -PythonExe 指定解释器即可。
Step '拉起本地服务（仓库自带 tools\start-farm.ps1）'
$startScript = Join-Path $tmp 'tools\start-farm.ps1'
$launched = $true
try {
    Invoke-Native { & $startScript -NoBrowser } | ForEach-Object { "     $_" }
} catch {
    Fail "启动脚本失败：$(Err-Text $_)"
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

# ---- 5. 界面路径验收（注入零资产态）----
# 为什么要单独验：这个脚本直接打 API，API 一直是通的；出问题的一直是界面。
# v0.11.55 修的那个死结就是这样漏的——脚本全过，人在界面点「开始建」直接失败，
# 提示还指向一个零环境时打不开的面板。
#
# 不要求这台机器真的是零资产：在页面里把 /api/comfyver 与 /api/engines 的响应改成空，
# 就能在任意树上复现「什么都没有」的那一屏。只读，不点拉取、不建任何东西。
Step '界面路径验收（注入零资产态）'
$html = Get-Content (Join-Path $tmp 'web\index.html') -Raw -Encoding UTF8
$need = [ordered]@{
    'btnWfPullSrc'    = '无快照时的「先拉一版 ComfyUI 源码」按钮'
    'btnWfGoEngine'   = '无引擎时的「去建一个引擎」按钮'
    'newWfPullSource' = '就地拉源码的处理函数'
    'noSnap'          = '快照为空的判断'
    'noEng'           = '引擎为空的判断'
    # 下面三个是脚本自己调用的入口：它们改名时浏览器断言会静默失败（只记一句跳过），
    # 那样这一步就退化成「什么都不验也全过」，必须在静态层抓住。
    'newWfUse'        = '灌工作流进 ⓪ 屏的入口（脚本要用）'
    'newWfBuildForm'  = '渲染建环境表单的入口（脚本要用）'
    'newWfBuildOpen'  = '建环境表单的展开标志（脚本要用）'
}
$miss = @($need.Keys | Where-Object { $html -notmatch [regex]::Escape($_) })
if ($miss.Count -eq 0) {
    Pass "前端源码含零资产引导的 $($need.Count) 个符号（含脚本依赖的三个入口）"
} else {
    Fail ('前端缺符号：' + (($miss | ForEach-Object { $need[$_] }) -join '；'))
}

# 真渲染断言需要 Edge + node（CDP 要 WebSocket，PowerShell 里手写很不划算）。
# 缺任一个就跳过并说清原因：静态契约已经过了，不能因为验不了就判失败。
$edge = @(
    (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'),
    (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe')
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
$node = Get-Command node -ErrorAction SilentlyContinue
if (-not $edge -or -not $node) {
    Note "本机没有 $(if (-not $edge) { 'Edge' } else { 'node' })，界面渲染断言跳过（静态契约已过）"
} else {
    $cdpPort = $Port + 400
    $jsPath = Join-Path $Work ("farm-smoke-ui-" + (Get-Date -Format 'HHmmss') + ".cjs")
    $profDir = Join-Path $Work ("farm-smoke-prof-" + (Get-Date -Format 'HHmmss'))
    New-Item -ItemType Directory -Force -Path $profDir | Out-Null
    $js = @'
const PORT = Number(process.argv[2]);
const CDP = Number(process.argv[3]);
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  let page = null;
  for (let i = 0; i < 40 && !page; i++) {
    try {
      const l = await (await fetch(`http://127.0.0.1:${CDP}/json/list`)).json();
      page = l.find(t => String(t.url).includes(String(PORT)));
    } catch (e) { }
    if (!page) await sleep(250);
  }
  if (!page) throw new Error('CDP 里没有目标页面');
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let mid = 0; const w = new Map();
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.id && w.has(m.id)) { const x = w.get(m.id); w.delete(m.id); m.error ? x.reject(new Error(JSON.stringify(m.error))) : x.resolve(m.result); }
  };
  const send = (method, params = {}) => new Promise((res, rej) => { const id = ++mid; w.set(id, { resolve: res, reject: rej }); ws.send(JSON.stringify({ id, method, params })); });
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws 打不开')); });
  const ev = async e => {
    const r = await send('Runtime.evaluate', { expression: e, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0, 300));
    return r.result.value;
  };
  await send('Page.enable');
  for (let i = 0; i < 40; i++) {
    const n = await ev(`document.querySelectorAll('#envList .pf').length`);
    if (n > 0 || await ev('!!window.state')) break;
    await sleep(250);
  }
  // 注入零资产态：只伪造这两个只读接口，其余请求照原样走
  await ev(`(function(){
    if (window.__smokeEmpty) return 1;
    window.__smokeEmpty = 1;
    const real = window.fetch;
    const J = o => new Response(JSON.stringify(o), { status: 200, headers: { 'Content-Type': 'application/json' } });
    window.fetch = async function(u, o){
      const url = String(u);
      if (url.includes('/api/comfyver') && !url.includes('/pull')) {
        return J({ local: [], tags: [{ tag: 'v0.42.1' }], tags_msg: '', mirror: false });
      }
      if (url.split('?')[0].endsWith('/api/engines')) return J({ items: [] });
      return real(u, o);
    };
    return 1;
  })()`);
  const wf = { nodes: [{ id: 1, type: 'KSampler', mode: 0, inputs: [], outputs: [] },
                       { id: 2, type: 'VAEDecode', mode: 0, inputs: [], outputs: [] }], links: [] };
  await ev(`newWfUse(${JSON.stringify(wf)}, 'smoke.json'); 1`);
  await sleep(600);
  await ev(`newWfBuildOpen = true; newWfBuildForm(); 1`);
  for (let i = 0; i < 80; i++) {
    const t = await ev(`(document.getElementById('newWfBuild')||{}).innerText || ''`);
    if (t && !t.includes('正在读')) break;
    await sleep(400);
  }
  const out = await ev(`({
    hasPull: !!document.getElementById('btnWfPullSrc'),
    hasEng: !!document.getElementById('btnWfGoEngine'),
    startDisabled: !!(document.getElementById('btnWfStart')||{}).disabled,
    text: ((document.getElementById('newWfBuild')||{}).innerText || '').split('\\n').filter(Boolean).slice(0, 8)
  })`);
  console.log('RESULT ' + JSON.stringify(out));
  process.exit(0);
})().catch(e => { console.log('RESULT ' + JSON.stringify({ error: e.message })); process.exit(1); });
'@
    Set-Content -LiteralPath $jsPath -Value $js -Encoding UTF8
    $ep = Start-Process -FilePath $edge -ArgumentList @(
        '--headless=new', '--disable-gpu', '--no-sandbox', '--hide-scrollbars',
        "--user-data-dir=$profDir", '--window-size=1400,1600',
        "--remote-debugging-port=$cdpPort", '--remote-allow-origins=*',
        "http://127.0.0.1:$Port/?new=1"
    ) -PassThru
    try {
        Start-Sleep -Seconds 6
        $raw = Invoke-Native { & node $jsPath $Port $cdpPort }
        $line = @($raw | Where-Object { $_ -match '^RESULT ' }) | Select-Object -Last 1
        if (-not $line) {
            Fail "界面断言没有输出：$($raw -join ' / ')"
        } else {
            $ui = ($line -replace '^RESULT ', '') | ConvertFrom-Json
            if ($ui.error) {
                Note "界面断言出错，跳过：$($ui.error)"
            } else {
                if ($ui.hasPull) { Pass '无快照时出现「先拉一版 ComfyUI 源码」' } else { Fail '无快照时没出现「先拉一版 ComfyUI 源码」——新机会点「开始建」直接失败' }
                if ($ui.hasEng) { Pass '无引擎时出现「去建一个引擎」' } else { Fail '无引擎时没出现「去建一个引擎」' }
                if ($ui.startDisabled) { Pass '缺东西时「开始建」是禁用的' } else { Fail '缺东西时「开始建」仍可点——点了会失败' }
                if ($ui.text -and @($ui.text).Count -gt 0) { Note ('表单首屏：' + (@($ui.text) -join ' | ')) }
            }
        }
    } finally {
        if ($ep -and -not $ep.HasExited) { Stop-Process -Id $ep.Id -Force -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath $jsPath -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $profDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# ---- 6. 拉 ComfyUI 源码 ----
Step '拉 ComfyUI 源码快照'
$ref = ''
try {
    $cv = Invoke-Api -Path '/api/comfyver' -Timeout 60
    if ($cv.tags -and @($cv.tags).Count -gt 0) { $ref = [string](@($cv.tags)[0].tag) }
} catch {
    Note "读远端 tag 失败：$(Err-Text $_)"
}
if (-not $ref) { $ref = 'v0.49.3'; Note "远端读不到，回落到已知可用版本 $ref" }
Note "目标版本：$ref"
try {
    # ref 走 JSON body；走 query 也行，两者接口都认
    $null = Invoke-Api -Path '/api/comfyver/pull' -Method Post -Body @{ ref = $ref } -Timeout 60
} catch {
    Fail "拉源码接口报错：$(Err-Text $_)"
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

# ---- 7. uv ----
Step 'uv 可用性'
$uvReady = $false
$uv = Invoke-Api -Path '/api/uvboot'
if ($uv.ok) {
    Pass "uv 就绪：$($uv.version)"
    $uvReady = $true
} elseif ($Full) {
    # 新 clone 的仓里不带 tools\bin\uv.exe。全量模式要真建引擎，所以这里把「干净机器
    # 点界面下载 uv」那一步也走一遍——否则第 8 步才失败，等于漏验一段真实链路。
    Note "本机没有 uv：$($uv.msg)"
    Note '全量模式要先补 uv，走 POST /api/uvboot（约 15 MB）'
    try {
        $dl = Invoke-Api -Path '/api/uvboot' -Method 'Post' -Timeout 300
        Note "下载返回：ok=$($dl.ok) $($dl.msg)"
    } catch {
        Note "下载请求报错：$(Err-Text $_)"
    }
    $again = Invoke-Api -Path '/api/uvboot'
    if ($again.ok) {
        Pass "uv 自举完成：$($again.version) → $($again.path)"
        $uvReady = $true
    } else {
        Fail "uv 自举失败：$($again.msg)"
    }
} else {
    Note "本机没有 uv：$($uv.msg)"
    Note '建引擎与装环境会在这一步被拦，界面提供「下载 uv」按钮（约 15 MB）'
}

if (-not $Full) {
    Write-Output ''
    Write-Output '轻量模式结束（clone / 配置自举 / 界面路径 / 源码 / uv 五项已验）。加 -Full 继续建引擎与建环境。'
} elseif (-not $uvReady) {
    # uv 没补上就别去建引擎了：那一步必然失败，还要白等几分钟。
    Note 'uv 没就绪，跳过第 8–10 步（建引擎 / 建环境 / 预检）'
    Fail 'uv 未就绪，全量链路走不下去'
} else {
    # ---- 8. 建引擎 ----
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
            Fail "建引擎接口报错：$(Err-Text $_)"
        }
        $ej = Wait-ApiJob -Path '/api/engine/job' -MaxSec 1800
        if ($ej -and $ej.status -eq 'done') { Pass "引擎 $engId 建成" } else { Fail "引擎没建成：$($ej.status)$($ej.msg)" }

        # ---- 9. 建环境 + 物化 ----
        if ($ej -and $ej.status -eq 'done') {
            Step '建环境（空白新建）+ 物化'
            # 两个参数不是一回事，混用会 400：
            #   create 的 source 要快照**目录的绝对路径**（后端 Path(source) 直接读它，前端传的也是 d.path）
            #   materialize 的 package 要快照**名字**（sources\wt 下的目录名）
            $snapDir = @($snaps)[0]
            $snapName = $snapDir.Name
            $snapPath = [uri]::EscapeDataString($snapDir.FullName)
            $envName = 'smoke-test'
            $createUrl = "/api/create?name=$envName&source=$snapPath&engine=$engId"
            Note "建环境 source=$($snapDir.FullName)"
            $created = $false
            try {
                $null = Invoke-Api -Path $createUrl -Method Post -Timeout 60
                # create 是后台线程：不等它 done 就调 materialize，只会拿到「环境不存在：xxx」，
                # 那是个假错误，跟真正的原因（源码路径不对）差着十万八千里。
                $cj = Wait-ApiJob -Path "/api/job?name=$envName" -MaxSec 600
                if ($cj -and $cj.status -eq 'done') {
                    Pass "环境 $envName 建成（端口 $($cj.port)）"
                    $created = $true
                } else {
                    Fail "建环境没成：$($cj.status) $($cj.msg)"
                }
            } catch {
                Fail "建环境报错：$(Err-Text $_)"
            }

            if ($created) {
                try {
                    $null = Invoke-Api -Path ("/api/materialize?name=$envName&package=$snapName") -Method Post -Timeout 60
                    # /api/job 没有 done 字段，判完成只能看 status。用 $mj.done 会永远为 null，
                    # 于是物化明明成功了也报失败。
                    $mj = Wait-ApiJob -Path "/api/job?name=$envName" -MaxSec 1800
                    if ($mj -and $mj.status -eq 'done') { Pass '物化完成（含装基础依赖）' } else { Fail "物化未完成：$($mj.status) $($mj.msg)" }
                } catch {
                    Fail "物化报错：$(Err-Text $_)"
                }
            }

            # ---- 10. 预检 ----
            if ($created) {
                Step '预检'
                try {
                    $pf = Invoke-Api -Path "/api/preflight?name=$envName" -Timeout 300
                    $block = @($pf.rows | Where-Object { $_.level -eq 'block' }).Count
                    if ($block -eq 0) { Pass "预检 $($pf.ok)/$(@($pf.rows).Count)，block 0" } else { Fail "预检有 $block 条 block" }
                } catch {
                    Fail "预检报错：$(Err-Text $_)"
                }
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
} elseif ($script:fails.Count -gt 0) {
    # 有失败就留现场：临时目录里躺着服务端日志和刚建出来的引擎，删掉就再也查不下去了。
    Note "有 $($script:fails.Count) 项失败，临时目录保留供排查（含 logs\farm.log）：$tmp"
    Note '确认不需要后手动删除即可'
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