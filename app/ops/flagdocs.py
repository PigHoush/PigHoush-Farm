# -*- coding: utf-8 -*-
"""ComfyUI 启动开关的中文名与「勾上会怎样」说明。

为什么要单独一个文件：解析（parse_flags）只负责从 comfy\\cli_args.py 读出**真实存在**
的开关，这份文案负责把开关翻译成人话。两者混在一起，以后改文案就得动解析逻辑。

写这些说明的规矩：
1. 只写能确认语义的项。看不准就留空 —— 界面会退回英文原文，绝不硬编瞎翻。
2. 每条必须回答两件事：**勾上起什么作用**、**要付什么代价**。只翻译字面意思没用，
   用户要知道的是「我该不该勾」。
3. 动到显存/精度的项，把代价写清楚（更慢 / 可能 OOM / 画质略降），这是用户唯一
   能自己判断的依据。
"""

# 中文名。已经在 launchargs.LABEL_OF 里的不重复写，这里补它没覆盖的。
NAME_OF = {
    "--async-offload": "异步卸载权重",
    "--cache-lru": "LRU 缓存条数",
    "--cuda-device": "只用哪几张卡",
    "--cuda-malloc": "cudaMallocAsync 分配器",
    "--disable-cuda-malloc": "关 cudaMallocAsync 分配器",
    "--disable-mmap": "不 mmap 读 safetensors",
    "--disable-pinned-memory": "关锁页内存",
    "--disable-smart-memory": "模型用完立刻卸走",
    "--gpu-only": "文本编码器也放显存",
    "--highvram": "模型常驻显存",
    "--lowvram": "低显存模式",
    "--novram": "不用显存",
    "--reserve-vram": "给系统留多少显存",
    "--bf16-text-enc": "文本编码器 bf16",
    "--bf16-unet": "UNet 跑 bf16",
    "--bf16-vae": "VAE 跑 bf16",
    "--fp16-text-enc": "文本编码器 fp16",
    "--fp16-unet": "UNet 跑 fp16",
    "--fp16-vae": "VAE 跑 fp16",
    "--fp32-vae": "VAE 跑 fp32",
    "--fp8_e4m3fn-unet": "UNet 存 fp8（e4m3fn）",
    "--fp8_e5m2-unet": "UNet 存 fp8（e5m2）",
    "--use-flash-attention": "FlashAttention",
    "--use-pytorch-cross-attention": "PyTorch 原生注意力",
    "--use-sage-attention": "SageAttention",
    "--preview-method": "采样预览方式",
    "--preview-size": "预览图最大边长",
    "--enable-cors-header": "允许别的程序跨域调用",
    "--dont-print-server": "不打印服务器信息",
    "--log-stdout": "日志走 stdout",
    "--quick-test-for-ci": "CI 快速自检",
    "--verbose": "详细日志",
    "--disable-all-custom-nodes": "一个自定义节点都不加载",
    "--assert-graph-breaks": "图断裂就直接报错",
    "--auto-launch": "起完自动开浏览器",
    "--cache-classic": "老式激进缓存",
    "--cache-ram": "内存压力缓存阈值",
    "--comfy-api-base": "Comfy API 地址",
    "--cpu": "全部走 CPU",
    "--cpu-vae": "VAE 解码走 CPU",
    "--debug-hang": "卡死时打堆栈",
    "--default-device": "默认设备编号",
    "--default-hashing-function": "去重用的哈希算法",
    "--deterministic": "确定性算法",
    "--directml": "走 DirectML（A 卡）",
    "--disable-api-nodes": "关 API 节点（旧写法）",
    "--disable-assets": "关资产系统",
    "--disable-async-offload": "关异步卸载",
    "--disable-auto-launch": "不自动开浏览器",
    "--disable-comfy-compiler": "关模型编译器",
    "--disable-cuda-graphs": "关 CUDA graph",
    "--disable-dynamic-vram": "关动态显存",
    "--disable-fast-disk": "关磁盘直读",
    "--disable-manager-ui": "只关 Manager 界面",
    "--disable-metadata": "不往图里写提示词",
    "--disable-nvml-pressure": "改用 CUDA 读显存压力",
    "--disable-partner-nodes": "不加载付费 API 节点",
    "--disable-triton-backend": "关 Triton 后端",
    "--disable-xformers": "关 xformers",
    "--disabled-nodes-config": "禁用节点清单文件",
    "--dont-upcast-attention": "注意力不升精度",
    "--enable-asset-hashing": "扫描资产时算哈希",
    "--enable-assets": "开资产系统",
    "--enable-compress-response-body": "响应体压缩",
    "--enable-dynamic-vram": "强制开动态显存",
    "--enable-manager": "开 ComfyUI-Manager",
    "--enable-manager-legacy-ui": "Manager 用老界面",
    "--enable-triton-backend": "开 Triton 后端",
    "--fast-disk": "磁盘直读加载",
    "--feature-flag": "服务端特性开关",
    "--force-channels-last": "强制 channels-last",
    "--force-fp16": "强制 fp16",
    "--force-fp32": "强制 fp32",
    "--force-non-blocking": "全程非阻塞传输",
    "--force-upcast-attention": "强制注意力升精度",
    "--fp16-intermediates": "中间张量用 fp16",
    "--fp32-text-enc": "文本编码器 fp32",
    "--fp32-unet": "UNet 跑 fp32",
    "--fp64-unet": "UNet 跑 fp64",
    "--fp8_e4m3fn-text-enc": "文本编码器 fp8（e4m3fn）",
    "--fp8_e5m2-text-enc": "文本编码器 fp8（e5m2）",
    "--fp8_e8m0fnu-unet": "UNet 存 fp8（e8m0fnu）",
    "--front-end-root": "前端用本地目录",
    "--front-end-version": "前端版本",
    "--high-ram": "大内存优先",
    "--list-feature-flags": "列出特性开关后退出",
    "--max-upload-size": "上传大小上限",
    "--mmap-torch-files": "ckpt/pt 用 mmap",
    "--models-directory": "模型目录",
    "--multi-user": "多用户隔离存储",
    "--offline": "完全断网",
    "--oneapi-device-selector": "oneAPI 设备",
    "--previews-directory": "预览图目录",
    "--supports-fp8-compute": "假装支持 fp8 计算",
    "--tls-certfile": "HTTPS 证书",
    "--tls-keyfile": "HTTPS 私钥",
    "--use-ck-attention": "Comfy Kitchen 注意力",
    "--use-quad-cross-attention": "sub-quad 交叉注意力",
    "--use-split-cross-attention": "split 交叉注意力",
    "--vram-headroom": "动态显存额外余量",
    "--whitelist-custom-nodes": "白名单节点目录",
    "--windows-standalone-build": "Windows 独立版便利项",
    "--fast": "fp8 快速矩阵运算",
    # Farm 接管项也要有中文名 —— 界面上留一个英文原文当标题，用户不知道那是什么
    "--base-directory": "基础目录",
    "--input-directory": "输入目录",
    "--output-directory": "输出目录",
    "--temp-directory": "临时目录",
    "--user-directory": "用户目录",
    "--database-url": "数据库地址",
    "--extra-model-paths-config": "额外模型路径表",
}

