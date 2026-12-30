"""成片出口：所有环境的产物统一落在 ``<DATA>\\outputs\\<环境名>\\output``。

为什么不再把成片留在 ``profiles\\<名>\\base\\output``（原来是这么放的）：

1) **找不到**。路径 5 层深、中间还夹着中文环境名，界面上没有任何入口，只能靠记；
2) **会误删**。删环境是整个 profile 目录送回收站，成片跟着走 —— 那是跑了几小时的活；
3) **看不全**。6 个环境各躺一处，新旧没法一眼比。

做法：``base\\output`` 建成 junction，指向出口目录：

- ComfyUI 无感：启动仍是 ``--base-directory profiles\\<名>\\base``，写 base\\output 就是写出口；
- 删环境安全：回收站删除不跟随 junction（实测见 ``ops/envmgr.py`` 模块说明），
  链接消失、成片原封不动；
- 目录浅：``outputs\\<名>\\output``，资源管理器里一眼看全，一个工作流一个文件夹。

为什么只搬 output、不搬 input / user：

- ``input`` 是「这次要跑什么」的临时投放，不是产物，跟着环境走才对；
- ``user`` 是 sqlite 库（comfyui.db），多环境共用一份会互相盖掉提示词库与设置。

迁移（老环境把已有成片挪出去）用 :func:`migrate_one`，先 dry-run 出清单再 ``apply=True``。
"""
from __future__ import annotations

import os
import shutil
import stat as _stat
from datetime import datetime
from pathlib import Path

from . import paths as _paths

# 环境名会拼进路径；这几个字符一个都不许出现（与 envmgr 的校验同口径）
_BAD_CHARS = set('\\/:*?"<>|')


def _is_link(p: Path) -> bool:
    """junction / 符号链接都算。

    判据与 ``ops/envmgr.py::_is_link`` 完全一样，故意复制一份而不是 import：
    materialize 顶层会 import 本模块，而 envmgr 又牵着 comfyver，import 链一长就容易成环。
    这里只有 8 行，重复比环便宜。
    """
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if _stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _check_name(name: str) -> str:
    if not name or name in (".", "..") or (_BAD_CHARS & set(name)) or name != name.strip():
        raise ValueError(f"环境名不合法：{name!r}")
    return name


def out_root(dirs: dict) -> Path:
    """成片总根：``<DATA>\\outputs``。侧栏/顶栏的「成片」入口打开这里。"""
    return dirs["outputs"]


def env_home(dirs: dict, name: str) -> Path:
    """一个工作流的家：``outputs\\<名>`` —— 里面放它自己产出的东西。"""
    return dirs["outputs"] / _check_name(name)


def env_out(dirs: dict, name: str) -> Path:
    """``base\\output`` 指向的目标。ComfyUI 的 SaveImage/SaveVideo 落在这里。"""
    return env_home(dirs, name) / "output"


def base_output(dirs: dict, name: str) -> Path:
    return dirs["profiles"] / _check_name(name) / "base" / "output"


def status(dirs: dict, name: str) -> dict:
    """这个环境的出口现在处于什么状态：没挂 / 已挂 / 还是老的真实目录。"""
    b = base_output(dirs, name)
    t = env_out(dirs, name)
    linked = _is_link(b)
    files = 0
    if b.is_dir():
        try:
            files = sum(1 for _ in b.rglob("*") if _.is_file())
        except OSError:
            files = 0
    return {
        "name": name,
        "base_output": str(b),
        "target": str(t),
        "linked": linked,
        "is_real_dir": b.is_dir() and not linked,
        "base_files": files,
        "target_exists": t.is_dir(),
    }


def attach(cfg: dict, dirs: dict, name: str) -> dict:
    """把 ``base\\output`` 换成指向出口的 junction。幂等。

    - 已经是链接 → ``state=already``，什么都不做；
    - 还是**真实目录** → ``state=real_dir``，**不擅自动**（老环境的成片在里面，
      动它要走 :func:`migrate_one` 出清单）；调用方自己决定要不要顺手迁移；
    - 不存在 → 直接建链接。
    """
    _check_name(name)
    target = env_out(dirs, name)
    target.mkdir(parents=True, exist_ok=True)
    b = base_output(dirs, name)
    if _is_link(b):
        return {"ok": True, "state": "already", "target": str(target)}
    if b.exists():
        return {"ok": True, "state": "real_dir", "target": str(target),
                "files": status(dirs, name)["base_files"]}
    # 延迟导入：materialize 顶层会 import 本模块，这里再回头 import 它就成环
    from .materialize import junction
    junction(b, target)
    return {"ok": True, "state": "linked", "target": str(target)}


def _move_tree(src: Path, dst: Path) -> tuple[int, list[str]]:
    """把 src 里的顶层条目搬进 dst。同盘是 rename，跨盘才真复制。

    目标里已有同名文件时不覆盖任何一方：旧的重命名成 ``<名>.farmdup<时间戳><后缀>``，
    两条都留着。宁可多一个怪名字，也不许悄悄盖掉一版成片。
    """
    moved = 0
    dups: list[str] = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for item in sorted(src.iterdir()):
        # 先数文件再搬：move 之后 item 已经不在原位，回头再 rglob 只会得到 0
        n = sum(1 for _ in item.rglob("*") if _.is_file()) if item.is_dir() else 1
        dest = dst / item.name
        if dest.exists():
            dest = dst / f"{item.stem}.farmdup{stamp}{item.suffix}"
            dups.append(item.name)
        shutil.move(str(item), str(dest))
        moved += n
    return moved, dups


