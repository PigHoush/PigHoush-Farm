"""本机盘信息：盘符 → 是固态还是机械、型号、容量。

模型库要按盘组织，就得知道哪块盘是 SSD。以前界面上没这项数据，"这个库在机械盘上"
只能靠人记 —— 也正是"老是命中机械盘那份、加载卡十几分钟"一直没被看见的原因。

只调一次 PowerShell（Get-Partition 与 Get-PhysicalDisk 按 DiskNumber 对上），
结果落 `cache/drives.json`，一天内复用。取不到就返回空字典：界面只是不显示介质
标签，绝不能因为某块盘的 WMI 查询失败让模型库整页打不开。
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

CACHE_TTL = 86400.0  # 一天。插拔外接盘想立刻看到，界面上的「重新扫描」会传 fresh

_PS = r"""
$rows = @()
try {
  $disks = @{}
  foreach ($d in (Get-PhysicalDisk -ErrorAction SilentlyContinue)) {
    $disks[[int]$d.DeviceId] = $d
  }
  $free = @{}
  foreach ($v in (Get-Volume -ErrorAction SilentlyContinue)) {
    if (-not $v.DriveLetter) { continue }
    $free[([string]$v.DriveLetter) + ':'] = [int64]$v.SizeRemaining
  }
  foreach ($p in (Get-Partition -ErrorAction SilentlyContinue)) {
    if (-not $p.DriveLetter) { continue }
    $d = $disks[[int]$p.DiskNumber]
    $lt = ([string]$p.DriveLetter) + ':'
    $rows += [pscustomobject]@{
      letter = $lt
      media  = $(if ($d) { [string]$d.MediaType } else { '' })
      bus    = $(if ($d) { [string]$d.BusType } else { '' })
      model  = $(if ($d) { [string]$d.FriendlyName } else { '' })
      bytes  = [int64]$p.Size
      free   = [int64]($free[$lt])
    }
  }
} catch { }
$rows | ConvertTo-Json -Compress -Depth 4
"""


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _probe() -> dict[str, dict]:
    try:
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
            capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    text = _decode(cp.stdout or b"").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if isinstance(data, dict):
        data = [data]
    out: dict[str, dict] = {}
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        letter = str(row.get("letter") or "").strip().upper()
        if not letter:
            continue
        media = str(row.get("media") or "").strip()
        # MediaType 有时是 "Unspecified"，那种情况当未知处理，别硬标成机械盘
        if media.lower() not in ("ssd", "hdd"):
            media = ""
        out[letter] = {
            "media": media.upper(),
            "bus": str(row.get("bus") or "").strip(),
            "model": str(row.get("model") or "").strip(),
            "bytes": int(row.get("bytes") or 0),
            "free": int(row.get("free") or 0),
        }
    return out


def scan(cache_dir: Path, fresh: bool = False) -> dict[str, dict]:
    f = Path(cache_dir) / "drives.json"
    now = time.time()
    if not fresh and f.is_file():
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            if now - float(doc.get("_at") or 0) < CACHE_TTL:
                got = doc.get("drives")
                if isinstance(got, dict):
                    return got
        except (OSError, ValueError, TypeError):
            pass
    rows = _probe()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"_at": now, "drives": rows}, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
    except OSError:
        pass
    return rows


def of(letter: str, table: dict[str, dict]) -> dict:
    return table.get((letter or "").strip().upper()) or {}


def summarize(table: dict[str, dict]) -> dict:
    """给界面顶部用的一行账：几块固态、几块机械。"""
    ssd = sum(1 for v in table.values() if v.get("media") == "SSD")
    hdd = sum(1 for v in table.values() if v.get("media") == "HDD")
    return {"ssd": ssd, "hdd": hdd, "total": len(table)}


def as_list(table: dict[str, dict]) -> list[dict]:
    """按盘符排序摊平成列表，给「点盘就扫」那排盘条用。

    这里**不过滤**任何一块盘：用户的库可能在哪块盘他自己清楚，界面替他藏盘就是
    又替他做主（"点哪个盘就扫哪个"要求盘先得看得见）。取不到介质信息的也照样列，
    只是不带 SSD/HDD 标签。
    """
    out: list[dict] = []
    for letter in sorted(table):
        v = table[letter] or {}
        out.append({
            "letter": letter,
            "media": str(v.get("media") or ""),
            "bus": str(v.get("bus") or ""),
            "model": str(v.get("model") or ""),
            "bytes": int(v.get("bytes") or 0),
            "free": int(v.get("free") or 0),
        })
    return out