# 「勾上会怎样 / 代价是什么」。键是开关原文。
DESC_OF = {
    # ---------- 显存与性能 ----------
    "--async-offload": "权重的搬运和计算重叠着做，官方在 N 卡上默认已开，勾了基本没变化；"
                       "后面可跟一个数字指定并发流数（默认 2）。显存很紧时才需要动它。",
    "--cache-lru": "只缓存最近 N 个节点的结果，超出按 LRU 淘汰。重复跑同一段能省时间，"
                   "代价是占内存/显存；填 0 或很小等于几乎不缓存。",
    "--cache-none": "一个节点结果都不缓存，每次运行整条链全重算。最省内存/显存、最慢，"
                    "显存小到跑不动、或怀疑缓存把错误结果留下来时用它对照。",
    "--cuda-device": "只用指定编号的卡，写 0 表示第一张，写 0,1 表示两张都用。"
                     "没写进去的卡对 ComfyUI 完全隐身，多卡机上防止它乱抓显存。",
    "--cuda-malloc": "改用 CUDA 的异步分配器（torch 2.0 以上本来就默认开）。"
                     "勾了通常没变化；长期跑大图后报显存碎片不够用时可以试着开关对比。",
    "--disable-cuda-malloc": "退回传统显存分配方式。碎片导致的假性 OOM 时是常用解法，"
                             "代价是分配稍慢一点。",
    "--disable-mmap": "加载 safetensors 不按需映射、整份读进内存。加载更慢，"
                      "但能避开 mmap 在部分磁盘/网络盘上的卡顿和占用。",
    "--disable-pinned-memory": "关掉锁页内存，省一点系统内存；"
                               "代价是 CPU↔GPU 搬数据变慢，加载模型能感觉到慢一截。",
    "--disable-smart-memory": "模型一用完就立刻卸回普通内存，不占着显存。"
                              "多环境抢同一张卡时最有用；代价是每次换模型都重新加载，明显变慢。",
    "--gpu-only": "文本编码器/CLIP 也全部常驻显存。显存富余时是最快的，"
                  "显存不够会直接 OOM —— 24G 以下跑视频模型别开。",
    "--highvram": "模型用完留在显存不卸载，反复用同一个模型时省掉重复加载。"
                  "显存必须真够，否则一跑就 OOM。",
    "--lowvram": "文本编码器改跑在 CPU 上，省显存。注意：这个版本开了动态显存时该项不生效，"
                 "勾了可能什么也不变。",
    "--novram": "连主模型都往系统内存挪，只留最小工作集在显存。极慢，"
                "只在显存小到没法跑、或要验证「是不是显存问题」时用。",
    "--reserve-vram": "给系统和其它软件留出 N GB 显存，ComfyUI 不去碰。"
                      "跑视频容易把整机拖死，建议填 1.5~2，别填 0。",
    # ---------- 加速与精度 ----------
    "--bf16-text-enc": "文本编码器权重用 bf16 存，显存比 fp32 省一半，精度损失几乎看不出来。"
                       "40 系推荐开。",
    "--bf16-unet": "扩散主干跑 bf16。省显存、比 fp16 更不容易溢出，"
                   "老卡（20 系以前）不一定支持。",
    "--bf16-vae": "VAE 跑 bf16，省显存。个别模型在 bf16 下解码会偏色，偏色就换回来。",
    "--fp16-text-enc": "文本编码器用 fp16。省显存，但 fp16 数值范围窄，"
                       "长提示词偶发溢出报错时优先改用 bf16。",
    "--fp16-unet": "扩散主干跑 fp16，省显存且多数卡更快；老卡上可能出现黑图/噪声。",
    "--fp16-vae": "VAE 跑 fp16，省显存且解码更快。官方明确提示**可能出黑图**，"
                  "解码黑屏就换回 fp32。",
    "--fp32-vae": "VAE 用全精度解码。最稳、最慢、最费显存，"
                  "出图发灰/色彩崩/黑图时这是第一顺位要试的开关。",
    "--fp8_e4m3fn-unet": "主干权重存成 fp8（e4m3fn）。显存砍到约一半，"
                         "画质有可见下降；40 系以前没有原生 fp8 计算，会走模拟、更慢。",
    "--fp8_e5m2-unet": "fp8 的另一种编码，动态范围大一点、精度低一点。"
                       "e4m3fn 出问题时可换它试，一般人不用动。",
    "--use-flash-attention": "换用 FlashAttention 算注意力，长序列/大分辨率明显快。"
                             "前提是环境里装对了对应的轮子，没装会直接起不来。",
    "--use-pytorch-cross-attention": "用 PyTorch 2.0 自带的注意力实现，不依赖任何第三方轮子。"
                                     "最不容易出事，速度中等 —— 排障时的安全档。",
    "--use-sage-attention": "SageAttention。通常比 FlashAttention 更快，40 系上收益最明显。"
                            "需要单独装好；没装会起不来。",
    "--preview-method": "采样过程中那张缩略图怎么生成：none 不出图、auto 自动挑、"
                        "latent2rgb 最快最糊、taesd 要额外模型但最准。关掉能省一点显存和时间。",
    "--preview-size": "预览图最大边长（像素）。调小省时间，调大看得清，不影响成图质量。",
    # ---------- 预览 / 网络 / 日志 ----------
    "--enable-cors-header": "允许浏览器里其它网站跨域读写这个 ComfyUI 的接口。只有自己搭前端、"
                            "或外部工具要对接时才用，默认必须关着 —— 开着等于你浏览器里"
                            "随便哪个网页都能操作你本机的 ComfyUI。用完就关。",
    "--dont-print-server": "启动时不打印服务器地址那一堆信息，日志更干净。",
    "--log-stdout": "日志改打到 stdout，而不是默认的 stderr。"
                    "有些抓日志的脚本只读 stdout，对接时才需要。",
    "--quick-test-for-ci": "CI 用的快速自检，跑完就退。日常启动别勾。",
    "--verbose": "打开详细日志（可跟 LEVEL 指定级别）。"
                 "起不来、节点报错、想看完整堆栈时勾上 —— 会让日志暴涨，正常运行别开。",
    "--disable-all-custom-nodes": "一个自定义节点都不加载。排障专用："
                                  "怀疑是某个节点把 ComfyUI 搞崩时，勾上能起来说明是节点问题。",
    # ---------- 其它：显存/精度细项 ----------
    "--assert-graph-breaks": "模型编译器遇到图断裂直接失败退出。开发调试用，日常别勾。",
    "--auto-launch": "启动完自动用默认浏览器打开界面。Farm 自己管界面，勾了会多弹一个窗口。",
    "--cache-classic": "退回老式激进缓存策略，节点结果尽量留着。"
                       "新版内存压力缓存出问题时用来对照。",
    "--cache-ram": "内存压力缓存的阈值：第一个数是活跃缓存上限，第二个（可选）是保留阈值。"
                   "不填就用默认（约系统内存 10%，最少 2G 最多 10G）。",
    "--comfy-api-base": "ComfyUI 官方 API 的地址，默认 api.comfy.org。"
                        "走自建反代或内网镜像时才改。",
    "--cpu": "连扩散计算也走 CPU。慢到没法用，只用于没有可用显卡时验证流程。",
    "--cpu-vae": "VAE 解码放 CPU。省显存（解码那一下很吃显存），代价是每次出图多等几秒到几十秒。",
    "--debug-hang": "按 Ctrl-C 时把各线程堆栈打出来，查「卡住不动」用。正常跑不需要。",
    "--default-device": "指定默认计算设备编号，其它卡仍然可见。"
                        "和「只用哪几张卡」不同：那个是把别的卡藏起来。",
    "--default-hashing-function": "判断两个文件是否重复时用的哈希算法，默认 sha256 最稳。"
                                  "换 md5 扫描快很多，但理论上更容易撞。",
    "--deterministic": "尽量用确定性算法，同样的输入尽量出同样的图。"
                       "代价是明显变慢，而且官方也说了不能保证完全可复现。",
    "--directml": "用 torch-directml 后端跑（Windows 上的 A 卡/核显路线）。N 卡别勾。",
    "--disable-api-nodes": "旧写法，等价于 --offline。新配置请直接用 offline。",
    "--disable-assets": "关掉资产系统（模型/图片的索引与后台扫描）。"
                        "能省启动时间和一点内存，代价是界面里的资产库不可用。",
    "--disable-async-offload": "关掉异步权重卸载，退回同步搬运。"
                               "异步卸载引发诡异报错时的对照开关。",
    "--disable-auto-launch": "禁止自动打开浏览器。Farm 里本来就不需要，勾不勾都差不多。",
    "--disable-comfy-compiler": "关掉模型编译器（含它的 CUDA graph 子功能）。"
                                "编译器在某些工作流上反而更慢或报错时用。",
    "--disable-cuda-graphs": "关 CUDA graph。它能减少重复启动开销，"
                             "但在动态 shape / 频繁换分辨率的工作流里容易出问题，出问题就关它。",
    "--disable-dynamic-vram": "关动态显存，改用估算方式决定模型放哪。"
                              "动态显存判断失误（该卸载没卸载、或频繁抖动）时的退路。",
    "--disable-fast-disk": "关掉磁盘直读、并关掉非锁页内存卸载。会覆盖 --fast-disk。",
    "--disable-manager-ui": "只关 ComfyUI-Manager 的界面和接口，"
                            "后台的定时安装任务照旧跑。不想让人乱装节点时用。",
    "--disable-metadata": "出图文件里不写入提示词等元数据。"
                          "发图给别人、不想暴露提示词时勾上；代价是以后没法从图里读回参数。",
    "--disable-nvml-pressure": "读显存压力改用 CUDA 接口而不是 NVML。"
                               "NVML 在某些驱动/虚拟化环境读不到数时才需要。",
    "--disable-partner-nodes": "不加载官方那些需要付费 API 的节点。"
                               "纯本地跑、不想看到付费节点时勾。",
    "--disable-triton-backend": "强制关掉 comfy-kitchen 的 Triton 后端，覆盖开启项。"
                                "Triton 编译报错时用它绕开。",
    "--disable-xformers": "关 xformers。它装了但和当前 torch 不匹配、"
                          "一跑就报错时，勾上能让 ComfyUI 起来。",
    "--disabled-nodes-config": "给一个 YAML 文件路径，里面列要禁用的节点 ID。"
                               "批量屏蔽某几个坏节点，比一个个删省事。",
    "--dont-upcast-attention": "注意力计算不做精度提升。官方说除了调试通常没必要动。",
    "--enable-asset-hashing": "扫描资产时算 blake3 哈希。能让以后的去重、跨机找模型可用，"
                              "代价是启动变慢、大模型目录每次扫描都更久。默认关。",
    "--enable-assets": "打开资产系统（接口 + 数据库同步 + 后台扫描）。默认关，"
                       "要用界面里的资产库/模型索引才需要开。",
    "--enable-compress-response-body": "响应体压缩后再发。走公网/远程访问省流量，"
                                       "本机访问只会多耗一点 CPU。",
    "--enable-dynamic-vram": "在默认没开动态显存的系统上强开。"
                             "它按当前显存压力动态搬模型，通常比手动 lowvram/highvram 更聪明。",
    "--enable-manager": "打开 ComfyUI-Manager 功能（装节点、查缺失节点都靠它）。"
                        "Farm 里一般由节点包机制管，重复开可能两套打架。",
    "--enable-manager-legacy-ui": "Manager 用老版界面，并隐含开启 Manager。",
    "--enable-triton-backend": "开 comfy-kitchen 的 Triton 后端，默认是关的。"
                               "部分算子能更快，但需要能正常编译 Triton。",
    "--fast-disk": "强制走「磁盘直读 + 非锁页内存卸载」。"
                   "NVMe 快盘上可能更快、更省内存；机械盘或网络盘上会更慢。",
    "--feature-flag": "设一个服务端特性开关，写法 KEY=VALUE 或只写 KEY（等于 true）。"
                      "官方没写进界面的实验功能，得知道具体 key 才有意义。",
    "--force-channels-last": "强制张量用 channels-last 内存排布。"
                             "某些卷积实现能提速，也可能和个别节点不兼容。",
    "--force-fp16": "全局强制 fp16。省显存、多数卡更快；老卡上容易出黑图/溢出。",
    "--force-fp32": "全局强制 fp32。最稳最慢最费显存，精度相关的怪问题用它排除。",
    "--force-non-blocking": "所有张量都用非阻塞传输。非 N 卡上可能提速，"
                            "但也可能让某些工作流结果错乱 —— 出怪图先关它。",
    "--force-upcast-attention": "强制注意力升精度算。官方让「如果它修好了黑图请反馈」，"
                                "属于黑图排查手段。",
    "--fp16-intermediates": "节点之间的中间张量用 fp16 传（实验性）。省显存和带宽，"
                            "但精度敏感的工作流可能出偏差。",
    "--fp32-text-enc": "文本编码器用 fp32，最准最费显存。提示词效果不对劲时用来排除精度问题。",
    "--fp32-unet": "扩散主干跑 fp32，最稳最慢最费显存。基本只用于精度排障。",
    "--fp64-unet": "主干跑 fp64，显存直接翻倍、速度崩掉。实际没人用，纯调试项。",
    "--fp8_e4m3fn-text-enc": "文本编码器权重存 fp8（e4m3fn），最省显存，提示词理解可能变粗糙。",
    "--fp8_e5m2-text-enc": "文本编码器 fp8 的另一种编码，动态范围大、精度更低。",
    "--fp8_e8m0fnu-unet": "fp8 的 e8m0fnu 变体，很新的格式，老卡/老 torch 可能不认。",
    "--front-end-root": "指定本地某个目录当前端，覆盖版本下载。改界面源码调试时用。",
    "--front-end-version": "指定前端版本，形如 owner/repo@版本，"
                           "启动时要联网去 GitHub 下 —— 断网环境下会起不来。",
    "--high-ram": "内存充裕时优先把模型留在内存、少走页面文件。"
                  "大内存机器上略微更顺；内存小反而更卡。",
    "--list-feature-flags": "把可用的特性开关清单打出来然后退出，不开服务。查 key 用。",
    "--max-upload-size": "单个上传文件的大小上限（MB）。传大模型/大视频被拦时调大。",
    "--mmap-torch-files": "ckpt/pt 格式也用 mmap 加载，省内存、加载更快。",
    "--models-directory": "模型根目录。Farm 已经按环境指向自己的目录，这里改会打架。",
    "--multi-user": "开启按用户隔离存储（每人自己的 workflows/output）。单机自用不需要。",
    "--offline": "加严格的 CSP 头，禁止前端联网，同时关掉付费 API 节点。"
                 "纯离线跑、防止界面偷偷外联时用。",
    "--oneapi-device-selector": "选 oneAPI（Intel 卡）设备。没有 Intel 计算卡就别动。",
    "--previews-directory": "资产预览图存哪个目录。",
    "--supports-fp8-compute": "让 ComfyUI 假装设备支持 fp8 计算。"
                              "本来不支持 fp8 的卡硬开，速度可能更慢甚至算错。",
    "--tls-certfile": "HTTPS 证书文件路径。必须和私钥一起给，只给一个起不来。",
    "--tls-keyfile": "HTTPS 私钥文件路径，和证书配对使用。",
    "--use-ck-attention": "用 Comfy Kitchen 的注意力实现。需要对应的后端支持。",
    "--use-quad-cross-attention": "sub-quadratic 交叉注意力，长序列省显存。"
                                  "装了 xformers 时该项被忽略。",
    "--use-split-cross-attention": "split 交叉注意力，老牌的省显存方案。"
                                   "装了 xformers 时该项被忽略。",
    "--vram-headroom": "让动态显存在默认余量之外再多留 N GB 空着不碰（连别的程序占的也算）。"
                       "和「给系统留多少显存」类似，这个是给动态显存算法看的。",
    "--whitelist-custom-nodes": "配合「一个自定义节点都不加载」用："
                                "只有这里列出的节点目录会被加载。",
    "--windows-standalone-build": "Windows 独立版的一堆便利默认值（自动开浏览器、开资产系统）。"
                                  "Farm 里用不上，勾了会多弹浏览器。",
    "--fast": "打开 fp8 快速矩阵运算。默认策略就够用；想细调可在后面跟一个："
              "fp16_accumulation / fp8_matrix_mult / cublas_ops / autotune。"
              "快多少取决于策略和显卡，画质会有可见下降 —— 逐帧抠细节的活儿别开。",

    # ---------- Farm 接管项：说明为什么不能在这里改 ----------
    "--port": "端口由 Farm 按环境自动分配（避免和环境打架），在这里填会被覆盖。",
    "--listen": "监听地址由 Farm 管，默认只对本机开放（127.0.0.1）。填 0.0.0.0 等于让"
                "整个局域网都能访问 —— Farm 不从这里放行，别手填。",
    "--base-directory": "基础目录由 Farm 指向该环境自己的 profile，手动改会让模型/输出错位。",
    "--input-directory": "输入目录由 Farm 指向该环境自己的 input，手动改会让上传的素材找不到。",
    "--output-directory": "输出目录由 Farm 指向该环境自己的 output，手动改会让出图跑到别处。",
    "--temp-directory": "临时目录由 Farm 管，手动改会和「清临时文件」功能错位。",
    "--user-directory": "用户目录由 Farm 指向该环境自己的 user（工作流就存在这里）。",
    "--database-url": "数据库由 Farm 管，每环境一份，手动改会让环境之间串数据。",
    "--extra-model-paths-config": "模型路径表由 Farm 按共享池生成，手动改会被下次物化覆盖。",
}