def migrate_one(cfg: dict, dirs: dict, name: str, apply: bool = False) -> dict:
    """老环境迁移：``base\\output``（真实目录）→ ``outputs\\<名>\\output`` + junction。

    ``apply=False`` 只算不动，返回要搬多少文件、多大、有没有同名冲突。
    """
    _check_name(name)
    b = base_output(dirs, name)
    t = env_out(dirs, name)
    file_list = []
    total = 0
    if b.is_dir() and not _is_link(b):
        for f in b.rglob("*"):
            if f.is_file():
                file_list.append(str(f.relative_to(b)))
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
    plan = {
        "name": name,
        "base_output": str(b),
        "target": str(t),
        "files": len(file_list),
        "gb": round(total / 1024 ** 3, 3),
        "sample": file_list[:5],
        "need_migrate": bool(file_list) or (b.is_dir() and not _is_link(b)),
    }
    if not apply:
        return {**plan, "applied": False}
    if _is_link(b):
        return {**plan, "applied": False, "state": "already"}

    t.mkdir(parents=True, exist_ok=True)
    moved = 0
    dups: list[str] = []
    if b.is_dir():
        moved, dups = _move_tree(b, t)
        left = [p.name for p in b.iterdir()]
        if left:
            raise RuntimeError(f"目录没搬干净，剩 {len(left)} 项，未建链接：{left[:5]}")
        b.rmdir()
    from .materialize import junction
    junction(b, t)
    _paths.log(cfg, f"outdir migrate {name}: {moved} 文件 → {t}"
                     + (f"（{len(dups)} 个同名已改名保留）" if dups else ""))
    return {**plan, "applied": True, "moved": moved, "dups": dups,
            "state": "migrated", "target": str(t)}


def migrate_all(cfg: dict, dirs: dict, apply: bool = False) -> dict:
    """所有环境一遍过。只处理还没挂链接的。"""
    rows = []
    for p in sorted(dirs["profiles"].glob("*/profile.toml")):
        name = p.parent.name
        try:
            rows.append(migrate_one(cfg, dirs, name, apply=apply))
        except Exception as exc:  # noqa: BLE001 — 单个环境失败不该挡住整批清单
            rows.append({"name": name, "error": f"{type(exc).__name__} {exc}"})
    return {"apply": apply, "rows": rows}

def orphans(dirs: dict) -> list[dict]:
    """``outputs`` 下没有环境认领的目录。

    删环境只删 ``profiles\\<名>``，成片出口 ``outputs\\<名>`` 在它之外、不跟着走；
    于是删掉一个环境就会剩一个侧栏看不见、顶栏也点不到的目录。这里把这类目录
    列出来，给它们一个「打开 / 送回收站」的出口，而不是靠人去翻资源管理器。

    判据只看「有没有同名 profile.toml」——目录里暂时是空的也算，空目录同样会
    被下次新建的同名环境直接复用，这正是要提前拦下的混淆源。
    """
    root = dirs.get("outputs")
    if root is None or not root.is_dir():
        return []
    live = {p.parent.name for p in dirs["profiles"].glob("*/profile.toml")}
    rows: list[dict] = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or _is_link(d) or d.name in live:
            continue
        files, size = 0, 0
        try:
            for x in d.rglob("*"):
                if x.is_file():
                    files += 1
                    try:
                        size += x.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        rows.append({"name": d.name, "path": str(d), "files": files,
                     "gb": round(size / 1024 ** 3, 2),
                     "mb": round(size / 1024 ** 2, 1),
                     # 空目录同样值得列（新建同名环境会直接复用它），但不能跟真成片混在
                     # 一个数里报——顶栏写「无主成片 3」点进去三行都是 0 文件，像坏了。
                     "empty": files == 0})
    return rows


def remove_orphan(cfg: dict, dirs: dict, name: str) -> dict:
    """把一个没人认领的成片目录送回收站。只认 ``outputs`` 下的真实目录。"""
    _check_name(name)
    root = dirs.get("outputs")
    if root is None:
        raise FileNotFoundError("没有成片目录")
    p = root / name
    if not p.is_dir():
        raise FileNotFoundError(f"没有这个成片目录：{name}")
    if _is_link(p):
        raise ValueError("这是个链接，不跟随目标，拒绝删除")
    if any(dirs["profiles"].glob(f"{name}/profile.toml")):
        raise ValueError(f"环境 {name} 还在，走「删除环境」处理，别从这个入口绕")
    files, size = 0, 0
    for x in p.rglob("*"):
        if x.is_file():
            files += 1
            try:
                size += x.stat().st_size
            except OSError:
                pass
    from . import comfyver as _cv
    ok, why = _cv._recycle_dir(p)
    if not ok or p.exists():
        raise RuntimeError(f"送回收站失败，目录还在：{p}（{why or '原因未知'}）")
    _paths.log(cfg, f"orphan outputs remove {name}: {round(size / 1024 ** 3, 2)} GB / {files} 文件入回收站")
    return {"name": name, "files": files, "gb": round(size / 1024 ** 3, 2), "path": str(p)}