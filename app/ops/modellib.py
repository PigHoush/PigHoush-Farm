"""模型库总览：本机每个盘上的模型库，看清"散在哪、多大、被哪些工作流挂着"。

和 catalog / assets 的分工：

    catalog  —— 按「谁在用哪份字节」算账（逻辑体积 / 实占 / 可回收重复），给去重与运维用
    modellib —— 按「盘 → 库 → 分类 → 模型」平铺，回答"我的模型到底在哪几个文件夹"

为什么单独一个模块：资产库里那套口径（逻辑/实占/hardlink 摊平）讲的是"省了多少空间"，
而用户找模型时想的是"G 盘那个 ComfyUI 里有几个 diffusion_models"。两件事混在一页，
就是之前资产页信息量过大、看不直白的原因。

**只读**：不写 extra_model_paths.yaml、不移动/删除任何文件。
"""
from __future__ import annotations

import time
from pathlib import Path

from . import catalog as _catalog
from . import paths as _paths

ROLE_TEXT = {
    "assets": "Farm 库",
    "source": "整合包自带",
    "external": "外部库",
}

_CACHE: dict = {"doc": None, "at": 0.0}


def _smart_label(p: Path, role: str) -> str:
    """库名要能一眼区分：`G:\\ComfyUI-MiniMaxH3\\ComfyUI\\models` → `G: ComfyUI-MiniMaxH3/models`。

    paths._lib_label 只取末两级，几个整合包的库会全变成「G: ComfyUI/models」，
    四个库长得一模一样等于没标签。这里遇到 `ComfyUI\\models` 就再往上取一级整合包名。
    中央库直接叫「中央库」——它的路径用户不用记，点「打开目录」就行。
    """
    if role == "assets":
        return "中央库"
    parts = [x for x in p.parts if x not in ("\\", "/")]
    drive = (p.drive or "").rstrip(":").upper()
    if drive and parts and parts[0].rstrip(":").upper() == drive:
        parts = parts[1:]
    if not parts:
        return str(p)
    name = parts[-1]
    if name.lower() == "models" and len(parts) >= 2:
        up = parts[-2]
        if up.lower() == "comfyui" and len(parts) >= 3:
            up = parts[-3]
        body = f"{up}/models"
    elif len(parts) >= 2:
        body = f"{parts[-2]}/{name}"
    else:
        body = name
    return f"{drive}: {body}" if drive else body


def _collect(dirs: dict, cfg: dict) -> tuple[dict[str, dict], list[Path]]:
    """收集全部库根（去重）与各环境 profile 目录。

    根的来源有两处，缺一不可：
      1. 各环境 extra_model_paths.yaml —— 整合包自带的 models 与资产库，是"正在用"的
      2. config 的主库 + 外部库 —— 一个环境都没挂时也要能看见
    同一目录被多个环境引用只留一条，envs 里记全部引用者。

    **失效的根也要收**：目录被删、盘符变了以后，登记还留在 yaml/config 里。这里
    漏掉它们，界面上就只剩一句"库少了"，用户连是哪条、该删哪条都看不见。
    """
    profiles = dirs["profiles"]
    bins: dict[str, dict] = {}

    def add(path_text: str, role: str, env: str | None, extra: bool = False) -> None:
        raw = str(path_text or "").strip()
        if not raw:
            return
        p = Path(raw)
        key = _paths._norm_key(p)
        cur = bins.get(key)
        if cur is None:
            cur = bins[key] = {
                "path": str(p),
                "role": role if role in ROLE_TEXT else "source",
                "extra": bool(extra),
                "envs": [],
                "files": 0,
                "bytes": 0,
                "cats": [],
            }
        elif cur["role"] != "assets" and role == "assets":
            # 同一个目录既是中央库又被某个环境引用时，按「Farm 库」显示
            cur["role"] = "assets"
        if extra:
            cur["extra"] = True
        if env and env not in cur["envs"]:
            cur["envs"].append(env)

    try:
        pdirs = sorted(
            [p for p in profiles.iterdir() if (p / "profile.toml").exists()],
            key=lambda p: p.name.lower(),
        )
    except OSError:
        pdirs = []
    for pdir in pdirs:
        try:
            roots = _catalog._roots(pdir)
        except (OSError, ValueError):
            roots = []
        for rt in roots:
            add(rt["path"], rt.get("role") or "source", pdir.name)

    try:
        # include_missing：失效的外部库登记要在界面上露出来，否则删不掉
        libs, _fell = _paths.lib_roots(cfg, include_missing=True)
    except (OSError, ValueError):
        libs = []
    for r in libs:
        add(str(r["path"]), "assets" if r.get("writable") else "external", None,
            extra=bool(r.get("extra")))
    return bins, pdirs


