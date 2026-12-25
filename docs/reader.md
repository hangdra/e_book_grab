# 阅读库、统一电子书身份、语料与迁移规程

## 1. 整体流程与权威边界

```mermaid
flowchart TD
  A["抓取／清洗／工作台上传"] --> C["唯一书籍正文：library.sqlite3"]
  B["阅读库上传／LAN同步／Batch上传"] --> C
  C --> D["稳定 work_id + 当前 book_id / book_md5"]
  D --> R["/reader /manage：引用、书签、进度"]
  D --> T["/tts/batch：登记派生章节/音色语料"]
  R --> E["改句／改章卷标题：revision CAS"]
  A --> F["清洗替换：统一SQL事务"]
  E --> C
  F --> C
  C --> X["按需下载TXT／ZIP，不另存修订正文"]
  R --> K{"音频"}
  K -->|正式语料／共享池命中| L["直接播放"]
  K -->|缺失且在线| N["整窗32 → 完成后播放 / 滚动"]
  K -->|离线无语料或失败| O["浏览器语音或提示"]
```

**现行设计：所有本机入口共享同一工作台 SQL 正文。** 阅读库不是第二份电子书正文，Batch不是第三份；旧 `reader/books/*.txt` 和旧 `reading.sqlite3.sections` 只为安全迁移兼容，绝不能再从旧路径反写当前正文。详情见 [统一书籍规约](canonical-books.md) 和 [数据模型](data-model.md)。本规程路径均相对仓库根，行号为2026-12-24工作树快照，后续以函数/路由定位为准。遵守 [AGENTS.md](../AGENTS.md)，禁止测试真实库、自动重置数据或无授权删除未知旧文件。

## 2. 入口、同书与版本规则

