# PigHoush Farm · 农场

**ComfyUI 多环境农场** —— 每个环境对应一份清单，目录由管理器依据清单物化。多环境并行互不冲突：引擎、源码、节点包各存一份共用，模型仅记录路径、不做复制。

**手上只有一份工作流、没有整合包，也能开工**：先把这份 json 要哪些节点、哪些模型只读算清楚，再一步建出能跑它的环境——缺的包自动安装，缺什么在开跑之前即可看清。

<p>
<img alt="version" src="https://img.shields.io/badge/version-1.3.17-blue">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-lightgrey">
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="deps" src="https://img.shields.io/badge/dependencies-0-brightgreen">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green">
  <a href="https://github.com/PigHoush/PigHoush-Farm/releases"><img alt="release" src="https://img.shields.io/github/v/release/PigHoush/PigHoush-Farm?label=release"></a>
  <a href="https://github.com/PigHoush/PigHoush-Farm/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/PigHoush/PigHoush-Farm/actions/workflows/ci.yml/badge.svg"></a>
</p>

> 「farm」在同行中另有 render farm（分布式渲染集群）之义。此处取字面义：一处场地，多个棚舍。

![主界面](docs/images/overview.png)

*主界面（v1.3.11，尚无环境时的首屏）。顶部为 CPU / GPU / 显存 / 内存 / 页面文件的实时读数；左栏为环境清单与共享池入口；右侧「从这里开始」是开机体检——显卡、引擎、模型、节点包、磁盘五项逐条判定，判据与各自明细页一致（引擎一行按 `python.exe` 是否存在计数，失效项直接给出跳转）。体检下方是三条建环境起点：有工作流、有别人的整合包、什么都没有。*

<details>
<summary>同一界面在浅色皮肤下（内置深浅两套，右上角切换）</summary>

![主界面·浅色](docs/images/overview-light.png)

</details>

---

## 它解决什么

多数 ComfyUI 部署的演化路径如下：每个整合包各存一份完整拷贝，数十至上百 GB 的模型被反复复制；安装插件需逐个目录重复操作；某个环境无法启动时，难以判断是缺节点、缺依赖还是缺模型。

Farm 将上述各层拆分，每层仅存一份：

| 层 | 存储方式 | 结果 |
|---|---|---|
| 环境 | 每个环境一张 `profile.toml`，记录用哪份源码、哪个引擎、开哪些节点 | 环境是一张清单，不是一份拷贝 |
| 源码 | `sources\wt\<commit12>`，同一 commit 只存一份（51 MB，不带 `.git`） | 4 个环境共用一份 ComfyUI |
| 引擎 | `engines\<id>`，Python + Torch + CUDA 的组合，多环境共用 | 切换环境无需重装 Torch |
| 节点包 | `nodepacks\<repo>\<commit12>`，按 commit 入池，junction 挂进环境 | 同一个包在几个环境里只存一份 |
| 模型 | 只在各环境的 `extra_model_paths.yaml` 里指路径 | 300 GB 模型一个字节都不复制 |

在此之上提供一组管理操作：体检、安装缺失节点包、单节点依赖安装、缺模型查下载地址、资产统计与去重、整包迁移后重挂。

```mermaid
flowchart LR
    P["环境清单<br/>profiles/x/profile.toml<br/>用哪份源码 / 哪个引擎 / 开哪些节点"]
    S["源码<br/>sources/wt/COMMIT<br/>同一 commit 只存一份"]
    G["引擎<br/>engines/ID<br/>Python + Torch + CUDA"]
    N["节点包<br/>nodepacks/REPO/COMMIT<br/>按 commit 入池"]
    M["模型库<br/>原地不动"]
    E["环境目录（薄壳）<br/>extra_model_paths.yaml 指模型"]

    P -->|"决定"| E
    S -->|"junction"| E
    G -->|"共用"| E
    N -->|"junction 挂入"| E
    M -.->|"只写路径，不复制"| E
```

*环境本身几乎不占空间——它只是一份清单加一层 `deps`。源码、引擎、节点包是共享的只读引用，模型一个字节都不进来。*

### 手上只有一份工作流

多数人第一次接触 ComfyUI，手里拿到的不是整合包，而是一份 `.json`——群里转的、教程里下的、别人分享的。打开它，要么满屏红框（缺节点），要么能连上但一跑就报缺包、缺模型。「到底缺什么」往往要花一晚上，靠一个个装、一项项试。

Farm 把这个顺序反过来：**先把「它要什么」算清楚，再决定装什么。**

把 json 拖进「新建环境」顶部的虚线框（也可以直接贴本机路径），选一个已有环境作参照，点「分析」。这一步是只读的——不启动 ComfyUI，不改任何环境，不装任何东西：

![工作流只读分析](docs/images/wf-read.png)

*新建环境弹层的 ⓪ 屏（v1.3.11）。文件、拖拽、贴路径三种入口；「参照环境」可选一个已有环境，也可以选「不比对（只看它要什么）」。这一步是只读的：不启动 ComfyUI、不改任何环境、不装任何东西。读出的形状包括节点数、连线数、类型种类，以及按出现次数排序的节点类型表——示例这份 H3 工作流为 81 个节点、105 条连线、27 种类型。*

确认缺口没问题，点「就用这份工作流建一个环境」——环境名、ComfyUI 源码快照、引擎都会被自动填好：

![从工作流建环境](docs/images/wf-build.png)

*确认形状后点「就用这份工作流建一个环境」，就地展开三行表单（v1.3.11）：环境名按工作流文件名预填，ComfyUI 快照下拉标出版本、体积与「有几个环境在用」，引擎下拉标出 python 与 torch 版本。快照是 ComfyUI 源码，环境从它长出来；引擎决定用哪套 python / torch。同一份源码可被多个环境共用，不复制第二份；**模型不会跟着建环境自动下**——这一步只把缺哪几个、该放哪个分类目录说清楚，下载地址已在分析阶段给出。*

「开始建」之后是完整的一条链：建清单 → 物化 → 装缺的包 → 预检。跑完直接能起，也可以先看预检再决定。

> 反过来也成立：手上什么都没有同样能开工——没有源码就从 GitHub 拉一份（约 51 MB），没有引擎就在引擎池里建一个（2~3 GB），没有 uv 界面直接给下载按钮。**「必须先有一份整合包」这个前提，Farm 不需要。**

### 切换引擎

引擎为独立运行时：创建后所有环境均可引用，不产生第二份副本；单台需下载 2~3 GB，全程不占用显存。

