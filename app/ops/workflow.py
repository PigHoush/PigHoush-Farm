"""工作流体检：从一份 ComfyUI 工作流 JSON 里读出「它需要哪些节点」，再对着环境问「缺哪个」。

为什么不用 `/object_info`：那要先把 ComfyUI 起起来（吃显存、占端口），而用户最需要这份答案的
时刻恰恰是「还没跑起来、想先知道缺什么」。所以走**离线索引**：扫 `base\\nodes.py`、
`base\\comfy_extras\\*.py` 与各 `custom_nodes\\*\\*.py`，把形如 `"名字":` 的键收成集合。

索引是粗的（会把一些无关字符串也收进来），但方向是安全的：
  - 命中 core / 某个包 → 说明这个名字**确实在那里出现过**；
  - 没命中 → 报「缺」，而真缺的代价是装一次；误报「有」的代价是起不来才发现。宁可报缺。

节点包里 `properties.cnr_id`（Comfy Registry id）与 `aux_id`（owner/repo）是工作流自带的线索，
原样带出来给下一版「一键装缺失包」用。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

KEY_RE = re.compile(r'"([^"\n]{2,80})"\s*:')
# 新版 ComfyUI 的 V3 节点 schema 不走 `"名字": 类` 字典，而是
#   class ImageFromBatch(IO.ComfyNode):
#       @classmethod
#       def define_schema(cls): return Schema(node_id="ImageFromBatch", ...)
# 只认 KEY_RE 会把这类核心节点全误判成「缺」（v0.11.0 实测：ImageFromBatch / ImageToMask 中招）。
NODE_ID_RE = re.compile(r'node_id\s*=\s*"([^"\n]{2,80})"')
COMFY_NODE_RE = re.compile(r'^class\s+([A-Za-z_]\w*)\s*\([^)]*IO\.ComfyNode', re.M)
# 还有一种注册法：常量拼名字，如 ComfyUI-Crystools 的
#   CSWITCH_ANY_NAME = 'Switch any [Crystools]'
# 只认以 _NAME 结尾的常量，避免把代码里普通字符串全收进索引（那是假命中，比漏报更危险）。
CONST_NAME_RE = re.compile(r"^\s*[A-Z][A-Z0-9_]*_NAME\s*=\s*['\"]([^'\"\n]{2,80})['\"]", re.M)
# 第四种注册法：装饰器工厂生成节点，名字是**参数**而不是字典键。如 comfyui-various：
#   @generate_functional_node("jamesWalker55", "JWInteger", "Integer")
# 只认「装饰器名里带 node 的调用」里那一段，再从中取**标识符形态**的字符串
# （`"Integer to Float"` 这种显示名不收，避免把人类可读标题塞进索引造成假命中）。
DECO_NODE_RE = re.compile(r"@\w*node\w*\([^)\n]*\)", re.M | re.I)
STR_IDENT_RE = re.compile(r"[\"']([A-Za-z_]\w{1,79})[\"']")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SKIP_DIRS = {"__pycache__", ".git", "node_modules", "site-packages", "venv", ".venv", "tests", "test", "docs"}
MAX_PY = 2 * 1024 * 1024  # 单个 .py 超过 2 MB 不读（多是数据文件改名的）

# 前端自己实现的节点：后端不需要任何包注册，装什么都没用。
# `GetNode` / `SetNode` 是前端 1.52.7 的 Set/Get 节点（在 comfyui_frontend_package 的
# GraphView / settingStore 里实现）——离线索引扫的是 python 源码，永远扫不到它们，
# v0.11.1 实测这三份工作流都被误报「缺」。
UI_NODES = {
    "Reroute", "Note", "MarkdownNote", "PrimitiveNode",
    "GetNode", "SetNode",
}

# 节点上的 mode：2 = 静音（mute），4 = 旁路（bypass）。这两种都不进执行队列。
BYPASS_MODES = {2, 4}


def _keys_in(files: list[Path]) -> set[str]:
    out: set[str] = set()
    for f in files:
        try:
            if f.stat().st_size > MAX_PY:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        out.update(KEY_RE.findall(text))
        out.update(NODE_ID_RE.findall(text))
        out.update(COMFY_NODE_RE.findall(text))
        out.update(CONST_NAME_RE.findall(text))
        for deco in DECO_NODE_RE.findall(text):
            out.update(STR_IDENT_RE.findall(deco))
    return out


def names_in_dir(root: Path) -> set[str]:
    """一个节点包目录**能注册出哪些节点名**：与 env_index 同一套口径。

    用途不是体检，而是回答「池子里这一版到底够不够」——同一个仓有新旧两个 commit 时，
    缺的节点名不在旧版里、只在新版里，那是要换版本，不是要再装一遍。
    """
    p = Path(root)
    return _keys_in(_py_files(p)) if p.is_dir() else set()


def _py_files(root: Path, limit_files: int = 4000) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for n in names:
            if n.endswith(".py"):
                files.append(Path(dirpath) / n)
                if len(files) >= limit_files:
                    return files
    return files


def _source_root(dirs: dict, name: str) -> Path | None:
    """核心节点在**源码快照**里，不在 base 里。

    base 只有 custom_nodes / extra_model_paths / user 这些「环境自己的东西」，ComfyUI 本体是
    `<DATA>\\sources\\wt\\<commit 前 12 位>`，启动时用 `--base-directory` 指回 base。
    第一版漏了这一步，结果 KSampler / UNETLoader 全被报成「缺」——最不该误报的正是核心节点。
    """
    from . import launch as _launch

    head = _launch._read_toml_head(dirs["profiles"] / name / "profile.toml")
    commit = str(head.get("comfyui") or "")
    wt = dirs["sources"] / "wt"
    if commit:
        cand = wt / commit[:12]
        if cand.is_dir():
            return cand
        if wt.is_dir():
            for d in wt.iterdir():
                if d.is_dir() and commit.startswith(d.name):
                    return d
    # profile.toml 里的 comfyui 可能是空串：早期版本创建时拿不到 commit 就照原样写了进去
    # （2026-12-22 实测 H3-复仇者-测试 就是 `comfyui = ""`）。这时退回物化记录里的
    # source_worktree——那是真正被这份环境用着的那棵源码树，比空值可靠。
    # 不兜这一手的后果很具体：core 节点一个都扫不到，整份工作流的 KSampler / UNETLoader /
    # VAEDecode 全被报成「说不出来源」，让人以为要装一堆包。
    man = dirs["profiles"] / name / "state" / "materialize.json"
    try:
        p = Path(str(json.loads(man.read_text(encoding="utf-8")).get("source_worktree") or ""))
        if str(p) and p.is_dir():
            return p
    except (OSError, ValueError):
        pass
    return None


_CACHE: dict[str, dict] = {}
INDEX_VER = 4  # 索引口径改了就 +1：否则内存里旧索引会让「已修好的误报」继续报


def _sig(dirs: dict, name: str) -> tuple:
    """索引指纹：源码快照 + custom_nodes 的目录改动时间。变了才重建（建一次 2 秒）。"""
    base = dirs["profiles"] / name / "base"
    src = _source_root(dirs, name)
    def mt(p: Path | None) -> int:
        try:
            return p.stat().st_mtime_ns if p else 0
        except OSError:
            return 0
    cn = base / "custom_nodes"
    writes = sorted((mt(b / "nodes.py"), mt(b / "comfy_extras")) for b in ([src] if src else []) + [base])
    return (INDEX_VER, name, str(src), mt(cn), tuple(writes), len(list(cn.iterdir())) if cn.is_dir() else 0)


def env_index(dirs: dict, name: str) -> dict:
    """给一个环境建「节点名 -> 出处」索引。core 与每个 custom_nodes 包分开记。"""
    base = dirs["profiles"] / name / "base"
    index: dict[str, str] = {}
    if not base.is_dir():
        return {"index": {}, "packages": [], "base": str(base), "source": ""}

    src = _source_root(dirs, name)
    core_files: list[Path] = []
    if src:
        if (src / "nodes.py").is_file():
            core_files.append(src / "nodes.py")
        if (src / "comfy_extras").is_dir():
            core_files += _py_files(src / "comfy_extras")
    if (base / "nodes.py").is_file():  # 万一以后 base 里也带一份
        core_files.append(base / "nodes.py")
    for k in _keys_in(core_files):
        index.setdefault(k, "core")

    packages: list[str] = []
    cn = base / "custom_nodes"
    if cn.is_dir():
        for d in sorted(os.scandir(cn), key=lambda x: x.name.lower()):
            if not d.is_dir():
                continue
            nm = d.name
            disabled = nm.endswith(".disabled")
            pkg = nm[: -len(".disabled")] if disabled else nm
            if pkg.startswith(".") or pkg == "__pycache__":
                continue
            if not disabled and (cn / f"{pkg}.disabled").is_dir():
                continue  # 同一包只记一次（停用态优先由上一条覆盖）
            label = f"custom:{pkg}" + ("（已停用）" if disabled else "")
            for k in _keys_in(_py_files(Path(d.path))):
                index.setdefault(k, label)
            packages.append(pkg)
    return {"index": index, "packages": packages, "base": str(base), "source": str(src or "")}


# ComfyUI 核心自带的「取值节点」：一个 widget 进、一个标量出。
# 缺的自定义节点只要是这个形状，就能用核心节点顶替，不必为一个来源不明的包去赌。
_CORE_PRIM = {
    "STRING": "PrimitiveStringMultiline",
    "INT": "PrimitiveInt",
    "FLOAT": "PrimitiveFloat",
    "BOOLEAN": "PrimitiveBoolean",
}


def _ports(n: dict) -> tuple[list[str], bool]:
    """节点的「输出类型清单」和「是否已有输入接线」。

    要不要建议用核心节点顶替，全靠这两个量：只有一个标量输出、且没有任何输入接线，
    换成核心 Primitive* 才真正等价（widget 值可以原样搬过去）；多输出、或输入接着上游的，
    换了会丢端口、断连线，那不叫顶替，叫把工作流改坏。
    """
    outs = [str((o or {}).get("type") or "") for o in (n.get("outputs") or []) if isinstance(o, dict)]
    linked = any((i or {}).get("link") not in (None, []) for i in (n.get("inputs") or []) if isinstance(i, dict))
    return outs, linked


def core_equiv(outs: list[str], linked: bool) -> str:
    """能等价顶替就返回核心节点名，否则返回空串（拿不准一律不猜）。"""
    if linked or len(outs) != 1:
        return ""
    return _CORE_PRIM.get(str(outs[0]).upper(), "")


def parse_workflow(doc: dict) -> list[dict]:
    """取出节点清单：类型 + 工作流自带的包线索（cnr_id / aux_id / ver）+ 是否被旁路。

    `mode` 是界面上右键节点选的那个开关：0 正常、2 静音（mute）、4 旁路（bypass）。
    被静音/旁路的节点**不进执行队列**，缺了也不拦着工作流跑起来；但界面上仍要画出这个节点，
    所以前端加载时缺了会标红。这两个后果不一样，必须分开报，否则会出现「两个环境同样装了
    四个包，一个报缺 1 个、一个报一个不缺，实际差别只在一个旁路备注节点」这种结论
    （v0.11.54 实测：97 个节点里 70 个是旁路，凑出来的「缺 1」全落在旁路节点上）。
    """
    nodes = doc.get("nodes")
    if nodes is None:
        # API 格式（prompt）：{id: {"class_type": ...}}，这种格式只含真正要执行的节点
        if isinstance(doc, dict) and all(isinstance(v, dict) and "class_type" in v for v in doc.values()):
            return [{"id": k, "type": v.get("class_type"), "cnr_id": "", "aux_id": "", "ver": "", "mode": 0,
                     "outs": [], "linked": False}
                    for k, v in doc.items()]
        return []
    out: list[dict] = []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        props = n.get("properties") or {}
        try:
            mode = int(n.get("mode") or 0)
        except (TypeError, ValueError):
            mode = 0
        outs, linked = _ports(n)
        out.append({
            "id": n.get("id"),
            "type": str(n.get("type") or ""),
            "cnr_id": str(props.get("cnr_id") or ""),
            "aux_id": str(props.get("aux_id") or ""),
            "ver": str(props.get("ver") or ""),
            "mode": mode,
            "outs": outs,
            "linked": linked,
        })
    # 子图内部的节点也要算（type 形如 "xxx" 的自定义子图本身不需要装）
    for sub in (doc.get("definitions") or {}).get("subgraphs") or []:
        for n in sub.get("nodes") or []:
            if isinstance(n, dict):
                props = n.get("properties") or {}
                try:
                    mode = int(n.get("mode") or 0)
                except (TypeError, ValueError):
                    mode = 0
                outs, linked = _ports(n)
                out.append({"id": n.get("id"), "type": str(n.get("type") or ""),
                            "cnr_id": str(props.get("cnr_id") or ""), "aux_id": str(props.get("aux_id") or ""),
                            "ver": str(props.get("ver") or ""), "mode": mode,
                            "outs": outs, "linked": linked})
    return out


def _js_files(root: Path, limit_files: int = 2000) -> list[Path]:
    out: list[Path] = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for n in names:
            if n.endswith((".js", ".mjs")):
                out.append(Path(dirpath) / n)
                if len(out) >= limit_files:
                    return out
    return out


BRACKET_RE = re.compile(r"^(.+?)\s*\(([\w .\-]{2,24})\)$")


def _frontend_hit(cn: Path, packages: list[str], type_name: str) -> str:
    """前端虚拟节点：不在 python 里注册，只在包的 js 里注册，节点名带包标记。

    实测（v0.11.1）：rgthree 的 `Label` 是纯前端节点，源码里只有
    `LABEL: addRgthree("Label")`，注册出来的类型名是 `Label (rgthree)`——
    **源码里根本没有完整的 `Label (rgthree)` 这个字符串**，所以扫字符串也没用。
    真正可靠的线索是工作流里的写法本身：`名字 (标记)`，标记对应包名。
    于是：名字带括号标记 → 去包名含该标记的包里搜 `"名字"` 字面量，搜到就算「有」。

    只在**已经判缺**时调用（每次至多一两个名字），不做全量 js 索引：83 个包的 js
    全扫一遍要几十秒，而这件事一天只发生几次。
    """
    m = BRACKET_RE.match(type_name)
    if not m:
        return ""
    base, tag = m.group(1).strip(), m.group(2).strip().lower().replace(" ", "")
    if not base or not tag:
        return ""
    for pkg in packages:
        if tag not in pkg.lower().replace("-", "").replace("_", ""):
            continue
        root = cn / pkg
        if not root.is_dir():
            continue
        needles = (f'"{base}"', f"'{base}'")
        for f in _js_files(root):
            try:
                if f.stat().st_size > MAX_PY:
                    continue
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(n in text for n in needles):
                return f"custom:{pkg}（前端节点）"
    return ""


def analyze(dirs: dict, name: str, doc: dict, with_models: bool = True) -> dict:
    nodes = parse_workflow(doc)
    if not nodes:
        raise SystemExit("这份 JSON 里没有 nodes（既不是界面格式也不是 API 格式）")
    sig = _sig(dirs, name)
    hit = _CACHE.get(name)
    if hit and hit["sig"] == sig:
        idx = hit["index"]
    else:
        idx = env_index(dirs, name)
        _CACHE[name] = {"sig": sig, "index": idx}
    seen: dict[str, dict] = {}
    for n in nodes:
        t = n["type"]
        if not t:
            continue
        if t not in seen:
            seen[t] = {"type": t, "count": 0, "active": 0, "bypass": 0,
                       "cnr_id": n["cnr_id"], "aux_id": n["aux_id"], "ver": n["ver"],
                       "outs": list(n.get("outs") or []), "linked": bool(n.get("linked"))}
        seen[t]["count"] += 1
        if n.get("mode") in BYPASS_MODES:
            seen[t]["bypass"] += 1
        else:
            seen[t]["active"] += 1
        seen[t]["cnr_id"] = seen[t]["cnr_id"] or n["cnr_id"]
        seen[t]["aux_id"] = seen[t]["aux_id"] or n["aux_id"]
        # 同一种节点可能有好几个，第一个没取到端口信息就往后补一个
        if not seen[t]["outs"]:
            seen[t]["outs"] = list(n.get("outs") or [])
            seen[t]["linked"] = bool(n.get("linked"))

    rows = []
    cn = dirs["profiles"] / name / "base" / "custom_nodes"
    for t, row in sorted(seen.items(), key=lambda kv: kv[0].lower()):
        where = idx["index"].get(t, "")
        subgraph = (
            t.startswith("workflow>")
            or t in UI_NODES
            or bool(UUID_RE.match(t))  # 子图定义：新版前端把 group/subgraph 存成 UUID 类型
        )
        if not where and not subgraph:
            where = _frontend_hit(cn, idx["packages"], t) if cn.is_dir() else ""
        missing = not where and not subgraph
        # 认不出来源（工作流没写 cnr_id/aux_id）的缺项，如果形状正好是「一个标量输出 +
        # 没有输入接线」，就直接指出核心自带的哪个节点能顶替。这类节点去 Registry 瞎猜包是
        # 撞运气（ComfyUI 里叫 Text / String 的包一搜一大把），而核心 Primitive* 是等价的，
        # 用户手上就有。形状不吻合就只给一句「自己搜」，不猜。
        suggest = "" if not (missing and not (row["cnr_id"] or row["aux_id"])) else \
            core_equiv(row["outs"], row["linked"])
        # 只有「还有节点是激活状态」的缺失才会拦住执行；全组都被旁路/静音的，缺了也能跑，
        # 只是界面上会把这个节点标红。两者分开报，见 parse_workflow 的说明。
        rows.append({**row, "found": where, "missing": missing, "ui_only": subgraph,
                     "blocking": missing and row["active"] > 0,
                     "suggest": suggest})

    missing = [r for r in rows if r["missing"]]
    blocking = [r for r in missing if r["blocking"]]
    parked = [r for r in missing if not r["blocking"]]

    def _group(items: list[dict]) -> tuple[dict, list[str]]:
        by_pkg: dict[str, list[str]] = {}
        unknown: list[str] = []
        for r in items:
            key = r["cnr_id"] or r["aux_id"]
            if key and key != "comfy-core":
                by_pkg.setdefault(key, []).append(r["type"])
            else:
                unknown.append(r["type"])
        return by_pkg, unknown

    by_pkg, unknown = _group(blocking)
    parked_by_pkg, parked_unknown = _group(parked)

    # 模型检查：按**这个环境实际挂载的路径**算，所以结论只对「环境 × 工作流」成立。
    # wfplan（预演装包）不需要它，传 with_models=False 省一次目录遍历。
    mres: dict = {"checked": 0, "have": [], "missing": [], "missing_blocking": [],
                  "missing_parked": [], "parked": [], "roots": [], "roots_missing": []}
    if with_models:
        from . import wfmodels as _wm

        refs = model_refs(doc)
        mres = _wm.check(dirs, name, [r["name"] for r in refs])
        # 只出现在旁路/静音节点上的模型，缺了也不拦执行（和节点体检一个口径）
        parked_only = {r["name"].lower() for r in refs if r["parked"]}
        mres["missing_blocking"] = [n for n in mres["missing"] if n.lower() not in parked_only]
        mres["missing_parked"] = [n for n in mres["missing"] if n.lower() in parked_only]
        mres["parked"] = [r for r in refs if r["parked"]]
        # 下载地址：作者填的优先，作者没填的查 Comfy-Org 官方索引（离线）
        mres["sources"] = model_sources(doc, refs)

    return {
        "env": name,
        "total_types": len(rows),
        "ok": sum(1 for r in rows if r["found"]),
        "missing": len(missing),
        # 真正拦执行的缺失（有激活节点用到了它）
        "missing_blocking": len(blocking),
        # 只在被旁路/静音的节点上出现，不拦执行
        "missing_parked": len(parked),
        "ui_only": sum(1 for r in rows if r["ui_only"]),
        "rows": rows,
        "missing_by_package": by_pkg,
        "missing_unknown": unknown,
        "parked_by_package": parked_by_pkg,
        "parked_unknown": parked_unknown,
        # 来源不明、但能用核心节点等价顶替的：{缺的类名: 核心节点名}
        "suggest_core": {r["type"]: r["suggest"] for r in missing if r.get("suggest")},
        "packages_installed": idx["packages"],
        "models": mres,
        "models_missing": len(mres.get("missing_blocking") or []),
        "models_missing_parked": len(mres.get("missing_parked") or []),
    }


_MODEL_EXT = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf", ".sft", ".onnx")


def _model_values(doc: dict):
    """遍历一份工作流里所有可能写着模型名的值，带上所在节点（界面格式 + 子图 + API 格式）。

    带节点是必须的：模型名可能只出现在被旁路（mode=4）或静音（mode=2）的节点上，
    那种「缺」不拦执行 —— ComfyUI 自己也不报（2026-12-23 实测：H3 模板里
    UNETLoader / LoraLoaderModelOnly / ModelPreviewOverrideKJ 三个节点都是 mode=4，
    它们的模型 ComfyUI 完全不提，Farm 若不分就会多报三个几十 GB 的下载）。
    """
    def walk(items):
        for n in items or []:
            if not isinstance(n, dict):
                continue
            w = n.get("widgets_values")
            vals = w if isinstance(w, list) else (
                list(w.values()) if isinstance(w, dict) else [])
            for v in vals:
                yield v, n

    if isinstance(doc.get("nodes"), list):
        yield from walk(doc["nodes"])
    for sub in (doc.get("definitions") or {}).get("subgraphs") or []:
        if isinstance(sub, dict):
            yield from walk(sub.get("nodes"))
    # API 格式（ComfyUI 的 Save (API Format) 导出）：顶层**没有** nodes 键，
    # 直接是 {"3": {"class_type": ..., "inputs": {...}}, ...}。
    # 只看 doc["nodes"] 会一个字都扫不到 —— 旧代码就吃这个亏，模型清单恒为空。
    api_nodes = []
    if isinstance(doc.get("nodes"), dict):
        api_nodes = list(doc["nodes"].values())
    elif not isinstance(doc.get("nodes"), list):
        api_nodes = [v for v in doc.values()
                     if isinstance(v, dict) and ("class_type" in v or "inputs" in v)]
    for n in api_nodes:
        if not isinstance(n, dict):
            continue
        for val in (n.get("inputs") or {}).values():
            yield val, n


def _model_file_name(v) -> str:
    if isinstance(v, str) and v.lower().endswith(_MODEL_EXT):
        return v.replace("\\", "/").split("/")[-1].strip()
    return ""


def model_names(doc: dict) -> list[str]:
    """这份工作流点名了哪些模型文件名（按扩展名认），保序去重。"""
    out: list[str] = []
    seen: set[str] = set()
    for v, _n in _model_values(doc):
        name = _model_file_name(v)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def model_refs(doc: dict) -> list[dict]:
    """模型名 + 它出现在哪类节点上（激活 / 旁路静音）+ 节点类型。

    同一个模型既有激活引用又有旁路引用时按「激活」算 —— 有节点真要用它。
    """
    out: list[dict] = []
    pos: dict[str, int] = {}
    for v, n in _model_values(doc):
        name = _model_file_name(v)
        if not name:
            continue
        k = name.lower()
        mode = n.get("mode") or 0
        parked = mode in BYPASS_MODES
        if k in pos:
            rec = out[pos[k]]
            if not parked and rec["parked"]:
                rec.update(parked=False, mode=mode,
                           type=n.get("type") or "", title=n.get("title") or "")
            continue
        pos[k] = len(out)
        out.append({"name": name, "parked": parked, "mode": mode,
                    "type": n.get("type") or "", "title": n.get("title") or ""})
    return out


#: 节点类型 → 模型该放的分类目录。只用来在官方索引里「多个同名源」时择优，
#: 猜不到也没关系（空字符串照常查，取路径最短的那个微调）。
_TYPE_DIR = {
    "unetloader": "diffusion_models",
    "unetloadergguf": "diffusion_models",
    "cliplloader": "text_encoders",
    "cliploader": "text_encoders",
    "dualcliploader": "text_encoders",
    "triplecliploader": "text_encoders",
    "vaeloader": "vae",
    "loraloader": "loras",
    "loraloaderonlymodel": "loras",
    "checkpointloadersimple": "checkpoints",
    "checkpointloader": "checkpoints",
    "controlnetloader": "controlnet",
    "upscalemodelloader": "upscale_models",
    "stylemodelloader": "style_models",
}

_URLINDEX: dict | None = None


def _url_index() -> dict:
    """Comfy-Org 官方组织的权重文件表（随 Farm 一起发布，离线可用）。

    由 tools\\refresh-model-index.ps1 重新生成；缺失时返回空表，不影响其它功能。
    """
    global _URLINDEX
    if _URLINDEX is None:
        p = (Path(__file__).resolve().parent.parent / "data" / "model_urls.json")
        try:
            _URLINDEX = json.loads(p.read_text(encoding="utf-8")).get("files", {})
        except (OSError, ValueError):
            _URLINDEX = {}
    return _URLINDEX


def official_url(name: str, node_type: str = "") -> dict:
    """在 Comfy-Org 官方组织里按**文件名完全相等**找下载地址。

    只认完全同名，不做相似度匹配 —— 这是这套方案敢用的前提：
    `qwen_image_vae.safetensors` 和 `qwen_image_2.1_vae_bf16.safetensors`
    看着很像，拿错了要跑起来画面发灰才发现。

    返回 {url, repo, path, directory}；找不到返回空字典。
    """
    idx = _url_index()
    rows = idx.get((name or "").strip().lower())
    if not rows:
        return {}
    want = _TYPE_DIR.get((node_type or "").strip().lower(), "")
    if want:
        for r in rows:                       # 目录对得上的优先
            if r["dir"].lower().endswith(want) or want in r["dir"].lower():
                return {"url": r["url"], "repo": r["repo"], "path": r["path"],
                        "directory": want}
    r = rows[0]
    return {"url": r["url"], "repo": r["repo"], "path": r["path"], "directory": r["dir"]}


def model_sources(doc: dict, refs: list | None = None) -> dict:
    """每个模型文件的下载地址，按可信度分两级。

    1. `node.properties.models = [{name, url, directory}]` —— **模板作者自己填的**。
       较新的 ComfyUI 前端保存时会写进去，比任何第三方清单都准：不用猜仓库、
       不用按名字搜，也不会出现「看着像但不是」的误配；`directory` 顺手解决了
       「下回来放哪个分类目录」。
    2. 作者没填的，查 Comfy-Org 官方组织索引（离线，697 个权重文件，完全同名才命中）。
       只能覆盖官方模型；社区/魔改模型（LoRA、换脸、自训量化）不在官方仓里，查不到就
       如实退回「去搜」，不硬凑。

    H3 那份模板实测：作者填了 5 条、覆盖它缺的 3 个拦执行模型；另外 3 个社区模型
    作者没填，官方索引也查不到 —— 与「官方有基本盘、魔改不保证」的边界一致。

    返回 {小写文件名: {name, url, directory, origin: "author"|"official", ...}}。
    """
    out: dict = {}

    def scan(nodes) -> None:
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            props = n.get("properties")
            if isinstance(props, dict):
                for m in (props.get("models") or []):
                    if not isinstance(m, dict):
                        continue
                    name = str(m.get("name") or "").strip()
                    url = str(m.get("url") or "").strip()
                    if not name or not url:
                        continue      # 只有名字没有地址：留给官方索引或「去搜」
                    out.setdefault(name.lower(), {
                        "name": name,
                        "url": url,
                        "directory": str(m.get("directory") or "").strip(),
                        "origin": "author",
                    })
            # 子图（subgraph）里的节点同样可能挂模型
            scan(n.get("nodes"))

    scan(doc.get("nodes"))
    defs = doc.get("definitions")
    if isinstance(defs, dict):
        for g in (defs.get("subgraphs") or []):
            if isinstance(g, dict):
                scan(g.get("nodes"))

    # 作者没填地址的，查官方组织索引；查不到就不放进去（前端退「去搜」）
    for r in (refs if refs is not None else model_refs(doc)):
        key = (r.get("name") or "").strip().lower()
        if not key or key in out:
            continue
        hit = official_url(r["name"], r.get("type") or "")
        if hit:
            out[key] = {"name": r["name"], "url": hit["url"],
                        "directory": hit["directory"], "origin": "official",
                        "repo": hit["repo"]}
            continue
        # 查不到源，但节点类型还能说明它该放哪个分类目录 —— 自己找到文件后不至于乱放
        guess = _TYPE_DIR.get((r.get("type") or "").strip().lower(), "")
        if guess:
            out[key] = {"name": r["name"], "url": "", "directory": guess,
                        "origin": "guess"}
    return out


def peek(doc: dict) -> dict:
    """不碰任何环境，只读一份工作流：多少节点、多少种类型、点名了哪些模型文件。

    给「还没建环境，先看这份工作流要什么」用；只做统计，不判定缺什么
    （缺什么要拿某个环境当基准，那是 analyze 的活）。
    """
    nodes = parse_workflow(doc)
    if not nodes:
        raise SystemExit("这份 JSON 里没有 nodes（既不是界面格式也不是 API 格式）")

    types: dict[str, int] = {}
    for n in nodes:
        t = n.get("type") or ""
        if t:
            types[t] = types.get(t, 0) + 1

    models: dict[str, int] = {}
    for v, _n in _model_values(doc):   # _model_values 产出 (值, 节点) 二元组
        name = _model_file_name(v)
        if name:
            models[name] = models.get(name, 0) + 1

    links = doc.get("links")
    return {
        "nodes": len(nodes),
        "links": len(links) if isinstance(links, list) else 0,
        "types": dict(sorted(types.items(), key=lambda kv: (-kv[1], kv[0].lower()))),
        "models": dict(sorted(models.items())),
    }