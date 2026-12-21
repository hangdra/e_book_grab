# 云台书屋 · 电子书阅读、管理与合成

一个仓库，两个可独立运行的服务。书屋使用 **8111**，负责阅读、书库和采集清洗。可选的 Qwen3-TTS 合成服务使用 **8787**。推荐在 Mac 运行书屋，在 Windows RTX 5070 Ti 上运行带合成服务的书屋。两台机器各用自己的数据目录，通过 HTTP 同步。

| 首页入口 | 用途 |
|---|---|
| [书籍阅读](http://127.0.0.1:8111/reader) | 阅读、听书、书签、改句与修改卷章标题 |
| [书籍管理](http://127.0.0.1:8111/manage) | 导入导出、音色和语料同步、朗读服务、本机合成开关 |
| [抓取与清洗](http://127.0.0.1:8111/#library) | 下载或上传 TXT、清洗、繁简转换、调整章节，完成后推送到阅读库 |
| [语料合成](http://127.0.0.1:8111/#synthesis) | 选择本机或远程服务，进入批量合成、语料管理、朗读台、音色工坊和读音训练场 |

## Mac 或普通 Windows 书屋

**Mac 用户请看 [macOS 启动说明](README_MAC.md)**。macOS / Linux 上重复运行 `start.sh` 会先调用 `stop.sh` 停止本项目各端口的书屋实例及托管的本机合成服务，再按本次参数启动。请先等运行中的任务完成。

需要 Python 3.10 或更高版本。以下命令均从仓库根目录运行。启动脚本首次运行会准备书屋的 Python 环境。默认不启动合成进程。

| 系统 | 启动 | 停止 |
|---|---|---|
| macOS / Linux | `./start.sh --open` | `./stop.sh` |
| Windows | `.\start.bat` | 窗口内 Ctrl+C，或另开窗口运行 `.\stop.bat` |

打开 [首页](http://127.0.0.1:8111/)。Mac 在「书籍管理 → 朗读服务」添加 `http://192.168.0.120:8787`，测试连接并设为默认。若 Windows 地址变化，请更新此地址。在 Mac 的「本机合成」勾选「强制关闭并禁止启动」可阻止误启动，包括启动参数 `--tts`。解除禁用后仍需手动启动。

### 向远程朗读服务同步电子书

在「书籍管理 → 朗读服务」找到目标服务，点击「同步本地电子书」，搜索并勾选本地书架中的书，再点击「开始同步」。筛选时会保留已勾选的书。同步完成后，失败的书仍会勾选，方便重试。

两端都需要更新代码。远端由 `synthesis/src/novel_tts/api/reader.py` 提供 `GET` 和 `POST /api/v1/reader/ebook-sync/{digest}`。本地先按正文指纹查重，远端缺书时才发送 TXT（单本上限 60 MB）、书名和作品编号。远端校验正文后导入。同名不同正文可以分别保留。查重失败时不会上传。此操作不传输朗读语料，也不会启动合成。

## Windows 5070 Ti 首次迁移

1. 先备份旧合成项目的 `data`。若要使用同一个 8787 端口，等旧任务完成再正常停止旧服务。升级时保留原 Python 环境。
2. 把原项目的 **`data\models` 整个文件夹复制到合并项目的 `data\synthesis\models`**。保留全部子目录、分词器和权重。只复制模型可以使用预置音色，但旧音色 ID、历史语料和服务身份也需要迁移时，建议首次启动前把旧 `data` 的内容完整复制到空的 `data\synthesis`。勿覆盖已有书库。若原索引记录了绝对路径，迁移后需检查书目和音频路径。
3. 在同一台 Windows 电脑上，将原来的 `F:\code\TrainModel\.venv` 完整复制为 `F:\code\download_e_book\.venv`。已有环境请先备份，避免混合两个环境的包。保留原环境和基础 Python。虚拟环境复制后可能仍引用旧路径，尤其是激活脚本和 pip.exe。无需激活，安装依赖时用 `.\.venv\Scripts\python.exe -m pip`。
4. 新开 PowerShell，在项目根目录检查解释器、CUDA 和合成依赖。通过后再启动。FFmpeg 可放在 PATH 中或通过 `NOVEL_TTS_FFMPEG` 指定。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\scripts\fast.ps1 -CheckOnly
.\scripts\fast.ps1 -Lan
```

`fast.ps1` 自动加载 [env.ps1](scripts/env.ps1)。手动配置当前窗口可执行 `. .\scripts\env.ps1`。环境变量只在当前窗口和子进程内生效。检查会导入依赖、检查 CUDA、模型文件和 FFmpeg，不加载权重。模型目录应包含以下子目录，至少备齐所用类型。

| 模型目录 | 用途 |
|---|---|
| `qwen3tts-0.6b-custom` | 预置音色 |
| `qwen3tts-0.6b-base` | 参考音频与克隆音色 |

不想重复复制大文件时，可单独设置 `NOVEL_TTS_QWEN_CUSTOM_MODEL` 和 `NOVEL_TTS_QWEN_MODEL` 指向旧模型的两个绝对目录。要沿用原合成数据根目录可设置 `EBOOK_TTS_DATA_DIR`，先备份且确保没有其他进程写入。不要将其指向合并项目的书屋数据根目录。

遇到 TorchInductor 报 `WinError 5` 时，快速脚本先用 PowerShell 建立编译缓存目录，再用合成 Python 检查文件写权限。探测失败时继续实际导入 PyTorch，以实际报错为准。项目缓存不可写时自动尝试 `%LOCALAPPDATA%\EBookTTS\GPUCache`。也可先运行 `$env:EBOOK_TTS_GPU_CACHE = 'F:\tts-cache'` 指定可写目录，再运行自检。此设置不改变模型、音色和书库路径。

## Windows 快速启动参数

[fast.ps1](scripts/fast.ps1) 启动书屋并通过 `--tts` 托管合成进程。默认启用 CUDA Graph、模型预热、合成期间暂停自动垃圾回收和流式批量合成。batch 是批量推理上限，实际每批大小由待处理片段数决定。

| 参数 | 默认值 | 说明 |
|---|---|---|
| `-BatchSize` | 32 | 范围 1–32，显存不足可降至 16 |
| `-GraphFrames` | 40000 | CUDA Graph 帧预算，显存不足可试 24000 |
| `-Port` | 8787 | 合成服务端口 |
| `-WebPort` | 8111 | Windows 本机书屋端口 |
| `-Lan` | 关闭 | 仅将合成服务开放到局域网，书屋仍绑定 127.0.0.1 |
| `-CheckOnly` | 关闭 | 仅检查运行环境，不启动服务 |
| `-Detach` | 关闭 | 另开进程启动，仍通过书屋管理本机合成 |

```powershell
.\scripts\fast.ps1 -Lan -BatchSize 32
.\scripts\fast.ps1 -Lan -BatchSize 16 -GraphFrames 24000 -Detach
```

以上命令二选一。仅在可信局域网使用 `-Lan`，脚本不自动放行防火墙。只向所需设备开放 TCP 8787。若 Windows 已启动普通书屋，先正常停止再用快速脚本启动，以便继承 GPU 配置。后台强制禁用优先于启动参数。

**启动验收**　Windows 打开 [系统信息](http://127.0.0.1:8787/api/v1/system/info)，检查 `default_engine` 为 `qwen3tts`、`batch_size` 为 32，再试听一句。Mac 打开 [远程健康检查](http://192.168.0.120:8787/healthz)。若只有 8111 可用，检查强制禁用、端口占用与 `data/synthesis/worker.log`。健康检查成功只表示服务可以访问。

## 通用启动选项

| 选项 | 含义 |
|---|---|
| `--host`、`--port` | 书屋监听地址和端口，默认 127.0.0.1 和 8111 |
| `--open` | 打开浏览器，Windows 批处理已默认开启 |
| `--foreground` | 仅限 start.sh，前台运行 |
| `--tts` | 同时启动本机合成，如 `./start.sh --tts` 或 `.\start.bat --tts`。普通启动不加载 fast.ps1 的 GPU 配置 |
| `EBOOK_DATA_DIR` | 书屋数据根目录，默认仓库下的 data |
| `EBOOK_TTS_LOCAL_HOST`、`EBOOK_TTS_LOCAL_PORT` | 普通启动的本机合成地址和端口，默认 127.0.0.1 和 8787 |
| `EBOOK_TTS_PYTHON` | Windows 优先使用项目根目录的 `.venv\Scripts\python.exe`，仅当该文件不存在时使用显式指定的合成解释器。Mac 可用此变量指定独立合成环境。 |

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
