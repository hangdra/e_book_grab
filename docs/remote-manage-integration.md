# 本地书库管理与远端朗读服务：发布前端到端联调

**状态：macOS 隔离 HTTP / Chromium 验证通过。** 本专题只描述模拟远端联调，不代表已在用户真实 Windows 朗读服务或真实 GPU 上验收。真实业务规则分别见 [reader](reader.md)、[narration](narration.md) 和 [remote-split-contract](remote-split-contract.md)。

## 1. 联调架构

```mermaid
flowchart LR
    CH["临时 Chromium"] --> RD["真实 Reader/Admin HTTP 随机高端口"]
    RD --> SQ["测试 SQLite 权威正文、阅读状态"]
    RD --> RM["独立模拟远端 HTTP 随机高端口"]
    RM --> CP["真实 CPU Opus 压缩包 / 实际导出器"]
    RD --> LP["本地测试 SQLite 语料池"]
    LP --> WAV["按需 WAV / HTTP Range"]
    WAV --> CH
    RM -. "延迟、HTTP503、连接关闭、旧修订" .-> RD
```

源码、真实数据库、运行中的 8111 服务不是测试清理对象。测试通过 `ApiTestBase` 创建系统 TEMP 和隔离真实服务；浏览器使用独立 TEMP profile，远端由另一个 `ThreadingHTTPServer` 提供当前 API JSON/ZIP，不拦截/替换 Reader 业务 HTTP 客户端。合成引擎以人工正弦 PCM 替代模型，但 Opus 编码、SQLite 压缩资产、导出和接收均实际执行。

## 2. 验证路径与分支

| 场景 | 入口 | 验收 |
|---|---|---|
| 常规远端书单、选书 | `GET /api/library/services/{id}/browse?directory=1`、`/browse/{book_id}/directory`、`/matrix` | 书与章节目录先显示；统计未返回时明确未知、禁用下载 |
| 同正文新规则 | `POST /browse/{book_id}/download-all` + 远端 `/split-contract` | 规范原文不改；稳定 work 不改；book ID、MD5 及章几何随新规则更新，书签按原文位置迁移；旧索引不误删 |
| 合同破坏 / 矩阵修订变化 | 上述合同及矩阵入口 | HTTP409，旧正文/原始几何不变或拒绝 stale 矩阵，禁止错误绑定 |
| 只下载指定语料 | Chromium 管理页点击音色、章节和“仅下载”；本地 `/readaloud/voices/sync` | 只请求选中缺失章节的 `/pool-transfer`，不能请求原音频/清单路径，不能触发合成 |
| 远端某章 HTTP503 | 同步任务终态 | 已成功章保留；失败可定位；再次任务只下载缺失；第三次重复操作不再传输 |
| 资产正确性 | SQLite packs、refs、foreign_key_check，公开清单、音频 Range | 逐个压缩 BLOB SHA/原始 bytes 与源包完全一致；4 个引用；无外键错误；无 owner 泄露；WAV Range206、完整解码率24kHz及采样数严格等于源清单 |
| 矩阵挂起、远端断开 | 模拟远端 HTTP gate、HTTP503、真实测试 socket 关闭 | 挂起时目录先出、本地书单/edition/进度仍响应；离线 HTTP200 中明确 error 和空结果，不能解释成成功的零语料 |
| 快速切换远端书 / 旧接口兼容 | 独立已有 `test_manage_browse_loading` | 270章→3章切换旧响应无串书；旧响应不改变当页选择；右侧刷新不等待整个远端书单 |

## 3. 代码与测试定位

以下函数为源码锚点（行号可随维护变动）：

- `tests/test_remote_manage_integration.py:RemoteManageIntegrationTests`：真实 Reader 和独立假远端双 HTTP 服务，建立新旧分句合同、实际 Opus pack、挂起 gate、断线；两个入口 `test_real_http_upgrade_download_resume_playback_and_offline`、`test_chromium_actual_remote_http_delayed_matrix`。
- `reader_app/server.py:download_all_from_service`、`_ensure_remote_split`：下载整书、核验权威文件和远端新分句合同；`start_voices_sync`、`_sync_one_chapter`、`_download_pool_chunks`：选定音色与缺失正确章节后传压缩包。
- `reader_app/browse_catalog.py`：目录和矩阵身份/修订检查；`reader_app/web/manage.html:startBrowseDownload`、`downloadAllFromBrowse`：实际 Chromium 页提交动作。
- `reader_app/server.py:resolve_readaloud_file` / HTTP handler：按需播放虚拟语料；`synthesis/src/novel_tts/services/corpus_transfer.py:export,receive`：原始 BLOB 校验及引用发布。
- 同步合同、语料传输、读页失去远端时独立回归：`tests/test_remote_split_upgrade.py`、`tests/test_corpus_transfer.py`、`tests/test_manage_browse_loading.py`、`tests/test_reader_progress_read_only.py`。

## 4. 发布前执行

在项目根目录用项目 Python 环境运行（macOS）：

```sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest \
  tests.test_remote_manage_integration tests.test_remote_split_upgrade \
  tests.test_manage_browse_loading tests.test_reader_progress_read_only \
  tests.test_corpus_transfer -v
```

实际联调样本为 2 章、每章由 4 个旧句组合为 2 个新句，总计 4 段真实 Opus。环境依赖：Python、numpy、soundfile、FFmpeg；真实浏览器验证还需 Chromium/Chrome 与 CDP 支持。

本次 macOS 联合执行 24 项，22 通过、2 跳过，17.189 秒；两项跳过为实际 FastAPI producer HTTP 端点（macOS Reader-only 环境无 FastAPI）。新增独立测试在补充完整 WAV 采样数验收后再次 2/2 通过，6.265 秒。已有 Chromium 270章首屏测试为72.62ms；远端扫描阻塞且全局 writer lock 被占用时两种目录实际 HTTP 为6.28ms；真实阅读页 Chrome 在锁释放前打开书籍为180.85ms。以上为受控小样本及大目录 fixture，不代表真实 LAN/Windows/GPU 延迟。

## 5. 发布安全及剩余验证

- 只运行显式 TEST TEMP 服务，不链接真实远端、不调用 GPU，不修改真实正文、阅读记录或语料。
- 模拟端的传输包和压缩资产使用实际 producer export 函数，但模拟 HTTP route 并不等于验证 Windows FastAPI 路由、反向代理、网络或驱动；Windows 发布后还需按照独立数据/端口规则运行 producer route 测试和真实局域网只读目录验证。
- 新增的 2 章测试覆盖定向下载和断点续跑；大书 1,821 章真实 LAN 吞吐、长时间真实服务器负载、Windows/Mac 多平台编解码差异仍需专项验收。不能据小样本宣布全量性能或真实模型质量已验证。