![新建引擎](docs/images/engine-new.png)

*新建引擎弹层（v1.3.11）。上半区是「使用现成组合」：池内已有引擎时按已装引擎反推可选项，池为空时给出一条实测推荐并标注该组合当前被几个环境占用；点「用这个」即填入下半区参数，也可手工逐项修改。引擎 id、python、torch、torchvision、torchaudio 与 index 一目了然，torch 三件套只填版本号、`+cuXXX` 后缀由 index 决定，避免手填后缀与源不一致。*

### 引擎池

Python / Torch / CUDA 的组合集中在一张表中，各引擎的占用环境与空闲状态可直接查看。环境的引擎可随时切换：Python 主次版本不变时切换约需两秒；若发生变化，则需清空依赖层并按新引擎重装（判据为 ABI，而非 Torch 版本号）。

![引擎池](docs/images/engines.png)

*引擎池（v1.3.11）。每行一台引擎，列出 python / torch / cuda 的实际版本、「自建 / 借用」类型、被哪些环境占用，以及删除入口。表头上方一行常驻显示当前装包源——换国内镜像时该行带「镜像」标记。拆除中的 `.build-*`、回退存档 `@old-*` 不计入此表。*

### 共享池

Farm 的空间节省来自三处共享：节点包按 commit 入池、源码快照按 commit 落盘、模型库原地只读引用。三者都可在界面内逐项查看来源、体积与引用关系。

![节点包池](docs/images/packs.png)

*节点包池（v1.3.11，示例机器 61 个包）。同一个包按不同 commit 分行记账，各自标注体积与被哪些环境使用；环境中以 junction 链接，因此几台环境共用同一份字节。未被引用的包保留在池内，下次建环境时可直接链接、不再下载。*

![模型库](docs/images/modellib.png)

*模型库（v1.3.11）。按盘分组列出本机已登记的库：库在哪、多大、被几个工作流引用。示例中 E 盘的 40 个模型、241.4 GB 为只读引用——环境的 `extra_model_paths.yaml` 只写路径，模型一个字节都不复制。同一份字节只计一次。*

![源码快照](docs/images/sources.png)

*源码快照（v1.3.11）。ComfyUI 源码按 commit 落成 `sources\wt\<commit 前 12 位>`，环境以 junction 指过去；同一 commit 只存一份，删除目录即删除快照。右侧「被环境引用」列出占用方，删除前可据此判断影响面。*

### 启动前的预检

启动之前先算一遍这个环境会踩到什么：Python / Torch / CUDA 组合、ComfyUI 源码版本与工作区是否干净、模型数量与盘余量、deps 实装与快照 `requirements.txt` 的版本约束、每个节点包 requirements 与「引擎 + deps」的差额、端口占用、来源包可读性、以及全部节点能否 import。

结果按「通过 / 提醒 / 阻断」分三档，「提醒」不算错误，但会逐条列出——例如节点包没有独立仓库时只能记目录名、锁不住版本。依赖差额那条会列出涉及哪几个节点包，点一下直接打开该包的装依赖弹层。

以一份没有 `.git`、也没有 `.farm-comfyver.json` 的快照为例：版本按目录名推定为 commit，界面如实标注「推定」，不冒充真 commit，该条落在「提醒」而非「阻断」。预检通过后启动，环境状态变为「运行中 · pid」，端口进入监听；浏览器打开该环境的端口即是它自己的 ComfyUI 实例，与同机其他环境互不干扰。

### 装依赖与撤回

预检指出某几个节点缺依赖时，从那条节点行直接打开装依赖弹层：先列清这次要装什么、哪些包归引擎所有不代装、哪些行只记账不执行，确认后再开装。装完对着 deps 实际列表回读一遍 import 冒烟。

装的过程中失败是常事——包已下架、wheel 与 Python 版本不配。失败项单独列出，同时给一个「回到操作前」：装之前记了 deps 的包清单，这一步按清单把这次新增的包连 dist-info 一起删掉。被顶掉版本的包，旧文件已经被覆盖，撤回后要按原版本重装——所以只有确实顶掉了版本，界面才会说这句话。失败项与「影子」（deps 里的版本盖过引擎自带版本）分开标注，避免把两类问题混作一条。

### 新机缺 uv

`tools/bin/` 在 `.gitignore` 里，`uv.exe` 不进仓——因此「整目录拷贝」可正常运行，「仅 clone 源码」必然缺失此项，而创建引擎的第一步即依赖它。此时弹窗顶部会显示提示与按钮，单击后从官方 release 获取、按 `.sha256` 校验、写入磁盘后执行一次 `uv --version` 确认可用（文件存在 ≠ 可执行）。

---

## 快速开始

1. 将仓库置于**不含空格**的路径，例如 `D:\PigHoushFarm`（目录名不含空格，显示名含空格——避免 bat 与子进程的引号问题）。
2. 双击 `启动Farm.bat`：后台启动服务 → 打开界面 → 输出状态。默认端口 **8819**。
3. 首次启动自动生成 `config.json`（扫描根、资产库位置、代理等属于个人配置，不入 git）。
4. 进入「引擎池」新建引擎。本机无 uv 时，界面直接提供「下载 uv（约 15 MB）」按钮，无需自行查找。
5. 创建环境：指定一个已有的 ComfyUI 整合包目录作为来源，或单击「拉取源码」从 GitHub 获取——仅有源码亦可从零部署。
   **如果手上只有一份工作流**，在同一个弹层顶部的 ⓪ 区把它拖进去，先只读看清它要什么（见上一节），再一步建出能跑它的环境。
6. 物化 → 完成后自动体检并安装基础依赖 → 启动。

> 界面本身零第三方依赖，本机存在 **Python 3.11+** 即可启动；引擎可在界面内创建，不存在「必须先有引擎才能打开界面」的阻塞。

### 国内网络：换 Python 包源

装引擎要装一批普通 Python 包（numpy、pillow、ComfyUI 的 requirements、节点包依赖），默认走 `pypi.org`，国内常常慢到装不完一台引擎。改 `config.json` 一行即可：

```json
"net": { "pypi_index": "https://pypi.tuna.tsinghua.edu.cn/simple" }
```

留空 = 官方源。界面上「引擎池」标题下面会显示当前用的源，换成镜像后会带一个「镜像」标记。其他可用镜像：阿里 `https://mirrors.aliyun.com/pypi/simple`、腾讯 `https://mirrors.cloud.tencent.com/pypi/simple`、中科大 `https://pypi.mirrors.ustc.edu.cn/simple`。

