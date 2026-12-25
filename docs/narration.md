# 阅读、增量听书与跨设备语料规程

## 1. 整体流与服务边界

```mermaid
flowchart TD
  R["Mac/本机书屋：采集章节或 /reader"] --> D{"读取入口"}
  D -->|旧采集章页| A["Narration：revision校验+句键"]
  D -->|阅读库| B["Shelf：revision校验+正式语料/修复查找"]
  A --> C{"本地WAV命中"}
  B --> E{"本地/远端正式块或旧WAV命中"}
  C -->|是| L["原音频 / Range"]
  E -->|是| L
  C -->|否且在线| T["旧单句 POST /api/v1/tts"]
  E -->|否且在线| W["当前及后续 ≤32 句预取窗口"]
  W --> H{"共享持久句级资产"}
  H -->|全部命中| G["已校验recipe ready"]
  H -->|缺失、GPU可用| X["真批量推理 → QC → 编码验证 → SQLite pin"]
  H -->|正式任务运行| Y["仅查库；等待，不争抢GPU"]
  X --> G
  Y --> H
  G --> J["新冷窗等complete；老缓存当前句可先播"]
  J --> O["按需解码播放/滚动/取消"]
  T --> P["验证WAV → 原子保存于旧缓存"]
  L --> O
  P --> O
  B -->|补齐/同步| S["book_md5 / chapter_md5 + voice/profile 对齐"]
  S --> Q["Windows 合成服务：正式块/共享池"]
  Q --> U["按缺失下载实际音频+公开清单"]
  U --> L
```

标题、书籍身份、编辑、书签和导出见 [reader.md](reader.md)。以下代码行号为 **2026-12-24 工作树快照**（仓库相对路径），函数/路由是稳定定位，后续修改以源码为准。遵守 [AGENTS.md](../AGENTS.md)；所有演示、压测及迁移验证均用系统临时副本和独立端口，不能重置真实数据。

## 2. 初次配置及业务选择

1. Windows 上运行合并启动的书屋和 novel-tts；在可信局域网确认 Mac 可打开 Windows 的 `/api/v1/voices`，选真实音色ID。合成接口与书屋共用端口，默认8111。默认监听局域网并开放合成API，不需要额外加 `--lan`；只有还要让Mac访问Windows书屋页面时才加。具体代理判断 `ebook_crawler/server.py:160 _handle_tts_request`，`reader_app/tts_proxy.py:83 proxy_tts_request`。
2. 新版启用前先备份整个数据目录（SQLite、正文、音频及合成共享池）。已有实例不会自动更新，自行选择正常停机时间。
3. Mac 抓取项目目录设置变量，替换实际地址与音色；首次试用将 `EBOOK_DATA_DIR` 指向系统临时副本，另选空闲端口。启动脚本共用运行状态文件，已有实例运行时不要再次执行。

```sh
export EBOOK_TTS_URL='http://192.168.1.100:8111'
export EBOOK_TTS_VOICE='实际音色ID'
export EBOOK_TTS_PROFILE='v1'
./start.sh
```

默认阅读页面只在本机提供。Windows 地址由配置决定，局域网HTTP未加密；仅在可信网络传送缺失的文本。打开章节仅查询本地状态，点击朗读/正文/补齐才请求缺失内容。已保存匹配音频在Windows离线时可用，必须保留兼容的音色与配置版本。

| 业务场景 | 操作及原则 |
| --- | --- |
| 从原采集页面听书 | 导入老TXT并进入“章节 → 阅读”，已在抓取库不用重复上传。可先看待合成不同句数，点句从指定位置开始。连播进入下一已下载章节。旧章页按单句准备，停止时正在合成句或继续并留缓存。 |
| 从新版阅读库听书 | 使用 `/reader`（`ds2V2.html`），已有本地正式语料优先；远端可用正式块或共享资产命中不需要重新合成，无语料才进入整窗预取。合成速度和浏览器倍速区别处理。 |
| 补齐本章 | 原采集页面逐句处理缺失，保持页面打开，中断重试保留成功；阅读库正式语料按章/块查询缺口并同步或申请合成。保存正文后重算清单，不自动发送修改稿。 |
| 继续听书 | 最近章节打开后再点朗读，进度按章（旧库原版/简体版分别）定位；同文多次出现按本章第几次锚定，锚点消失回章首。重新转换失效的简体版，可复用未变句。 |
| 离线/本地模式 | 只可查已有本地匹配录音；不能偷偷调用在线合成。缺失时提示/选择浏览器音色；服务地址可恢复后手动重试。 |

## 3. 数据、ID、分句及匹配

