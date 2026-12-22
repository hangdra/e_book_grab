# 云台书屋 · macOS 启动说明

在 Mac 上运行书屋即可阅读、管理书籍和采集清洗。语音合成可以连接 Windows 上的朗读服务，也可以在本机使用 MLX 真实模型（Apple Silicon；8GB 的 M1 Air 默认使用 4bit 量化模型）或 mock 占位引擎验证流程。Mac 默认不启动本机合成，也不会加载语音模型；加 `--tts` 或在管理页手动开启后才运行。

## 首次启动

1. 打开「终端」，输入 `cd` 和一个空格，把包含 `start.sh` 的项目文件夹从 Finder 拖入终端，按回车。
2. 运行 `python3 --version`，确认版本为 **Python 3.10 或更高**。如果命令不存在或版本过低，可从 [Python 官网](https://www.python.org/downloads/macos/) 安装新版，重新打开终端后再进入项目目录。
3. 在项目目录运行以下命令。

```bash
./start.sh --open
```

首次启动会准备项目的 `.venv` 虚拟环境并按需联网安装依赖。无需手动激活环境。启动成功后会打开 [书屋首页](http://127.0.0.1:8111/)，关闭终端后服务仍在后台运行。

`./start.sh --open` 只启动书屋，**不会启动本机语音合成**。需要在本机合成时，先完成下面「本机语音合成（可选）」的依赖安装，再使用 `./start.sh --tts --open`。

如果提示 `Permission denied`，可以用 `bash start.sh --open` 启动，停止时用 `bash stop.sh`。

## 日常使用

在项目目录中按需执行下列命令。**每次运行 `start.sh` 都会先调用 `stop.sh`，停止当前项目目录下所有端口的书屋实例和托管的本机合成服务。** 只想打开页面时，直接访问 [首页](http://127.0.0.1:8111/)，避免中断任务。

| 操作 | 命令 |
|---|---|
| 后台启动并打开浏览器（不启动本机合成） | `./start.sh --open` |
| 仅后台启动（不启动本机合成） | `./start.sh` |
| 后台启动并开启本机合成 | `./start.sh --tts --open` |
| 局域网启动并打开浏览器 | `./start.sh --lan --open` |
| 前台运行，按 Ctrl+C 停止 | `./start.sh --foreground` |
| 停止后台服务 | `./stop.sh` |
| 查看最近 50 行后台日志 | `tail -n 50 logs/server.log` |
| 查看启动参数 | `./start.sh --help` |

更新代码后，如需重启，先等采集、清洗和同步任务完成，再运行 `./start.sh --open`。如需同时重启本机合成，请使用 `./start.sh --tts --open`。如果使用了自定义端口或数据目录，重启时请沿用原配置。旧服务停止失败时，脚本会取消启动。

## 局域网访问（可选）

`start.sh` 默认监听 `0.0.0.0`，但局域网设备**只能访问合成 API**（`/api/v1/...`、`/healthz` 等；需要先用 `--tts` 启动本机合成）。书屋页面、阅读器、管理页和书库接口默认仅限本机访问。

要让局域网里的手机、平板或另一台电脑打开书屋页面，启动时加 `--lan`：

```bash
./start.sh --lan --open
```

`--lan` 会允许局域网访问全部页面；监听地址默认仍是 `0.0.0.0`，也可以用 `--host` 指定具体网卡。只想本机访问时使用：

```bash
./start.sh --host 127.0.0.1 --open
```

启动后本机访问 `http://127.0.0.1:8111/`；局域网设备访问 `http://<Mac 的局域网 IP>:8111/`。`192.168.0.120` 只是文档中 Windows 的示例地址，不一定是你的 Mac 地址；请先用 `ipconfig getifaddr en0`（Wi‑Fi）确认。

注意：`--lan` 会同时开放书屋页面、管理接口和（启用 `--tts` 时的）本机合成接口，全部都在 8111 端口。默认开放的合成 API 和加了 `--lan` 后的书屋页面都没有登录鉴权，只应在可信局域网使用，不要映射到公网。macOS 防火墙可能会询问是否允许 Python 接受传入连接，需要允许。

局域网访问不通时，在 Mac 上依次检查：

```bash
ipconfig getifaddr en0
lsof -nP -iTCP:8111 -sTCP:LISTEN
curl -i http://127.0.0.1:8111/api/health
curl -i "http://$(ipconfig getifaddr en0):8111/api/health"
```

`lsof` 应显示 `*:8111` 或 `0.0.0.0:8111`；如果显示 `127.0.0.1:8111`，说明启动时用了 `--host 127.0.0.1` 或旧服务仍只监听本机，先用 `./stop.sh` 停止，再按上面的命令重启。未加 `--lan` 时，局域网访问 `http://<Mac 的局域网 IP>:8111/api/health` 返回 403 是正常的；加 `--lan` 后应返回 200。启动失败原因可查看 `logs/server.log`。

## 本机语音合成（可选）

> **8GB M1 Air 注意**：默认 8bit 模型在 8GB 机型上内存不足，但可以使用 **4bit/6bit 量化模型**（需要安装 `mlx-audio`）。程序检测到统一内存低于 12GB 且没有显式指定模型时，默认会选择 4bit 版本；也可以在命令里显式指定 4bit/6bit。若配置的是 8bit 或未知精度模型，仍按 12GB 门槛判断，内存不足时 `auto` 回退 mock。也可以直接使用 mock 或连接 Windows 朗读服务。如要在更低内存上强制尝试，可设置 `NOVEL_TTS_MLX_ALLOW_LOW_MEMORY=1`，但不保证成功。

默认 `./start.sh` 只启动书屋，**不会启动本机语音合成，也不会加载语音模型**。需要在本机朗读时有两种开启方式：

- 启动时一起启动：`./start.sh --tts --open`（或只后台启动：`./start.sh --tts`）。
- 书屋已启动后，在「书籍管理 → 本机合成」点击「启动本机合成」。这种方式不会在下次运行 `start.sh` 时自动恢复，除非启动命令加上 `--tts`。

本机合成和书屋共用 8111 端口，合成地址是 `http://127.0.0.1:8111`，不需要额外端口。

### 安装本机合成依赖

`start.sh` 只会安装书屋自身的 `requirements.txt`。本机合成还需要把合成基础依赖装进项目 `.venv`；使用 MLX 时再安装 `mlx-audio`：

```bash
.venv/bin/python -m pip install -r synthesis/requirements.txt
.venv/bin/python -m pip install -U mlx-audio
```

- MLX 只在 **Apple Silicon（M 系列）** 上可用；Intel Mac 不能使用 MLX。8GB 的 M1 Air 请使用 4bit/6bit 量化模型，默认 8bit 模型在 8GB 上内存不足。
- 首次使用 MLX 合成会下载模型。16GB 及以上机型默认使用 `mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit` 和 `mlx-community/Qwen3-TTS-12Hz-0.6B-Base-8bit`；8GB 机型自动使用 4bit 版本。需要降低占用时也可显式指定 4bit/6bit：

```bash
NOVEL_TTS_ENGINE=mlx \
NOVEL_TTS_MLX_CUSTOM_MODEL=mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-4bit \
NOVEL_TTS_MLX_BASE_MODEL=mlx-community/Qwen3-TTS-12Hz-0.6B-Base-4bit \
./start.sh --tts --open
```

### 选择引擎

| 引擎 | 启动命令 | 说明 |
|---|---|---|
| MLX | `NOVEL_TTS_ENGINE=mlx ./start.sh --tts --open` | 真实模型；Apple Silicon 上可用，8GB M1 Air 请用 4bit/6bit 量化模型，默认 8bit 建议 16GB 及以上；需要已安装 `mlx-audio` |
| mock | `NOVEL_TTS_ENGINE=mock ./start.sh --tts --open` | 占位节奏音，不是可听懂语音，仅用于验证界面和流程；8GB 机型也可用于本地验证，不需要模型 |
| 自动（默认） | `./start.sh --tts --open` | `auto`：低内存默认选择 4bit 量化模型；内存或环境仍不满足时回退 mock |

- `NOVEL_TTS_ENGINE` 默认是 `auto`。指定 `mlx` 但环境或内存不满足时也会回退 mock。
- mock 仍需要上面的合成基础依赖，但不会下载模型。若通过 `EBOOK_TTS_URL` 接入自动朗读，还需要设置 `EBOOK_TTS_PROFILE=mock`，否则占位音频会被拒绝；不要在真实书库里把 mock 当正式语音使用。
- 修改 `NOVEL_TTS_ENGINE` 或 MLX 模型变量后，需要重新运行 `./start.sh --tts`，让本机合成进程重新加载。
- 启动后打开 [系统信息](http://127.0.0.1:8111/api/v1/system/info) 查看 `default_engine`，确认实际使用的引擎（如 `mlx` 或 `mock`）；合成失败时查看 `data/synthesis/worker.log`。
- 如需使用独立的合成 Python 环境，可设置 `EBOOK_TTS_PYTHON=/path/to/venv/bin/python` 后再启动，该环境也需要安装上述依赖。

## 连接 Windows 朗读服务（可选）

1. 让两台电脑连接同一可信局域网。在 Windows 上按 [Windows 启动说明](README.md#windows-5070-ti-首次迁移) 启动合成服务。默认局域网已经开放合成 API，不需要额外加 `--lan`；只有还想从 Mac 访问 Windows 上的书屋页面时才加 `--lan`。
2. 在 Mac 打开 [书籍管理](http://127.0.0.1:8111/manage)，进入「朗读服务」，点击「新增服务」。
3. 填写 Windows 电脑的局域网地址和合并端口，例如 `http://192.168.0.120:8111`。请替换为实际地址。Mac 上的 `127.0.0.1` 指向 Mac 自己。
4. 保存后点击「测试连接」，成功后可设为默认。需要传书时，在该服务卡片点击「同步本地电子书」，勾选书籍后开始同步。远端已有相同正文会跳过，操作不会上传语料或启动合成。

## 启动问题排查

- **Python 版本不符合要求**。如果已安装多个版本，可指定解释器，例如 `PYTHON=python3.11 ./start.sh --open`。该命令要求本机已有 `python3.11`。
- **依赖安装失败**。检查网络。若虚拟环境已经创建，可运行 `.venv/bin/python -m pip install -r requirements.txt`，完成后重新启动。
- **本机合成没有启动或没有声音**。确认已用 `.venv/bin/python -m pip install -r synthesis/requirements.txt` 安装合成基础依赖；MLX 还需要安装 `mlx-audio`，并且只能在 Apple Silicon 上使用。8GB 的 M1 Air 请使用 4bit/6bit 量化模型（默认 8bit 内存不足）；也可改用 mock 或连接 Windows 服务。mock 只会生成占位节奏音，不是可听懂语音。启动后查看[系统信息](http://127.0.0.1:8111/api/v1/system/info)里的 `default_engine` 和 `data/synthesis/worker.log`。
- **局域网设备访问不了**。如果要访问的是书屋页面，确认启动时加了 `--lan`（不加时局域网只能访问合成 API，页面和书库接口会返回 403）；确认监听地址没有用 `--host 127.0.0.1`，访问地址用的是 Mac 的局域网 IP 而不是 `127.0.0.1`，两台设备在同一网络，并在 macOS 防火墙允许 Python/终端接受传入连接。
- **8111 端口被占用**。先看 [首页](http://127.0.0.1:8111/) 是否已能打开。如果端口由其他应用使用，可运行 `./start.sh --port 8112 --open`，访问 [8112 首页](http://127.0.0.1:8112/)。
- **浏览器没有自动打开**。按终端提示手动打开地址。若无法访问，查看 `logs/server.log` 中最近一次启动的报错。

默认书库存放在 `data/`。如启动后看不到原有书籍，请先核对项目位置和 `EBOOK_DATA_DIR` 设置。保留原书库、虚拟环境、运行状态和日志，避免清空目录排错。
