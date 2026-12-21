# PigHoush Farm · 农场

**ComfyUI 多环境农场** —— 一个环境一张清单，目录由管理器按清单物化。多开不打架：引擎、源码、节点包共用一份，模型只指路径不复制。

<p>
  <img alt="version" src="https://img.shields.io/badge/version-0.11.35-blue">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-lightgrey">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="deps" src="https://img.shields.io/badge/dependencies-0-brightgreen">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
  <a href="https://github.com/PigHoush/PigHoush-Farm/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/PigHoush/PigHoush-Farm/actions/workflows/ci.yml/badge.svg"></a>
</p>

> 「farm」在同行里另有 render farm（分布式渲染集群）的含义。这里的 farm 是字面那个农场：一块地，好几个棚。

![总览](docs/images/overview.png)

*总览页：一行 KPI（环境 / 引擎池 / 节点包池 / 资产实占）+ 待办，每条都能一键办掉。截图里的 `D:\PigHoushFarm`、`D:\ComfyUI-portable` 是示例路径。*

---

## 它解决什么

多数人的 ComfyUI 是这么长出来的：每个整合包一份完整拷贝，几十上百 GB 的模型复制来复制去；装个插件要逐个目录装一遍；某个环境起不来时，分不清是缺节点、缺依赖还是缺模型。

Farm 把这些层拆开摊平，各存一份：

| 层 | 怎么存 | 结果 |
|---|---|---|
| 环境 | 每个环境一张 `profile.toml`，记录用哪份源码、哪个引擎、开哪些节点 | 环境是一张清单，不是一份拷贝 |
| 源码 | `sources\wt\<commit12>`，同一 commit 只存一份（51 MB，不带 `.git`） | 4 个环境共用一份 ComfyUI |
| 引擎 | `engines\<id>`，python + torch + cu 的组合，多环境共用 | 换环境不用重装 torch |
| 节点包 | `nodepacks\<repo>\<commit12>`，按 commit 入池，junction 挂进环境 | 同一个包在几个环境里只存一份 |
| 模型 | 只在各环境的 `extra_model_paths.yaml` 里指路径 | 300 GB 模型一个字节都不复制 |

在此之上还有一组管理动作：体检、装缺失节点包、单节点装依赖、资产账与去重、整包搬走再重挂。

### 换引擎

引擎是独立的东西：建好之后所有环境都能引用它，不复制第二份；建一台要下 2~3 GB，全程不占显存。

![新建引擎](docs/images/engine.png)

*新机上的引擎池是空的，会先给一条实测过的推荐组合；池里已有引擎时，选项从「装过的那几台」反推，不维护手抄版本表。*

### 引擎池

python / torch / CUDA 的组合摊在一张表里，谁在被哪个环境用着、谁空闲，一眼能看到。同一条环境的引擎可以随时换：python 主次版本不变就两秒换完，变了就清空依赖层按新引擎重装（判据是 abi，不是 torch 版本号）。

![引擎池](docs/images/engines.png)

*引擎池与节点包池。节点包按 commit 入池，环境里是 junction，多环境共用同一份字节。*

### 新机缺 uv

`tools/bin/` 在 `.gitignore` 里，`uv.exe` 不进仓——所以「整个目录拷走」能跑，「只 clone 源码」必然缺这一块，而装引擎第一步就要它。同一个弹窗顶上会多一条提示和一个按钮，点一下从官方 release 取、按 `.sha256` 校验、落盘后再跑一次 `uv --version` 确认真能执行（文件存在 ≠ 能用）。

![缺 uv 时的提示](docs/images/uvboot.png)

---

## 快速开始

1. 把仓库拷到一个**没有空格**的路径，例如 `D:\PigHoushFarm`（目录名不带空格，显示名带空格——避免 bat 与子进程的引号坑）。
2. 双击 `启动Farm.bat`：后台起服务 → 开界面 → 打印状态。默认端口 **8819**。
3. 首次启动自动生成 `config.json`（你的扫描根、资产库位置、代理这些属于个人配置，不进 git）。
4. 进「引擎池」新建一台引擎。机器上没有 uv 时界面会直接给一个「下载 uv（约 15 MB）」按钮，不需要自己去找。
5. 建环境：给一个已有的 ComfyUI 整合包目录当来源，或者点「拉源码」直接从 GitHub 拉一份——新机器只有源码也能从零跑起来。
6. 物化 → 结束自动体检 + 自动装基础依赖 → 启动。

> 界面本身零第三方依赖，只要能找到一个 **Python 3.11+** 就能把界面拉起来，引擎可以进界面再建，不会卡在「要先有引擎才能开界面」。

---

## 目录形态

**单目录形态**：一个文件夹就是全部。

```
D:\PigHoushFarm\                      ← 整个文件夹拷走即用
├─ app\ web\ tools\ docs\             程序（进 git）
├─ tools\bin\uv.exe                   自带的 uv（不进 git，拷目录时跟着走）
├─ config.json                        端口与路径，路径一律 token
├─ 启动Farm.bat / Farm控制台.bat
└─ engines\ sources\ nodepacks\ profiles\ assets\ services\ cache\ logs\    运行数据（不进 git）
```