**torch 三件套不受这项影响**，固定从 `download.pytorch.org` 装：镜像上的 torch 是 CPU 轮子，混进同一次解析就会把 GPU 版顶掉，装完 `torch.version.cuda` 是 `None`，界面上全绿、跑图才发现没卡。

---

## 目录形态

**单目录形态**：一个文件夹就是全部。

```
D:\PigHoushFarm\                      ← 整个文件夹拷走即用
├─ app\ web\ tools\ docs\             程序（进 git）
├─ tools\bin\uv.exe                   自带的 uv（不进 git，拷目录时跟着走）
├─ config.json                        端口与路径，路径一律 token
├─ 启动Farm.bat / 停止Farm.bat / Farm控制台.bat
└─ engines\ sources\ nodepacks\ profiles\ assets\ services\ cache\ logs\    运行数据（不进 git）
```

`config.json` 的 `data_root` 写 `"<ROOT>"` 就是单目录形态；想把这堆大体积数据放别的盘，改成 `"D:/PigHoushFarmData"` 即成分离形态——两种形态代码完全一致，仅 token 展开位置不同。

### 环境是薄壳

`profiles\<环境名>\` 里**没有 `main.py`**：源码全库只有一份，在 `sources\wt\<commit 前 12 位>\`。环境自己只有四样：

| 项 | 内容 |
|---|---|
| `profile.toml` | 清单：引擎、ComfyUI commit、端口、节点与模型归属 |
| `base\` | 薄壳：`custom_nodes` / `input` / `output` / `user` / `extra_model_paths.yaml` |
| `deps\` | 这份 ComfyUI 自己的依赖（几百 MB 到 2 GB） |
| `state\` | 扫描结果、任务、日志 |

启动拼的是 `python <源码快照>\main.py --base-directory profiles\<环境名>\base`，`cwd` 同样指向源码。因此新建环境仅需**数 MB 与一次 junction 创建**，无需再复制一份 ComfyUI；`base\` 内没有 `main.py` 属正常现象。

---

## 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10 / 11 | 链接用 NTFS junction，路径展开按 `os.sep`。代码本身跨平台，但「单目录便携 + junction 挂节点」方案仅在 Windows 上验证 |
| PowerShell | 任意（7 更好） | 两个 bat 入口优先使用 `pwsh`，缺失时回退系统自带 5.1；两个 ps1 按 5.1 兼容语法编写并保存为 UTF-8 with BOM，5.1 下中文不乱码 |
| Python | **3.11+**（推荐 3.12 / 3.13） | 读 `profile.toml` 用 `tomllib`（3.11 才有）。**无任何第三方依赖**，全部基于标准库 |
| uv | `tools\bin\uv.exe`，或装进 PATH | 创建引擎、安装节点依赖均使用它。缺失时明确报错，亦可单击界面按钮自动补充 |
| git | 可选 | 仅在「从 GitHub 拉取 ComfyUI 源码」「创建裸镜像」「克隆节点包」时需要。未安装时界面给出明确提示与替代路径 |
| 磁盘 | 建环境时才知道要多少 | 一个 ComfyUI 环境通常 20~300 GB（看模型）。模型默认不复制，只写路径 |

**Python 从哪找**：`config.json` 的 `runtime.python` → `engines\*\python\python.exe` → PATH 上的 `python` / `python3` → `py -3`。

**端口冲突**：若 8819 已被其他服务占用（例如另一个 Farm 或其他程序），启动脚本会**识别出该实例并非由本目录启动**，并提示更换端口，而非误报「已在运行」。

---

## 三个入口

| 文件 | 干什么 |
|---|---|
| `启动Farm.bat` | 一键完成：后台启动服务 → 以独立应用窗口打开界面（找不到 Edge/Chrome 时回退默认浏览器）→ 输出状态，随后关闭控制台窗口 |
| `停止Farm.bat` | 只退出监听端口的 Farm 本体。正在运行的引擎与 ComfyUI 进程不受影响 |
| `Farm控制台.bat` | 菜单：启动并开界面 / 只启动 / 打开界面 / 看状态 / 停止 / 翻日志尾部 / 重挂链接（搬目录后） / 退出 |

三个入口均通过 `pwsh` 执行 `tools\` 下的脚本，端口从 `config.json` 读取，bat 中不写死任何端口。控制台只做启停与查看，**不改配置、不删文件**。所有 ps1 与 bat 均以 UTF-8 with BOM / CRLF 保存，Windows PowerShell 5.1 下中文不乱码。

亦可使用任意 3.12+ 解释器直接执行 `python app\serve.py`，随后访问 `http://127.0.0.1:8819`。

---

## 可搬运

**能带走的**：程序、uv 自建的引擎、源码快照、节点包池、环境清单与状态、`tools\bin\uv.exe`、`config.json`。

**不能带走的**：NTFS junction 里存的绝对路径（迁完要重挂），以及本来就指在别处的字节（外部整合包里的模型、`assets.library` 指向的资产库）——这些要一起拷，或者在新位置改 `extra_model_paths.yaml` / `assets.library`。

搬迁三步：

