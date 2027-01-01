# 云台书屋 · 电子书阅读、管理与合成

一个仓库、一个对外端口（默认 **8111**），包含抓取清洗工作台、阅读器、书籍管理与可选 TTS。推荐 Mac 运行书屋，Windows RTX 5070 Ti 运行 GPU 合成；两台机器用不同数据目录，经 HTTP 同步，不共写数据库。

## 1. 总览：业务流、运行边界与入口

```mermaid
flowchart TD
    A["抓取或上传 TXT"] --> B["工作台：清洗、拆章、繁简转换"]
    IP["Batch 上传 TXT（IP上传）"] --> B
    B --> C["阅读库：推送定稿 / 本机共享"]
    B --> D["批量合成登记"]
    C --> E{"朗读当前句已有语料？"}
    E -->|正式或可用本地音频| F["直接播放"]
    E -->|在线 AI 缺语料| G["提交最多 32 句预合成"]
    G --> H{"本机 / 远程朗读服务"}
    D --> H
    H --> I["统一分句和内容指纹"]
    I --> J{"共享池中同配置可复用？"}
    J -->|是| K["引用压缩资产"]
    J -->|否| L["模型推理 → 质检"]
    L -->|合格| K
    L -->|不合格| M["记录书、章、句和原因 / 人工处理"]
    K --> N["单句持久断点 → 完整块索引"]
    N --> F
    M --> O["勾选重试，或预览确认删除生成新修订"]
    O --> C
```

**运行边界**：允许的客户端只连接书屋公共端口。书屋的 `AdminServer` 检查客户端访问范围，将合成请求代理给本机回环 worker（内部动态端口），或由阅读页连接用户配置的远程合成服务。不需要额外对外开放 worker 端口。Windows 脚本默认本机 TTS 和快速模式开启；macOS/Linux 脚本默认只启书屋，合成另选。