| 层次 | 数据与真实身份 |
| --- | --- |
| 采集工作台 | `library.sqlite3` 原有 books、volumes、chapters、chapter_contents；旧阅读锚点 `reading_marks` 关联 chapters.id（删章级联进度）。采集书ID只定位采集记录；编辑/出版到阅读库须遵循版本流程。 |
| 旧采集听书缓存 | `speech_assets` 保存音频键、配置版本、音色、文件大小及远端缓存键；旧听书首次初始化新增相关表。文件位于 `speech/前两位/音频键.wav` 并原子写入；不同书可共享，同书/章删除不自动清掉共享文件。旧WAV占空间较大，无通用自动回收。 |
| 阅读库 | `reader/reading.sqlite3` 保存按章正文及 corrections、clip_files、clips；本地书目ID定位管理记录、revision验证编辑/取音频、work_id作品UUID关联版本。正式语料目录可以是旧实体文件或合法池虚拟JSON；同一录音的多个位置必须精确对齐。 |
| 合成书库 | `book_id=bk_<book_md5>` 来自规范正文完整内容MD5；章相同正文 `chapter_md5` 用于异版章号对齐，句MD5用于位置/文本校验。外层 `text_md5` 含标题的规范TXT指纹与正文book_md5不同。不要将采集内部ID或阅读书目ID冒充内容地址。 |
| 音频资产 | 旧WAV键由协议、profile、voice、精确trim文本及合成语速生成；speed=1保留历史键。播放倍速、书名、章号、句序不参与。新池不能只用句MD5判定可复用，还必须验证实际文本、音色内容版本、引擎及pipeline、语速、采样/种子变体、情绪、格式等。 |

权威分句：`synthesis/src/novel_tts/frontend/segment.py:183 _soft_split_text`、`:245 split_text_to_segments`、`:296 split_sentences`；`synthesis/src/novel_tts/services/book_import.py:270 chapter_sentence_lines` 按段落生成规范分句，`:287 chapter_sentences` 展平。旧采集 `ebook_crawler/narration.py:30 sentences` 调用同一后台规则；阅读 `reader_app/shelf.py:309 audio_sentences` 最多缓存八份结果。换行、自然句末、句尾闭引号，160字硬限制和容错规则均以后台为准；保护数字、英文缩写、文件名，找不到自然点必须安全强切，不可给推理器超长原段。不擅改小说字符；换标点/合句/改长句会改变邻接边界。重复句保留多个位置，禁止模糊匹配读旧字。

旧WAV键 `ebook_crawler/narration.py:42 speech_key`；`:83 publish`、`:95 render`、`:125 snapshot`、`:143 request`；新合成配置签名及分句复用由 `synthesis/src/novel_tts/services/synth.py:1562 streaming_config_signature`、`:1577 synthesize_groups_streaming` 维护。历史 qwen3tts manifest 缺 model_version 按v1，指定版本须与 EBOOK_TTS_PROFILE 匹配；更换模型/同ID音色素材须更新配置版本和Windows模型缓存，禁止用旧声线假命中。

## 4. 接口和读音分支执行

### 4.1 旧采集页兼容路径

- Mac `POST /api/books/{book}/chapters/{idx}/speech`（`ebook_crawler/server.py:453`）接收 edition=original/simplified，返回revision、句序和就绪状态。带revision与从0开始的position时处理该句，mark=true记录进度。过期版本拒绝。
- `GET /api/speech/{key}` 支持单段字节Range；旧远端 `POST /api/v1/tts` 接收 text、voice_id、format=wav、cache=true。对应 `ebook_crawler/narration.py:95 render` 与 `synthesis/src/novel_tts/api/speech.py:414 tts`；网页 `web/static/narration.js:25 open`、`:86 ensure`、`:94 speak`。保留旧入口兼容，并非新版整窗批量路径。

### 4.2 阅读库本地、远端和实时预取

```mermaid
flowchart TD
  R["playFrom / playShelfSentence"] --> A{"显式浏览器模式"}
  A -->|是| B["浏览器语音"]
  A -->|否| C["POST sentence-audio offline=true"]
  C --> D{"正式/修复/精确WAV命中"}
  D -->|是| E["直接播放时间范围"]
  D -->|否且本地模式| B
  D -->|否且在线| F["远端正式块可用?"]
  F -->|是| E
  F -->|否| G["整窗最多32句 POST prefetch"]
  G --> H["已有持久recipe/池资产直出；缺失真批量"]
  H --> I{"正式批任务运行"}
  I -->|是| J["cache-only + waiting"]
  I -->|否| K["完成各项QC/持久化终态"]
  J --> H
  K --> L{"当前项失败?"}
  L -->|是| B
  L -->|否| M["老缓存或complete后按需GET当前音频"]
  M --> N["播放到半窗且余项终态 → 下一窗"]
```

