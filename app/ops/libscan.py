"""本机模型库侦察：找出所有「像 ComfyUI models 目录」的位置，供勾选后只读挂载。

**只读**：不建目录、不改文件、不复制、不移动。Farm 只把路径记进
`config.assets.extra_roots`，物化时写进 `extra_model_paths.yaml` 交给 ComfyUI 读。

为什么要扫而不是让用户手填：模型散落的位置五花八门（整合包自带 models、旧机器残留、
公共库单独放一个盘、ComfyUI 本体在 X 盘而 models 在 Y 盘），用户记不住；手工填路径
的失败率又高得离谱（正反斜杠、漏一层 ComfyUI、盘符大小写）。

判定「像模型目录」**看内容不看名字**：至少含 2 个已知分类子目录，其中至少一个有文件。
只按名字匹配会把 `node_modules\\models`、`Windows\\Models` 这类噪音全卷进来。
"""
from __future__ import annotations

import os
import string
import time
from pathlib import Path

# ComfyUI 认得的模型分类目录名（小写比较）。与 materialize.LIB_CATS 同源，
# 这里额外带上 unet / clip_vision 这些老包常见别名，识别面更宽。
CATS = {
    "checkpoints",
    "diffusion_models",
    "unet",
    "loras",
    "vae",
    "text_encoders",
    "clip",
    "clip_vision",
    "controlnet",
    "upscale_models",
    "embeddings",
    "insightface",
    "facerestore_models",
    "interpolation",
    "latent_upscale_models",
    "rembg",
    "hypernetworks",
    "style_models",
    "gligen",
    "photomaker",
}

# 遍历时不进去的目录：系统目录、回收站、包缓存、仓库元数据。进这些地方纯属浪费
# 时间预算，而且里面不可能有用户想要的模型。
SKIP_NAMES = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "winsxs",
    "node_modules",
    ".git",
    ".svn",
    ".cache",
    "appdata",
    "__pycache__",
    "site-packages",
    "program files",
    "program files (x86)",
    "programdata",
    "recovery",
    "perflogs",
}

MIN_CATS = 2          # 至少几个分类子目录才算「像模型目录」
# 核心分类：真正的模型库一定有其中至少一个。只有 insightface / rembg 这类附属目录的
# 目录（实测 `profiles\\H3-视频\\deps` 就是）不算库——那些是环境私有依赖，不是模型库。
CORE_CATS = {"checkpoints", "diffusion_models", "unet", "loras", "vae", "text_encoders", "clip"}
DEFAULT_DEPTH = 4     # 盘根往下几层
DEFAULT_BUDGET = 90.0  # 秒；机械盘上一层一层列目录也不快，给个上限免得界面像卡死


def _drives() -> list[Path]:
    out: list[Path] = []
    for ch in string.ascii_uppercase:
        p = Path(f"{ch}:\\")
        try:
            if p.exists():
                out.append(p)
        except OSError:
            continue
    return out


def _classify(p: Path) -> tuple[list[str], int]:
    """返回 (命中的分类目录, 命中的分类里有几个含文件)。只列一层，不深挖。"""
    cats: list[str] = []
    with_files = 0
    try:
        it = os.scandir(p)
    except OSError:
        return [], 0
    with it:
        for e in it:
            try:
                if not e.is_dir():
                    continue
            except OSError:
                continue
            name = e.name.lower()
            if name not in CATS:
                continue
            cats.append(e.name)
            try:
                with os.scandir(e.path) as sub:
                    for f in sub:
                        try:
                            if f.is_file():
                                with_files += 1
                                break
                        except OSError:
                            continue
            except OSError:
                pass
    return cats, with_files


def _dir_size_gb(p: Path, budget_entries: int = 4000) -> float:
    """粗算体积：只在本目录树下走，条目数封顶。用于界面排序，不做精确账。"""
    total = 0
    n = 0
    for dirpath, _dirnames, filenames in os.walk(p):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).stat().st_size
            except OSError:
                continue
            n += 1
            if n >= budget_entries:
                return total / 1073741824
    return total / 1073741824


def scan(roots: list[str] | None = None, depth: int = DEFAULT_DEPTH,
         budget_sec: float = DEFAULT_BUDGET, max_hits: int = 80) -> dict:
    """广度优先扫一遍给定根（默认全部盘符），返回命中的候选模型目录。

    限深、限时、限量：目的是「几秒到几十秒内给出一份可勾选的清单」，不是把整台
    电脑的每个文件夹都数一遍。扫不完不算失败，结果里 `partial=True` 说明还有没走到的。
    """
    paths = [Path(r) for r in roots] if roots else _drives()
    started = time.monotonic()
    hits: list[dict] = []
    seen: set[str] = set()
    partial = False
    visited = 0

    queue: list[tuple[Path, int]] = [(p, 0) for p in paths if p.exists()]
    while queue:
        if time.monotonic() - started > budget_sec:
            partial = True
            break
        cur, level = queue.pop(0)
        key = _key(cur)
        if key in seen:
            continue
        seen.add(key)
        visited += 1

        cats, with_files = _classify(cur)
        # 命中：认得的分类够多、其中有真正的模型分类、且不止一个空壳目录
        if len(cats) >= MIN_CATS and with_files >= 1 and any(c.lower() in CORE_CATS for c in cats):
            hits.append(
                {
                    "path": str(cur),
                    "label": _label(cur),
                    "categories": sorted(cats),
                    "gb": round(_dir_size_gb(cur), 2),
                    "writable": False,
                }
            )
            if len(hits) >= max_hits:
                partial = True
                break
            # 模型目录内部不再往下找（子目录是分类，不是新的库）
            continue

        if level >= depth:
            continue
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if e.name.lower() in SKIP_NAMES or e.name.startswith("."):
                    continue
                queue.append((Path(e.path), level + 1))

    hits.sort(key=lambda h: -h["gb"])
    return {
        "ok": True,
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "roots": [str(p) for p in paths],
        "visited_dirs": visited,
        "elapsed_sec": round(time.monotonic() - started, 1),
        "partial": partial,
        "hits": hits,
    }


def _key(p: Path) -> str:
    try:
        return str(p.resolve()).rstrip("\\/").lower()
    except OSError:
        return str(p).rstrip("\\/").lower()


def _label(p: Path) -> str:
    parts = [x for x in p.parts if x not in ("\\", "/")]
    drive = p.drive.rstrip(":") or ""
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else str(p))
    return f"{drive}: {tail}" if drive else tail