`config.json` 的 `data_root` 写 `"<ROOT>"` 就是单目录形态；想把这堆大体积数据放别的盘，改成 `"D:/PigHoushFarmData"` 即成分离形态——两种形态代码完全一样，只是 token 展开到哪儿。
### 环境是薄壳

`profiles\<环境名>\` 里**没有 `main.py`**：源码全库只有一份，在 `sources\wt\<commit 前 12 位>\`。环境自己只有四样：

| 项 | 内容 |
|---|---|
| `profile.toml` | 清单：引擎、ComfyUI commit、端口、节点与模型归属 |
| `base\` | 薄壳：`custom_nodes` / `input` / `output` / `user` / `extra_model_paths.yaml` |
| `deps\` | 这份 ComfyUI 自己的依赖（几百 MB 到 2 GB） |
| `state\` | 扫描结果、任务、日志 |

启动拼的是 `python <源码快照>\main.py --base-directory profiles\<环境名>\base`，`cwd` 也指向源码。所以新建环境只花**几 MB 加一次 junction**，不是再拷一份 ComfyUI；`base\` 里没有 `main.py` 属于正常。

---

## 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10 / 11 | 链接用 NTFS junction，路径展开按 `os.sep`。代码本身跨平台，但「一目录便携 + junction 挂节点」这套只在 Windows 上验过 |
| PowerShell | 任意（7 更好） | 两个 bat 入口先找 `pwsh`，没有就退回系统自带的 5.1；两个 ps1 按 5.1 兼容语法写、存成 UTF-8 with BOM，5.1 下中文不乱码 |
| Python | **3.11+**（推荐 3.12 / 3.13） | 读 `profile.toml` 用 `tomllib`（3.11 才有）。**没有任何第三方依赖**，全部标准库 |
| uv | `tools\bin\uv.exe`，或装进 PATH | 建引擎、装节点依赖用它。找不到会明确报错，也可以点界面上那个按钮自动补 |
| git | 可选 | 只在「从 GitHub 拉 ComfyUI 源码」「建裸镜像」「克隆节点包」时需要。没装时界面会说人话并给出替代路径 |
| 磁盘 | 建环境时才知道要多少 | 一个 ComfyUI 环境通常 20~300 GB（看模型）。模型默认不复制，只写路径 |

**Python 从哪找**：`config.json` 的 `runtime.python` → `engines\*\python\python.exe` → PATH 上的 `python` / `python3` → `py -3`。

**端口冲突**：如果 8819 上已经有别的服务（比如你另一个 Farm、或别的程序），启动脚本会**认出那不是本目录起的实例**并提示改端口，而不是假装「已在运行」。

---

## 两个入口

| 文件 | 干什么 |
|---|---|
| `启动Farm.bat` | 一键：后台起服务 → 打开界面 → 打印状态，然后关掉窗口 |
| `Farm控制台.bat` | 菜单：启动并开界面 / 只启动 / 打开界面 / 看状态 / 停止 / 翻日志尾部 / 重挂链接（搬目录后） / 退出 |

两个都用 `pwsh` 跑 `tools\` 里的脚本，端口从 `config.json` 读，bat 不写死任何端口。控制台只做启停与查看，**不改配置、不删文件**。

也可以用任意 3.12+ 解释器直接跑 `python app\serve.py`，然后开 `http://127.0.0.1:8819`。

---

## 可搬运

**能带走的**：程序、uv 自建的引擎、源码快照、节点包池、环境清单与状态、`tools\bin\uv.exe`、`config.json`。

**不能带走的**：NTFS junction 里存的绝对路径（迁完要重挂），以及本来就指在别处的字节（外部整合包里的模型、`assets.library` 指向的资产库）——这些要一起拷，或者在新位置改 `extra_model_paths.yaml` / `assets.library`。

搬迁三步：

