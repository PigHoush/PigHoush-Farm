"""物化：按 profile.toml 清单把运行目录搭出来。

只做三件事：
1) 源码快照：`sources\\wt\\<commit>\\`（从既有包里拷 ComfyUI 代码，不含模型/输入输出/节点）
2) 节点池：`nodepacks\\<名字>\\<版本>\\`，base 里用 junction 指过去（源码共享）
3) 私有节点：无独立仓或含编译产物的，直接拷进 `base\\custom_nodes\\`（状态与产物落在本环境）

模型一律不复制，只生成 `extra_model_paths.yaml` 指向既有库。
本模块所有写入都落在 <DATA> 与 <ROOT>，绝不写被扫描的源包。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import outdirs
from . import paths

SRC_SKIP = {
    "models",
    "output",
    "input",
    "user",
    "custom_nodes",
    "__pycache__",
    "extra_model_paths.yaml",
}
NODE_SKIP = {"__pycache__", ".git"}


def _size(path: Path) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def _copy_tree(src: Path, dst: Path, skip: set[str], skip_parent: bool = True) -> int:
    """拷贝树；skip 只作用于**顶层**，返回字节数。

    坑：`models` 这类名字在深层也存在（`comfy/ldm/models` 就是代码目录）。
    若每层都按 skip 过滤，会把源码里的模块一起剪掉，启动时表现为
    `ModuleNotFoundError: No module named 'comfy.ldm.models'`。
    """
    total = 0
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        if rel == ".":
            if skip_parent:
                dirs[:] = [d for d in dirs if d not in skip]
                files = [f for f in files if f not in skip]
        else:
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            files = [f for f in files if not f.endswith(".pyc")]
        target_root = dst if rel == "." else dst / rel
        target_root.mkdir(parents=True, exist_ok=True)
        for name in files:
            s = Path(root) / name
            try:
                shutil.copy2(s, target_root / name)
                total += s.stat().st_size
            except OSError:
                pass
    return total


def _pwsh() -> str:
    return shutil.which("pwsh") or "powershell"


def remove_link(link: Path) -> None:
    """只删联接本身，不动目标。

    坑（v0.6.0 实测）：`cmd /c rmdir "<path>"` 在中文路径下会返回 123
    「文件名、目录名或卷标语法不正确」，链接纹丝不动——因为 subprocess 传列表参数时
    又把引号套了一层，cmd 解析不到路径。改成先 os.rmdir（对 junction 就是删链接），
    失败再走 .NET Directory.Delete，最后**以盘上事实判定**，删不掉就报错，不许静默。
    """
    if not os.path.lexists(link):
        return
    try:
        os.rmdir(link)
    except OSError:
        pass
    if not os.path.lexists(link):
        return
    cmd = f"[System.IO.Directory]::Delete('{link}', $false)"
    subprocess.run(
        [_pwsh(), "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if os.path.lexists(link):
        raise RuntimeError(f"删链接失败（链接仍在）：{link}")


def junction(link: Path, target: Path) -> None:
    """目录联接：不需要开发者模式/管理员，只能指本机盘。

    两个坑都踩过：
    1) `cmd /c mklink /J` 的路径里出现 `&` 时，cmd 会把它当命令分隔符，目标被截断成半截路径；
       所以改用 PowerShell 的 New-Item -ItemType Junction（-LiteralPath 不做通配与解析）。
    2) mklink 成功时也可能返回非零码，判定以「链接是否真的出现在盘上」为准，不看返回码。
    """
    if os.path.lexists(link):
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    cmd = (
        f"New-Item -ItemType Junction -Path '{link}' "
        f"-Target '{target}' -ErrorAction Stop | Out-Null"
    )
    rc = subprocess.run(
        [_pwsh(), "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if os.path.lexists(link):
        return
    raise RuntimeError(f"junction 失败 {link} -> {target}: rc={rc.returncode} {rc.stdout or rc.stderr}")


def source_key(comfy: dict) -> tuple[str, str]:
    r"""决定这份源码在 `sources\wt\` 下的目录名，以及要不要附带一句提醒。

    正常情况用 git HEAD 的前 12 位。head 为空（源码不是 git 仓库）时以前一律退化成
    `unknown`——这不只是占空间的问题，是**正确性**问题：`ensure_source` 一旦命中
    已有的 `wt\unknown\main.py` 就直接复用，于是第二个「无版本」的来源包会悄悄跑上
    第一份源码，账本里还看不出来（v0.11.30 在 D 盘冷启动时抓到 `unknown` 目录，
    v0.11.31 顺着查到这个复用分支）。

    现在的取名顺序，稳定且互不串：
      1. `head` 前 12 位——最可靠，git 仓库与 `.farm-comfyver.json` 快照都走这条；
      2. 目录名本身是 7~40 位 hex——`sources\wt\<commit12>` 这类快照，名字就是 commit；
      3. 目录名 slug（去掉路径非法字符、截 40）+ 源路径的 8 位哈希——同一个来源重复
         物化会算出同一个名字（仍然幂等），不同来源绝不共用（不会互相污染）。
    """
    head = (comfy.get("head") or "").strip()
    if head:
        return head[:12].lower(), ""
    src = Path(comfy.get("path") or "")
    name = src.name
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", name):
        return name[:12].lower(), ""
    slug = re.sub(r"[^\w\-]+", "-", name).strip("-")[:40] or "src"
    tail = hashlib.md5(str(src.resolve()).encode("utf-8")).hexdigest()[:8]
    key = f"{slug}-{tail}"
    return key, (
        f"源码没有版本信息（不是 git 仓库、也没有 .farm-comfyver.json）："
        f"快照按 {key} 落盘，能跑但无法按 commit 还原"
    )


def ensure_source(dirs: dict, scan: dict, report: list[str]) -> Path:
    comfy = scan["comfyui"]
    commit, note = source_key(comfy)
    if note:
        report.append(note)
    wt = dirs["sources"] / "wt" / commit
    main_py = wt / "main.py"
    if main_py.exists():
        report.append(f"源码快照已存在：{wt}")
        return wt
    src = Path(comfy["path"])
    mb = _copy_tree(src, wt, SRC_SKIP, skip_parent=True) / 1048576
    report.append(f"源码快照新建：{wt}（{mb:.0f} MB）")
    return wt


def ensure_nodepack(dirs: dict, node: dict, src_root: Path) -> Path:
    name = node["name"]
    ver = node["short"] or "nosha"
    pack = dirs["nodepacks"] / name / ver
    if (pack / "__init__.py").exists() or pack.exists():
        if pack.exists() and any(pack.iterdir()):
            return pack
    _copy_tree(src_root / name, pack, NODE_SKIP, skip_parent=False)
    return pack


LIB_CATS = (
    "checkpoints",
    "diffusion_models",
    "loras",
    "vae",
    "text_encoders",
    "clip",
    "controlnet",
    "upscale_models",
    "embeddings",
    "insightface",
)  # 库这边固定挂的分类：与 fetch.KINDS 对齐，去掉 ComfyUI 不认的 other


def write_extra_model_paths(dirs: dict, profile_dir: Path, scan: dict, cfg: dict | None = None) -> Path:
    """写出这份环境的 `extra_model_paths.yaml`。

    两条 base 的分工要拎清：
    - `farm_shared` = **来源包的 models**，只读，`is_default: true`（ComfyUI 的默认存盘路径）
    - `farm_assets` = **中央库根**，路径按 `paths.lib_root()` 算，跟下载器落盘位置同一个函数

    第二轮踩到的坑写在这里：上一版下载器落 `<DATA>/assets/models/<cat>`，而这里挂的是
    `<DATA>/assets`，差一层目录，结果「模型下完了，ComfyUI 里看不见」。库根判定只允许
    有一处实现，就是这个函数和 dlq 都调 `paths.lib_root` 的原因。

    `farm_assets` **无条件写**：库可能是空的，但空库也要挂上——下载器往空库写第一份
    文件时，已经跑着的 ComfyUI 只要重启就能看见，不用重新物化。
    """
    raw_comfy = str((scan.get("comfyui") or {}).get("path") or "")
    models_root = Path(raw_comfy) / "models" if raw_comfy else None
    cats = [c for c, b in scan["models"]["totals"].items() if b > 0]
    lines = [
        "# 由 PigHoush Farm 生成，不要手改；改清单后重新物化，或点界面上的「重挂库」。",
        "# 模型不复制：所有环境共用同一份字节，来源包只读。",
    ]
    if models_root and models_root.is_dir():
        lines += [
            "farm_shared:",
            f'    base_path: "{models_root.as_posix()}"',
            "    is_default: true",
        ]
        for cat in cats:
            lines.append(f"    {cat}: {cat}")
    else:
        lines.append(f"# 来源没有 models 目录（{models_root.as_posix() if models_root else '未登记'}），只挂资产库")

    if cfg:
        roots, _fell = paths.lib_roots(cfg)
    else:
        roots = [{"path": Path(dirs["assets"]), "label": "中央库", "writable": True, "extra": False}]
    lib = roots[0]["path"]
    # 库这边挂**全集**，不是「现在有哪些目录」。原因：下载器落盘时会新建分类目录
    # （`assets\checkpoints\` 这类），而 ComfyUI 只在启动时读一次 yaml。若只挂现存的，
    # 下完 checkpoints 仍然看不见，得再点一次「重挂库」——那就不算下载器真接上了。
    # 顺手把缺的分类目录建出来（空目录 0 字节，不产生任何模型文件）。
    if lib.is_dir():
        for cat in LIB_CATS:
            try:
                (lib / cat).mkdir(exist_ok=True)
            except OSError:
                pass
    lib_cats = sorted({p.name for p in lib.iterdir() if p.is_dir()}) if lib.is_dir() else list(LIB_CATS)
    lib_keys = list(LIB_CATS) + [c for c in lib_cats if c not in LIB_CATS]
    has_files = lib.is_dir() and any(True for p in lib.rglob("*") if p.is_file())
    # 中央库这一段先收进 assets_block，**排在外部库之后**再拼进 lines。
    # 原因（2026-12-24 实测）：ComfyUI 按 yaml 里 base 出现的先后找文件，同名的
    # 「先出现者胜」。中央库和外部库常有一模一样的文件（整合包自带一份、早年又
    # 往中央库拷过一份），若中央库写在前，用户勾了外部库、日志里读的还是中央库，
    # 「我用的是那个整合包的模型」就落不到实处。用户主动勾选的库优先级更高。
    assets_block = [
        "",
        "# 中央库根（下载器落盘位置）：同内容多路径已由 linkpool 摊平成 hardlink。",
        "# 与来源包同名类别会同时被扫到，ComfyUI 按 base 顺序择一，不会重复加载。",
        "# 本段排在外部库之后：同名文件优先取外部库那份，中央库只兜底外部库没有的。",
    ]
    if not has_files:
        assets_block.append("# 库现在还空着：往库里下一份模型并重启 ComfyUI 就能看见。")
    assets_block += [
        "farm_assets:",
        f'    base_path: "{lib.as_posix()}"',
    ]
    for cat in lib_keys:
        assets_block.append(f"    {cat}: {cat}")

    # 外部模型库：只读挂载，原地不动。
    # 为什么不复制进中央库：模型常在多个位置各有一份（各整合包自带、旧目录残留、
    # 公共库放在别的盘），整份拷进来既费空间又会造成版本分叉。Farm 只把路径交给
    # ComfyUI 读，源文件一个字节都不动，撤掉勾选也只是从 yaml 里消失。
    # 类别只写「实际存在且 ComfyUI 认识」的，避免多余 key 在启动日志里刷告警。
    lines += ["", "# 外部模型库（只读挂载：Farm 不复制、不改动其中任何文件）",
              "# 排在中央库之前：同名文件优先取这里。" ]
    if len(roots) == 1:
        lines.append("# 暂无外部库。在「资产库」页扫描本机模型目录、勾选后重新挂库即可出现在这里。")
    for idx, root in enumerate(roots[1:], start=1):
        ext = Path(root["path"])
        cats = sorted(x.name for x in ext.iterdir() if x.is_dir()) if ext.is_dir() else []
        cats = [c for c in cats if c in LIB_CATS]
        lines.append(f"# 外部库 {idx}：{root.get('label') or ext.name}")
        lines.append(f"farm_ext{idx}:")
        lines.append(f'    base_path: "{ext.as_posix()}"')
        for cat in cats:
            lines.append(f"    {cat}: {cat}")

    lines += assets_block

    path = profile_dir / "base" / "extra_model_paths.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def regen_model_paths(cfg: dict, dirs: dict, name: str) -> dict:
    """只重写 `extra_model_paths.yaml`，不碰任何模型、不重新物化。

    用途只有两个：库根变了（`config.assets.library` 改指向，或原来那个目录被搬走/删掉），
    或者库里出现了 yaml 还没写的分类（库这边挂的是 `LIB_CATS` 全集，一般不会漏，
    除非用户往库里自建了别的目录名）。

    注意——**已经在 yaml 里的分类不用重挂**：往那些目录里丢新文件，ComfyUI 下次启动
    自己就扫到了。这句话要说到界面上，否则用户会反复点这个按钮。

    不复用 materialize 的整条流程，是因为物化会重做 junction / 覆盖 custom_nodes，
    而这里只该动一个 yaml 文件。
    """
    from . import assets as assets_mod

    pdir = dirs["profiles"] / name
    toml = pdir / "profile.toml"
    if not toml.exists():
        raise ValueError(f"环境不存在：{name}")

    comfy: Path | None = None
    try:
        comfy = assets_mod.source_package(toml) / "ComfyUI"
    except SystemExit:
        comfy = None  # 空白新建的环境没有来源包，只挂库

    totals: dict[str, int] = {}
    if comfy and (comfy / "models").is_dir():
        for sub in (comfy / "models").iterdir():
            if not sub.is_dir():
                continue
            n = 0
            for f in sub.rglob("*"):
                try:
                    if f.is_file():
                        n += f.stat().st_size
                except OSError:
                    continue
            if n:
                totals[sub.name] = n

    scan = {"comfyui": {"path": str(comfy) if comfy else ""}, "models": {"totals": totals}}
    yml = write_extra_model_paths(dirs, pdir, scan, cfg)
    lib, fell = paths.lib_root(cfg)
    lib_cats = sorted(p.name for p in lib.iterdir() if p.is_dir()) if lib.is_dir() else []
    return {
        "name": name,
        "yaml": str(yml),
        "lib": str(lib),
        "lib_fallback": fell,
        "lib_cats": lib_cats,
        "shared_cats": sorted(totals),
        "source": str(comfy.parent) if comfy else "",
    }


def regen_all(cfg: dict, dirs: dict) -> dict:
    """给所有环境重挂一遍；单个失败不影响其它（记在 errors 里）。"""
    done, errors = [], []
    for p in sorted(dirs["profiles"].iterdir()):
        if not p.is_dir() or not (p / "profile.toml").exists():
            continue
        try:
            done.append(regen_model_paths(cfg, dirs, p.name))
        except (ValueError, OSError) as exc:
            errors.append({"name": p.name, "msg": str(exc)})
    return {"done": done, "errors": errors}


def ensure_engine(dirs: dict, scan: dict, cfg: dict, report: list[str]) -> Path:
    """整包导入时借用既有包的 python（junction）；空白新建时直接认池子里那台引擎。

    两种来源的判据是「来源包里有没有 python\\python.exe」，不是清单里写了什么——
    清单里的 engine 只是名字，真东西得在盘上。
    """
    eng_id = cfg["_engine_id"]
    eng = dirs["engines"] / eng_id
    meta = eng / "engine.json"
    py_dir = Path(scan["package"]["path"]) / "python"
    src_py = py_dir / "python.exe"
    if not src_py.exists():
        if not (eng / "python" / "python.exe").exists():
            raise SystemExit(f"引擎不可用：{eng}\\python\\python.exe 不存在（清单 engine = {eng_id}）")
        report.append(f"引擎（池内已有，来源无 python）：{eng_id}")
        return eng
    if not meta.exists():
        eng.mkdir(parents=True, exist_ok=True)
        junction(eng / "python", py_dir)
        meta.write_text(
            json.dumps(
                {
                    "id": eng_id,
                    "borrowed": True,
                    "python_dir": str(py_dir),
                    "python": scan["python"].get("version"),
                    "torch": scan["dists"].get("torch"),
                    "note": "借用既有整合包的运行时；正式引擎用 uv 自建后替换本目录。",
                    "created": datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        report.append(f"引擎登记（借用）：{eng_id} -> {py_dir}")
    else:
        report.append(f"引擎已登记：{eng_id}")
    return eng


def seed_user(base: Path, src_comfy_user: Path) -> dict:
    """把源整合包里的「界面状态」拷成这个环境自己的：设置 + 自己的工作流。

    为什么要拷：base\\user 空着起服务，ComfyUI 会报
    `sqlite3.OperationalError: unable to open database file`（user\\default 这层不存在），
    而且用户在这套整合包里攒的 comfy.settings.json / workflows 全丢。
    这些是**状态**，状态必须隔离 —— 拷一份，不 junction。
    日志、`comfyui.db`、`.lock` 一律不要：那是上一次运行的残留，带过来只会互相打架。
    """
    out = {"settings": False, "workflows": 0}
    if not src_comfy_user.is_dir():
        return out
    dst = base / "user"
    (dst / "default").mkdir(parents=True, exist_ok=True)
    settings = src_comfy_user / "comfy.settings.json"
    if settings.exists():
        shutil.copy2(settings, dst / "comfy.settings.json")
        out["settings"] = True
    wsrc = src_comfy_user / "default" / "workflows"
    if wsrc.is_dir():
        wdst = dst / "default" / "workflows"
        wdst.mkdir(parents=True, exist_ok=True)
        for f in wsrc.rglob("*"):
            if f.is_file():
                rel = f.relative_to(wsrc)
                (wdst / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, wdst / rel)
                out["workflows"] += 1
    return out


def materialize(cfg: dict, dirs: dict, name: str, scan: dict) -> dict:
    profile_dir = dirs["profiles"] / name
    toml_path = profile_dir / "profile.toml"
    if not toml_path.exists():
        raise SystemExit(f"清单不存在，先 propose：{toml_path}")
    base = profile_dir / "base"
    for sub in ("input", "user", "custom_nodes"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    # 成片不再留在 base\output：那是 5 层深的 profile 里，删环境会跟着进回收站。
    # 统一挂到 <DATA>\outputs\<名>\output（理由见 ops/outdirs.py 模块说明）。
    outdirs.attach(cfg, dirs, name)

    report: list[str] = []
    wt = ensure_source(dirs, scan, report)
    eng = ensure_engine(dirs, scan, cfg, report)
    seeded = seed_user(base, Path(scan["comfyui"]["path"]) / "user")
    if seeded["settings"] or seeded["workflows"]:
        report.append(
            "user 状态：设置%s / 工作流 %d 个（拷成私有，不共享）"
            % ("已带过来" if seeded["settings"] else "无", seeded["workflows"])
        )

    cls = cfg["_sharing"]
    shared = set(cls["shared"])
    private = set(cls["private"])
    src_nodes = Path(scan["comfyui"]["path"]) / "custom_nodes"

    links, copies = [], []
    for node in scan["nodes"]:
        name_n = node["name"]
        dst = base / "custom_nodes" / name_n
        if node["name"] in shared and node["name"] not in private:
            pack = ensure_nodepack(dirs, node, src_nodes)
            junction(dst, pack)
            links.append({"node": name_n, "kind": "junction", "target": str(pack)})
        else:
            if not dst.exists():
                mb = _copy_tree(src_nodes / name_n, dst, NODE_SKIP, skip_parent=False) / 1048576
                report.append(f"私有节点拷贝：{name_n}（{mb:.0f} MB）")
            copies.append({"node": name_n, "kind": "copy", "target": str(dst)})

    yml = write_extra_model_paths(dirs, profile_dir, scan, cfg)

    manifest = {
        "profile": name,
        "materialized_at": datetime.now().isoformat(timespec="seconds"),
        "source_worktree": str(wt),
        "engine": str(eng),
        "custom_nodes": links + copies,
        "extra_model_paths": str(yml),
        "models_shared_gb": round(scan["models"]["bytes"] / 1073741824, 2),
    }
    (profile_dir / "state" / "materialize.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    text = toml_path.read_text(encoding="utf-8")
    text = text.replace("materialized = false", "materialized = true")
    toml_path.write_text(text, encoding="utf-8")

    report.append(f"节点：共享 {len(links)} 个（junction）、私有 {len(copies)} 个（拷贝）")
    report.append(f"模型：不复制，extra_model_paths 指向 {scan['models']['bytes'] / 1073741824:.1f} GB 既有库")
    return {"report": report, "engine": eng, "worktree": wt, "profile_dir": profile_dir}