def known_roots(dirs: dict, cfg: dict | None = None) -> set[str]:
    """已登记库根的规范键集合：只允许在这些路径上「打开目录」，不接受任意路径。"""
    bins, _ = _collect(dirs, cfg or {})
    return set(bins)


def build(dirs: dict, cfg: dict | None = None) -> dict:
    """扫全部库根，按盘分组返回。约 0.13 秒（130 个模型、736 GB 实测）。"""
    cfg = cfg or {}
    bins, pdirs = _collect(dirs, cfg)

    # 逐库列出分类与文件
    for item in bins.values():
        root = Path(item["path"])
        item["label"] = _smart_label(root, item["role"])
        item["role_text"] = ROLE_TEXT.get(item["role"], "整合包自带")
        item["writable"] = item["role"] == "assets"
        item["exists"] = root.is_dir()
        if not item["exists"]:
            item["missing"] = True
            continue
        try:
            found = _catalog._walk(root)
        except OSError:
            found = []
        item["files"] = len(found)
        item["bytes"] = sum(x["bytes"] for x in found)
        cats: dict[str, dict] = {}
        for f in found:
            name = f["category"] or "（根目录）"
            c = cats.setdefault(name, {"name": name, "files": 0, "bytes": 0, "models": []})
            c["files"] += 1
            c["bytes"] += f["bytes"]
            c["models"].append({
                "name": Path(f["abs"]).name,
                "rel": f["rel"],
                "bytes": f["bytes"],
            })
        ordered = sorted(cats.values(), key=lambda c: (-c["bytes"], c["name"].lower()))
        for c in ordered:
            c["models"].sort(key=lambda m: (-m["bytes"], m["name"].lower()))
        item["cats"] = ordered

    # 4) 按盘分组：盘符升序，组内体积降序（失效库沉底）
    drives: dict[str, dict] = {}
    for item in bins.values():
        letter = (Path(item["path"]).drive or "?").upper().rstrip("\\")
        letter = letter or "?"
        g = drives.setdefault(letter, {"drive": letter, "roots": [], "files": 0,
                                      "bytes": 0, "missing": 0})
        g["roots"].append(item)
        g["files"] += item["files"]
        g["bytes"] += item["bytes"]
        if item.get("missing"):
            g["missing"] += 1

    groups = []
    for letter in sorted(drives):
        g = drives[letter]
        g["roots"].sort(key=lambda r: (1 if r.get("missing") else 0, -r["bytes"], r["label"].lower()))
        groups.append(g)

    live = [it for it in bins.values() if it["exists"]]
    gone = [it for it in bins.values() if not it["exists"]]
    _mark_forgettable(bins, pdirs)
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "drives": groups,
        "totals": {
            "drives": len(groups),
            "roots": len(live),
            "roots_missing": len(gone),
            "files": sum(it["files"] for it in bins.values()),
            "bytes": sum(it["bytes"] for it in bins.values()),
            "envs": len(pdirs),
        },
    }


def _mark_forgettable(bins: dict[str, dict], pdirs: list[Path]) -> None:
    """标出哪些库根可以「删除」（=从各环境清单与外部库登记里摘掉，不动磁盘）。

    唯一不可删的是中央库（Farm 的收库目录，删了下载器没落盘位置）。
    整合包自带的 models 目录也允许删：它同样只是一条引用，用户完全可能
    「模型都在 E 盘，导入包自带这份不用」。以前把 source 也保护起来，
    结果是这一行永远给着红色删除键、点了必然被拒，等于骗人。

    其余全可删：某个环境外挂的库、config 里登记但暂时没人挂的库（存档库就是这种）。
    这里只读清单文件，不写盘（build 是只读接口）。
    """
    for key, item in bins.items():
        item["can_forget"] = item["role"] != "assets"


def invalidate() -> None:
    """丢掉内存缓存：库根登记变了（新增/移除）之后必须调，否则界面还拿旧账。"""
    _CACHE["doc"] = None
    _CACHE["at"] = 0.0


def cached(dirs: dict, cfg: dict | None = None, fresh: bool = False, ttl: float = 300.0) -> dict:
    """带内存缓存：默认 5 分钟内复用上次结果，fresh=True 强制重扫。"""
    now = time.time()
    if not fresh and _CACHE["doc"] is not None and now - _CACHE["at"] < ttl:
        return {**_CACHE["doc"], "ok": True, "cached": True}
    try:
        doc = build(dirs, cfg)
    except Exception as exc:  # noqa: BLE001 — 界面要拿到原因，不能只剩 500
        if _CACHE["doc"] is not None:
            return {**_CACHE["doc"], "ok": True, "cached": True, "stale": True, "err": str(exc)}
        return {"ok": False, "msg": f"扫描模型库失败：{exc}"}
    _CACHE["doc"] = doc
    _CACHE["at"] = now
    return {**doc, "ok": True, "cached": False}