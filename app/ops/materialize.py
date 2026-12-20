"""物化：按 profile.toml 清单把运行目录搭出来。

只做三件事：
1) 源码快照：`sources\\wt\\<commit>\\`（从既有包里拷 ComfyUI 代码，不含模型/输入输出/节点）
2) 节点池：`nodepacks\\<名字>\\<版本>\\`，base 里用 junction 指过去（源码共享）
3) 私有节点：无独立仓或含编译产物的，直接拷进 `base\\custom_nodes\\`（状态与产物落在本环境）

模型一律不复制，只生成 `extra_model_paths.yaml` 指向既有库。
本模块所有写入都落在 <DATA> 与 <ROOT>，绝不写被扫描的源包。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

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


def ensure_source(dirs: dict, scan: dict, report: list[str]) -> Path:
    comfy = scan["comfyui"]
    commit = (comfy.get("head") or "")[:12] or "unknown"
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


def write_extra_model_paths(dirs: dict, profile_dir: Path, scan: dict) -> Path:
    models_root = Path(scan["comfyui"]["path"]) / "models"
    cats = [c for c, b in scan["models"]["totals"].items() if b > 0]
    lines = [
        "# 由 PigHoush Farm 生成，不要手改；改清单重新物化。",
        "# 模型不复制：所有环境共用这一处字节，来源只读。",
    ]
    if not models_root.is_dir():
        # 空白新建的源码目录常常一个模型都没有：照样写出文件，靠资产库那条补上
        lines.append(f"# 来源没有 models 目录（{models_root.as_posix()}），只挂资产库")
    lines += [
        "farm_shared:",
        f'    base_path: "{models_root.as_posix()}"',
        "    is_default: true",
    ]
    for cat in cats:
        lines.append(f"    {cat}: {cat}")

    # 资产库：同内容多路径已摊平成 hardlink（linkpool）。这里同样按类别挂一遍，
    # 让 ComfyUI 既能从来源包、也能从库根看到同一份字节。
    lib = Path(dirs["assets"])
    if lib.is_dir() and any(lib.iterdir()):
        lines += [
            "",
            "# 资产库根：linkpool 摊平后的同一份物理文件，只增路径不增占用。",
            "farm_assets:",
            f'    base_path: "{lib.as_posix()}"',
        ]
        for cat in cats:
            lines.append(f"    {cat}: {cat}")

    path = profile_dir / "base" / "extra_model_paths.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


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
    for sub in ("input", "output", "user", "custom_nodes"):
        (base / sub).mkdir(parents=True, exist_ok=True)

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

    yml = write_extra_model_paths(dirs, profile_dir, scan)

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