<#
.SYNOPSIS
    PigHoush Farm 碎片文件清理器：只清白名单里的可再生垃圾，默认干跑。

.DESCRIPTION
    为什么要单独一个脚本：十万级小文件送回收站会让系统卡死——回收站要逐个文件记账，
    清空时还要再遍历一遍。这里一律 **直接删**，不进回收站；并且在删之前先把清单、
    文件数、体积打出来给人过目。

    删除范围是白名单，不是「整个目录」：
      · __pycache__ / *.pyc                         Python 字节码，可再生
      · cache\tmp\ 与 cache\*.tmp                   本工具自己的临时落点
      · web\_preview\                               界面静态预览产物
      · profiles\*\state\logs\comfy-*.log           引擎日志，只删超过 Days 天的
      · logs\*.log                                  管理器日志，同样按天数
      · %TEMP%\farm-*                               本工具的一次性临时目录
    绝不触碰：assets、engines、sources、nodepacks、profiles 下的 input/output、
    以及回收站本身（回收站要清请单独按盘处置，见 -PurgeRecycle 说明）。

.PARAMETER Root
    工具根目录，默认脚本所在目录的上一级（tools\ 的父目录）。

.PARAMETER Days
    日志保留天数，默认 14。只作用于 *.log。

.PARAMETER Apply
    真删。不加这个参数就是干跑：只列清单与统计，一个文件都不动。

.PARAMETER PurgeRecycle
    额外把 Root 所在盘的回收站整盘清空（rd /s /q 直删，不经 Shell）。
    这是**永久删除**该盘回收站里的全部内容，必须显式给这个开关，且只在 -Apply 时生效。

.EXAMPLE
    .\clean-junk.ps1                 # 干跑，看会删什么
    .\clean-junk.ps1 -Apply          # 真删
    .\clean-junk.ps1 -Apply -PurgeRecycle -Root "D:\PigHoush Studio WebUI\PigHoush Farm"
#>
[CmdletBinding()]
param(
    [string]$Root = (Split-Path -Parent (Split-Path -Parent $PSCommandPath)),
    [int]$Days = 14,
    [switch]$Apply,
    [switch]$PurgeRecycle
)

$ErrorActionPreference = 'Stop'
$UTF8 = [System.Text.Encoding]::UTF8

function Write-Head([string]$Text) {
    Write-Host ""
    Write-Host "== $Text ==" -ForegroundColor Cyan
}

function New-Bucket([string]$Name) {
    [pscustomobject]@{ Name = $Name; Paths = New-Object System.Collections.ArrayList; Files = 0; Bytes = 0 }
}

# 统计一个路径（文件或目录）的文件数与体积
function Measure-Path($Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return @(0, 0) }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return @(0, 0) }
    if ($item.PSIsContainer) {
        $n = 0; $b = 0
        Get-ChildItem -LiteralPath $Path -Recurse -Force -File -ErrorAction SilentlyContinue | ForEach-Object {
            $n++; $b += $_.Length
        }
        return @($n, $b)
    }
    return @(1, [int64]$item.Length)
}

# 直删：文件多就走 robocopy 空目录镜像（比 Remove-Item 快一个量级）
function Remove-Fast($Path, [int]$Count) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $isDir = (Get-Item -LiteralPath $Path -Force).PSIsContainer
    if ($isDir -and $Count -ge 2000) {
        $empty = Join-Path $env:TEMP ("farm-empty-" + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $empty -Force | Out-Null
        try {
            & robocopy $empty $Path /MIR /NFL /NDL /NJH /NJS /NC /NS /NP /R:1 /W:1 | Out-Null
        } finally {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $empty -Recurse -Force -ErrorAction SilentlyContinue
        }
    } elseif ($isDir) {
        Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
    } else {
        Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    }
}

$cutoff = (Get-Date).AddDays(-$Days)
$buckets = New-Object System.Collections.ArrayList

# ── 1. Python 字节码 ───────────────────────────────────────────────
$b = New-Bucket "__pycache__ / *.pyc"
# 只在代码目录里找，绝不从 Root 递归：Root 下挂着 assets / engines / sources
# 几十万文件，整根递归会让本脚本自己变成卡顿源。
foreach ($dir in @("app", "tools", "tests", "web")) {
    $base = Join-Path $Root $dir
    if (-not (Test-Path -LiteralPath $base)) { continue }
    Get-ChildItem -LiteralPath $base -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        ForEach-Object { [void]$b.Paths.Add($_.FullName) }
    Get-ChildItem -LiteralPath $base -Recurse -Force -File -Filter "*.pyc" -ErrorAction SilentlyContinue |
        ForEach-Object { [void]$b.Paths.Add($_.FullName) }
}
[void]$buckets.Add($b)