阅读端首选 `reader_app/shelf.py:313 sentence_audio` （revision、章/位置、音色、合成速率、已登记服务，offline分支），occurrence重合成仅替换本次位置，不覆盖共享录音。旧语料通过 `reader_app/clips.py:24 records`、`:68 refresh`、`:114 find` 建立/查询：每分钟检查文件变化，分片完整且按序才能合并时间范围；命中先本书，再他书，再单句WAV，不存在可验证清单或不兼容则不复用。A改B再改A时依据现文本查旧A，修订记录仍保存。

| 规则 | 当前实现定位 |
| --- | --- |
| 每窗最多32句，冷书缺失统一真批量，不拆首句B1。正式/既有持久cache当前句可先播；新合成必须等全窗终态 `complete`。 | `reader_app/ds2V2.html:3943 openPrefetchWindow`、`:4025 canPlayPrefetchItem`；`synthesis/src/novel_tts/services/live_prefetch.py:175 _pick`、`:134 _snapshot`。 |
| 请求、状态、取消、取音频 | `synthesis/src/novel_tts/api/speech.py:580` POST `/api/v1/tts/prefetch`；`:620` GET `/{window_id}`；`:629` DELETE；`:638` GET `/{window_id}/audio`。session_id+window_id+item_id隔离，TTL、容量和请求频率有限。仅使用用户提交的当前文本/实际上下文，不信任远端book_id去读取其他内容。 |
| 正式批任务正在运行 | `synthesis/src/novel_tts/api/speech.py:540 _live_busy` 与 `synthesis/src/novel_tts/services/live_prefetch.py:200 _loop`；先cache-only，缺失状态waiting，不提交另一个GPU任务争抢，不停止正式作业。 |
| 已有池/新合格句 | `synthesis/src/novel_tts/services/live_synth.py:224 live_synthesize`、`:115 _lookup_live`、`:139 _publish_live`、`:327 live_lookup`；历史缓存才标 cached／available_immediately，不把新同任务alias冒充热命中。 |
| 取音频/失败 | `synthesis/src/novel_tts/services/live_synth.py:211 live_audio` 仅当前句按需解码；`reader_app/ds2V2.html:4085 ensureLiveAudio`、`:5318 playLiveAi`；按终态失败逐句兜底。429/409读音频有限重试，不另开合成。 |
| 窗口推进 | `reader_app/ds2V2.html:3998 maybeRollPrefetch` 半窗且余项终态再滚动；停播/跳章/切换/改文由`:3899 cancelLivePrefetch`取消未开始任务及浏览器URL；已质检持久化资产不删。旧服务器不支持新API才走兼容模式。 |

## 5. 正式语料同步及共享池断点

1. 远端按全文内容或章指纹查找已有版本；查出版语料时核验音色/语速/配置及句内容、章映射，而非仅标题。异版章号不同，远端URL使用远端章，本地文件名使用本地章。对应 `reader_app/server.py:3670 _remote_book_by_md5`、`:5182 _find_local_book_for_remote`、`:4927 _map_local_for_remote`；合成端 `synthesis/src/novel_tts/services/library.py:5259 lookup_book_by_md5`、`:5375 lookup_chapter_by_md5`。
2. 预览缺失 → 申请/等待生成 → 下载缺失真实音频及清单。同步任务可暂停、继续、取消，已经成功块保留。`reader_app/server.py:5659 sync_preview`、`:6159 start_readaloud_sync`、`:6413 _save_sync_index`、`:6499 _download_remote_chunk`、`:6634 _sync_one_chapter`、`:6774 _run_readaloud_sync`。合成服务章/块API data由 `synthesis/src/novel_tts/services/library.py:5784 chapter_detail`、`:5838 chapter_manifest`。虚拟recipe不能裸复制到别机；传输实体的实际fmt、bytes和可用时间轴。
3. 正式合成默认流式持久分句路径，QC合格每句立即编码成当前支持的 Opus、WAV、FLAC（保留真实profile，不强行有损），验证后事务内写BLOB、语义键、seed/slot、样本数、peak和pending引用；不是整书逐一写raw .part。批量全部部件齐全才发布有序recipe和时间轴；断点成功句可重用。对应 `synthesis/src/novel_tts/services/asset_pool.py:322 checkpoint_put`、`:286 checkpoint_get_all`、`:430 checkpoint_compose`、`:593 publish`、`synthesis/src/novel_tts/services/pool_corpus.py:67 PendingChunk`、`:126 prepare`、`synthesis/src/novel_tts/services/library.py:4346 _save_chunk`。manifest原子发布及章汇总成功后释放pending；失败/停止保持已验证引用，不能丢弃可恢复句或发布缺句假时间轴。
4. 旧实体语料保留原格式（WAV/Opus等），可以加载、迁移，不因池引入自动删除。新版本机合法虚拟块 `pool_manifest_v1` 由 `reader_app/server.py:344 virtual_chunk`、`:2509 _scan_corpus_index`、`:2843 resolve_readaloud_file` 识别、按需物化；不可信路径或缺失引用不算ready；公开manifest与完整包去除内部owner/pending和池路径。`synthesis/src/novel_tts/services/pool_corpus.py:261 materialize`、`:283 public_manifest`。新共享池根 `readaloud/asset-pool`（见`:28 root`），池BLOB与manifest引用需同时备份。
5. 跨版复用保留引擎分段指纹、采样位置及复用计数。仅未命中片段进引擎，旧版本音频保持不变；无指纹/不可解码/配置差异时重新生成。早期方案曾要求两端新版且关闭 `NOVEL_TTS_READER_USE_CACHE` 才走流式复用；**当前持久阅读批任务统一流式共享池，不能用此历史开关说明新路径绕过句级索引**。非WAV格式需FFmpeg。导出旧目录可直接打包，虚拟块物化见 [reader.md](reader.md)。

