"""uv 自举：新机只有源码时，装引擎的第一步就缺 uv。

`tools/bin/` 在 `.gitignore` 里，31.5 MB 的 `uv.exe` 不进仓——于是「整个目录拷走」
能跑，「只 git clone 源码」必断：`engine.uv_bin()` 直接 SystemExit，
`/api/engine/build` 回 400「找不到 uv」。之前换盘冷启动验的是「整包复制」，
这条路一直没被真正走过，缺口就藏在那里。

本模块把它补上：从 astral-sh/uv 官方 release 取
`uv-x86_64-pc-windows-msvc.zip`，用同目录的 `.sha256` 校验，解出 `uv.exe`
放进 `tools\\bin\\`。下完落盘，之后 `engine._uv_candidates()` 第二顺位就能命中，
全工程不需要知道这里发生过什么。

为什么不改成「先 pip install uv」绕过去：
  Farm 的引擎池靠 uv 自带 CPython 下载（`uv python install <ver>`）来建第一个
  引擎，新机上本来就没有可信的 python。再去要求一个系统 python，只是把「缺 uv」
  换成「缺 python」，缺口挪了个位置。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from . import fetch, paths

ASSET = "uv-x86_64-pc-windows-msvc.zip"
RELEASES = "https://github.com/astral-sh/uv/releases"
UA = {"User-Agent": "PigHoushFarm/0.11"}


def _base(version: str) -> str:
    """release 前缀：不给版本走 latest/download，给了就走 download/<tag>。"""
    v = (version or "").strip()
    if not v or v.lower() == "latest":
        return f"{RELEASES}/latest/download"
    return f"{RELEASES}/download/{v}"


def target(cfg: dict) -> Path:
    """uv.exe 的落点：`<ROOT>/tools/bin/uv.exe`，与便携包里的位置一致。"""
    return Path(paths.expand("<ROOT>/tools/bin/uv.exe", cfg))


def _opener(proxy: str):
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def version_of(exe: Path) -> str:
    """跑一次 `uv --version`；失败返回空串。

    探状态不该让页面 500：uv 被杀软拦下、位数不对、文件被占，全都只表现为
    「跑不起来」，让人看见一句「本机没有可用的 uv」比抛栈有用。
    """
    try:
        p = subprocess.run(
            [str(exe), "--version"], capture_output=True, text=True, timeout=30
        )
    except Exception:  # noqa: BLE001 — 探测失败就是失败，不区分原因
        return ""
    out = (p.stdout or p.stderr or "").strip()
    return out.splitlines()[0].strip() if out else ""


def probe(cfg: dict) -> dict:
    """本机有没有能用的 uv。先认已有位置（config / tools/bin / PATH），不看落点。"""
    from . import engine  # 循环安全：engine 不 import 本模块

    miss = engine.uv_missing(cfg)
    if not miss:
        exe = engine.uv_bin(cfg)
        return {
            "ok": True,
            "path": str(exe),
            "version": version_of(exe),
            "target": str(target(cfg)),
            "msg": "",
        }
    return {"ok": False, "path": "", "version": "", "target": str(target(cfg)), "msg": miss}


def _remote_sha(url: str, proxy: str) -> str:
    """取 release 里 `.sha256` 文件的哈希。文件形如 `<64 位 hex>  <文件名>`。

    拿不到（404、网络、格式变了）返回空串，由调用方决定「跳过校验继续」——
    宁可少一层校验也不把整条链路卡死，但要把这件事记进返回的 note。
    """
    try:
        req = urllib.request.Request(url, headers=UA)
        with _opener(proxy).open(req, timeout=30) as r:
            text = r.read(8192).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"\b([0-9a-fA-F]{64})\b", text)
    return m.group(1).lower() if m else ""


def _fail_hint(cfg: dict, dest: Path, msg: str, kind: str = "net") -> str:
    """失败时说人话。

    新机最容易卡在这一步，而「下载失败」四个字等于没说：用户不知道是代理、是防火墙、
    还是 GitHub 被墙。两条出路都是真能走通的——
      1. 配 `net.proxy`（uvboot 与 engine 共用这一个开关），重试；
      2. 手动把 uv.exe 放到目标位置 —— 探针会自己认到，不需要重启 Farm。
    """
    proxy = str((cfg.get("net") or {}).get("proxy") or "").strip()
    where = f"{dest.parent}"
    if "404" in msg:
        # 版本号写错会报 404，跟网络无关：别让人去查代理
        return (f"{msg}。这个版本在 release 里不存在 —— 把 config.json 的 net.uv_version 留空"
                f"（走 latest），或填一个真实存在的 tag：{RELEASES}")
    if kind == "blocked":
        # 文件在、跑不起来：几乎都是被杀软/EDR 拦了执行，跟网络无关，别让人去查代理
        return (f"{msg}。文件已经放在 {where}，但执行不了 —— 这是安全软件拦截的典型表现："
                f"把这个目录加进白名单（或临时关掉实时防护）后点「重试」。")
    if kind == "unzip":
        return (f"{msg}。下载到的包不完整或不是预期的 zip：把 {RELEASES} 的 "
                f"{ASSET} 手动下下来解压，uv.exe 放到 {where} 即可。")
    if proxy:
        tail = f"当前在走 net.proxy={proxy}，确认代理在线、能连 github.com。"
    else:
        tail = ("这台机器如果连不上 github.com：在 config.json 的 net.proxy 填本机代理"
                "（如 http://127.0.0.1:7890）后点「重试」。")
    return (f"{msg}。{tail}或者手动下载 {ASSET}（{RELEASES}），"
            f"解压出 uv.exe 放到 {where} —— 放好点一次「重试」就能认到，不用重启 Farm。")


def install(
    cfg: dict,
    *,
    root: Path | None = None,
    version: str = "",
    force: bool = False,
    on_step=None,
    stop=None,
) -> dict:
    """下载并装好 uv。返回 `{ok, path, version, cached, bytes, msg, note}`。

    root 只给验证用（装到临时目录，不碰真 `tools\\bin\\`）；正常调用不传。
    已存在且非 force 直接返回 cached，避免把一个正在用的 uv 覆盖掉。
    """
    def step(msg: str) -> None:
        if on_step:
            on_step(msg)

    dest = (Path(root) / "tools" / "bin" / "uv.exe") if root else target(cfg)
    if dest.exists() and not force:
        return {
            "ok": True,
            "cached": True,
            "path": str(dest),
            "version": version_of(dest),
            "bytes": dest.stat().st_size,
            "msg": "本机已有 uv，未执行下载",
            "note": "",
        }

    proxy = str((cfg.get("net") or {}).get("proxy") or "")
    ver = (version or str((cfg.get("net") or {}).get("uv_version") or "")).strip()
    base = _base(ver)
    zip_url = f"{base}/{ASSET}"

    dirs = paths.data_dirs(cfg)
    cache = dirs.get("cache") or (paths.ROOT / "cache")
    zp = cache / "_uv" / f"uv-{ver or 'latest'}.zip"
    note = ""

    if not zp.exists():
        want = _remote_sha(f"{zip_url}.sha256", proxy)
        if not want:
            note = "没拿到官方的 .sha256，本次跳过哈希校验"
        step("下载 uv（约 15 MB）…")
        r = fetch.run(
            zip_url,
            zp,
            proxy=proxy,
            stop=stop,
            on_step=lambda got, total, _sp: step(
                f"下载 uv {got / 1048576:.1f} / {total / 1048576:.1f} MB"
                if total else f"下载 uv {got / 1048576:.1f} MB"
            ),
            expect_sha256=want,
        )
        if not r.get("ok"):
            if not r.get("canceled"):
                zp.unlink(missing_ok=True)  # 坏档留着会让下次照样用错文件
            return {"ok": False, "msg": _fail_hint(cfg, dest, r.get("msg") or "下载失败"),
                    "note": note, "path": "", "version": "", "cached": False}

    step("解压 uv.exe…")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name("uv.exe.tmp")
    try:
        with zipfile.ZipFile(zp) as z:
            name = next(
                (n for n in z.namelist()
                 if n.replace("\\", "/").rstrip("/").split("/")[-1].lower() == "uv.exe"),
                "",
            )
            if not name:
                return {"ok": False, "path": "", "version": "", "cached": False,
                        "msg": f"{zp.name} 里没有 uv.exe（官方可能改了打包结构）",
                        "note": note}
            with z.open(name) as src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out)
        os.replace(tmp, dest)
    except Exception as exc:  # noqa: BLE001 — 坏 zip / 磁盘满 / 占用，都转成人话
        tmp.unlink(missing_ok=True)
        zp.unlink(missing_ok=True)
        return {"ok": False, "path": "", "version": "", "cached": False,
                "msg": _fail_hint(cfg, dest, f"解压失败：{type(exc).__name__} {exc}", "unzip"),
                "note": note}

    got_ver = version_of(dest)
    if not got_ver:
        return {"ok": False, "path": str(dest), "version": "", "cached": False,
                "bytes": dest.stat().st_size,
                "msg": _fail_hint(cfg, dest, f"uv.exe 已放到 {dest}，但无法执行", "blocked"),
                "note": note}
    return {"ok": True, "cached": False, "path": str(dest), "version": got_ver,
            "bytes": dest.stat().st_size, "msg": f"uv 已就位：{got_ver}", "note": note}