# PigHoush Farm · 农场

> ComfyUI 多环境管理器 + 启动器。一个环境＝一张清单（profile.toml），目录由本工具按清单物化。
> 产品名读作 `PigHoush Farm`，副标题固定为「ComfyUI 多环境农场」——「farm」在同行里另有 render farm（分布式渲染集群）的含义，副标题要把这个歧义当场掐掉。
> **单目录形态**：一个文件夹就是全部（示例 `D:\PigHoushFarm\`）——`app\ web\ tools\` 是程序，`engines\ sources\ nodepacks\ profiles\ assets\` 是运行数据，整包拷到别的盘/别的机器，跑一次 `relink` 就能用（见「可搬运」）。目录名不带空格，显示名带空格，避免 bat 与子进程的引号坑。

## 现状 v0.11.33

一条链已经闭合：**扫盘发现 → 建环境（物化）→ 起停与启动参数 → 节点开关 → 单节点装依赖 → 资产账 → 工作流体检 → 装缺失节点包 → 整包搬走再重挂**。ComfyUI 版本不再是「包里有什么就用什么」：本地养一份 bare 镜像（25 MB），要哪个 tag 就从镜像摊一份源码快照（51 MB，不带 .git），换版本＝改指针，0.1 秒；空快照与老 `.git` 一键送回收站（实测 620 MB → 209 MB）。节点包也一样：同一个仓在池里可能躺着几个 commit，环境节点列表里点「换版本」就换指向（同步改账本），旁边「查上游」只 `git fetch` 数差几次提交，不自动拉。装包也不怕断：clone 失败会保留已下载的对象，下次只补缺的（实测 3.1 秒 → 1.9 秒），永久性错误（404/无权限）不重试、直接清掉半截库；没装成的进 `state\packqueue.json`，界面上就地变成「继续装这 N 个」。引擎也不再只读：池里能新建一台（可选组合从**装过的**引擎反推，不维护手抄版本表）也能删（在用的一律拒、借用要 force、删除走回收站），已经存在的环境还能换引擎——清单里 `engine` 那一行换指针，python 主次版本不变就两秒钟搞定，变了就把依赖层清空按新引擎重装（判据是 abi，不是 torch 版本号）。模型也能成批下了：输 `owner/repo`（HF / ModelScope 都认，只写仓库名会自动换站试）列出仓库里的文件，勾一批一起进队列，分类与落盘路径自动排；也可以直接粘单条直链。粘一条 HF / ModelScope 直链，队列串行下进中央库，`.part` 断点续传（停掉服务、点重试都接着下），可暂停 / 取消 / 重试失败；落盘根取 `config.assets.library`，那个目录不存在就回落到 `assets`（**不再有 `models` 中间层**）并在界面上标出来，这个判定只有 `paths.lib_root()` 一处实现。下进库的东西 ComfyUI 立刻能用：每个环境的 `extra_model_paths.yaml` 同时挂「来源包 models（只读、默认存盘）」和「中央库根」，库这边按分类全集挂（10 个 key，缺的目录顺手建空），所以往库里下 checkpoints / loras 这类新分类也不用重新物化——重启 ComfyUI 就扫到；库根换了或要做一次全量对齐，点「资产库」卡片上的「重挂库到环境」，只重写 yaml，不复制不移动任何模型。装包也不再是一个环境一个环境地点：预演完可以「加入队列」，队列里排着几个环境，一个 worker 串行跑（环境在跑就跳过、不堵队列），进度在「装包队列」卡片里，可暂停 / 重试失败 / 清已完成。库与来源包之间的账也摊开了：四个来源包的 `ComfyUI\models` 里散着 495.5 GB / 91 个文件，点「入库规划（只读）」按体积分桶 + 首尾指纹算出四类去处——`已在库` / `库内补路径`（同内容不同路径，补个硬链接，0 字节）/ `同卷可硬链接`（0 字节）/ `跨卷要复制`，各自的个数、体积、粗估耗时与库所在卷剩余空间都在表里。**只算不搬**，真复制要用户点头。算的时候顺手在来源内部去重：同一份字节放了两个路径的（H3 把 vae 塞在 `diffusion_models\vae\` 下、Scal2 把同一个 safetensors 放两个目录、改过名的 lora）只入库一份，落点选「分类与文件名猜得一致、层数最浅」的那条，所以同一份不会被算两次复制——本机这一遍就剥掉 25.7 GB 重复。主页最上方是「总览」：一行 KPI（环境 / 引擎池 / 节点包池 / 资产实占）+ 待办列表，每条带一个能直接办掉的按钮。

- 环境：每环境一张 `profile.toml`；源码按 `sources\wt\<commit12>` 共享、节点包按 `nodepacks\<仓>\<commit12>` 共享、模型只在 `extra_model_paths.yaml` 里指过去。环境之间的差异只剩「链接组合 + 自己的 user/deps 状态」。
- 引擎池：uv 自建 `py312/py313 + torch`，可借用既有整合包的 python（junction）；池里可新建一台（组合从池里已有引擎反推）与删除（在用拒绝、走回收站）。启动参数不硬编码——从该版本 ComfyUI 的 `comfy\cli_args.py` 用 AST 读出来生成表单。
- 节点包：体检报缺 → 按工作流里的 `cnr_id`/`aux_id` 认来源 → 池子里有就复用、没有就 `git clone --depth 1` → junction 进环境并登记 → 调 nodedeps 装它自己的依赖（带引擎 constraints，torch 一律挡）。
- 资产：模型按路径记引用、按首尾块指纹去重；`hardlink` 摊平后可回收多少一目了然。

已做但还没接界面：库内摊平只接了只读预览（本机库已成全硬链，可省 0）、库迁移改各环境 yaml。入库能真搬了，而且**跑在后台队列里**——`POST /api/lib/intake` 接 `{smallest:N, max_bytes}` / `{picks:[{models,rel}]}`，带 `"async":true` 就只记参数、立刻返回（实测 0.02 秒），算账（把四个来源包走一遍比指纹，6~8 秒）与复制都在队列线程里做：`GET /api/lib/queue` 看进度（总数、当前文件、实时速度、剩余秒数），`POST /api/lib/queue/ctl` 暂停 / 继续 / 取消 / 清已完成。**暂停只挡下一条、不打断正在写的那条**（实测 1.17 GB 写到 240 MB 时暂停，它照旧写完 1170 MB 才停）；取消删掉 `.part`、库里不留半成品，取消过的队列下一批照常跑。复制仍先写 `.part` 再 `os.replace`（半截 `.safetensors` 会被 ComfyUI 当成模型列出来，`.part` 扫不到），同卷走 `os.link` 0 字节、跨卷自动退化成复制；不带 `async` 的同步路径保留给小批量脚本，硬上限 20 个 / 20 GB。界面上既能「入库最小的 3 个（后台队列）」，也能在规划表里**逐条勾**：表头全选、每行勾选框（已在库的那几行禁用）、表上方一条工具条（分类下拉 / 勾选本分类 / 反选 / 全选要复制的 / 清空 / 入库选中的 + 「已选 N 条 · X GB」统计），合计超过 50 GB 会弹一次确认（本机「全选要复制的」是 449.3 GB / 约 51 分钟，误点代价太大）。**分类下拉的选项从数据自己聚合、带条数**（85 条全部 / loras 25 / diffusion_models 16…），选中就把表格收到该分类——列表只列前 60 条，不切分类的话排在后面的分类根本够不着。勾选状态活在集合里而不是 DOM 上，换分类不会丢，统计里会写「其中 N 条不在当前视图」；`反选` 与 `勾选本分类` 只作用当前视图（怕误伤全局），`全选要复制的` 才是全局那个量。真搬闭环已验过：勾最小两条（242+271 MB）→ 入队 → 库内出现且 mtime 保留 → 来源未动 → 复算两条从 `复制` 翻成 `已在库`（已在库 29→31，跨卷要复制 56→54 条）。入队后就在资产库里长出进度条与逐条结果。规划本身是只读的幂等计算，加了 30 秒缓存（键＝库根 + 排序后的来源 models），命中时界面显示「（缓存 N 秒前）」并给「重扫」按钮走 `?fresh=1`；冷算 8.6 秒 → 热命中 0.058 秒，每搬完一条自动失效，账不会停在旧状态。**库根不为「省复制」而迁到来源卷**——最终形态是把整个工具目录拷到目标盘、模型直接放进库，本机那 462 GB 跨卷复制只用于验证流程，不做全量搬运。**H3 环境已真启动过一次**（2026-12-20）：191 秒就绪（首次 import 34 个私有节点），ComfyUI 0.42.1 / torch 2.8.0+cu129 / VRAM 32760 MB，`/object_info` 2473 个节点类型；库内 6 个 vae 全在 `VAELoader` 下拉里（**没点重挂**，yaml 本来就有这分类），`/models/facerestore_models` 也列出了刚入库的 `GPEN-BFR-512.onnx`；拿库里的 `minimax_h3_video_vae_fp16`（4.97 GB）配 `EmptyMiniMaxH3LatentAV` 真解码出 5 张图（52 秒、峰值 6.6 GB），库内两条新入库文件与来源 **SHA256 完全一致**。停服 0.8 秒释放端口。**节点导入体检已落地**（v0.11.21）：不再靠「另起子进程逐个 import」去猜（那套实测 37 个报 26~31 个假失败，已废弃），而是解析 ComfyUI 自己启动日志里的 `IMPORT FAILED`——`GET/POST /api/importcheck?name=` 毫秒级返回「共 37 个 / 失败 N 个 / 每个的节点名+原因+归类（deps-version / missing-lib / node-error）」，停服后自动跑一次，preflight 里固定一行；没有日志时只提示「启动一次后自动生成依据」，不当故障。断链本身也修掉了：同一环境真启动 **89 秒**就绪（比上一版快 102 秒），`IMPORT FAILED` **6 → 1**，只剩 `ComfyUI-llama-cpp_vlm` 真缺 `llama-cpp-python`。**踩到的坑值得记**：`huggingface_hub>=0.34` 会被 uv 装成 2.8.0，而 diffusers/transformers/peft 硬要求 `<1.0`；真凶不是 diffusers，是 `transformers.modeling_utils` 顶层 `from kernels import get_kernel` 带进来的 **kernels**——kernels 0.19.3 要 hub≥1.32。配平点是 `kernels==0.12.3`（最后一个允许 hub 0.x 的版本）+ `huggingface_hub 0.36.2`（0.x 最高），改完九个相关包全 import 通。**未做**：`llama-cpp-python` 没装（按需再装）；物化末尾自动体检还没接（现在只有停服与手动两个入口）；「节点导入」没有独立详情面板（只有 preflight 一行）；没 `.git` 的节点包版本（池里 11/68）无法对上游——只能重新 clone 一份入池；ACE / SUNO / Scal2 三个环境仍没真启动过；「全选要复制的」449.3 GB 未执行；全局反选（只做了当前视图反选）；按体积上限自动挑（只有「最小的 3 个」）。新建引擎已真装跑通一台（py3.12.16 + torch2.8.0+cu129，7.14 GB，约 4 分钟，验收后删掉进回收站）；环境换引擎已接界面并实测往返与重建分支。

## 版本变更

- v0.11.33 没 git 时说人话：拉 ComfyUI 源码、建裸镜像都要 git，没装时 `subprocess` 抛的 `FileNotFoundError([WinError 2])` 等于没说。`comfyver._git()`（所有 git 调用的唯一出口）现在捕获它抛 `NoGit(RuntimeError)`，文案直接给两条路：装 git（附下载地址）或把已有 ComfyUI 目录当「源码目录」；因为继承 `RuntimeError`，`/api/comfyver/pull` 原有的 400 分支零改动就跟着说人话。`tags()` 不抛而回 `ok:False + no_git + 旧缓存`，让这句话能落进版本下拉（页面一加载就调，抛出去整块变 500）。不做 git 自举：装 git 属常识、且有替代路径，只提示就够。
- v0.11.32 新机缺 uv 也能自己补：`tools/bin/` 在 `.gitignore` 里、`uv.exe` 不进仓，所以「整个目录拷走」能跑、「只 `git clone` 源码」必断——装引擎第一步就 400「找不到 uv」。新增 `app/ops/uvboot.py`：从 astral-sh/uv 官方 release 取 `uv-x86_64-pc-windows-msvc.zip`，用同目录 `.sha256` 校验，解出 `uv.exe` 落进 `tools\bin\`，落盘后再跑一次 `uv --version` 确认真能执行；走 `config.net.proxy`、可续传，`net.uv_version` 可钉版本（留空走 latest）。接口 `GET /api/uvboot`（探状态）与 `POST /api/uvboot`（补上，同步约 5 s），前端「新建引擎」里只在缺 uv 时出现「下载 uv（约 15 MB）」按钮。实测把 `uv.exe` 挪走模拟新机：`GET ok:false` → `POST` 5 s 真下载 → 新旧 exe **sha256 完全一致** → `GET ok:true`。
- v0.11.31 「没有版本」的源码不再共用一个 `unknown`：`materialize.ensure_source()` 原来的 `(head or "")[:12] or "unknown"` 会让所有 head 为空的来源都落到 `sources\wt\unknown`，而函数开头就是「`wt\main.py` 存在就复用」——第二个「无版本」来源包会静默跑上第一份源码，账本里看不出来（这是正确性问题，不只是白占空间）。新增 `materialize.source_key()` 独立决定快照目录名：① `head` 前 12 位；② 目录名本身是 7~40 位 hex 就用它；③ 目录名 slug + 源路径 8 位 md5（如 `某个整合包A-07401725`），稳定派生所以同来源幂等、不同来源不撞，并在物化 report 里明说「能跑但无法按 commit 还原」。单测覆盖三条取名路径 + 幂等 + 不互串，`compileall` 通过；主实例 4 份快照都有 head，走第 ① 条，路径与改前一致。
- v0.11.30 新机自己拉 ComfyUI：新增 `POST /api/comfyver/pull`（只认 ref，不点环境名）与「新建环境」里的「拉源码」入口——以前 `POST /api/comfyver` 是「给**已有**环境换版本」、`/api/create` 的 `source` 又必须是本地目录，新机上这条路断着，只能写脚本调 `comfyver.snapshot()`。快照现在自带 `.farm-comfyver.json`（sha / commit12 / tag / version）：快照按设计不带 `.git`，没标记时 `git_info()` 只能判「不是仓库」，`profile.toml` 的 `comfyui` 被写成空串、`materialize` 退化成 `sources\wt\unknown` 把同一份源码再复制一遍（白占 51 MB），多个「空版本」环境还会共用那个目录。改完在 D 盘干净目录实测：拉源码 8.1s → 建环境 2s（`comfyui` 记完整 sha）→ 物化 165.2s（`wt` 下只有一份 50.7 MB，账本与 `farm.log` 都指向 `a75193d3fb72`）→ 体检 `block=0 warn=0 ok=12` → 启动 36s 起 ComfyUI 0.49.3 / py3.13.18 / torch2.13.0+cu130。体检那条「ComfyUI 源码不是 git 仓库」不再对快照误报 block。
- v0.11.29 装引擎也认 `net.proxy`：`config.net.proxy` 原来只被 git（`comfyver` / `packpin`）与 urllib（`fetch` / `repo` / `dlq` / `wfpacks`）那几处读——拉源码、下模型、装节点包都走它，唯独 `engine._env_for_uv()` 没带。填了代理也拦不住 uv，装 torch 那 3 GB 轮子照旧按 Farm 进程的系统环境走。现在 `net.proxy` 非空时给 uv 子进程注入 `HTTP_PROXY` / `HTTPS_PROXY`（含小写）并设 `NO_PROXY=127.0.0.1,localhost,::1`；留空时一个变量都不注，现在能直连的机器行为一字不变。实测两态对照：指向死代理 `127.0.0.1:1` 时 uv 立刻报 `tunnel error … os error 10061`（证明注入真作用到 uv），不注入时 `--dry-run` 正常解析出 `torch==2.8.0+cu129`。
- v0.11.28 新机零点击补最后一块砖：引擎池是空的时候 /api/engine/presets 给一条「内置推荐」组合（照抄本机真装成的那台 ngine.json：py3.13.18 / torch2.13.0 / vision0.28.0 / audio2.11.0 / cu130，带日期与出处），新机点一下就填满六个字段，不用手打；池里一有引擎就不再出现，不跟真实装机事实抢位置。修建引擎失败提示把内部异常名甩到界面上——原来显示「SystemExit: torch 安装失败」，现在只说「torch 安装失败（见 …）」。换盘冷启动（D 盘全新 clone、无 uv、无 config）四项全过：config 就地自举、端口被占能认出是别的实例、PATH 上 python 是 Alias 也能取到真路径、八个数据目录全落在新盘根下。
- v0.11.27 物化后零点击装基础依赖：物化一结束就判断「现在能不能 import yaml / torchsde / aiohttp」，缺就接着装（约 3–6 分钟），装完再体检，结果显示在物化弹窗第一行；能导入的老环境直接跳过，不白跑。`engine._run` 改流式写日志，六分钟里界面能看到装到哪、日志涨到多少 KB。
- v0.11.26 物化后自动体检：物化一结束就把 13 项体检结果摊在弹窗里（通过 / 提醒 / 阻断），有提醒或阻断就不自动关窗；预检新增「基础依赖」一行，「装没装」改成以实测为准（老环境没有 `basedeps.json` 也照实报，不再一律标成「没装、启动会被拦」）；修两处节点导入误判——零自定义节点时 ComfyUI 0.49 不打印导入汇总段，原来会显示「None 个节点全部 import 成功」。
- v0.11.25 空白环境跑通：新增「装基础依赖」（把这份 ComfyUI 的 requirements 装进环境 deps，装完自动体检 torch / CUDA）；启动前探 yaml / torchsde / aiohttp，缺了在界面上直说该点哪一个；启动失败不再只写日志。实测 specs 34 → 装成 32 / 0 失败，torch 2.8.0+cu129 没被 deps 盖掉，起服务 35 秒。
- v0.11.24 建引擎链路验收：真装一台 py3.12+torch2.8 引擎（CUDA 可用）；修解释器探测认不出 alias、英文系统控制台打中文崩、缺 uv 要点下去才知道；
- v0.11.23 冷克隆验收：首次启动不再卡死（Python 探测加 PATH/py 兜底）、端口被占能认出不是本实例、ps1 兼容 powershell 5.1 且中文不乱码；加 CI 与 issue/PR 模板；主页截图。
- v0.11.22 开源清壳：`config.json` 移出仓（改由 `config.example.json` 首启生成）、README 补「要求与首次启动」、加 MIT LICENSE。
- v0.11.21 节点导入体检改读启动日志（pp\ops\comfylog.py），/api/importcheck + 停服自动体检 + preflight 一行；修掉 hub/kernels 版本断链，H3 启动 IMPORT FAILED 6 → 1。
- v0.1.2 定名 `PigHoush Farm`，根目录 `PigHoushDockyard` → `PigHoushFarm`，补 `subtitle` 字段。
- v0.1.1 归入家族命名，换用家族图标（`web\static\brand\`，深浅两版），状态点补 `inline-block`。
- v0.1.0 骨架：config / 概念表 / 品牌壳 / 日志。

## 铁律

1. 改前备份（`.bak-<日期>`），只在副本上试。
2. 端口只写 `config.json`；bat 不硬编码。
3. 动手前先查进程与端口（`nvidia-smi`、监听端口、渲染子进程），有活在跑先报告。
4. 清理走回收站，不强删。
5. 路径只存 token，读时展开；失效路径回退并明确提示。
6. `.gitignore` 先于 `git add`；推送前先问。

## 目录

```
D:\PigHoushFarm\            ← 整个文件夹拷走即用（示例路径）
├─ app\ web\ tools\ docs\   程序（进 git）
├─ tools\bin\uv.exe         自带的 uv（不进 git，拷目录时跟着走）
├─ config.json              端口与路径，路径一律 token
├─ 启动Farm.bat / Farm控制台.bat
└─ engines\ sources\ nodepacks\ profiles\ assets\ services\ cache\ logs\   运行数据（不进 git）
```

## 要求与首次启动

| 项 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10/11 | 链接用 NTFS junction，路径展开按 `os.sep`；代码本身是跨平台的，但「一目录便携 + junction 挂节点」这套在 Windows 上验过 |
| PowerShell | 任意（7 更好） | 两个 bat 入口先找 `pwsh`，没有就退回系统自带的 `powershell` 5.1；两个 ps1 都按 5.1 兼容语法写、存成 UTF-8 with BOM，5.1 下中文不会乱码 |
| Python | **3.11+**（推荐 3.12 / 3.13） | 读 `profile.toml` 用 `tomllib`（3.11 才有）。**没有任何第三方依赖**，全部标准库 |
| uv | 放 `tools\bin\uv.exe`，或装进 PATH | 建引擎、装节点依赖用它。找不到会明确报错，不会静默降级 |
| 磁盘 | 建环境时才知道要多少 | 一个 ComfyUI 环境通常在 20~300 GB（看模型）；模型默认不复制，只写路径 |

**Python 从哪找**：`config.json` 的 `runtime.python` → `engines\*\python\python.exe` → PATH 上的 `python` / `python3` → `py -3`。界面本身零第三方依赖，所以**只要是 3.11+ 就能先把界面拉起来**，引擎可以进界面再建——不会卡在「要先有引擎才能开界面」。

首次启动：把仓库整个拷到一个**没有空格**的路径（如 `D:\PigHoushFarm`），双击 `启动Farm.bat`。仓库里只有 `config.example.json`，第一次跑会自动生成 `config.json`（你的扫描根、资产库位置、代理这些是个人的，不进 git）。没有引擎时先在「引擎池」新建一台，再建环境。

端口默认 8819，写在 `config.json` 的 `app.port`。如果这个端口上已经有别的服务（比如你另一个 Farm、或别的程序），启动脚本会**认出那不是本目录起的实例**并提示你改端口，而不是假装「已在运行」。

`config.json` 的 `data_root` 写 `"<ROOT>"` 就是单目录形态；想把这堆大体积数据放别的盘，改成 `"D:/PigHoushFarmData"` 即成分离形态——两种形态代码完全一样，只是 token 展开到哪儿。

## 预览

![PigHoush Farm 主页](docs/screenshot.png)

主页最上方是「总览」：一行 KPI（环境 / 引擎池 / 节点包池 / 资产实占）加一份待办列表，每条带一个能直接办掉的按钮。左栏是环境与共享池的入口。

`web\index.html` 可直接双击打开（纯静态壳，数据要服务在跑才有）。只截这一段是因为界面里凡是显示路径的地方（环境详情里的「来源包」、预检里的「数据盘余量」）都是本机真实盘位，属于个人配置，不适合放进仓库。

## 两个入口（双击即可）

| 文件 | 干什么 |
|---|---|
| `启动Farm.bat` | 一键：后台起服务 → 打开界面 → 打印状态，然后关掉窗口 |
| `Farm控制台.bat` | 菜单：启动并开界面 / 只启动 / 打开界面 / 看状态 / 停止 / 翻日志尾部 / 重挂链接（搬目录后） / 退出 |

两个都用 `pwsh` 跑 `tools\` 里的脚本，端口从 `config.json` 读，bat 不写死任何端口。控制台只做启停与查看，**不改配置、不删文件**；要改端口请改 `config.json`。

## 管理界面（8819）

也可以用任意 3.12+ 解释器直接跑 `python app\serve.py`。解释器优先取 `config.json` 的 `runtime.python`，没配就探 `engines\*\python\python.exe`。

界面做四件事：看环境（引擎 / ComfyUI / 端口 / 节点分布 / 模型引用量）、看日志尾、起停（启动前先查显存，忙就拒绝并说明原因）、以及工作流相关的一组操作（体检 / 装缺失包 / 节点开关 / 单节点装依赖 / 启动参数）。

**装缺失包认的是「这一版注册得出这个节点」，不是「仓名对得上」**：预演会分三种——复用池内、池内版本不够、要 clone；池内版本不够时真装会去上游取最新、扫过再决定换不换，换完把 junction 摘了重挂并同步 `state\materialize.json`。环境里若是自己的私有副本（真实目录），一律不覆盖。

## 可搬运（v0.11.0）

**能带走的**：程序、引擎（uv 自建的那几台）、源码快照、节点包池、环境清单与状态、`tools\bin\uv.exe`、`config.json`。

**不能带走的**：NTFS junction 里存的绝对路径（迁完要重挂）、以及本来就指在别处的字节（外部整合包里的模型、`assets.library` 指向的资产库）——这些要一起拷，或者在新位置改 `extra_model_paths.yaml` / `assets.library`。

搬迁三步：

1. 停 Farm，整个 `PigHoushFarm` 文件夹拷到新位置（同盘可剪切）。**`cache\` 可以不拷**（本机 43.3 GB / 36.8 万文件，全是 uv 下载缓存与 torch 轮子，新机重下即可）：不拷就是 33 GB，拷全 76 GB。
2. 双击 `Farm控制台.bat` → 选 `7 重挂链接`（等价于 `python app\cli.py relink`）。
3. 起服务看状态。断链没重挂上的会在输出里点名：`external python 不在盘上` / `节点池里找不到同名包`。

`relink` 判的是盘上事实：链接能不能真的解析到 `python.exe` / `__init__.py`，不看记录里写了什么；重挂成功后顺手把 `materialize.json` 里的老绝对路径改成新路径。

## 命令

用任意一个 3.12+ 解释器跑（本机 PATH 无 python，实验时借的是被扫包的 `python\python.exe`）：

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

`materialize` 需要 `--package`：源码快照与模型库位置都从来源包取，所以重挂链接的前提是来源包还在。这也是「借引擎」阶段的临时形态——引擎一旦用 uv 自建，模型仍可只读指向任意盘位。

## 许可与第三方内容

本仓库（`PigHoush Farm` 管理器本体）以 **MIT** 许可发布，见 `LICENSE`。

**仓库里不包含任何第三方程序或模型**：没有 ComfyUI 源码、没有 custom node 包、没有 `.safetensors` / `.gguf` / `.onnx` 之类的模型权重，也没有 `uv` 二进制。这些都在运行时由使用者自行获取：

| 内容 | 来源 | 许可 |
|---|---|---|
| ComfyUI 本体 | 从官方仓库克隆到本地 bare 镜像后摊出快照（`sources\`） | GPL-3.0，按原许可使用 |
| 节点包 | 从各自 GitHub / Comfy Registry 拉取（`nodepacks\`） | 各自仓库许可，装之前请自行确认 |
| 模型 | 使用者自己的盘位，或用内置下载器从 Hugging Face / ModelScope 取 | 各模型自带许可，尤其注意非商用/需授权模型 |
| uv | 自行下载放进 `tools\bin\` | MIT / Apache-2.0 |

管理器只做「摆放与记账」：不修改上游代码，不打包分发上游字节。所以本仓库的 MIT 只覆盖 `app\`、`web\`、`tools\` 这些自研部分，**不构成对上述第三方内容的转授权**。

`更新日志.md` 与 `docs\实测记录.md` 是开发期内部实测记录（含具体盘位、体积、环境名），不属于对外文档。