## 6. 旧阅读器语料导入（兼容工具）

指定直接包含 `c0001-001.json` 和同名音频的单音色目录。使用与启动一致的 EBOOK_TTS_PROFILE，默认仅预览，不打开目标数据库：

```sh
.venv/bin/python -m ebook_crawler.import_speech "/旧语料音色目录" --voice "$EBOOK_TTS_VOICE"
```

确认音色、模型、预览结果，再在已备份的独立书库副本中写入。写入执行正常书库初始化，不与运行中的正式服务共用目标：

```sh
.venv/bin/python -m ebook_crawler.import_speech "/旧语料音色目录" --voice "$EBOOK_TTS_VOICE" --write-to "/书库副本目录"
```

工具按manifest的text/start_ms/duration_ms提取，仅接受当前分句规则可核验的独立句；无确认音色、无时间戳、跨句片段跳过。实际命中取决于当前正文，预览量不等于命中数。PCM WAV可直接提取，压缩需要FFmpeg；保留旧目录和已有目标，旧书架偏好、历史任务、进度不会自动迁移。定位 `ebook_crawler/import_speech.py:17 extract`、`:48 import_corpus`、`:96 main`。本工具仍是旧WAV兼容路径，不应将池BLOB误当WAV，也不应假设旧压缩块任意按句切片可保持原数据与精确时间。

## 7. 验收和未来展望

使用占位引擎验证两端通信：配置独立合成Python环境后，项目根运行以下命令，临时目录创建源/目标书库和合成服务器，随机回环端口，不依赖8111；未设置 `EBOOK_TEST_MOCK_TTS` 时可选用例默认跳过。

```bash
EBOOK_DATA_DIR="$(mktemp -d)" EBOOK_TEST_MOCK_TTS=1 .venv/bin/python -m unittest discover -s tests -t . -v
```

用例使用 `NOVEL_TTS_ENGINE=mock` 和独立 `EBOOK_TTS_PROFILE=mock`，阅读端按配置隔离mock录音，常规配置拒绝旧单句接口返回的mock音频。不得在真实书库产生占位语音。

- 核对测试：`tests/test_live_prefetch_api.py`、`tests/test_live_prefetch_ui.py`、`tests/test_live_synth.py`，以及 `tests/test_pending_pool.py`、`tests/test_reader_failures.py`；关注一次32句真批、缓存0新推理、取消、错误隔离、故障后仍有可恢复引用。真实GPU结果和硬件限制统一见 [tts-performance.md](tts-performance.md)，不把mock吞吐写作真显卡性能。
- 待进一步验证：跨设备/跨版本缓存实际命中与音色兼容、长时间混合长度窗口、断网恢复、物化导出成本；失败时保留旧版本/真实源数据，先在临时库验证。旧Opus无转码按句重建需真实帧边界/preroll/样本数验证，不因省空间冒充无损。
- 未来外部在线音色必须取得明确授权及可靠协议后独立验证；[readify-tts.md](readify-tts.md)为历史可行性和计划，不是当前已运行的远端合成接口。内置32句窗口不自动适用于第三方联网服务。
