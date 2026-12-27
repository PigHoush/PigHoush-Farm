"""每环境的模型库清单：这个环境挂哪些库、按什么顺序。

为什么要有这个模块
------------------
库根本身是**全机**的东西（`config.assets` 里登记一份，谁都能用），但"这个环境
该挂哪些库、谁先被扫到"是**按环境**的决定。以前两者混在一起，结果就是用户说的：

    "老是引用最先扫描进来的，而且还是机械盘的。"

`extra_model_paths.yaml` 的段落顺序就是 ComfyUI 的搜索顺序，同名文件先出现者胜。
顺序写死在生成器里（来源包 → 外部库 → 中央库），等于替用户做了决定，而且重新物化
会把手工调好的顺序冲掉。这里把顺序交给清单，清单是唯一来源。

清单文件
--------
`profiles/<环境>/state/model_roots.json`

    {"version": 1, "at": "...", "roots": [
        {"path": "E:/xxx/models", "role": "external", "on": true,  "label": "..."},
        {"path": "G:/yyy/models", "role": "source",   "on": false, "label": "..."}
    ]}

- 数组顺序 = yaml 段落顺序 = 优先级
- `on: false` = 这个环境不挂它：**不写进 yaml，ComfyUI 连扫都不扫**
- 取消勾选只置 `on: false`，不删记录——否则界面里再也找不到它、加不回来
- 首次接管（还没有清单文件）时按现 yaml 的段落顺序反推，手工调过的顺序原样保住

只负责清单的读写与默认值；真正落 yaml 的仍是 `materialize.write_extra_model_paths`。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import paths as _paths

STATE_REL = Path("state") / "model_roots.json"

ROLE_TEXT = {"source": "整合包自带", "assets": "Farm 库", "external": "外部库"}

# 这些不是模型类别，写进 yaml 只会让 ComfyUI 认错/刷告警
NOT_CATS = {
    "output", "input", "temp", "custom_nodes", "user", "web", "tests",
    "__pycache__", ".git", ".github", "node_modules", "venv", ".venv",
}


# ---------- 基础读写 ----------

def state_path(pdir: Path) -> Path:
    return pdir / STATE_REL


def _clean(text) -> str:
    """统一成正斜杠的绝对路径串：yaml 与清单里用同一种写法，比较才好使。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        return Path(raw).as_posix()
    except (OSError, ValueError):
        return raw.replace("\\", "/")


def _norm(text: str) -> str:
    return _clean(text).rstrip("/").lower()


def _role_of(value, fallback: str = "external") -> str:
    v = str(value or "").strip().lower()
    return v if v in ROLE_TEXT else fallback


def load(pdir: Path) -> list[dict] | None:
    """读清单；文件不存在或读坏了返回 None（由调用方决定要不要 bootstrap）。"""
    f = state_path(pdir)
    if not f.is_file():
        return None
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = doc.get("roots") if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for it in rows:
        if not isinstance(it, dict):
            continue
        p = _clean(it.get("path"))
        if not p or _norm(p) in seen:
            continue
        seen.add(_norm(p))
        out.append({
            "path": p,
            "role": _role_of(it.get("role")),
            "on": bool(it.get("on", True)),
            "label": str(it.get("label") or ""),
        })
    return out


def save(pdir: Path, roots: list[dict]) -> Path:
    f = state_path(pdir)
    f.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 1,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "顺序即 ComfyUI 的搜索优先级；on=false 表示本环境不挂这个库（不会写进 extra_model_paths.yaml）",
        "roots": [{"path": _clean(r["path"]),
                   "role": _role_of(r.get("role")),
                   "on": bool(r.get("on", True)),
                   "label": str(r.get("label") or "")} for r in roots if _clean(r.get("path"))],
    }
    f.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f


def label_of(path: str, role: str = "external") -> str:
    """界面显示名。用 modellib 那套智能标签：几个整合包的库都叫 `ComfyUI\\models`
    时，只看末两级会四个库长得一模一样，等于没标签。"""
    if role == "assets":
        return "中央库"
    try:
        from . import modellib as _ml
        return _ml._smart_label(Path(path), role)
    except Exception:  # noqa: BLE001 — 标签算不出来不该拦住挂载
        return _paths._lib_label(Path(path))


# ---------- 首次接管：从现 yaml 反推 ----------

def _guess_role(path: str, section: str) -> str:
    sec = (section or "").lower()
    if "assets" in sec:
        return "assets"
    if "shared" in sec or "source" in sec:
        return "source"
    return "external"


def from_yaml(pdir: Path) -> list[dict]:
    """按段落顺序读出 yaml 现有的挂载（保住手工调过的顺序）。"""
    y = pdir / "base" / "extra_model_paths.yaml"
    out: list[dict] = []
    if not y.is_file():
        return out
    section = ""
    for line in y.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith(":") and not s.startswith(("base_path", "is_default")):
            section = s[:-1].strip()
            continue
        if s.startswith("base_path:"):
            raw = s.split(":", 1)[1].strip().strip('"').strip("'")
            p = _clean(raw)
            if p:
                out.append({"path": p, "role": _guess_role(p, section),
                            "on": True, "label": ""})
    return out


def source_models(pdir: Path) -> str:
    """该环境来源包的 models 目录（没有来源包就空串）。"""
    try:
        from . import assets as _assets
        comfy = _assets.source_package(pdir / "profile.toml") / "ComfyUI"
    except (SystemExit, OSError, ValueError, KeyError):
        return ""
    models = comfy / "models"
    return _clean(models.as_posix()) if models.is_dir() else ""