1. 停 Farm，整个 `PigHoushFarm` 文件夹拷到新位置（同盘可直接剪切）。**`cache\` 可以不拷**：那是 uv 下载缓存与 torch 轮子，本机 43.3 GB / 36.8 万文件，新机重下即可（不拷 33 GB，拷全 76 GB）。
2. 双击 `Farm控制台.bat` → 选 `7 重挂链接`（等价于 `python app\cli.py relink`）。
3. 起服务看状态。没重挂上的会点名：`external python 不在盘上` / `节点池里找不到同名包`。

`relink` 判的是盘上事实——链接能不能真的解析到 `python.exe` / `__init__.py`，不看记录里写了什么；重挂成功后顺手把 `state\materialize.json` 里的老绝对路径改成新路径。

---

## 命令

用任意一个 3.11+ 解释器跑：

```
python app\cli.py scan        --package "<来源包>" [--json <输出文件>]
python app\cli.py propose     --package "<来源包>" --name <环境名>
python app\cli.py materialize --name <环境名> --package "<来源包>"
python app\cli.py start       --name <环境名>
python app\cli.py status      --name <环境名>
python app\cli.py stop        --name <环境名>
python app\cli.py dedupe      --name <环境名>          # 或 --package "<来源包>"，只读侦察
python app\cli.py linkpool    --name <环境名>          # 预览入库；加 --apply 执行，--undo 撤销
python app\cli.py list
python app\cli.py relink      # 整包搬到别的盘/机器后，重挂 junction（判盘上事实）
```

**大包加 `--fast`**：`propose` / `materialize` 默认会统计每个节点与 `python\Lib\site-packages` 的体积，24 万文件的包要多等几分钟；`--fast` 跳过这些 MB 数（判定共享/私有的字段一个不少）。实测同一个 179 GB 的包：默认 3 分钟还没出清单，`--fast` 28.7 秒。

---

## 版本要点

一版一句。详细实测记录（盘位、体积、耗时）在开发期内部文档里，不随仓库发布。

| 版本 | 要点 |
|---|---|
| v0.11.35 | git 出口收成一个：`packpin` / `wfpacks` 原来各有一份自己的 git 调用，合到 `comfyver._git`，没装 git 时三处都说人话（回 400 + `no_git`），不再甩 `WinError 2` |
| v0.11.34 | README 门面重做：三张界面图、徽章、长段落拆成表格，修掉两处被转义吃掉的字符 |
| v0.11.33 | 没装 git 时说人话：`comfyver._git()` 抛 `NoGit` 并给两条路（装 git / 直接拿现有目录当源码目录）；`tags()` 回 `ok:False` + 旧缓存，不让整块变 500 |
| v0.11.32 | 新机缺 uv 自己补：从 astral-sh/uv 官方 release 取、按 `.sha256` 校验、解进 `tools\bin\`、再跑一次 `uv --version` 确认能用 |
| v0.11.31 | 「没有版本」的来源码不再共用一个 `unknown`：`source_key()` 按 head / hex 目录名 / slug+md5 三条路取名，同来源幂等、不同来源不撞 |
| v0.11.30 | 新机能自己拉 ComfyUI：`POST /api/comfyver/pull` + 快照自带 `.farm-comfyver.json` 标记，无 `.git` 也能认出 commit |
| v0.11.29 | 装引擎也认 `net.proxy`：`engine._env_for_uv()` 注入 `HTTP_PROXY`/`HTTPS_PROXY`，3 GB 的 torch 轮子终于能过代理 |
| v0.11.28 | 空池给一条内置推荐组合（照抄真装成的那台）；换盘冷启动四项全过 |
| v0.11.27 | 物化后零点击装基础依赖，`engine._run` 改流式写日志 |
| v0.11.26 | 物化后自动 13 项体检；预检「基础依赖」以实测为准 |
| v0.11.25 | 空白环境跑通：装基础依赖 + 启动前探 yaml / torchsde / aiohttp |
| v0.11.24 | 建引擎链路验收（真装一台 py3.12 + torch2.8 + CUDA 可用） |
| v0.11.23 | 冷克隆验收；加 CI 与 issue/PR 模板 |
| v0.11.22 | 开源清壳：`config.json` 移出仓、补要求与首次启动、加 MIT LICENSE |
| v0.11.21 | 节点导入体检改读启动日志（`app\ops\comfylog.py`），修掉 hub / kernels 版本断链 |
| v0.11.0 | 可搬运：单目录 + relink |
| v0.1.0 | 骨架：config / 概念表 / 品牌壳 / 日志 |

---

## 设计约束

这几条是写代码时不能松的：

1. **改前备份**（`.bak-<日期>`），只在副本上试。
2. **端口只写 `config.json`**；bat 里不硬编码任何端口。
3. **动手前先查进程与端口**（`nvidia-smi`、监听端口、渲染子进程），有活在跑先报告，不抢占。
4. **清理走回收站**，不强删。
5. **路径只存 token**，读时展开；失效路径回退并明确提示。
6. **`.gitignore` 先于 `git add`**。

---

## 许可与第三方内容

本仓库（`PigHoush Farm` 管理器本体）以 **MIT** 许可发布，见 `LICENSE`。

**仓库里不包含任何第三方程序或模型**：没有 ComfyUI 源码、没有 custom node 包、没有 `.safetensors` / `.gguf` / `.onnx` 之类的模型权重，也没有 `uv` 二进制。这些都在运行时由使用者自行获取：

| 内容 | 来源 | 许可 |
|---|---|---|
| ComfyUI 本体 | 从官方仓库克隆到本地 bare 镜像后摊出快照（`sources\`） | GPL-3.0，按原许可使用 |
| 节点包 | 从各自 GitHub / Comfy Registry 拉取（`nodepacks\`） | 各自仓库许可，装之前请自行确认 |
| 模型 | 使用者自己的盘位，或用内置下载器从 Hugging Face / ModelScope 取 | 各模型自带许可，尤其注意非商用/需授权模型 |
| uv | 下载后放进 `tools\bin\` | MIT / Apache-2.0 |

管理器只做「摆放与记账」：不修改上游代码，不打包分发上游字节。所以本仓库的 MIT 只覆盖 `app\`、`web\`、`tools\` 这些自研部分，**不构成对上述第三方内容的转授权**。