启动后打开 [首页](http://127.0.0.1:8111/)。Mac 可以阅读/管理，Windows 可以运行合成，也可同机使用。启动地址、旧客户端兼容见 [增量听书说明](narration.md)。

| 入口 | 当前规则 |
| --- | --- |
| [抓取与清洗](http://127.0.0.1:8111/#library) | 管理原始抓取、处理后正文、目录、替换、插入删除等；同一本权威书自动出现在阅读库和Batch，无需手动推送才可见。未完成抓取可查看状态或已取得正文，不允许把缺章当完整本合成。简体是派生导出/预览，不能自动变成另一份当前正文。 |
| [书籍管理](http://127.0.0.1:8111/manage) | 上传TXT/ZIP/远端同步进入统一书目；阅读管理状态、音色语料及书签仍独立记录。现行 `book_path` 仅兼容/原来源定位，不能当权威文件编辑。明确“打开文件”仅导出临时当前正文，移正文目录对SQLite不生效。 |
| [批量合成](http://127.0.0.1:8111/tts/batch) | 本地上传复用工作台处理流程，来源IP上传；Batch由稳定work_id解析当前内容book_id后提交。旧历史音频可供匹配，不能列作重复当前书目。 |
| [书籍阅读](http://127.0.0.1:8111/reader) | 以同一个稳定内部work_id定位书籍与书签。读句、改句、章卷标题、书签/进度都以当前SQL版本；相同本机正文更新即反映到所有入口。 |

幂等入库 by canonical 当前指纹及明确来源别名，不按名称猜测相同。存在书籍相似但正文/章卷有冲突不得自动覆盖，明确关联或人工解决；旧reader含冲突保留原数据并禁当独立可合成当前版本。已抓取本机书无需再次上传。任何设备同步须校验实际内容和版本，不能把旧远端ID关联到当前不同内容。

定位：`ebook_crawler/canonical.py:99 list_books`、`:122 snapshot`、`:176 import_book`；`reader_app/shelf.py:271 ensure_canonical_views`、`:417 link_canonical`、`:570 import_book_bytes`；`reader_app/server.py:9776 _handle_upload`。阅读库整书删除不偷偷删除工作台正文，统一书目只可到工作台明确执行全局删除；阅读语料删除保留独立入口。

## 3. 数据与统一书籍身份

| 标识/数据域 | 权责 |
| --- | --- |
| `work_id` / 内部 `id` | 稳定权威SQL books.id，所有界面共用内部键；书签、进度和关联状态依赖它，不作为展示的内容书目ID。旧reader ID迁移为legacy alias并后端重映射。 |
| `book_md5` | 各章规范分句用换行、各章之间双换行连接后取UTF-8 MD5，独立内容摘要；不是原文件字节或书名。实际分句边界变化会影响它。 |
| `book_id` / `tts_book_id` | 当前版本内容地址：由唯一共享 `identity.book_id_from_md5` 以book_md5和规则版本/默认分句阈值的签名计算 `bk_...`。书籍正文或分句规则变化产生新ID；仅书名不参与。托管书从authority/API读取，不在前端另算；临时文件预览仅使用与后端相同契约的离线v2镜像。旧 `bk_<book_md5>` 仅为经核验的历史兼容身份。 |
| `chapter_md5` / `sentence_md5` | 章规范句或trim句文本摘要；用于跨版本精确定位，不等价声学缓存键。 |
| `file_md5` / `text_md5` | 当前可导出UTF-8规范正文的字节摘要 / 统一换行、去首尾空白后全文摘要（含章卷标题）。旧原始文件字节MD5仅作为迁移证据。 |
| `revision` | 当前权威正文revision，编辑/逐句取音频必须核验；失效409后重新载入，禁止旧请求覆写新版本。 |
| SQL正文 | `data/library.sqlite3` books/volumes/chapters/chapter_contents。阅读 `library.json` 仅书目视图、canonical_ref、来源及状态；`reading.sqlite3` 存音频索引、位置修订标记和旧迁移兼容表。新当前正文不写第二套sections/TXT；独立旧reader无canonical service时才使用过渡DB-first模式。 |
| TTS数据 | 按当前内容ID生成派生章节/任务、共享压缩音频及manifest；旧音频可复用，不能把旧内容ID对到新正文。 |

权威函数 `synthesis/src/novel_tts/services/identity.py:104 book_id_from_md5`、`:124 splitter_signature`。卷章解析防止漏缩进、以句末标点结束的普通正文误判卷/章；后端与浏览器回退规则同步，MD5_VERSION=4后重验，普通书实际未变的book_md5不变。后台权威分句 `synthesis/src/novel_tts/frontend/segment.py:245 split_text_to_segments` 与 `services/book_import.py:270 chapter_sentence_lines`。不得用前端独立正则改变边界或时间轴。

**现行登记入口（2026-12-26）**：本机托管书通过 [ds2V2.html L3467 ensureRegistered](../reader_app/ds2V2.html#L3467) 持久合成时，走同一规范正文网关空POST（`canonical_ref`、`expected_md5`、`expected_book_id`），回读核验SQL修订、v2 ID和完整章节；不再使用浏览器章节PUT作为本机托管书兜底。直接打开的临时TXT保留预览/即时朗读，持久语料先加入书库。明确远端旧API兼容使用当前v2 ID及已核实句列表，返回ID/MD5失配拒绝。详细契约、历史同正文证明、实际浏览器及17项联合回归见 [统一书籍规约 §3.2](canonical-books.md#32-旧格式同正文证明及登记入口一致性现行2026-12-26)。

## 4. 修订、迁移和安全清理

```mermaid
flowchart TD
  A["阅读改句、清洗替换、质检选中删除"] --> B["确切 work_id + revision + 原句位置/token"]
  B --> C{"完整、版本匹配、精确重分句可验证?"}
  C -->|否| D["拒绝/重载/同步待处理"]
  C -->|是| E["唯一 canonical SQL CAS事务"]
  E --> F["新book_md5与book_id；保持work_id及书签"]
  F --> G["其他本机页面同读新正文；旧语料保留refs"]
  E --> H["不生成edition-* / revision-*历史TXT"]
```

1. 读页进入“改句 / 标题”，支持替换、前后插入、删除、整章及卷章标题。Ctrl/Command+Enter保存，“完成校对”恢复点句朗读。每次提交核验revision和精确位置/原文字，越权旧版本、未补齐或正在抓取/清洗拒绝；章卷结构变化由工作台章节管理处理。统一renderer规范化换行/缩进而不丢章标题和正文字符、标点。SQL一次事务保存；其它页同一底层生效。
2. 普通阅读编辑调用 `reader_app/shelf.py:820 _canonical_edit`、`:843 _canonical_rename_heading` → `ebook_crawler/canonical.py:228 commit`。标题编辑 `canonical.py:286 rename_title`；读章/句 `shelf.py:788 edition`、`:1054 sentence_audio`。失败质检句的勾选删除先预览确认，再发送精确章/句位置+稳定work_id+旧/新MD5到认证回环 `ebook_crawler/local_revision.py:21 request_commit`、`:114 _canonical_commit`，直接删当前权威SQL中的指定整句，不再要求或制造新TXT。已在新版本可按journal复核幂等；不同第三版拒绝。journal只含身份/位置/状态，不保存成功历史正文。
3. 旧迁移：`shelf.py:243 _migration_proof`、`:271 ensure_canonical_views`、`:214 _migrate_reader_keys`。只按核验相同正文及章卷标题/已有明确来源关系映射；不同版本冲突不自动覆盖。旧reader ID映射为 `legacy_ids`，书签、进度和修复状态迁移；有其它旧音频目录保留链接供精确匹配。已完成一次隔离实际数据复制预演（旧工作台10本、旧reader7本；1精确匹配、6新权威，共16；7本逐章MD5与章卷标题一致，旧10工作台正文校验不变，0冲突），非生产正式迁移。
4. 生产不能直接按文件名批量删旧TXT。迁移记录仅存源文件SHA256、大小、旧/新ID与章卷及内容摘要，供后续核验。审计命令：
   ```powershell
   .\.venv\Scripts\python.exe -B scripts/reader_storage_audit.py --data-dir data
   ```
   此命令只读；输出逐候选路径、大小、SHA256、引用、当前迁移证明、旧SQLite行及计划token。必须先完成迁移并确保所有仍有效正文可由权威SQL读出。未知/外部/任务/旧备份引用、无法读取数据、签名不匹配一律保留。只对已证明迁移且不再活跃引用的副本或明确系统生成且无引用的旧TXT，以及已完成状态迁移的旧SQLite正文行做候选。真实清理另行审核授权；`execute_temp_plan` 仅在系统TEMP演练，不自动删除生产数据/共享TTS音频。源码 `scripts/reader_storage_audit.py:75 audit`、`:195 execute_temp_plan`；`tests/test_reader_storage_audit.py` 验证未知及任务引用文件保留、书签/alias仍可用。

## 5. 朗读决策及整窗预取

| 条件 | 执行方法及失败保护 |
| --- | --- |
| 显式浏览器模式 | 不使用合成服务，采用系统浏览器音色；UI入口 `reader_app/ds2V2.html:5662 playFrom`、`:5273 startBrowserLive`。 |
| 阅读库本地已合成/修复片段 | 优先 occurrence 修复、当前本书正式语料，然后符合精确音频键的其它书/单句缓存。请求 `POST /api/library/books/{id}/sentence-audio` 携带revision、chapter、position、voice、speed；先离线查询，不触发远端推理。 `reader_app/shelf.py:1054 sentence_audio`、`reader_app/clips.py:68 ClipIndex.refresh`、`:114 find`、UI `:5097 playIndexed`。 |
| 远端正式语料 | 以版本与章/句精确内容匹配，需要时远端读取正式块或按管理页同步至本机；不得将不兼容内容直接当当前音频。 |
| 以上均未命中、在线且可用AI | 当前句连同后续最多32句一次POST窗口（不单独B1）；服务先检索共享池，缺失用真正批量核心。冷窗刚生成的当前句亦须等待`complete=true`，已持久化命中或进入窗口前已ready的匹配句可立即播放。中间句失败不阻断其余句，失败句兜底。 |
| 本地模式且缺音频；网络或质检失败 | 本地模式不得外发推理请求；按UI提示/浏览器语音兜底或手动重试。旧服务器不支持预取时才走既有兼容逐段接口，不冒认为GPU B32。 |

当前内置AI窗口实现：

- `reader_app/ds2V2.html:3869` 常量32/低水位16、`:3943 openPrefetchWindow`、`:3976 pollPrefetchWindow`、`:4025 canPlayPrefetchItem`、`:4085 ensureLiveAudio`、`:5318 playLiveAi`。状态轮询正常1.2秒、正式任务等待3秒；单句失败/取消及时结束等待，窗口等待上限180秒。使用真实 `ready` 状态与 `complete` 或 `available_immediately`，不以估算进度当成功。
- 播放至半窗后且剩余已终态才滚动下一窗（`:3998 maybeRollPrefetch`）。跳句/章、停播、换音色、改正文或服务时取消会话，清理Blob URL（`:3899 cancelLivePrefetch`）；迟到结果不得覆盖新会话；已QC及持久化资产保留。
- `synthesis/src/novel_tts/api/speech.py:580 POST /api/v1/tts/prefetch`，`:620 GET` 状态，`:629 DELETE` 取消，`:638 GET .../audio`；session/window/item能力隔离、状态 `active|waiting|done|cancelled`，item `queued|running|ready|failed|cancelled`。正式批活跃仅查缓存，不争抢GPU。服务端不会凭不可信的客户端书ID读取额外正文。
- `synthesis/src/novel_tts/services/live_prefetch.py:77 create`、`:134 _snapshot`、`:175 _pick`、`:200 _loop`；`synthesis/src/novel_tts/services/live_synth.py:224 live_synthesize`、`:327 live_lookup`、`:211 live_audio`。共享池存压缩合格分句和recipe，只有请求的句才解码为可播放WAV，不长期落独立WAV或raw .part。冷/热缓存及真实GPU验收见 [tts-performance.md](tts-performance.md)。

## 6. 书签、进度、故障保护

- 日常停止、继续阅读及最近章节、书签采用阅读库现有格式；同文重复句按本章出现位置锚定，锚点失效时回退，不用旧句序认错句。进度、书签、服务设置和语料目录随库备份。
- 打开书签面板针对当前书籍重新加载。每本书的本地/服务端读写串行，校验书ID和请求代次，旧书迟到响应不能覆盖当前书。10秒超时或读取失败，保留本机缓存，明确提示加载失败/可重试，不冒称“没有书签”。只同步服务端缺少或较旧记录，不重复全量写入；多次删除串行。
- 服务端严格区分文件不存在与损坏/暂不可读。仅不存在可视作空；JSON损坏或结构不合法返回503，绝不以空对象覆盖；不再超过3000本自动静默淘汰书签。禁止自动删用户真实书签。
- 定位：`reader_app/ds2V2.html:7969 queueBookmarkRequest`、`:7977 fetchBookmark`、`:8187 postBookmarksToServer`、`:8243 hydrateBookmarks`、`:8450 openBookmarkPanel`；`reader_app/server.py:8538 _read_bookmark_store`、`:8512 list_bookmarks`、`:8523 merge_bookmarks`、`:8552 delete_bookmark`；GET/POST `/api/library/bookmarks`（`:9340 / :9560`）和 DELETE（`:9699`）。

## 7. 导出、恢复和设备同步

```mermaid
flowchart LR
 U["书籍管理：选择书籍"] --> T["TXT"]
 U --> M["元数据ZIP"]
 U --> F["完整ZIP"]
 F --> V{"语料块"}
 V -->|旧实体| A["原格式打包"]
 V -->|共享虚拟manifest| B["临时物化音频及公开清单"]
 V -->|缺失/损坏| E["明确报错，不输出假完备语料"]
 A --> D["可信设备导入/合并"]
 B --> D
 M --> D
 T --> D
 D --> C["按全文身份去重、校验作品/版本"]
```

| 格式 | 内容 | 适用 |
| --- | --- | --- |
| TXT | UTF-8 正文与标题，单本直接下载，多本ZIP | 外部阅读、修改或分享 |
| 元数据 ZIP | TXT、稳定work_id/版本指纹、书目、进度、书签、设置及朗读服务配置 | 迁移阅读库，或选一本传新版合成服务 |
| 完整 ZIP | 元数据包 + 选中书籍本地正式朗读文件 + 可关联单句WAV缓存 | 跨机器离线迁移 |

- 默认选中有正文的书；导入默认合并，按包含卷章标题的规范全文去重。纯TXT无稳定作品ID，按已验证内容确认同书；相似度仅提示，达到90%也不得自动合并，不能用于一句语音的模糊复用。先导入元数据再完整包可补缺音频，已有文件保留；替换模式重写书目及服务列表，仅迁移部分书籍使用合并。上限ZIP 4 GiB、解压16 GiB、30000文件（`reader_app/server.py:72`）；超过分批。仅可信来源；转交他人用纯TXT避免泄露私人书签、服务地址。
- 完整包不得携带仅本机有效的池 owner、路径、pending 或虚拟引用。原有实体音频原样保存；虚拟块按实际 profile 临时物化，文件字节数和清单一致，Opus需重新有损编码时导出注明 `lossy_reencode`，不能声称无损；缺失资产报错。定位 `reader_app/shelf.py:128 build_export`、`reader_app/portable.py:135 build`、`:39 _write_audio_tree`、`:202 write_speech`、`:247 prepare`、`:307 restore_speech`、`reader_app/server.py:8935 import_zip`。
- 未登记合成的远端当前权威书可直接通过 ebook API 同步正文，worker离线也不假报音频就绪；仅已有正式或历史资产走语料同步。
- 同步远端语料以前先预览按book/chapter MD5比对匹配与缺失。不同版本章号可以不同，下载URL用远端章号、当地文件用本地章号；维护独立 voice/profile 与可恢复任务，取消不删除已下载成功块。定位 `reader_app/server.py:5659 sync_preview`、`:6159 start_readaloud_sync`、`:6317 cancel_readaloud_sync`、`:6355 pause_readaloud_sync`、`:6388 resume_readaloud_sync`、`:6499 _download_remote_chunk`、`:6634 _sync_one_chapter`。共享池虚拟块请求实际格式下载，清除内部池标识后形成可独立使用的实体清单；本机合法虚拟块按需物化播放（`:344 virtual_chunk`、`:2843 resolve_readaloud_file`）。
- 完整备份同时包括唯一权威书库、`reader/` 状态与旧迁移数据、`speech/` 和新合成数据目录（含 `readaloud/asset-pool` 数据库及引用元数据）。宜先正常停止服务再备份，勿在运行中替换SQLite及日志。服务有本地文件管理权限，仅在可信设备/局域网使用。

## 8. 待解决和未来验收

- 设备迁移后应复核跨版本重复句定位、音色与真实profile、书签/进度和全部导出块可播放；跨机器没有共享池时必须通过可移植实体文件，禁止复制裸manifest。需要新增自动迁移回归时只在临时副本执行。
- 整窗冷启动必需等一批，即使首句已运算完成也不能把新音频伪报缓存命中；冷/热时延、批内失败和尾窗吞吐以后用实测基线验证，动态性能/内存优化另见 [tts-performance.md](tts-performance.md)。不再默认B1首句/启动缓冲策略。
- 外部悦读AI与内置合成服务是不同契约，尚未具备独立授权；见 [readify-tts.md](readify-tts.md)，不得默认联网传整书或把外部建议写作已实现。

## 9. 旧语料 Update：转换到共享池

只有真实发现本机旧实体音频块及相应清单、并通过归属/几何/配置预检时，书籍管理页才显示可执行 Update。不是仅凭目录、旧ID或服务状态判断，也不把新虚拟manifest/按需物化缓存误认为旧块。

```mermaid
flowchart TD
  A["管理页批量查询旧语料状态"] --> B{"当前 work_id + 几何 book_md5 匹配实际物理目录?"}
  B -->|无| C["不显示Update"]
  B -->|有但缺清单/活跃任务/无法确认| D["显示阻断原因，保留旧文件"]
  B -->|有可迁移| E["用户明确确认转换并在验证成功后删除旧实体"]
  E --> F["本机Gateway → worker逐物理目录处理"]
  F --> G["精确样本位置/数量、格式、质检与压缩验证"]
  G -->|失败/中断| D
  G -->|成功| H["SQLite BLOB/refs + 新manifest + 时间轴验证"]
  H --> I["删除已验证同源旧实体；未验证/关联不明的保留"]
```

- GET `/api/library/audio-migration` 一次批量返回实际各书状态与旧块数、可转换数、阻断数、旧文件大小、任务状态。POST `/api/library/books/{work_id}/audio-migration` 必须提交确认的当前book_id、book_md5、实际目标book_id和`remove_originals:true`；同书多份经核验的独立目录串联后台处理，物理别名去重。GET同路径查询任务，DELETE携带job_id取消当前及未开始目标；取消保留尚未验证的原文件，已成功资产不回滚。
- 仅可信本机管理页可执行，公开TTS proxy拒绝直接迁移写操作；不向任意配置的远端地址发删除请求。旧登记ID仅在同稳定work且当前几何MD5核验通过时可迁移；不同正文的历史留存，不能冒充当前书。
- 转换可能需要把旧Opus解码后重新编码成合格分句资产，有损重新编码不得描述为无损。现有正式合成、读取同步或语料管理等冲突任务应先结束。只有单句资产引用、manifest、章汇总以及真实样本数/时间轴验证完成后，才删除已验证旧实体或确定属于它的冗余中间数据。文本、书签、当前book_md5不修改。
- 无法安全识别的本地阅读旧块（如仅从其它设备同步的实体文件、缺精确清单、未登记worker）只统计阻断，不冒充已迁移或删除原件。实际Windows旧音频存在位置须以预览结果为准，不自动扫描远端并变更其文件。
- 代码：`reader_app/audio_migration.py Gateway`、`reader_app/routes.py ReaderRequest._route`、`reader_app/tts_proxy.py proxy_tts_request`；`synthesis/src/novel_tts/services/pool_migration.py`、`synthesis/src/novel_tts/api/reader.py`。隔离验收 `tests/test_audio_migration_gateway.py`（真实本机HTTP+旧Opus fixture、同书多目标、取消/权限）及 `tests/test_pool_migration_apply.py`（真实压缩样本与故障恢复）；不是自动运行的清理操作。
