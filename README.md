# 云台书屋 · 电子书阅读、管理与合成

一个仓库，书屋与可选的 Qwen3-TTS 合成服务共用 **8111** 端口：书屋负责阅读、书库和采集清洗，合成接口与合成工具也通过同一端口提供。推荐在 Mac 运行书屋，在 Windows RTX 5070 Ti 上运行带合成服务的书屋。两台机器各用自己的数据目录，通过 HTTP 同步。

| 首页入口 | 用途 |
|---|---|
| [书籍阅读](http://127.0.0.1:8111/reader) | 阅读、听书、书签、改句与修改卷章标题 |
| [书籍管理](http://127.0.0.1:8111/manage) | 导入导出、音色和语料同步、朗读服务、本机合成开关 |
| [抓取与清洗](http://127.0.0.1:8111/#library) | 下载或上传 TXT、清洗、繁简转换、调整章节，完成后推送到阅读库 |
| [语料合成](http://127.0.0.1:8111/#synthesis) | 选择本机或远程服务，进入批量合成、语料管理、朗读台、音色工坊和读音训练场 |

## Mac 或普通 Windows 书屋

**Mac 用户请看 [macOS 启动说明](README_MAC.md)**。macOS / Linux 上重复运行 `start.sh` 会先调用 `stop.sh` 停止本项目各端口的书屋实例及托管的本机合成服务，再按本次参数启动。请先等运行中的任务完成。

需要 Python 3.10 或更高版本。以下命令均从仓库根目录运行。启动脚本首次运行会准备书屋的 Python 环境。macOS/Linux 默认不启动合成进程；Windows 默认启动本机合成（普通配置），可用 `.\start.bat --no-tts` 关闭。两个启动脚本默认监听所有网卡，但局域网设备只能访问合成 API；加 `--lan` 后局域网设备才可以访问书屋的全部页面。

| 系统 | 启动 | 停止 |
|---|---|---|
| macOS / Linux | `./start.sh --open` | `./stop.sh` |
| Windows | `.\start.bat` | 窗口内 Ctrl+C，或另开窗口运行 `.\stop.bat` |

Windows 只有一个启动脚本 `start.bat`，默认同时启动书屋和本机合成，二者共用 **8111**，并默认启用 `--fast` 的 GPU 合成配置；`--no-tts` 只启动书屋，`--no-fast` 关闭快速配置。完整参数见 `.\start.bat --help` 和下方「Windows 启动参数」。`stop.bat` 是唯一的停止入口，内部调用 `stop.ps1` 查找并停止书屋以及它启动的本机合成服务。

升级后，已有朗读服务地址中的旧默认端口 `8787` 会在启动时自动改为 `8111`，原 `services.json` 会备份为 `services.json.bak`；也可以在「书籍管理 → 朗读服务」中手动修改。

打开 [首页](http://127.0.0.1:8111/)。Windows 直接启动后（默认局域网只开放合成 API；如还要访问 Windows 上的书屋页面，再加 `--lan`），Mac 在「书籍管理 → 朗读服务」添加 `http://192.168.0.120:8111`，测试连接并设为默认。若 Windows 地址变化，请更新此地址。在 Mac 的「本机合成」勾选「强制关闭并禁止启动」可阻止误启动，包括启动参数 `--tts`。解除禁用后仍需手动启动。

Mac 也可以使用本机语音合成：Apple Silicon 机型可尝试 MLX，8GB 的 M1 Air 默认使用 4bit 量化模型；也可用 mock 验证流程或连接 Windows 朗读服务，安装与启动方式见 [macOS 启动说明](README_MAC.md)。

### 向远程朗读服务同步电子书

在「书籍管理 → 朗读服务」找到目标服务，点击「同步本地电子书」，搜索并勾选本地书架中的书，再点击「开始同步」。筛选时会保留已勾选的书。同步完成后，失败的书仍会勾选，方便重试。

两端都需要更新代码。远端由 `synthesis/src/novel_tts/api/reader.py` 提供 `GET` 和 `POST /api/v1/reader/ebook-sync/{digest}`。本地先按正文指纹查重，远端缺书时才发送 TXT（单本上限 60 MB）、书名和作品编号。远端校验正文后导入。同名不同正文可以分别保留。查重失败时不会上传。此操作不传输朗读语料，也不会启动合成。

## Windows 5070 Ti 首次迁移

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

遇到 TorchInductor 报 `WinError 5` 时，快速模式会先创建编译缓存目录，再用合成 Python 检查文件写权限。探测失败时继续实际导入 PyTorch，以实际报错为准。项目缓存不可写时自动尝试 `%LOCALAPPDATA%\EBookTTS\GPUCache`。也可先运行 `$env:EBOOK_TTS_GPU_CACHE = 'F:\tts-cache'` 指定可写目录，再运行 `.\start.bat --check` 或 `.\start.bat`。此设置不改变模型、音色和书库路径。

## Windows 启动参数

Windows 只保留 [start.bat](start.bat) 一个启动脚本。不带参数默认同时启动书屋和启用 GPU 优化配置的本机合成，二者共用 8111；`--no-tts` 只启动书屋；`--no-fast` 关闭快速配置。默认监听 `0.0.0.0`，局域网设备只能访问合成 API；`--lan` 才允许局域网访问书屋全部页面。本机合成需要按迁移步骤准备的 `.venv`（含合成依赖）；`--fast`、快速模式和 `--check` 会直接检查现有 `.venv`，`--no-tts` 这种普通书屋启动会在首次运行时创建基础环境。快速模式默认启用 CUDA Graph、模型预热、合成期间暂停自动垃圾回收和流式批量合成。batch 是批量推理上限，实际每批大小由待处理片段数决定。

`start.bat` 和 `stop.bat` 本身保持纯 ASCII，避免 `cmd.exe` 解析含中文的 UTF-8 批处理时错位；`start.bat` 的中文提示和帮助分别放在 [start_messages.txt](scripts/start_messages.txt) 与 [start_help.txt](scripts/start_help.txt)。修改启动文案时请改这些文件，不要把中文写回 `.bat`。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--tts` | 开启 | 同时启动本机合成（默认已开启） |
| `--no-tts` | 关闭 | 启动时不自动启动本机合成，只启动书屋；仍可在管理页手动开启 |
| `--fast` | 开启 | 使用 GPU 优化配置启动本机合成，隐含 `--tts` |
| `--no-fast` | — | 关闭 GPU 快速配置，仍按普通配置启动本机合成 |
| `--lan` | 关闭 | 允许局域网访问书屋全部页面；不加时局域网只能访问合成 API |
| `--batch-size` | 32 | 快速模式批量上限 1–32，显存不足可降至 16，隐含 `--fast` |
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

**启动验收**　Windows 使用 `--fast` 启动后打开 [系统信息](http://127.0.0.1:8111/api/v1/system/info)，检查 `default_engine` 为 `qwen3tts`、`batch_size` 为 32，再试听一句。Mac 打开 [远程健康检查](http://192.168.0.120:8111/healthz)。若合成接口没有响应，检查强制禁用、书屋端口占用与 `data/synthesis/worker.log`。健康检查成功只表示服务可以访问。

## 通用启动选项

| 选项 | 含义 |
|---|---|
| `--host`、`--port` | 书屋监听地址和端口，默认 0.0.0.0 和 8111；`--host 127.0.0.1` 仅本机 |
| `--lan` | 允许局域网访问书屋全部页面；不加时局域网只能访问合成 API |
| `--open` | 打开浏览器，Windows 批处理已默认开启 |
| `--foreground` | 仅限 start.sh，前台运行 |
| `--tts` | 同时启动本机合成；Windows 默认已开启（用 `--no-tts` 关闭），Mac 需显式指定 `./start.sh --tts` |
| `EBOOK_DATA_DIR` | 书屋数据根目录，默认仓库下的 data |
| `EBOOK_TTS_LOCAL_HOST`、`EBOOK_TTS_LOCAL_PORT` | 兼容旧配置；合并运行时本机合成始终跟随书屋端口，默认 8111，一般无需设置 |
| `EBOOK_TTS_PYTHON` | Windows 优先使用项目根目录的 `.venv\Scripts\python.exe`，仅当该文件不存在时使用显式指定的合成解释器。Mac 可用此变量指定独立合成环境。 |

单独运行 `python -m novel_tts serve` 时，合成服务也默认监听 8111。通过 Windows 启动脚本合并运行时，书屋和合成对外仍只使用书屋端口，不需要再配置或放行第二个端口。

## 数据与项目结构

- `ebook_crawler/` 和 `web/` 提供采集与清洗，采集库位于 `data/library.sqlite3`。
- `reader_app/` 提供阅读器和管理页。阅读库在 `data/reader/`，章节索引在 `reading.sqlite3`，正文 TXT、书签和音频随书库一起备份。
- `synthesis/` 存放合成源码、前端及独立依赖清单，模型和运行数据默认在 `data/synthesis/`。Mac 和 Windows 通过 Git 同步同一仓库的代码、启动脚本和文档。
- `data/speech/` 保存单句音频。整机迁移前正常停止服务并备份整个数据目录。不要用 Git 同步实时数据库或让两台机器共享写入同一数据目录。

作品 UUID 在修订时保留。导入按含标题的全文去重，朗读按正文、章节和片段分别匹配。选书导出支持 TXT、含正文的元数据 ZIP 和含音频的完整 ZIP。跨服务传递修订版优先使用单本元数据 ZIP。

## 详细文档

- [阅读、书库迁移与导入导出](docs/reader.md)
- [语料复用、旧音频导入与 Mock 联调](docs/narration.md)
- [抓取、网络设置和清洗脚本](docs/crawler.md)
- [采集数据库结构](docs/data-model.md)
- [数据保护和测试约定](AGENTS.md) · [OpenCC 词典来源与许可](ebook_crawler/opencc_data/README.md)