def main_lib(cfg: dict | None) -> str:
    try:
        lib, _fell = _paths.lib_root(cfg or {})
    except (OSError, ValueError):
        return ""
    return _clean(lib.as_posix())


def bootstrap(pdir: Path, cfg: dict | None = None) -> list[dict]:
    """首次接管：照现 yaml 段落顺序生成；空白环境则默认「来源包 models + 中央库」。"""
    roots = from_yaml(pdir)
    if not roots:
        src = source_models(pdir)
        lib = main_lib(cfg)
        if src:
            roots.append({"path": src, "role": "source", "on": True, "label": ""})
        if lib:
            roots.append({"path": lib, "role": "assets", "on": True, "label": ""})
    # 中央库无论 yaml 里有没有都要在清单里：下载器的落盘位置，不能丢
    lib = main_lib(cfg)
    if lib and all(_norm(r["path"]) != _norm(lib) for r in roots):
        roots.append({"path": lib, "role": "assets", "on": True, "label": ""})
    for r in roots:
        if not r.get("label"):
            r["label"] = label_of(r["path"], r["role"])
    return roots


def ensure(pdir: Path, cfg: dict | None = None) -> list[dict]:
    """取清单；没有就 bootstrap 并落盘。"""
    roots = load(pdir)
    if roots is not None:
        return roots
    roots = bootstrap(pdir, cfg)
    try:
        save(pdir, roots)
    except OSError:
        pass
    return roots


def reset(pdir: Path, cfg: dict | None = None) -> list[dict]:
    """丢掉清单、重新按现 yaml 反推（用户点了「从 yaml 重新读取」时用）。"""
    roots = bootstrap(pdir, cfg)
    save(pdir, roots)
    return roots


# ---------- 生效集合与候选集 ----------

def effective(pdir: Path, cfg: dict | None = None) -> list[dict]:
    """真正要写进 yaml 的段：只要 on=True 的，顺序照清单。"""
    return [r for r in ensure(pdir, cfg) if r["on"]]


def _scan_pool(dirs: dict, cfg: dict | None) -> dict[str, dict]:
    """全机已知的库根（含别的环境的来源包），用来给「加入」列表供料。"""
    try:
        from . import modellib as _ml
        doc = _ml.build(dirs, cfg or {})
    except Exception:  # noqa: BLE001 — 候选列表拿不到不该让整页打不开
        return {}
    pool: dict[str, dict] = {}
    for group in doc.get("drives") or []:
        for item in group.get("roots") or []:
            pool[_norm(item["path"])] = item
    return pool


def candidates(pdir: Path, dirs: dict, cfg: dict | None = None) -> list[dict]:
    """该环境可挑的全部库：清单里的（含未挂载）在前，其余本机库作为候选在后。

    未挂载的也要留在列表里 —— 用户点掉一个库只是"这个环境不用它"，不是"从机器上
    删掉它"；不给留着就会变成取消后再也加不回来的死路。
    """
    roots = ensure(pdir, cfg)
    pool = _scan_pool(dirs, cfg)
    rows: list[dict] = []
    seen: set[str] = set()
    for r in roots:
        key = _norm(r["path"])
        seen.add(key)
        hit = pool.get(key) or {}
        rows.append({
            "path": r["path"],
            "role": r["role"],
            "on": bool(r["on"]),
            # 显示名以实时算的为准：清单里存的可能是早期版本写的短名，别拿它盖住好标签
            "label": hit.get("label") or label_of(r["path"], r["role"]),
            "files": int(hit.get("files") or 0),
            "bytes": int(hit.get("bytes") or 0),
            "exists": bool(hit.get("exists", Path(r["path"]).is_dir())),
            "in_list": True,
        })
    extra = []
    for key, item in pool.items():
        if key in seen:
            continue
        extra.append({
            "path": _clean(item["path"]),
            "role": _role_of(item.get("role"), "external"),
            "on": False,
            "label": item.get("label") or label_of(item["path"], "external"),
            "files": int(item.get("files") or 0),
            "bytes": int(item.get("bytes") or 0),
            "exists": bool(item.get("exists")),
            "in_list": False,
        })
    extra.sort(key=lambda r: ((Path(r["path"]).drive or "?").upper(), -r["bytes"], r["label"]))
    return rows + extra


# ---------- 编辑操作（都就地改内存里的清单，由调用方 save） ----------

def find(roots: list[dict], path: str) -> int:
    key = _norm(path)
    for i, r in enumerate(roots):
        if _norm(r["path"]) == key:
            return i
    return -1


def toggle(roots: list[dict], path: str, on: bool) -> list[dict]:
    i = find(roots, path)
    if i >= 0:
        roots[i]["on"] = bool(on)
    return roots


def move(roots: list[dict], path: str, delta: int) -> list[dict]:
    i = find(roots, path)
    j = i + (1 if delta > 0 else -1)
    if i >= 0 and 0 <= j < len(roots):
        roots[i], roots[j] = roots[j], roots[i]
    return roots


def add(roots: list[dict], path: str, role: str = "external", label: str = "") -> list[dict]:
    """加一条并**立刻置为挂载**（用户点「加入」就是要用它）。已存在则只置 on。"""
    i = find(roots, path)
    if i >= 0:
        roots[i]["on"] = True
        return roots
    roots.append({"path": _clean(path), "role": _role_of(role),
                  "on": True, "label": label or label_of(path, role)})
    return roots


def remove(roots: list[dict], path: str) -> list[dict]:
    """从清单里彻底去掉（不是取消勾选）。取消勾选走 toggle。"""
    i = find(roots, path)
    if i >= 0:
        roots.pop(i)
    return roots