| 用户要做什么 | 入口 | 规则详情 |
|---|---|---|
| 阅读、听书、书签、改句、改章节 | [阅读](http://127.0.0.1:8111/reader) | [阅读与迁移](docs/reader.md) |
| 导入导出、音色/语料同步、朗读服务、本机合成 | [管理](http://127.0.0.1:8111/manage) | [阅读库](docs/reader.md)、[本机旧语料 Update](docs/local-reader-pool-migration.md)、[局域网大包同步](docs/pool-transfer-v2.md) |
| 抓取、上传 TXT、清洗、替换、分句预测、推送定稿 | [电子书工作台](http://127.0.0.1:8111/#library) | [工作台](docs/crawler.md)、[替换历史](docs/replacement-history.md) |
| 选服务、进入批量合成/语料管理/朗读台/音色工坊 | [语料合成](http://127.0.0.1:8111/#synthesis)、[Batch](http://127.0.0.1:8111/tts/batch) | [语料与质检](docs/narration.md)、[性能](docs/tts-performance.md) |
| 配音工作室（本机实验版） | 语料合成 → 配音工作室，录音建包、同稿盲听、逐句配音、全稿试听与视频稿成片 | [进度与试用](docs/进度说明.md) · [实施方案](docs/voice-production.md) · [管道与复用](docs/voice-pipeline.md) · [现有实现改进](docs/voice-improvements.md) |
| 数据结构、消费端协议 | [数据模型](docs/data-model.md)、[统一书籍权威与动态 ID](docs/canonical-books.md) | [Readify 接入](docs/readify-tts.md) |

### 1.1 身份、分句及持久化决策

- **先判断正文而非文件名**。整书 `book_md5` 是按章节顺序拼接的原文句子（句间 LF、章间两个 LF）UTF-8 MD5；`text_md5` 是解码全文统一换行、去首尾空白后的 MD5；`file_md5` 是原文件字节。三个值不是同一个概念。作品 UUID 用于关联同作品修订，语料 key 还包含音色、引擎、采样、语速、标注等真实合成条件。
- **后台优先**。切分硬上限默认 160 字符，尽量贴自然标点与闭引号，无法找到合法停顿必须强制切分；不擅自修复正文，TTS 文本归一化不是原文改写。浏览器保留兼容切分实现，必须与后端规则同步测试。
- **共享池优先**。检索当前断点、同配置共享池的已有压缩句段/变体及可用旧索引，剩余才推理；新流程质检合格片段直接压缩写入 SQLite，持久化后才算进度，不再生成新的 raw PCM `.part`。旧断点兼容读取，旧 Ogg 不因迁移自动重编码或删除。原文件、索引、压缩资产、逻辑引用大小并非相同指标。
- **失败不停止整项任务**。单句质检耗尽则记录定位信息，其他句继续；未齐的块不得假报完成。Batch 失败清单支持勾选定向重试及显式删除预览；删除生成新修订，原版保留。本机引用更新失败保留待同步事务，重试同一事务不重复删除。
- **阅读端**：正式语料/已持久缓存优先；冷缺失当前句时最多 32 句一个窗口，等待全部终态后播当前句，后续按半窗滚动；有现成语料的当前句无需等待缺失后续。跳章、停播、切换音色/服务取消旧会话；失败句走兼容兜底。不把后台完成标成正在播放。

### 1.2 代码责任定位（行号为当前版本定位提示，函数名优先）

| 责任 | 路径、函数或接口 |
|---|---|
| 启动、局域网权限、同端口路由 | [app.py](app.py#L107) `main`；[server.py](ebook_crawler/server.py#L198) `AdminHandler.do_GET/do_POST`；[worker.py](reader_app/worker.py#L15) `LocalSpeech` |
| TXT 统一入库、IP 标签 | [service.py](ebook_crawler/service.py#L4896) `LibraryService.import_txt_book`；[server.py](ebook_crawler/server.py#L362) `_import_tts_txt_via_workbench`，POST `/api/v1/reader/import` |
| 书/章/句身份、分句 | [bookid.py](reader_app/bookid.py#L70) `book_md5_from_chapter_texts / parse_book / split_sentences`；[identity.py](synthesis/src/novel_tts/services/identity.py#L36)；[segment.py](synthesis/src/novel_tts/frontend/segment.py#L245) `split_text_to_segments` 与 [sentence-splitter.js](synthesis/web/sentence-splitter.js) |
| 推理、断点、压缩池 | [synth.py](synthesis/src/novel_tts/services/synth.py#L85) `_check_engine_texts / _generate_isolated`；[library.py](synthesis/src/novel_tts/services/library.py)；[asset_pool.py](synthesis/src/novel_tts/services/asset_pool.py#L322) `checkpoint_put / checkpoint_compose / publish` |
| 阅读批窗口 | [ds2V2.html](reader_app/ds2V2.html#L4030) `getPrefetchedAudio / playIndexed / playLiveAi`；[speech.py](synthesis/src/novel_tts/api/speech.py#L580) POST/GET/DELETE `/api/v1/tts/prefetch`；[live_prefetch.py](synthesis/src/novel_tts/services/live_prefetch.py#L47) `LivePrefetch` |
| 失败选择、修订引用 | [reader.py](synthesis/src/novel_tts/api/reader.py#L267) `/batch/failures` 查询、retry、delete/preview、delete/sync；[local_revision.py](ebook_crawler/local_revision.py#L114) `commit` |
| 替换历史、书签 | [replacement-history.md](docs/replacement-history.md)；[ds2V2.html](reader_app/ds2V2.html#L8243) `hydrateBookmarks` |
| 性能和显存 | [performance.py](synthesis/src/novel_tts/engines/performance.py)；[graph_tiers.py](synthesis/src/novel_tts/engines/graph_tiers.py#L10) `select_capacity`；[vram_budget.py](synthesis/src/novel_tts/engines/vram_budget.py#L7) `reserve_percent / reserve_bytes` |

## 2. 启动路径选择及操作约束

| 场景 | 建议命令 | 默认行为 |
|---|---|---|
| Mac 只阅读/抓取，连接 Windows 合成 | `./start.sh --open` | 后台，不启动模型；默认允许可信局域网页面 |
| Mac 仅本机 | `./start.sh --host 127.0.0.1 --open` | 仅回环；也可以用 `--no-lan` 保留局域网合成 API |
| Apple Silicon 本机 MLX / mock | `./start.sh --tts --open` | 需另装依赖；详见 [macOS](README_MAC.md) |
| Windows GPU 服务 | `.\start.bat --detach` | TTS/fast 开启，默认所有网卡监听但局域网仅合成 API |
| Windows 只书屋 | `.\start.bat --no-tts` | 不自动启合成 |
| Windows 允许远端开全部页面 | `.\start.bat --lan --detach` | 可信局域网才允许 |
| Windows 一键重启 | `.\restart.bat` | 无需参数，默认在新窗口启动并向局域网开放全部页面 |

Windows 停止和重启时，stop.ps1 的 Stop-ServiceProcess 只结束识别出的书屋和合成服务进程，不连带关闭由书屋启动的浏览器。

双击 [restart.bat](restart.bat) 前请等待运行中的任务完成。脚本不接受命令行参数，传参时会在停服前退出。无参数运行时先调用 [stop.bat](stop.bat)，停止失败则中止，停止成功或未发现服务时调用 `start.bat --lan --detach`。**页面没有登录鉴权，仅在可信局域网使用。** 如需其他启动配置，请单独运行 `stop.bat`，再用 `start.bat` 指定参数。

两端需要 Python 3.10+，从项目根目录执行。停止 Windows 用 Ctrl+C 或 `.\stop.bat`，Mac/Linux 用 `./stop.sh`。**Mac 重跑 start.sh 会先停止本项目旧实例**，先等待运行任务完成；代理不得为测试执行真实重启。强制关闭并禁止本机合成的管理页开关优先于启动参数，解除后仍需手动启动。旧默认端口 8787 在启动时自动迁为 8111，旧 `services.json` 备份为 `services.json.bak`；也可手动维护服务地址。

无登录鉴权，禁止直接映射到公网。实际 Windows 地址通过系统网络配置确认，Mac 管理 → 朗读服务填 `http://<Windows IP>:8111`，测试连接再设默认；Mac 上的 localhost 是 Mac 而非 Windows。脚本不自动开放防火墙。

### 向远程朗读服务同步电子书

在「书籍管理 → 朗读服务」找到目标服务，点击「同步本地电子书」，搜索并勾选本地书架中的书，再点击「开始同步」。筛选时会保留已勾选的书。同步完成后，失败的书仍会勾选，方便重试。

两端都需要更新代码。远端由 `synthesis/src/novel_tts/api/reader.py` 提供 `GET` 和 `POST /api/v1/reader/ebook-sync/{digest}`。本地先按正文指纹查重，远端缺书时才发送 TXT（单本上限 60 MB）、书名和作品编号。远端校验正文后导入。同名不同正文可以分别保留。查重失败时不会上传。此操作不传输朗读语料，也不会启动合成。

## 3. Windows GPU 环境与启动

### Windows 5070 Ti 首次迁移

1. 先备份旧合成项目的 `data`。若要使用同一个 8111 端口，等旧任务完成再正常停止旧服务。升级时保留原 Python 环境。
2. 把原项目的 **`data\models` 整个文件夹复制到合并项目的 `data\synthesis\models`**。保留全部子目录、分词器和权重。只复制模型可以使用预置音色，但旧音色 ID、历史语料和服务身份也需要迁移时，建议首次启动前把旧 `data` 的内容完整复制到空的 `data\synthesis`。勿覆盖已有书库。若原索引记录了绝对路径，迁移后需检查书目和音频路径。
3. 在同一台 Windows 电脑上，将原来的 `F:\code\TrainModel\.venv` 完整复制为 `F:\code\download_e_book\.venv`。已有环境请先备份，避免混合两个环境的包。保留原环境和基础 Python。虚拟环境复制后可能仍引用旧路径，尤其是激活脚本和 pip.exe。无需激活，安装依赖时用 `.\.venv\Scripts\python.exe -m pip`。
4. 新开 PowerShell，在项目根目录检查解释器、CUDA 和合成依赖。通过后再启动。FFmpeg 可放在 PATH 中或通过 `NOVEL_TTS_FFMPEG` 指定。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\start.bat --check
.\start.bat --lan --detach  
```

`start.bat` 启动合成时（默认开启，或用 `--tts`、`--check`）会按 [env.ps1](scripts/env.ps1) 的规则设置合成数据目录、缓存目录、解释器和 FFmpeg；快速模式默认开启（`--no-fast` 关闭）并启用其缓存、TMP 与 GPU 配置，`--check` 也使用该配置。手动配置当前窗口仍可执行 `. .\scripts\env.ps1`。环境变量只在当前窗口和子进程内生效。检查会导入依赖、检查 CUDA、模型文件和 FFmpeg，不加载权重。模型目录应包含以下子目录，至少备齐所用类型。

| 模型目录 | 用途 |
|---|---|
| `qwen3tts-0.6b-custom` | 预置音色 |
| `qwen3tts-0.6b-base` | 参考音频与克隆音色 |

不想重复复制大文件时，可单独设置 `NOVEL_TTS_QWEN_CUSTOM_MODEL` 和 `NOVEL_TTS_QWEN_MODEL` 指向旧模型的两个绝对目录。要沿用原合成数据根目录可设置 `EBOOK_TTS_DATA_DIR`，先备份且确保没有其他进程写入。不要将其指向合并项目的书屋数据根目录。

遇到 TorchInductor 报 `WinError 5` 时，快速模式会先创建编译缓存目录，再用合成 Python 检查文件写权限。探测失败时继续实际导入 PyTorch，以实际报错为准。项目缓存不可写时尝试项目根目录下的 `.cache\tts-gpu`。Windows 跳过 C 盘编译缓存路径。也可先运行 `$env:EBOOK_TTS_GPU_CACHE = 'F:\tts-cache'` 指定可写目录，再运行 `.\start.bat --check` 或 `.\start.bat`。此设置不改变模型、音色和书库路径。

### Windows 启动参数

Windows 只保留 [start.bat](start.bat) 一个启动脚本。不带参数默认同时启动书屋和启用 GPU 优化配置的本机合成，二者共用 8111；`--no-tts` 只启动书屋；`--no-fast` 关闭快速配置。默认监听 `0.0.0.0`，局域网设备只能访问合成 API；`--lan` 才允许局域网访问书屋全部页面。本机合成需要按迁移步骤准备的 `.venv`（含合成依赖）；`--fast`、快速模式和 `--check` 会直接检查现有 `.venv`，`--no-tts` 这种普通书屋启动会在首次运行时创建基础环境。快速模式默认启用 CUDA Graph、模型预热、合成期间暂停自动垃圾回收和流式批量合成。batch 是批量推理上限，实际每批大小由待处理片段数决定。

下表中的环境变量默认开启，启动合成服务前设为 `0` 可分别关闭。对比性能时建议固定文本、音色和批大小，并排除预热和缓存命中。

| 环境变量 | 设为 0 的效果 |
|---|---|
| `NOVEL_TTS_DURATION_SORT` | 从按标点、英文词长和汉字估算时长排序切回按字数排序 |
| `NOVEL_TTS_INCREMENTAL_PENALTY` | 从增量标记已生成 token 切回按完整历史计算重复惩罚 |
| `NOVEL_TTS_ADAPTIVE_EOS` | 关闭批末加密检查，恢复每 8 帧检查一次。开启时，至少 75% 的句子结束后每 2 帧检查一次 |
| `NOVEL_TTS_SHORT_KV` | 关闭 Talker 短序列图，全程使用完整 KV 长度。开启时根据活跃槽位最大物理位置选择已捕获的 256/512/768/1024 档或完整图。档位共用 KV 缓存，补位后允许降档，预算不足时回退 |
| `NOVEL_TTS_FULL_SUB` | 关闭 SubTalker 整帧图，恢复逐步执行。开启后，手动 CUDA Graph 多条批次可合并子模型预填充、15 次采样与嵌入组装。每种批大小保留一套采样参数，参数不匹配或预算不足时沿用单步路径 |
| `NOVEL_TTS_CODEC_TRIM` | 恢复解码所有图补位条目。默认跳过只含补位的尾部解码组，真实句子所在的最后一组完整保留，避免改变卷积的批形状。满批不受影响 |
| `NOVEL_TTS_GRAPH_METRICS` | 关闭 Graph 帧数统计和 CUDA Event 耗时抽样，保留批次 RTF |

下面三个开关在引擎自身默认关闭；**Windows 快速启动脚本**会默认启用 `NOVEL_TTS_REAL_EOS=1` 和 `NOVEL_TTS_CONTINUOUS=1`（用户已配置值优先），`NOVEL_TTS_CODEC_SORT` 仍默认关闭。可在本机面板单独切换，重启从环境恢复。它们可能改变解码小批形状、调度与浮点计算，固定种子不承诺波形逐点相同。

- `NOVEL_TTS_CODEC_SORT` 按实际音频码帧数从长到短分组，只有在解码组数不增加且补齐后的总帧数减少时采用，输出恢复原序。
- `NOVEL_TTS_REAL_EOS` 仅等待真实句子的结束标记，填充占位还未结束时也可提前结束推理。
- `NOVEL_TTS_CONTINUOUS` 开启连续补位，是否走实际 Graph 路径仍取决于输入、已捕获容量、显存与配置；看面板准入、实际补位、回退与 cap 计数，不能根据开关直接认定已执行。

性能面板最近 32 批窗口可能包含其他任务和重试；批次 RTF=调用耗时/实际输出音频秒数，任务 RTF=端到端耗时/本任务新合成音频秒数，不是同一口径。有效帧为真实槽位在 EOS 前的帧数/总计算帧数，KV 效率是另一指标。SubTalker 整帧统计包含采样等操作；百分比分布是估算，绝对 CUDA Event 毫秒是抽样值，核对样本覆盖。稳定性重试、显存回退按进程累计。音频解码阶段跳过条数不含混合组保留的补位。本机面板参数可写，局域网远端只读；切换清空最近批次内存统计，保留已捕获 Graph 到进程退出，避免在线销毁。



`start.bat` 和 `stop.bat` 本身保持纯 ASCII，避免 `cmd.exe` 解析含中文的 UTF-8 批处理时错位；`start.bat` 的中文提示和帮助分别放在 [start_messages.txt](scripts/start_messages.txt) 与 [start_help.txt](scripts/start_help.txt)。修改启动文案时请改这些文件，不要把中文写回 `.bat`。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--tts` | 开启 | 同时启动本机合成（默认已开启） |
| `--no-tts` | 关闭 | 启动时不自动启动本机合成，只启动书屋；仍可在管理页手动开启 |
| `--fast` | 开启 | 使用 GPU 优化配置启动本机合成，隐含 `--tts` |
| `--no-fast` | — | 关闭 GPU 快速配置，仍按普通配置启动本机合成 |
| `--lan` | 关闭 | 允许局域网访问书屋全部页面；不加时局域网只能访问合成 API |
| `--batch-size` | 32 | 快速模式批量上限 1–48 或 `auto`，显存不足可降至 16，隐含 `--fast` |
| `--graph-frames` | 40000 | 快速模式 CUDA Graph 帧预算 1–200000，显存不足可试 24000，隐含 `--fast` |
| `--host`、`--port` | 0.0.0.0、8111 | Windows 书屋监听地址和端口；`--host 127.0.0.1` 可限制为仅本机 |
| `--open`、`--no-open` | 打开浏览器 | Windows 批处理默认打开浏览器 |
| `--check` | 关闭 | 用快速配置仅检查本机合成环境，不启动服务 |
| `--detach` | 关闭 | 另开窗口启动，当前窗口立即返回，仍通过书屋管理本机合成 |
| `--help` | — | 显示全部参数和示例 |

```powershell
.\start.bat
.\start.bat --no-tts
.\start.bat --fast --lan --batch-size 32
.\start.bat --fast --lan --batch-size 16 --graph-frames 24000 --detach
.\start.bat --check
```

合成服务不再单独监听端口，`--tts-port` 已移除；系统信息、合成 API 和 `/tts/` 页面都跟随书屋的 `--port`（默认 8111）。以上命令按需选择。默认已经监听所有网卡，但局域网只开放合成 API（同样没有登录鉴权）；`--lan` 会开放书屋全部页面，请仅在可信局域网使用。脚本不自动放行防火墙。只向所需设备开放书屋端口（默认 8111）。Windows 默认已启用快速配置；如需以普通合成配置启动，使用 `--no-fast`。后台强制禁用优先于启动参数。停止时运行 `.\stop.bat`；若书屋换过端口，可用 `.\stop.bat --port 8123`。

### Windows 批大小离线寻优

本机合成服务停止后，在项目根目录运行以下命令。第一条命令只测量，不会停止服务或修改启动配置。第二条在启动时读取推荐值。

```powershell
.\.venv\Scripts\python.exe -B scripts\tune_tts_batch.py
.\start.bat --batch-size auto
```

- 默认测试 16、24、32、40、48。每档独立进程，使用本机 0.6B CustomVoice 模型和 Vivian 音色。预热后用种子 42、43 各合成同样的 96 条短句，包含不足一批的尾批。计时包含合成和音频质检，不含加载、预热、编码和写盘。
- 排除质检异常、图回退、显存降级及估算显存余量不足 1 GiB 的档位。余量按启动时空闲显存减去 PyTorch 峰值预留估算。总耗时不超过最快合格档 103% 时优先选较小批次。面板的有效帧为两轮占比的平均值。
- 报告保存在系统临时目录的 `qwen-batch-*/report.json`。启动脚本在重定向临时目录前记录原位置。使用默认 40000 帧预算时，读取最近 30 天内同型号、相近显存容量的最新报告。报告缺失时 `auto` 按显存选档。临时目录被清理后可重新测量。
- 在批量合成页展开「批大小寻优」查看实测表。固定数字始终优先，例如 `--batch-size 32`。运行中不销毁和重建图。长句、克隆音色或其他显存负载下的表现可能不同。

**启动验收**　Windows 使用 `--fast` 启动后打开 [系统信息](http://127.0.0.1:8111/api/v1/system/info)，检查 `default_engine` 为 `qwen3tts`、`batch_size` 与所选档位一致（默认 32），再试听一句。Mac 打开 [远程健康检查](http://192.168.0.120:8111/healthz)。若合成接口没有响应，检查强制禁用、书屋端口占用与 `data/synthesis/worker.log`。健康检查成功只表示服务可以访问。

### 通用启动选项

| 选项 | 含义 |
|---|---|
| `--host`、`--port` | 书屋监听地址和端口，默认 0.0.0.0 和 8111；`--host 127.0.0.1` 仅本机 |
| `--lan` | 开放局域网全部页面；Windows 默认关闭，macOS/Linux 脚本默认开启，后者用 `--no-lan` 限为合成 API |
| `--open` | 打开浏览器，Windows 批处理已默认开启 |
| `--foreground` | 仅限 start.sh，前台运行 |
| `--tts` | 同时启动本机合成；Windows 默认已开启（用 `--no-tts` 关闭），Mac 需显式指定 `./start.sh --tts` |
| `EBOOK_DATA_DIR` | 书屋数据根目录，默认仓库下的 data |
| `EBOOK_TTS_LOCAL_HOST`、`EBOOK_TTS_LOCAL_PORT` | 兼容旧配置；合并运行时本机合成始终跟随书屋端口，默认 8111，一般无需设置 |
| `EBOOK_TTS_PYTHON` | Windows 优先使用项目根目录的 `.venv\Scripts\python.exe`，仅当该文件不存在时使用显式指定的合成解释器。Mac 可用此变量指定独立合成环境。 |

单独运行 `python -m novel_tts serve` 时，合成服务也默认监听 8111。通过 Windows 启动脚本合并运行时，书屋和合成对外仍只使用书屋端口，不需要再配置或放行第二个端口。

## 4. 书籍操作与合成入口

### 合成前检查单字片段

1. 在清洗工作区打开「设置 → 分句预测」，多选书籍，输入最少和最多字数。设为 1～1 可检查单字。统计包含上下限，按合成文本中的汉字、字母和数字计数，标点不计。每本按字数分组，每组按阅读顺序展示全部匹配，附同章前后各最多 5 个字符。
2. 在「设置 → 替换」中先查找，再按书确认。文字模式可把 `『色』` 替换为 `色`。正则模式查找 `『([^\r\n])』`，替换为 `\1`，可保留中间的字。替换框留空会删除整个匹配。先核对样例，以免误改真正的对白。
3. 替换只更新清洗书库的原文章节正文。写入前自动备份到 `backups/preprocess/`，查找后原文变化会要求重新查找。已翻译的简体版会失效，需要重新转换。已推送的版本、语料和音频保持原样，更新时请重新推送定稿。
4. 批量合成页选书、选章节后点击「语句预切分」，按同样的字数区间检查所选范围，包含已合成章节。预览使用新切分规则，已有旧版断点的块续跑时保留旧切分，以便复用片段。

### 本机共享书籍

清洗工作区、阅读库和批量合成页的已收录列表均可展开「本机共享书籍」。仅本机回环访问可用，开启局域网页面也不会开放共享接口。分句预测可直接勾选共享书籍。要编辑正文，请先加入清洗书库，按原有 TXT 上传设置处理。加入合成书库会登记并选中，按原有内容指纹复用。来源和目标各自保留版本，修改不自动回写。

## 5. 数据与测试保护

| 目录 | 内容/保护原则 |
|---|---|
| `data/library.sqlite3`、`data/books/` | 清洗采集真实书库 |
| `data/reader/` | 阅读正文、`reading.sqlite3`、书签及音频，整体备份 |
| `data/synthesis/` | 模型、音色、共享句段池、索引、历史/任务状态 |
| `data/speech/` | 单句音频 |
| `run/`、`logs/`、`.venv/` | 正在运行的 PID/状态、日志、依赖；禁止作为测试垃圾清除 |

完整保护规则以 [AGENTS.md](AGENTS.md) 为准。只允许测试使用自己创建的系统临时目录（TemporaryDirectory/临时 EBOOK_DATA_DIR），随机高端口，不触碰实际书库和运行实例。清理前确认解析后的绝对路径；严禁项目根目录递归清理、重建真实库、覆盖运行 PID。任何真实数据迁移先备份或验证副本。经用户明确批准的生产重启/迁移和单句删除是独立的业务操作，不是测试清理。

```bash
python -m unittest discover -s tests -t . -v
```

Mac 与 Windows 通过 Git 同步代码/文档，不同步运行中的 SQLite 数据库或共写同目录。整机迁移前正常停止并备份完整数据目录。导入按全文去重，选书导出支持 TXT、含正文的元数据 ZIP、含音频的完整 ZIP；修订版跨服务传递优先单本元数据 ZIP。

## 6. 验收与规范性排错

1. **页打不开/端口不通**：先看书屋 `/api/health`、监听地址和 `logs/server.log`。默认 Windows 局域网页面 403 是预期权限；Mac 脚本默认开，`--no-lan` 才禁。不要为排错清空目录。
2. **合成健康/模型**：`/healthz`、`/api/v1/system/info` 核对真正引擎、batch上限与服务地址；看 `data/synthesis/worker.log`、强制禁用状态、模型路径、CUDA/FFmpeg环境。`healthz` 成功不是质量保证。跨机检查端口/防火墙及实际 IP。
3. **书 MD5 不同/断点未复用**：比对是否同一指定版本、书/章/文本/文件指纹、服务器端切分与音色配置，不凭前8位作唯一身份判断。工作台替换会产生新正文，未推送修订前旧语料保持不变。按 [语料规则](docs/narration.md) 查看索引与缓存拒绝原因。
4. **批合成卡住或显存高**：Batch 性能面板只在展开可见时低频刷新（性能4秒、池30秒）；看实时 producer/writer 阶段、有效槽位/有效 KV 两个维度、档位回退、EOS cap、实际 CUDA Event ms 与估算墙时比例、编解码/提交队列吞吐及背压。GPU Busy 不等于 SM Active，显存控制器忙不等于实际 DRAM 带宽；缺计数器显示不可用，进一步用离线 profiler 验证。默认 CUDA 显存保留 15%（可配），batch 32 是上限而非保证每次32；基于实际 prompt、预测帧/预算和剩余显存防止超载，不把所有长句简单砍成极小批。详见 [性能优化](docs/tts-performance.md) 和 [离线寻优](#windows-批大小离线寻优)。
5. **质检/阅读中断**：先查失败清单的书、章节、句序、错误与尝试次数，按选择重试；确认确需修改原文才预览删除。读取语料失败、共享池积压、模型报错分别排查，不把未完成的块标记成功。
6. **书签和替换纠错**：核对同作品/修订及本机同步状态，按 [阅读](docs/reader.md) 和 [替换历史](docs/replacement-history.md) 操作，禁止清库来修复个别记录。

## 7. 已实现和待验证

当前代码含统一 TXT 导入、160 硬切分、共享池直接压缩断点、可重复句变体/复用、批量失败选择与同步、混长连续补位及多档共享 KV、冷书整窗预合成、书签及替换历史等实现。具体功能的自动化/实机证据和触发阈值以专题文档为准；**代码存在不等于所有音色、设备、语速、混长场景均实测稳定**。Mac 的 MLX/mock 是可选路线，不能引用 Windows CUDA 数据作为 Mac 结果。长时并发、跨平台音质/缓存迁移及新的性能调度应在隔离库与合理显存余量下验证后推广。

开发与新 Agent 先读 [AGENTS.md](AGENTS.md)，再根据第1节导航进入具体专题。运行前先核对当前代码、配置与数据归属，后续更改应同步专题中的流程图、判定条件、测试与未验证边界。OpenCC 词典见 [来源与许可](ebook_crawler/opencc_data/README.md)。