# ── 2. 工具自身的临时落点 ──────────────────────────────────────────
$b = New-Bucket "cache\tmp\ 与 cache\*.tmp"
$tmpDir = Join-Path $Root "cache\tmp"
if (Test-Path -LiteralPath $tmpDir) { [void]$b.Paths.Add($tmpDir) }
$cacheDir = Join-Path $Root "cache"
if (Test-Path -LiteralPath $cacheDir) {
    Get-ChildItem -LiteralPath $cacheDir -Force -File -Filter "*.tmp" -ErrorAction SilentlyContinue |
        ForEach-Object { [void]$b.Paths.Add($_.FullName) }
}
[void]$buckets.Add($b)

# ── 3. 界面静态预览产物 ────────────────────────────────────────────
$b = New-Bucket "web\_preview\"
$pv = Join-Path $Root "web\_preview"
if (Test-Path -LiteralPath $pv) { [void]$b.Paths.Add($pv) }
[void]$buckets.Add($b)

# ── 4. 超期日志（引擎 + 管理器） ───────────────────────────────────
$b = New-Bucket "超期日志（>$Days 天）"
$logDirs = @((Join-Path $Root "logs"))
$profiles = Join-Path $Root "profiles"
if (Test-Path -LiteralPath $profiles) {
    Get-ChildItem -LiteralPath $profiles -Directory -Force -ErrorAction SilentlyContinue | ForEach-Object {
        $logDirs += (Join-Path $_.FullName "state\logs")
    }
}
foreach ($d in $logDirs) {
    if (-not (Test-Path -LiteralPath $d)) { continue }
    Get-ChildItem -LiteralPath $d -Force -File -Filter "*.log" -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $cutoff } |
        ForEach-Object { [void]$b.Paths.Add($_.FullName) }
}
[void]$buckets.Add($b)

# ── 5. 本工具在 %TEMP% 的一次性目录 ───────────────────────────────
$b = New-Bucket "%TEMP%\farm-*"
Get-ChildItem -LiteralPath $env:TEMP -Force -Directory -Filter "farm-*" -ErrorAction SilentlyContinue |
    ForEach-Object { [void]$b.Paths.Add($_.FullName) }
[void]$buckets.Add($b)

# ── 统计 ──────────────────────────────────────────────────────────
Write-Head "扫描 $Root"
foreach ($bk in $buckets) {
    $seen = @{}
    foreach ($p in @($bk.Paths)) {
        if ($seen.ContainsKey($p)) { continue }
        $seen[$p] = $true
        $m = Measure-Path $p
        $bk.Files += $m[0]
        $bk.Bytes += $m[1]
    }
}

$totalFiles = ($buckets | Measure-Object -Property Files -Sum).Sum
$totalBytes = ($buckets | Measure-Object -Property Bytes -Sum).Sum
$totalGB = [math]::Round($totalBytes / 1GB, 3)

foreach ($bk in $buckets) {
    $gb = [math]::Round($bk.Bytes / 1GB, 3)
    $state = if ($bk.Files -gt 0) { "{0} 个 / {1} GB" -f $bk.Files, $gb } else { "无" }
    Write-Host ("  {0,-26} {1}" -f $bk.Name, $state)
}
Write-Host ""
Write-Host ("合计可清理：{0} 个文件 / {1} GB" -f $totalFiles, $totalGB) -ForegroundColor Yellow

if ($totalFiles -eq 0) {
    Write-Host "没有可清理的东西。" -ForegroundColor Green
    if (-not $PurgeRecycle) { return }
}

# ── 执行 ──────────────────────────────────────────────────────────
if (-not $Apply) {
    Write-Host ""
    Write-Host "这是干跑：没有删除任何文件。确认清单无误后加 -Apply 真删。" -ForegroundColor Yellow
} else {
    Write-Head "开始删除（直删，不进回收站）"
    foreach ($bk in $buckets) {
        $n = 0; $nf = 0
        foreach ($p in @($bk.Paths)) {
            $m = Measure-Path $p
            if ($m[0] -eq 0) { continue }
            Remove-Fast $p $m[0]
            if (-not (Test-Path -LiteralPath $p)) { $n++; $nf += $m[0] }
        }
        Write-Host ("  {0,-26} 已清 {1} 处 / {2} 个文件" -f $bk.Name, $n, $nf)
    }
}

# ── 回收站（显式开关 + Apply 才动） ────────────────────────────────
if ($PurgeRecycle) {
    $drive = (Split-Path -Qualifier $Root).TrimEnd(':')
    if (-not $drive) { Write-Host "取不到盘符，跳过回收站" -ForegroundColor Yellow; return }
    if (-not $Apply) {
        Write-Host ("  回收站：将清空 {0}: 盘回收站（干跑未执行）" -f $drive) -ForegroundColor Yellow
        return
    }
    Write-Head ("清空 {0}: 盘回收站（永久删除）" -f $drive)
    $bin = "${drive}:\`$Recycle.Bin"
    if (Test-Path -LiteralPath $bin) {
        cmd /c "rd /s /q `"$bin`"" 2>$null
        Write-Host ("  {0} 已清理（系统会自动重建）" -f $bin)
    } else {
        Write-Host "  该盘没有回收站目录，跳过"
    }
}

Write-Host ""
Write-Host "完成。" -ForegroundColor Green