1. 停 Farm，整个 `PigHoushFarm` 文件夹拷到新位置（同盘可直接剪切）。**`cache\` 可跳过**：该目录为 uv 下载缓存与 torch 轮子，本机 43.3 GB / 36.8 万文件，新机重新下载即可（跳过可省 33 GB，全拷为 76 GB）。
2. 双击 `Farm控制台.bat` → 选 `7 重挂链接`（等价于 `python app\cli.py relink`）。
3. 起服务看状态。没重挂上的会点名：`external python 不在盘上` / `节点池里找不到同名包`。

`relink` 以磁盘实际状态为准——即链接能否真正解析到 `python.exe` / `__init__.py`，不依赖记录内容；重挂成功后同时将 `state\materialize.json` 中的旧绝对路径更新为新路径。

---

## 命令

使用任意 3.11+ 解释器执行：

```
python app\cli.py scan        --package "<来源包>" [--json <输出文件>]
python app\cli.py propose     --package "<来源包>" --name <环境名>
python app\cli.py materialize --name <环境名> --package "<来源包>"
python app\cli.py start       --name <环境名>
python app\cli.py status      --name <环境名>
python app\cli.py stop        --name <环境名>
python app\cli.py dedupe      --name <环境名>          # 或 --package "<来源包>"，只读侦测
python app\cli.py linkpool    --name <环境名>          # 预览入库；加 --apply 执行，--undo 撤销
python app\cli.py list
python app\cli.py relink      # 整包迁移至其他磁盘/机器后重挂 junction（以磁盘实际状态为准）
```

**大包使用 `--fast`**：`propose` / `materialize` 默认统计每个节点与 `python\Lib\site-packages` 的体积，24 万文件的包将额外等待数分钟；`--fast` 跳过体积统计（判定共享/私有的字段完整保留）。实测同一 179 GB 包：默认 3 分钟内未生成清单，`--fast` 为 28.7 秒。

---

## 常见问题

**端口 8819 被占用，界面打不开。**
改 `config.json` 的 `app.port`——端口只写在那里，bat 与代码都不硬编码。想先看是谁占着：`Get-NetTCPConnection -LocalPort 8819`。

各环境自己也各占一个端口，默认从 8188 起（`ports.profile_range`），冲突时自动顺延（`auto_shift_on_conflict`）。

**仓库目录能带空格或中文吗？**
**目录名不得含空格**——bat 与子进程的引号问题，这是少数必须守的规则。中文路径可用，工作流分析入口对中文文件名单独做了处理。

**模型要不要复制到农场里？**
不要。模型只在各环境的 `extra_model_paths.yaml` 里指路径，农场本身一个字节都不存。整个农场搬到别的盘或机器时，模型留在原地指过去就行；`assets.library` 可以指向任何盘。

**国内装引擎很慢，几十 KB/s。**
`config.json` 的 `net.pypi_index` 填镜像（见上一节）。注意它只管普通 Python 包，**torch 三件套固定从 `download.pytorch.org` 装**，这一项控制不了。

**装完发现 `torch.cuda` 是 `None`，但界面上全绿。**
镜像上的 torch 是 CPU 轮子。Farm 把 torch 固定走官方源正是为了避开这件事；如果你手动往环境里装过包、把 GPU 版顶掉了，重装那个引擎即可——共享层不动，环境不用重建。

**一个环境坏了，会带崩别的吗？**
不会。环境是薄壳：源码、引擎、节点包都是共享的只读引用，它自己只有一层 `deps` 和一份配置。删掉这个环境重新物化就行。

**物化完之后，能删掉源码快照吗？**
可以。源包是以只读方式扫描生成清单的，物化完成之后源包即可删除，不影响环境运行。

**支持 macOS / Linux 吗？**
不支持。依赖 Windows 的 junction、盘符与 pwsh，这三样在别的系统上都没有对应物。

**1.0.0 里点预检，报「ComfyUI 源码：不是 git 仓库，无法按 commit 还原」？**
这是 1.0.0 的误判，1.0.1 已修。`sources\wt\<commit12>` 这类快照本来就不带 `.git`，但目录名本身就是 commit——现在按目录名推定，界面上如实标「推定」，不冒充真 commit。升级后重新扫一次清单即可；那个环境从始至终都是能正常启动的，红字只是误报。

---

## 版本要点

一版一句。详细实测记录（盘位、体积、耗时）存于开发期内部文档，不随仓库发布。

| 版本 | 要点 |
|---|---|
| v1.3.11 | 停止与构建脚本补 UTF-8 BOM。Windows PowerShell 5.1 在无 BOM 时按 ANSI 读取，中文注释即乱码、脚本直接 `ParserError`。 |
| v1.3.10 | 补 `停止Farm.bat` 与 `tools\stop-farm.ps1`，与启动脚本配成一对；启动 bat 统一 CRLF，避免 `cmd` 解析异常。停止只退出监听端口的 Farm 本体，已启动的 ComfyUI 一律不 taskkill。 |
| v1.3.9 | 两处收口。①总览体检的引擎行改按 `engines_broken` 判定：此前只数带 `engine.json` 的目录，借用型 junction 悬空后仍被算作可用，与引擎池页的「来源已失效」自相矛盾；失效时就地给出「打开引擎池」跳转。②`<head>` 内联 SVG favicon，全站不再有 `GET /favicon.ico` 404。 |
| v1.3.8 | 启动设置按「常改 / 全部」分层：第一屏由 11 项收到 5 项（显存、注意力、UNet、VAE、预览），其余参数折叠进「全部」并各带中文说明；新增低显存与动态显存联动黄条，改动项在组头计数。 |
| v1.3.7 | 巡检剩余五条体验项。节点包表的体积列与版本列合并；源码快照页补齐版本、体积、占用环境与删除入口（新增 `GET /api/sources` 与单份回收）；侧栏「库运维」与卡标题统一为「资产库」；无主成片目录按有无文件分两组；0 环境时队列空态改指「新建环境」。 |
| v1.3.6 | 修五处。①引擎元数据里的绝对路径在整目录搬迁后失效，改为按「元数据 → 引擎目录实际路径」取可用的 python；②借用型引擎区分「来源已失效」与「缺 python.exe」；③刷新后停在模型下载页不再漏掉连通性检测；④九个弹层补 Esc 与点遮罩关闭；⑤侧栏由每 5 秒整块重建改为内容未变不重建，点击不再被吞、焦点不再跳走。 |
| v1.3.5 | 模型下载页新增「下载源连通性」：并发探测装一台环境会依次碰到的六条路（PyPI、PyTorch 索引、Comfy Registry、GitHub、Hugging Face、ModelScope），按通 / 被拒 / 不通三档回毫秒数与该改哪项配置。4xx 与连不上分开报——前者是路通而对面上限，不应误导人去查路由器。 |
| v1.3.4 | 一轮巡检修三处：①0 环境时 `selected` 残留已删环境名，节点卡报「环境不存在」；②引导卡的模型行误报「还没有挂模型目录」——外挂库本就不计入中央库占用；③盘条首次读盘有十几秒空白，补「正在读盘」占位，并把「读不到」与「还没读完」分开。 |
| v1.3.3 | 首次引导：0 环境时以「从这里开始」替换总览——五行体检（显卡 / 引擎 / 模型 / 节点包 / 磁盘）加一条结论、三张路径卡。五行数据全部取自 `/api/state`，不估算「还能建几个环境」。 |
| v1.3.2 | 启动失败翻译：12 条判定规则把常见启动失败翻成可读结论，独立成块给出，不再只抛原始日志。 |
| v1.3.1 | 总览新增「关闭 Farm」：只退出 Farm 本体，正在运行的引擎与 ComfyUI 一律不动。 |
| v1.2.9 | 启动参数预设支持自行命名、自行写备注、自行删除，不再限于内置几套。 |
| v1.2.8 | 取消勾选的模型库不再被自动勾回；导入包自带的库也支持删除。 |
| v1.2.7 | 模型库「按盘看」直接铺出整机磁盘，点哪块盘扫哪块，不再要求先手工添加路径。 |
| v1.2.6 | 模型库改为每个环境独立勾选：新环境按需引用哪些库，之后可随时改挂。 |
| v1.2.5 | 后台任务卡死可中止，不必等待超时或重启服务。 |
| v1.2.4 | 修深色皮肤下原生下拉列表不可读。 |
| v1.2.3 | 删除环境时可一并处理该环境的成片；无主成片目录有了独立入口。 |
| v1.2.2 | 失效的模型库记录自动标记为失效并支持移除登记；新增「选目录加库」。 |
| v1.2.1 | 环境详情分组改为独立开合；启动设置改三列排布；新增独立模型库视图。 |
| v1.2.0 | 成片统一出口：一个工作流一个文件夹。 |
| v1.1.5 | 把工具当「刚从 GitHub 下载、机器上什么都没有」原样走一遍，修 4 处断点：①预检的模型行把 `configs\*.yaml` 当权重报（11 个配置文件被算成模型）→ 改成按 `files` 现算三分法（权重 / `put_*_here` 占位 / 配置），不再依赖建环境时冻结的 `scan.json`，老环境也报得对；②建环境收尾不说「还有 N 种节点、M 个模型只在旁路节点上」，容易被当成漏装 → 补进收尾那句；③0 环境时左栏「用 CLI 建第一个」、总览「没查出问题」、工作流卡「先选一个环境」三处全是死路（不能点、不能拖）→ 左栏改可点按钮、总览改引导语、**整页任何位置拖入 .json 都直接进向导**；④机器上没有 Python 时抛一整段红色 `Exception` → 改成三行可读提示 + `exit 1`。另新增两件：体检卡的旁路分组加「把这些包也装上（N 个）」，复用 `wfinstall` 补包、装完提示重启环境（实测 VHS 补回后 `object_info` 1586 类型、四种节点全 ✓）；来源不明的缺节点给替代建议——**只有一个标量输出、且没有任何输入接线**时才指出核心自带的 `Primitive*` 能等价顶替（H3 模板的 `Text` → `PrimitiveStringMultiline`，换完 35 种节点 0 缺、界面无红节点），形状不吻合就只说「去 Manager 按类名搜」，不猜包。顺手给 `smoke-new-machine.ps1` 与 `refresh-model-index.ps1` 补 UTF-8 BOM——没 BOM 时 Windows PowerShell 5.1 按 ANSI 读，中文全乱码、脚本直接语法报错 |
| v1.1.4 | 官方模型兜底地址：作者没填 `url` 的模型，按文件名到 Comfy-Org 官方组织里查（106 个仓、697 个权重文件，完全同名才命中，**随 Farm 发布、离线可用**）。三级来源在界面上分开标：作者指定 / 官方仓 / 去搜；查不到源的也按节点类型标出该放哪个分类目录。`tools\refresh-model-index.ps1` 可刷新索引（3.7 秒）。覆盖边界：官方模型有基本盘，社区魔改模型不在官方仓里、查不到就如实退「去搜」，不硬凑 |
| v1.1.3 | 缺失模型直接给下载地址：ComfyUI 存工作流时会把节点用到的模型写进 `node.properties.models`（`name` / `url` / `directory`），这是**模板作者自己填的地址**，比任何第三方清单都准，还顺带说明该放哪个分类目录。实测 H3 模板带 5 条、正好覆盖它缺的 3 个拦执行模型（3 个地址 HEAD 全 302 到 HF CDN，确认真实可下），作者没给地址的（旁路节点上那 3 个社区模型）仍退回「去搜」。比原先设想的「按名字全网搜」省掉了猜仓库和误配版本的整条风险；也因此确认不必做一键下载——把地址给准就够了 |
| v1.1.2 | 按用户真实路径走一遍（拿到工作流 → 建环境 → 装包 → 下模型 → 启动），修 5 个交互断点：①`env_running()` 用 `os.kill(pid,0)` 判活，Windows 上对别的会话拉起的 ComfyUI 抛 `OSError 22` → 恒返回 0，「环境正在运行」这道拦截整年没生效，装包会直接写进正在被读的 `custom_nodes`（改走 `watchdog` 那套 ctypes + 端口兜底）；②预演框不感知运行态、按钮不禁用，用户点到「开始安装」才撞墙（`/api/wfplan` 补 `env_running`，黄条 + 按钮改「先停掉环境」）；③装完按钮写「开始安装（0 个）」却仍挂旧 `fpKeys`，点下去照旧清单再装一遍；④模型缺项只报「缺失」没有任何可点入口，只缺模型时不生成安装按钮 → 死路（每行补「去搜 ↗」跳 HF 搜索 + 「复制名」）；⑤`wfopen` 同名静默覆盖用户在 ComfyUI 里改过的文件，且 `write_text` 把 LF 改成 CRLF（26 万字节的工作流胖出 9 KB），改为存 `-2/-3` 不覆盖、按字节复制并去 BOM。另补：新建向导的比对只比节点不比模型（数据早有、没渲染），建环境前看不到还差多少 GB |
| v1.1.1 | 修 v1.1.0 自查出的 4 个 bug：①`peek()` 因元组解包回归导致模型清单恒空（新建环境向导会说「这工作流不需要模型」）；②API 格式导出的工作流（顶层无 `nodes` 键）一个模型都扫不到，模型检查形同虚设；③`keep`/`unknown` 分支跳过队列落库，那条永远停在 running —— 界面一直显示在装、续装又把它当没成重跑，正是「点安装缺失包、环境一行没变」的另一半；④结果页把 keep 算进「成功 N 个」，看不出一个都没动（现在真装的行也带 `action`，与预演共用同一套徽标，并单列 `kept` 计数）。另修两处误导显示：模型盘掉线时只报「缺 N 个」不说有目录不存在（现在两级判定并单独提示，类别子目录没建不算故障），以及几 KB 的小包被 1 位小数抹成「0 MB」 |
| v1.1.0 | 启动设置从 113 个裸 flag 收成「4 预设 + 8 个常改开关 + 全部参数折叠」，新增 `flagdocs.py`（110 条中文名 / 113 条作用说明，前后端同一份字），顺手修掉 `POST /api/launchargs` 的路径穿越、坏 `profile.toml` 被静默吞成空、带引号参数丢引号三个会真出事的坑。装包预演与真装改为**共用一套判定**（`_decide`）：结论落在「环境里现在用的那一份」上，池子只当可选来源——分清 `keep`（真不动）/ `reuse`（接上池内）/ `swap`（换指向）/ `relink`（私有副本缺节点：原副本改名存档再挂池内版本，绝不覆盖，挂链接失败回滚原名）。起因是实测里预演说「复用池内」、真装回「私有副本未改动」，两句各说一套、环境一行没变。新增 `wfmodels.py` 做模型检查：按该环境 `extra_model_paths.yaml` 实际挂载的目录算（同一份工作流在两个环境结论不同，这是对的），并像节点体检一样区分「激活节点缺 → 拦执行」与「只在旁路/静音节点上缺 → 不影响运行」，实测与 ComfyUI 界面报的 3 个完全对齐 |
| v1.0.2 | 补上删除入口，并修掉「双击启动不了」。删除的边界是**环境只是索引，不是仓库**：删环境只回收本环境私有的 `deps\`、清单与账本，`custom_nodes\*` 的 junction 只删链接，引擎、ComfyUI 快照、模型、节点包源码这些共享资产一个字节不动（各自由自己的入口删）。弹层按引用计数分左右两栏——左栏标注每项共享资产还有几个环境在用，右栏列出一起删的私有物，必须手打环境名才解禁删除键；删完把引用归零的「孤儿」列出来指路，但不自动删。整目录进回收站。启动 bug 是两条叠加：Windows 的 `SO_REUSEADDR` 允许第二个进程再绑同一端口（改用 `SO_EXCLUSIVEADDRUSE`），加上判活只看 2 秒的 `/api/state`（冷启动十几秒必超时），人再点一次正好被放行；判活改看端口监听、窗口放宽到 14 秒，顺带给 `restart-farm.ps1` 补了 UTF-8 BOM |
| v1.0.1 | 修一个把「没记版本」当成「不可还原」的假阻断。1.0.0 之前建的快照环境（既无 `.git`、也无 `.farm-comfyver.json`）预检必报一条 `block`：「ComfyUI 源码：不是 git 仓库，无法按 commit 还原」——而 `sources\wt\<commit12>` 的目录名本身就是 commit，版本完全够推定。`scan.git_info()` 新增 `allow_name_hint`：目录名匹配 7~40 位 hex 时返回 `pinned/assumed`，预检改走「提醒」并如实写「按快照目录名推定」，不冒充真 commit。这个开关**只对 ComfyUI 主源码开启**——`scan_nodes()` 也走同一个函数，一并开启会把碰巧像哈希的节点目录误认成快照。六个环境实测全部 `block=0` |
| v1.0.0 | 第一个正式版。承诺的是同一件事：**一台干净的 Windows 机器，只有这一份工具加一份工作流，也能把环境建起来跑**。这一版把三件事收了尾——① 手上只有一份 `.json` 也能开工：先只读算清它要哪些节点、哪些模型（不启动 ComfyUI、不改环境），缺口按来源包分组，没写来源包的按社区映射表猜，再从零建出能跑它的环境；② 服务不再跟着调用它的终端一起退出（改用系统服务派生进程，此前每 3–30 分钟被宿主带走一次）；③ 验收脚本不再往系统盘扔垃圾——全量验收要占 13~14 GB，工作根与 uv/pip 缓存默认改到仓库所在盘。发版前在干净目录 clone 跑完 11 步全量验收（真下 2.85 GB 引擎、预检 12/15 阻断 0），CI 全绿 |
| v0.11.60 | 把「Farm 老是自己关掉」这件事从根上修了。日志里每一代 `serve` 的父进程都是 agent 的 `pwsh`，宿主一退出它就消失，间隔 3–30 分钟，留一串「上次没有退出来」。原来的 `start-farm.ps1` 用 `Start-Process` 起，子进程还挂在调用方的进程树上；检测到再危险也只是提示一句「请双击 bat」。现在统一走 `Win32_Process.Create`（由系统服务派生，不挂在当前 shell 的进程树上），环境变量（`PATH`、`GIT_PYTHON_GIT_EXECUTABLE`）通过一份 `cache\_spawn-farm.cmd` 带过去；WMI 起不来时退回 `Start-Process`。原来那个 `watchdog.py --injob` 判据不再参与决策——它只看 `IsProcessInJob`，而用受限令牌 + 主动杀进程树的沙箱里进程根本不在 job 里，永远报 `N`，但服务照样死（实测日志每代都写「作业=N」，然后每 3–30 分钟消失一次）。踩坑记录：函数参数别叫 `$Args`，那是 PowerShell 自动变量，即使写进 `param` 也会被覆盖成空数组，拼出的命令行会丢掉脚本路径，`python.exe` 无参数启动挂在交互式解释器里 |
| v0.11.59 | 全量验收真跑通了，顺带修掉验收脚本里三处会「自己骗自己」的地方。第一次 `-Full` 卡在建环境 400，`/api/job` 里那句真话被 `Invoke-RestMethod` 丢了，只剩「Bad Request」——补 `Err-Text`，7 处 catch 现在都带服务端 msg。查下去发现三处：① create 的 `source` 要快照**目录绝对路径**（后端 `Path(source)` 直接用），脚本传的是目录名，所以 create 后台线程直接失败；而返回的 `{"ok":true}` 是排队成功，不是建成功。② create 是后台线程，脚本没等 job done 就调 materialize，拿到的「环境不存在」是假错误，把真正的「源码路径不对」盖掉了——现在先等 create job，失败就停。③ 判断物化完成用的是 `$mj.done`，但 `/api/job` 根本没有 `done` 字段，物化成功也会被判失败——改看 `status -eq 'done'`。另外：`-Full` 时缺 uv 会自己走 `POST /api/uvboot` 补（新 clone 的仓里不带 uv.exe），uv 没补上就跳过建引擎不再白等；有失败时临时目录保留供排查（含 `logs\farm.log`），不再连现场一起删。终验 11 步全过：clone 2.6 MB、快照 3 秒、uv 15 MB、引擎 2.85 GB（torch 2.13.0+cu130 / CUDA 13.0）、物化装 75 个依赖、预检 12/15 block 0 |
| v0.11.58 | 一次纯静态排查，修掉两个「平时跑不到、一跑到就是崩溃」的缺陷。① `app/ops/basedeps.py` 在 v0.11.56 里改用了 `_engine.pypi_index(cfg)`，但 `engine` 模块没导出这个名字（`from .paths import expand` 落在函数体内），装基础依赖时会直接 AttributeError——改走 `paths.pypi_index`。② `app/serve.py` 的 `/api/packupd` 在 `except (subprocess.TimeoutExpired, OSError)` 里用了没导入的 `subprocess`，上游一超时，异常处理自己再抛 NameError——补 `import subprocess`。另把 smoke 脚本的静态契约从 5 个符号扩到 8 个：`newWfUse` / `newWfBuildForm` / `newWfBuildOpen` 是脚本自己调用的入口，前端一改名断言就只记「跳过」，那一步会退化成「什么都不验也全过」 |
| v0.11.57 | 两处「验不到 / 说不清」补上。① `tools/smoke-new-machine.ps1` 原来只打 API，所以 v0.11.55 那个界面死结它照过——现在加一步「界面路径验收」：在页面里把 `/api/comfyver`、`/api/engines` 的响应改成空（任意机器都能复现零资产那一屏），断言两个出口按钮出现、「开始建」被禁用；优先做不依赖浏览器的静态契约，本机有 Edge + node 才做真渲染断言，缺了只记一笔不判失败。② uv 自举失败不再只回一句「下载失败」：按原因分开说——版本号写错（404）让人去改 `net.uv_version`、连接失败让人配 `net.proxy`、解压坏让人手动下、文件在但跑不起来提示是安全软件拦截，每种都附一条「手动放 uv.exe 到 `tools\bin\`」的兜底 |
| v0.11.56 | 补上国内网络的第一步：装引擎要装的普通 Python 包（numpy / pillow / ComfyUI requirements / 节点包依赖）原来把 `https://pypi.org/simple` 硬写在 6 个模块 9 处，官方源在国内常常慢到装不完一台引擎。现在收敛成 `config.net.pypi_index` 一个配置项（`paths.pypi_index`），缺省仍是官方源；**torch 三件套不跟着走**，仍固定从 `download.pytorch.org` 装——镜像上的 torch 是 CPU 轮子，混进同一次解析就会把 GPU 版顶掉。「引擎池」标题下多一行显示当前源，换镜像时带「镜像」标记。实测清华源装 `six`：解析 555 ms、下载 71 ms |
| v0.11.55 | 补掉干净机器上的第一个死结：新建向导弹层（⓪ 屏）在没有任何源码快照、或引擎池为空时，「开始建」直接失败，而原提示指向的「换版本」面板在没有环境时根本打不开（`cvOpen` 里 `if (!selected) return`）。现在这两处就地给出口——没有快照出现「先拉一版 ComfyUI 源码」（走同一个 `/api/comfyver/pull`，拉完自动重建表单），没有引擎出现「去建一个引擎」（收起弹层跳到引擎池卡片）；缺什么就把「开始建」禁用，说明文字跟着换 |
| v0.11.54 | 把「缺节点」拆成两类：至少有一个**激活**节点用到它（真拦执行），和用到它的节点**全被旁路/静音**（不拦执行，只是界面上标红）。实测同一份 97 节点模板里 70 个是旁路，两个测试环境的「缺 1」其实全是旁路备注节点。顺带修 `/api/wfanalyze` 把命中数覆盖掉信封 `ok` 的问题（一个节点都不命中时会误报「分析失败」） |
| v0.11.53 | 复测工作流体检页（与新建向导 ⓪ 屏共用同一个 `analyze`）：修复后明细行里 `BasicGuider`/`KSampler`/`VAEDecode` 全部带「核心」徽章，缺 4 个时「安装缺失包（1）」按钮正常出现、缺 1 个无包线索时正确不出现，没有同类误报。顺带修环境卡片的 `ComfyUI` 一栏：`profile.toml` 字段为空时不再显示成「—」，退回物化记录里的源码目录名 |
| v0.11.52 | 修掉核心节点被误报成「缺」：`profile.toml` 的 `comfyui` 为空时，节点索引拿不到源码树，`KSampler`/`UNETLoader`/`VAEDecode` 一律被算成「说不出来源」（实测同一份工作流从 6/35 变成 34/35）。现在退回 `materialize.json` 的 `source_worktree` 兜底。另在建环境里补了起点说明：新环境是从零链接节点包的，装过的包留在共享池，下一个环境直接链接不再下载 |
| v0.11.51 | 从一份工作流长出一个环境：⓪ 屏的分析结果下面多一个「就用这份工作流建一个环境」，选 ComfyUI 快照与引擎、给个环境名，后端 `POST /api/wfnew` 串起建骨架 → 物化补依赖 → 按工作流算缺包 → 装包 → 收尾预检，界面每 1.5 s 轮询显示五步进度。实测一份 97 节点的第三方工作流：第二次建环境 `block=0`、4 个包全装、结论「可以直接启动」。顺带修好两处误判：无 `.git` 的快照按目录名当版本（`pinned+assumed`，降为 warn 不再 block）、无来源节点只认唯一候选才自动装。 |
| v0.11.50 | 新建环境先看工作流：向导顶部多一屏「⓪ 先看这份工作流要什么」，文件/拖拽/路径三种入口，读完列出节点数、连线数、类型频次和点名的模型文件名；选一个参照环境就顺带告诉你那边缺哪几个包里的哪几个节点。后端新增只读的 `/api/wfpeek`（不需要环境名），装包仍然走环境卡片的工作流体检，这一屏只报不改。另补 `tools/restart-farm.ps1`：先查有没有环境在跑、再核对端口归属，最后才停、才起 |
| v0.11.49 | 服务的生死有记录：`serve.py` 启动写一条 `serve boot`（父进程 exe、是否在 Windows 作业对象里、命令行），每 30 s 更新 `services/serve.json` 心跳，退出写 `serve bye`；下次启动发现上一条没有 clean 标记就明写「上次没有退出来：最后心跳 …」。`taskkill /F` 一类 TerminateProcess 不会执行任何退出钩子，所以这版不承诺「当场记到」，承诺的是「下一次一定知道上一次没好好退」 |
| v0.11.48 | 启动脚本自己找 git：ComfyUI-Manager 的 prestartup 走 GitPython，只认 `$PATH` 或 `GIT_PYTHON_GIT_EXECUTABLE`；从计划任务、别的程序或被裁剪过 PATH 的 shell 拉起时子进程看不见 git，Manager 静默起不来（表现只是「面板打不开 / 节点装不上」）。现在 `start-farm.ps1` 先把 git 找出来写进 PATH 与环境变量，找不到时明确报出来 |
| v0.11.47 | 回滚入口的文案分情况：这次没有包被顶版本时只说「落进 N 个新包」，真顶掉了才补「其中 M 个覆盖了已有版本，撤回后要按原版本重装」。原来这半句无条件输出，等于对着一个干净的现场报损 |
| v0.11.46 | 回滚接进界面：装依赖失败且这次确实落了新包时，结果区多一行「回到操作前」，`POST /api/nodedeps-rollback` 直接删掉那批新增包并清空记录，界面回读预检；同版更新界面截图（重截总览、新增预检图） |
| v0.11.45 | 装依赖失败能回到操作前：装前记 deps 包清单，装完落 `state/deps-rollback.json`，`nodedeps-rollback` 按清单删掉这次新增的包（被顶版本还原不了，`bin`/`Scripts` 与共用 namespace 一律保留） |
| v0.11.44 | 停服先停队列再杀进程（`/queue clear` + `/interrupt`，等 3 秒收尾，实测 4.8 s）；端口被占报出占用者 PID 与进程名；修掉 `port_free` 的 Windows 假绿——`SO_REUSEADDR` 允许绑到已监听端口，旧写法让端口检查从未生效 |
| v0.11.43 | 预检行直达节点：缺件那条右侧列出涉及的节点，点一下打开该节点的「装依赖」弹层，省掉「读详情 → 翻节点表 → 找那一行」三步 |
| v0.11.42 | 预检新增「节点依赖」：静态比对每个节点包 requirements 与「引擎 + deps」实装，缺件在点启动前就能看见（SUNO 实测抓出 20 个可选功能缺失，Scal2/H3/ACE 全绿） |
| v0.11.41 | 真启动验收修三处：显存判定由固定 2048 MB 改为按卡容量 25%（下限 6 GB，可用 `launch.gpu_busy_mb` 覆盖）；启动前把 deps / `PYTHONPATH` 实际值写进 `farm.log`；SUNO-测试 补 `soundfile` 后 68 秒起服务、1605 节点全加载 |
| v0.11.40 | 自检修复计数口径：引擎池不再把 `.build-*` / `@old-*` 当引擎，源码快照只数 `sources\wt`（曾把 4 报成 2）；README 与概念表对齐现状 |
| v0.11.39 | 用户可见文案全面改为书面表述（前端 141 处 / 后端 99 处）；新增 `tools\smoke-new-machine.ps1` 新机端到端验收（7 步，实跑全部通过） |
| v0.11.38 | 预检新增「依赖配套」：读快照 `requirements.txt` 的版本约束与实装逐项比对，静态抓出引擎与快照版本错配 |
| v0.11.37 | llama-cpp 预编译轮子在本机老 CPU 上触发非法指令的根因与处置：改用本机编译 CPU 版；启动层剔除空壳 `CUDA_PATH` |
| v0.11.36 | 预检端口自检：判定「被占用」前先判「是否本目录启动的实例」，消除误报 |
| v0.11.35 | git 出口收敛为一份：`packpin` / `wfpacks` 原有的独立 git 调用合并至 `comfyver._git`，未安装 git 时三处均给出明确提示（返回 400 + `no_git`），不再抛出 `WinError 2` |
| v0.11.34 | README 门面重做：三张界面图、徽章、长段落拆为表格，修正两处被转义吞掉的字符 |
| v0.11.33 | 未安装 git 时给出明确提示：`comfyver._git()` 抛出 `NoGit` 并提供两种方案（安装 git / 直接使用现有目录作为源码目录）；`tags()` 返回 `ok:False` + 旧缓存，避免接口整块返回 500 |
| v0.11.32 | 新机缺失 uv 时自动补齐：从 astral-sh/uv 官方 release 获取、按 `.sha256` 校验、解压至 `tools\bin\`、再执行一次 `uv --version` 确认可用 |
| v0.11.31 | 「没有版本」的来源码不再共用一个 `unknown`：`source_key()` 按 head / hex 目录名 / slug+md5 三条路取名，同来源幂等、不同来源不撞 |
| v0.11.30 | 新机能自己拉 ComfyUI：`POST /api/comfyver/pull` + 快照自带 `.farm-comfyver.json` 标记，无 `.git` 也能认出 commit |
| v0.11.29 | 装引擎也认 `net.proxy`：`engine._env_for_uv()` 注入 `HTTP_PROXY`/`HTTPS_PROXY`，3 GB 的 torch 轮子终于能过代理 |
| v0.11.28 | 空池提供一条内置推荐组合（依据实际安装成功的引擎）；换盘冷启动四项全部通过 |
| v0.11.27 | 物化后无需操作即安装基础依赖，`engine._run` 改为流式写日志 |
| v0.11.26 | 物化后自动 13 项体检；预检「基础依赖」以实测为准 |
| v0.11.25 | 空白环境验证通过：安装基础依赖 + 启动前探测 yaml / torchsde / aiohttp |
| v0.11.24 | 建引擎链路验收（真装一台 py3.12 + torch2.8 + CUDA 可用） |
| v0.11.23 | 冷克隆验收；加 CI 与 issue/PR 模板 |
| v0.11.22 | 开源清壳：`config.json` 移出仓、补要求与首次启动、加 MIT LICENSE |
| v0.11.21 | 节点导入体检改读启动日志（`app\ops\comfylog.py`），修掉 hub / kernels 版本断链 |
| v0.11.0 | 可搬运：单目录 + relink |
| v0.1.0 | 骨架：config / 概念表 / 品牌壳 / 日志 |

---

## 设计约束

以下为编码时不可放松的约束：

1. **改前备份**（`.bak-<日期>`），只在副本上试。
2. **端口只写 `config.json`**；bat 里不硬编码任何端口。
3. **动手前先确认进程与端口状态**（`nvidia-smi`、监听端口、渲染子进程），有任务在运行先报告，不抢占。
4. **清理走回收站**，不强删。
5. **路径只存 token**，读时展开；失效路径回退并明确提示。
6. **`.gitignore` 先于 `git add`**。

---

## 文档与反馈

| 文档 | 内容 |
|---|---|
| [`docs/概念表.md`](docs/概念表.md) | 环境、引擎、节点包、源码快照、模型库、资产库六个概念的边界与判定规则 |
| [Releases](https://github.com/PigHoush/PigHoush-Farm/releases) | 版本说明与标签 |
| [Issues](https://github.com/PigHoush/PigHoush-Farm/issues) | 问题与建议 |

界面截图均取自发布版本的实际运行界面，未经合成；图中数值来自具体机器，仅作说明。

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
