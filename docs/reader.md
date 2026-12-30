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

### 阅读正文缓存（2026-12-26 核对）

```mermaid
flowchart TD
  A["读取统一书库正文"] --> B{"有本地分句缓存且未强制刷新？"}
  B -->|是| C{"SQL 摘要完整且版本一致？"}
  C -->|是| D["复用正文并更新最近使用顺序"]
  B -->|否| E["读取并校验完整快照"]
  C -->|否| E
  E --> F{"完整、本地分句、原文不超过 32 MiB？"}
  F -->|是| G["缓存并淘汰最久未使用项"]
  F -->|否| H["仅返回当前结果"]
```

[reader_app/shelf.py 的 Shelf._load_content](../reader_app/shelf.py#L837) 在书架锁内调用
[canonical.summary](../ebook_crawler/canonical.py#L97)，校验作品、完整 revision、正文及文件指纹、
朗读 ID、分句签名与原文大小。摘要查询出错时向调用方报告错误，不能回退到旧正文。
本地冷读复用完整快照中已经解析的章节，仅提取朗读句子，避免重复解析整书和计算指纹。远程分句每次恢复并验证完整证明。单个书架最多缓存 8 本统一书库正文，UTF-8 原文累计
最多 32 MiB，超限按最近使用顺序淘汰。该预算不包含分句、章节对象和请求中的临时内存。

在隔离临时目录运行 `python -B -m unittest discover -s tests -t . -p test_canonical_book.py -v`。
[缓存回归测试](../tests/test_canonical_book.py#L20) 验证同一本书连续两次读取只请求一次完整快照，
编辑后重新读取新正文，模拟 1 字节预算时不保留超限书籍。本组 5 项通过。首次导入时的
相似度比较仍会同步读取未缓存的候选书，尚未测量大型书库的耗时和进程内存峰值。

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

### 4.1 阅读页改句与待重新合成（2026-12-28，现行）

```mermaid
flowchart TD
  A["/reader 校验 revision、章、原句并保存正文"] --> B["保留完整未改句边界，同时计算目标分句"]
  B --> C{"当前播放句有精确本地音频？"}
  C -->|有| D["复核音色、原句和音频片段后播放"]
  C -->|无| E["待补章跳过缺音句，继续下一句"]
  B --> F["/manage#edits 展示改稿缺口和手动标记"]
  M["朗读页悬停句子按 Delete"] --> N{"已手动标记？"}
  N -->|是| O["撤销标记和该句候选，正文缺口仍需处理"]
  N -->|否| F
  F --> G{"是否勾选并提交？"}
  G -->|否| H["保留队列，不发送正文"]
  G -->|是| I["按章分窗，逐句下载并验证 WAV"]
  I --> J{"下载成功且版本匹配？"}
  J -->|否| K["保留已成功的候选，可重试"]
  K --> F
  J -->|是| L{"试听当前可用原版和各轮候选，是否采用？"}
  L -->|否，重新勾选| F
  L -->|是| P["核对计划与句位，保留原版或发布所选 WAV，移除该句候选"]
  P --> Q{"本章还有未处理句？"}
  Q -->|有| F
  Q -->|无| R["完成该章，改稿章切换到目标分句"]
```

| 判断 | 当前行为 |
|---|---|
| 保存改句或插句 | `reader_app/shelf.py:_canonical_edit` 先提交权威正文，书籍身份随正文更新。`reader_app/edit_audio.py:preserve/record` 从前后定位未改句，只切中间空隙。整章编辑按相同文本片段对齐。服务离线也登记，不在保存时发起推理。 |
| 重新打开或继续修改 | `Shelf.edition` 和 `local_occurrence.chapter_geometry` 使用待补章的播放分句，下一次编辑也按该布局定位。旧索引只按原版本、同章、相同句文及实际清单校验，`edit-clip` 在 Range 请求时重新核验。缺音句由 `ds2V2.html:playIndexed` 跳过。原先就缺音频、原文件已损坏或多句编辑可能出现多个缺口。 |
| 悬停标记 | `reader_app/ds2V2.html:toggleHovered` 对书库当前正文响应 Delete 或 Backspace。虚线表示手动标记，连按按顺序提交，长按不重复。输入框、改句弹窗、历史版本不响应。再次按键取消该标记并清除该句候选。改稿后的必补缺口不能手动取消。 |
| 查看与提交 | `reader_app/routes.py` 的 `GET /api/library/edit-audio` 返回书章、音色、语速和逐句版本。展开书后可勾选单句、整章或全选。POST 提交 `计划ID:句序` 列表与已登记服务 ID，兼容整章计划 ID。缺音色时可填缺省值。每章同时使用一组音色和语速。无缺口的改稿章直接确认切换。 |
| 下载与重试 | `edit_audio.run/download` 同时只运行一个批次。按章向 `/api/v1/tts/prefetch` 每窗最多发送 32 句、8192 字，每窗使用新随机种子。404/405 回退到单句强制合成。服务报告 ready 后即可下载，`Narration.read_audio` 与 `check_wav` 检查占位音频、大小和 WAV 完整性。失败保留已入库候选，重选同一句会追加新版。 |
| 试听与确认 | `manage.html:editChapter` 通过原音频片段或 `GET /api/library/edit-audio/{候选ID}` 试听。仅列出当前句文、音色可核实的原版。POST 同路径入口 `/api/library/edit-audio` 的 `action=confirm` 复查 revision、计划和句位，正在生成的该句暂不能确认。采用原版会重查原音频，采用新版通过 `Narration.publish` 存成独立 WAV，`Shelf.replacement` 按书、版本、章、句位和原音频键读取。原始语料包和共享缓存保持不变。 |

**存储与边界**　`reading.sqlite3.reader_edits` 记录书籍 revision、历史索引来源、各章布局和手动句位 `marked`。`edit_candidates` 保存候选 ID、书、计划、句位和 WAV，未确认时不进入播放缓存。确认时同一阅读库事务更新 `shelf_sentence_audio` 和 `shelf_speech` 引用、移除该句全部候选记录并更新队列。删除记录不保证 SQLite 文件立即缩小。进程重启后保留候选，运行进度不跨进程。整书删除沿用 `book_deletion._READER_TABLES` 的授权流程。

改标题或编辑其他章保留已确认的录音。重改同章只沿用句位、句文未变的替换，候选和标记还需音色、语速一致。播放句位与目标句不一致时先完成改稿再标记。工作台外部改稿导致 revision 不符时忽略旧计划。正文库、WAV 和阅读库分别提交，异常中断可能留下未引用文件。后续可验证跨库中断恢复和大队列的存储开销。

**人工选版回归（2026-12-28）**　临时目录、随机高端口、模拟 HTTP 合成服务。按下方阅读器命令执行 22 项通过，覆盖 Chromium 悬停加减、试听和连续播放、同句多轮保留与选择、保留原版、批次运行期间逐句确认、失败重试和跨章沿用。相同 discover 入口分别用 `-p 'test_narration.py'` 和 `-p 'test_book*.py' -k BookAudioCleanupTest -k BookDeletionTests`，3 项和 21 项通过。更宽的模块发现受 FastAPI 缺失、novel_tts 导入路径和 Python 3.11 解析既有测试的限制。未验证真实 GPU 音质、远端随机种子的实际效果和生产书库。

**首轮隔离回归**　使用临时 `EBOOK_DATA_DIR` 和随机端口，在项目虚拟环境执行 `python -B -m unittest discover -s tests -t . -v -p 'test_reader*.py' -k ReaderShelfTests -k EditAudioTests -k ReaderLocalFirstTests`。10 项通过。新增 `tests/test_reader_edit_audio.py` 覆盖 Chromium 改后连播与管理页操作、插入无标点文本后再次编辑、Range 读取、模拟 HTTP 批量合成返回损坏 WAV 后只补缺失句、多章提交和旧计划拒绝。未连接真实 GPU 服务，未在生产书库执行编辑或同步。

### 4.2 改句后的当前语料与 SQL 统计（2026-12-28，现行）

```mermaid
flowchart TD
  A["本地索引与当前书的指纹不同"] --> B{"当前 revision 的编辑记录能证明原书、版本和目录？"}
  B -->|否| C["保持原有历史版本隔离"]
  B -->|是| D["核验索引、清单、共享池引用和包长度"]
  D -->|核验失败| E["保留待核验，不推断完整覆盖"]
  D -->|通过| F{"章节指纹相同？"}
  F -->|是| G["复用原章已核实的句区间"]
  F -->|否| H["在已编辑章内逐句核对文本与分片"]
  H --> I{"本章已确认且本地音频仍有效？"}
  I -->|否| J["只统计实际命中的原句"]
  I -->|是| K["合并相同音色的补句覆盖"]
  G --> L["返回当前章覆盖与 SQL 包统计"]
  J --> L
  K --> L
```

| 入口 | 规则及边界 |
|---|---|
| `reader_app/edit_audio.py:current_state/source_header` | 按稳定书号和 revision 读取 `reader_edits`，核对 work_id、来源 book_id、book_md5 及目录。`historical_audio._candidates` 排除该来源，历史清理也不能把它列为可删除旧版。其它无关历史版本仍独立。 |
| `reader_app/local_occurrence.py:_playback_indexes` | 阅读器只将章指纹相同的旧块直接提供给当前版本。改动章逐句匹配，旧块原始位置不对外冒充新句序。补句从单句 WAV 接回原播放序列。 |
| `reader_app/stats_cache.py:_compute_variant/inspect` | 旧策略只看整书 MD5 即排除全部旧块。现按已确认来源校验原索引，沿用共享池 owner、generation、position、asset 和 pack 校验。改动章由 `projected_intervals` 对照目标句序，缓存有效区间和缺口位置、音频键，不在统计库写入正文。初次升级后受影响的旧排除缓存会失效。 |
| `edit_audio.include_downloads/invalidate_books` | 人工选版后使相关书籍管理详情和章节矩阵失效，管理页刷新所选书。再次核验覆盖时检查单句缓存，缺失文件不计入。SQL 逻辑引用、去重包衡量现有池引用及实际编码包，独立 WAV 不增加 SQL 包大小。若存在无法核实的独立历史目录或损坏的共享引用，仍可显示待核验。 |

**章节副本验证**　只读比对 309 个章节索引，只有序号 136 的章指纹变化。临时库复现该章 6 块、57 句和对应的 Opus 资产及引用，重绑临时清单路径，使用测试 WAV 替代 GPU 返回值。编辑前、改后、补齐的覆盖依次为 57/57、56/57、57/57，缺口仅第 23 句。逐句读取成功，6 个原块均能解码。样本章 SQL 逻辑引用为 1,330,819 字节，去重包为 1,319,860 字节，三阶段相同。未在真实书库发布音频，未验证真实 GPU 音质或全书逐句解码。

**回归入口**　`tests/test_reader_edit_audio.py` 中 `test_edit_pool_statistics_and_chapter_coverage` 验证双音色、历史清理隔离、统计缓存和管理矩阵。`test_browser_manage_and_continuous_playback` 使用随机端口 HTTP 模拟服务，Chromium 记录连续三个 playing 事件，依次为原句、下载的 WAV、原句。后续可在大规模多章改动下测量统计首次核验耗时。

**联合回归**　在上述临时环境使用 `python -B -m unittest discover -s tests -t . -v -p 'test_reader*.py' -k ReaderShelfTests -k EditAudioTests -k ReaderLocalFirstTests -k ReaderPersistentStatisticsTests`，20 项通过。扩大到 `test_*.py` 并追加 `-k HistoricalReadaloudTest -k HistoricalCleanupTests -k ManageAudioScopesTest` 时，发现过程也加载了合成模块和自定义测试集。80 项中 62 项通过，18 项报错，涉及 Python 3.11 不支持的 f-string 语法、找不到 novel_tts 和缺少 fastapi。上述阅读器、历史语料及管理范围用例无失败。

### 4.3 清洗替换、分句复用与手动清理（2026-12-31，现行）

```mermaid
flowchart TD
  T["清洗库替换或阅读改稿，保留原录音"] --> A{"可核验来源和当前版本？"}
  A -->|否| Y["保留独立历史索引，禁止猜测句位"]
  A -->|是| B{"同章播放布局或目标分句仍含原句？"}
  B -->|是，含改回原文| C["继续复用，不列为准遗弃"]
  B -->|否| D["按来源清单及旧句记录查找音频，按书汇总"]
  D --> D0{"文件指纹及本句起止时间匹配 clips？"}
  D0 -->|是| D1["计入播放时间索引，另列分句录音和另存的单句录音"]
  D0 -->|否| D1a["不计播放时间索引，仍展示实际录音项"]
  D1 --> R{"全库正文、跨书 WAV、池资产有其他引用或待提交任务？"}
  D1a --> R
  R -->|是| F
  R -->|否| D2["展开一本书，逐句勾选或全选本书"]
  D2 --> E{"同书选择有效，用户预览并确认？"}
  E -->|否| F["保留所有数据"]
  E -->|是| G{"版本、全库引用、文件和池引用复核通过？"}
  G -->|否| F
  G -->|是| H["按块合并裁剪，同步旧版录音、分句索引、WAV 和修复记录"]
  H --> I{"提交成功？"}
  I -->|否| J["回滚并恢复暂存文件，异常中断保留日志"]
  I -->|是| K["回收独占资产和空包，失效旧版分句缓存，刷新统计"]
```

| 判断 | 行为与实现 |
|---|---|
| 清洗替换 | `ebook_crawler/text_tools.py:run` 在备份后通过 `reader_app/edit_audio.py:before_cleaning/after_cleaning` 登记来源和新 revision。书号与章节索引用于核验出处，底层音频仍由原资产和位置引用管理。未变章沿用已核验的索引，变化章通过 `projected_intervals/lookup` 按原句全文、音色、片段和时间轴匹配，句序后移也能复用。修复录音在变化章仅随新旧各出现一次的原句移动。不会自动生成或删除音频。 |
| 已有旧版 | `edit_audio._recover_sources` 在没有登记来源时只读检查本书独占的当前本地目录、现行分句合同派生的旧 ID、章节范围以及相同章摘要或可验证的同章原句。远端分句、未知合同和无法核验的独立版本继续留在历史入口。未按标题跨目录认领。 |
| 准遗弃 | 本机 `/manage#retired` 列出书、章、原句序号、文本、索引版本数及单句缓存。`retired_audio._unreferenced/_exclusive` 过滤仍有正文、外部 WAV、池引用、暂存或断点引用的旧句。仅展示候选，原位置仍在语料中。改回原句后刷新即移出，可直接复用。删除后再改回可能需要补合成。 |
| 独立历史预览 | `historical_audio_cleanup._proof` 用 `book_audio_cleanup._deletion_geometry` 校验有明确来源的池块，分开记录句位和采样终点。块内缺句可按部分范围核验，重复、倒序、越界、来源矛盾或不连续时间轴仍拒绝。此证明仅用于删除。整书清理的 `_pending` 按系统路径分隔符核验断点。 |
| 来源 | `reader_app/edit_audio.py:record` 在 `reading.sqlite3.reader_edits` 的 `retired` 中记录移出的原句及音色语速。`reader_app/retired_audio.py:_records/_items` 同时从登记的编辑前目录推导已有改稿的旧句，关联本书同章同文的旧索引、可证实归属的单句 WAV 和历次修复。无已登记来源且没有可验证记录的文件不自动推断。 |
| 操作入口 | `reader_app/routes.py` 的 `GET /api/library/retired-audio` 查看，POST JSON 使用 action=preview / delete。仅允许本机同源，删除要求 confirm=true 和 5 分钟内的一次性预览令牌。刷新后应重新预览。无自动清理、定时回收或远端删除。 |
| 保护 | `retired_audio.action/_plan` 遇到合成、下载、迁移或音频占用先停止。原文、简体、旧阅读库正文仍包含句文（包括子串）、跨书 WAV 引用、目录共用、路径或引用不明确、文件哈希变化均拒绝。其它书或同块保留部分仍引用的 SQL 资产、暂存及断点引用不回收。 |
| 列表计数 | `retired_audio._records/_clip_file/_items` 的 occurrences 按清单和原句序号计数，同句的多个片段合为一处。cached_clips 是按文件指纹和本句起止毫秒匹配的 SQL 播放时间索引数。wavs 是归属本书的独立 WAV 记录数，包含修复记录。管理页将 occurrences 显示为分句录音，将 wavs 显示为另存的单句录音。数量为零的项目隐藏。预览先列删除的旧句数、移除的块内录音数，再列整块受影响的播放时间索引总数。 |
| 按书全选 | `reader_app/web/manage.html:retiredSelection` 仅切换所在书的复选框。全选后可取消部分句子，确认前显示章节、句子、音频块及缓存数量。POST 传 book 和 ids 数组，兼容单个 id。预览绑定所选集合，顺序可变。空选择、重复、混书、失效、任一句仍被引用或确认时改变范围都拒绝整批。 |
| 分句缓存 | `retired_audio._media/_apply` 按书、音色目录、文件名及文件指纹核对 clip_files（旧根目录使用 legacy），级联移除对应 clips，裁剪后剩余句可重新建索引。清理匹配的池试听 WAV、转码 M4A 和本书独占的单句 WAV、修复引用。提交后 `edit_audio.invalidate_positions` 只淘汰受影响的清单，`local_occurrence.invalidate_old_editions` 只淘汰该书旧版本分句。保留现行正文、分句合同、待合成播放布局及其他书的缓存。已打开的浏览器和远端合成服务缓存不在清理范围内。 |
| 同块多句 | 同一清单内的所选原句集中裁剪一次，共用的 WAV 和池引用合并核算。`_media/_trim/_cut_recipe` 核对采样边界与片段关系，保留原句序号，用 `retired_positions` 记录缺口。删除片段后前移剩余时间轴和采样偏移，重排本块 refs，不重新编码其它 SQL 片段。整块无剩余句时移除对应块及清单。多句 PCM WAV 仅在采样可精确对齐时裁剪，多句旧压缩实体或跨句不可拆分的资产拒绝整次操作。 |
| 提交与异常 | `_commit/_apply` 在本地阅读库、正文库及可用的 SQL 语料池间使用 ATTACH 和写事务，逐项暂存核验过的文件，失败时回滚并恢复。提交后只清理本次暂存，更新相关书的管理统计。跨 WAL 库与文件操作不保证断电原子性，发现 `.retired-audio-*` 暂存目录后阻止下一次删除。保留现场按 journal.json 人工核验，未来可增加断电恢复演练。 |

**本次验证**　Windows、Python 3.12、系统临时书库和随机端口。用 `python -m unittest discover -s tests -t . -v` 加 `-p test_reader_edit_audio.py` 验证两章样本，第一章中间一句改成两句后覆盖 2/4，第二章完整。旧句独占时可预览，另一本书引用正文或池资产后列表隐藏且拒绝旧令牌。用 `-p test_historical_audio_cleanup.py` 验证池块句位 0、2、3 可预览，重复位置拒绝。未访问真实书库。后续需衡量大书库全库引用扫描耗时，以及跨章移动的复用率。

**历史实测**　沿用 4.2 的临时章副本。补齐第 23 句后手动清理原录音，释放 2 条旧位置引用，保留 1 个共享资产，回收 1 个独占包。样本章 SQL 逻辑引用为 1,322,860 字节，去重包为 1,315,441 字节。再次实际读取全部 57 句，6 个音频块均能解码。现行规则会先过滤仍有外部引用的候选。

**复查**　临时目录、随机高端口按 4.2 阅读器专项执行，首轮 23 项通过，含浏览器取消、确认、继续播放。补充后执行 `python -B -m unittest discover -s tests -t . -v -k retired -p 'test_reader_edit_audio.py'`，5 项通过，含改回自动移出、另一本书引用保护、旧版本和单句修复同步处理、下载 WAV 单独回收、共享块裁剪及注入写入错误后的回滚。未对真实书库运行删除。

**按书删除复查**　在独立临时 EBOOK_DATA_DIR 和随机高端口运行 `python -B -m unittest discover -s tests -t . -v -p 'test_reader*.py' -k ReaderShelfTests -k EditAudioTests -k ReaderLocalFirstTests -k ReaderPersistentStatisticsTests`，28 项通过。Chromium 验证全选、部分取消、两章两句一次确认及保留句朗读。临时双书验证混选拒绝、另一本的候选及音频保留。三句共享块删除两句后剩余 2400 个采样点，注入写入错误可回滚。旧句 SQL 分句索引、内存位置表与转码缓存清除，未选块缓存保留。未测大型书库全选耗时。

**分句计数复查**　在独立临时书库及随机端口执行 `python -B -m unittest discover -s tests -t . -v -p 'test_reader_edit_audio.py'`，13 项通过。覆盖 Chromium 零缓存展示、同句两片合一、排除其他时间段与过期指纹、旧版本多份统计。未读取真实《昆仑》条目的缓存数量。

**删除提示复查**　在上述临时环境使用同一测试命令追加 `-k browser -k retired`，10 项通过。Chromium 验证无辅助索引、无另存录音时，单句预览明确显示从一个音频块移除一条分句录音。未操作真实书库。

### 书库管理的语料更新分页（现行）

```mermaid
flowchart TD
 A[进入语料更新页] --> B[按本地书籍及下载音色查询全部已配置服务的变更记录]
 B -->|服务异常或记录断档| C[列出待处理提示，继续其余检查]
 B -->|有更新| D{同位置的音频摘要一致吗}
 D -->|一致或无重叠| E[合并去重]
 D -->|冲突| F[手动选择该音色的来源]
 E --> G[勾选或全选可更新书籍]
 F --> G
 G --> P[按书和来源提交最多 128 片]
 P --> K[向合成端每次最多取 32 片]
 K -->|旧端仅支持单片| L[最多 4 路并发，按请求顺序回收]
 K -->|压缩包合计超过 16 MiB| M[拆半再取]
 M --> K
 K -->|正常| N[复核正文、位置、旧资产及新包摘要]
 L --> N
 N -->|冲突| C
 N -->|通过| Q{锁内复核版本、正文摘要、目录、索引与旧清单}
 Q -->|已改变| C
 Q -->|一致| H[提交新引用，并发写独立清单，更新整书索引，再释放旧引用]
 H -->|中途停止| I[已提交部分保留，重新检查剩余更新]
 H -->|完成或失败| J[重新核对该书并保留仍需更新的记录]
```

reader_app/web/manage.html 的 bookUpdates 在 /manage#updates 用目录接口和单书 audio-changes 的 voices、check、apply 操作。最多同时检查三本书，每本依次核对各服务，只针对本地有可追溯下载记录的音色。不同音色分别汇总，冲突时全选跳过尚未选定来源的书。选择来源后该音色仅使用所选服务器的更新，其他服务仍可能报告差异。每次最多提交 128 片，停止在当前请求结束后生效。重查时不自动全量核验。任务由页面驱动，操作期间保持页面打开。

**2026-12-30 写入优化**　权威书库的初始化与 `Review.guard` 分别重新读取 `canonical_summary`，使用同一份版本头里的 revision 和 book_md5。旧书库或缺少摘要时仍调用 book_content_identity。原先每批两次调用会触发 canonical_snapshot 渲染和解析整书，只有锁内那次计入写入。编辑来源和逐句核验仍由原流程处理。

`handle` 合并多次下载的不同块，超过 32 MiB 前先提交已有组。同一块跨下载批次时先发布前一组，再读取最新清单。每组至少四份清单时用最多四个线程分别执行 atomic_write_bytes，保留 fsync 和原子替换。任一清单失败时等待工作线程退出后尝试恢复已写清单。

Windows 隔离实测使用 `python -m unittest discover -s tests -t . -v -p test_corpus_transfer.py -k sparse_update`。test_sparse_update_2475 在随机回环端口启动合成端，用两个短 Opus 资产、临时 SQLite 和 2475 份单片清单，消费端直接调用 handle。78 次下载不变，提交从 78 次减至 20 次，写入从 5.815 秒降至 3.063～3.845 秒，清单从 4.002 秒降至 2.086～2.796 秒。断言提交次数、每份清单、旧引用释放和注入清单失败后的恢复。

另按 tests/test_canonical_book.py 的 test_audio_update_guard_uses_current_header 构造 2000 章、每章 120 行的 6740893 字符临时书，预热身份后对空章节音频索引测三次。单次 guard 从 2.769～2.801 秒降至 0.019～0.020 秒。回归要求初始化与复核不加载完整快照，正文修改后拒绝提交。两组计时独立，未复现真实《遮天》书库的音频大小、磁盘负载或远端 Mac。后续在同版本消费端比较写入明细中的版本复核、分块清单、整书索引及数据库提交耗时。

合成端 `audio_changes.request` 在一次只读事务内读取多片，消费端 `reader_app/audio_updates.py` 中的 `Review.fetch_rows` 仅在明确收到旧端范围限制时回退单片。每组待写配方和压缩包不超过 32 MiB。`Review.publish` 先锁内复核版本与旧清单，固定新引用，写入各块清单并一次更新整书索引，成功后再释放旧引用。索引写入抛错时尝试恢复本组清单。进程被强制终止不保证文件级回滚。页面分列下载、校验整理、写入耗时。明确未启动的本机服务在本轮跳过，再次扫描时重试。

隔离验证使用 unittest discover 的 test_manage_corpus_loading.py 和 test_corpus_transfer.py，合计 13 项通过。Chromium 临时网关验证跨服务去重、全选、取消单本、更新后复查和冲突来源选择。test_bulk_update_7335 使用两个重复的短 Opus 资产、真实 SQLite、临时清单和进程内 HTTP 测试客户端，7335 个位置共 230 次请求，更新阶段一次实测 6.516 秒。另测索引失败回退、旧服务与超限拆分。尚未实测 Mac 跨设备整书，后续需对比实际音频字节量和各阶段时间。

**耗时口径**　书库管理页面累计本次操作已成功返回的各批用时。下载包含向合成端发起请求和解析响应。校验整理包含位置与正文核对、压缩包摘要、同块旧资产读取、时间轴及配方检查。写入从调用 `Review.publish` 到返回，包含书库锁、版本复核、读取音频包、SQLite 事务、清单、索引、释放旧引用和关闭连接。每组复用 `corpus_transfer.ReceiveWriter`，保留 FULL 同步与两次事务的先后顺序。页面按累计用时降序展示 `write_ms` 明细。测试 `test_bulk_update_7335` 逐批核对分项与写入总计，旧版只保存总计，无法回溯此前瓶颈。

### 已下载分句更新（现行）

```mermaid
flowchart TD
 A[朗读数据中检查语料更新] --> B{变更记录连续吗}
 B -->|是| C[合并未处理位置和新变更]
 B -->|否| D[提示中止]
 D -->|用户确认全量核验| E[只比较已下载块]
 E --> F{来源和当前正文能核实吗}
 C --> F
 F -->|编辑来源不明| G[拒绝更新]
 F -->|同书编辑且句文或位置不符| H[跳过并计数]
 F -->|一致且音频有变化| I[试听或勾选替换]
 I --> J{版本和音频摘要仍匹配吗}
 J -->|否| D
 J -->|是| K[按块发布并重新增量检查]
```

书库管理选择书籍的「朗读数据 → 检查语料更新」。reader_app/web/manage.html 经 server.py 的 POST /api/library/books/{book_id}/readaloud/audio-changes 调用 audio_updates.Review。只处理有来源信息的共享池下载清单。index.json 的 audio_change_cursors 和 audio_change_pending 按服务、来源书、来源版本、音色和当前正文隔离，完整检查后一起保存。只选部分时，其余位置下次继续核对。初次检查可利用合成端保留的历史记录，缺失历史时可手动核验。全量操作仍需用户选择才下载。

本地编辑须通过 edit_audio.source_header 核实历史下载目录，compatible 对照当前章节同位置整句摘要。改动一个字会跳过整句各片，移位后不猜测对应关系。写入前复核版本与本地清单，更新分块时长和索引，索引写入异常尝试回写原清单。多块中途失败时已完成的块保留，重新检查后继续。

隔离验证使用 unittest discover 的 test_corpus_transfer.py，8 项通过。test_incremental_audio_updates 使用临时双池、真实 Opus、模拟编辑状态与当前分句，验证同块两句一改一留、来源缺失拒绝、断档手动核验及余项再检查。未验证真实书库和跨设备网络中断。后续可增加插句后唯一对齐的测试，未证实位置前继续跳过。

编辑任务并发读取时，edit_audio.listing 先复制任务状态，再读候选版本。若读取期间才完成，下一轮轮询显示完成，避免旧列表提前显示完成。test_reader_edit_audio.py 在临时目录复测插句、重试、回退与播放，15 项通过。未做长时间并发压力测试。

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
- 同步远端语料以前先预览按book/chapter MD5比对匹配与缺失。不同版本章号可以不同，下载URL用远端章号、当地文件用本地章号；维护独立 voice/profile 与可恢复任务，取消不删除已下载成功块。定位 `reader_app/server.py:5659 sync_preview`、`:6159 start_readaloud_sync`、`:6317 cancel_readaloud_sync`、`:6355 pause_readaloud_sync`、`:6388 resume_readaloud_sync`、`:6499 _download_remote_chunk`、`:6634 _sync_one_chapter`。历史逐块实体下载已替代，现行仅使用原压缩语料包（见下文）；已核验旧实体保留读兼容，本机合法虚拟块按需物化播放（`:344 virtual_chunk`、`:2843 resolve_readaloud_file`）。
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


## 10. 书籍管理首屏目录与朗读统计分离

```mermaid
flowchart TD
    A[打开 /manage] --> B[GET /api/library/state?directory=1]
    B --> C[单SQL只读事务：当前书目与已经缓存的身份]
    C --> D{reader持久章节摘要与SQL revision/ID/MD5/规则均一致？}
    D -- 是 --> E[复用精确摘要，无整书分句]
    D -- 否 --> F[当前ID/MD5已知则展示，章节句数字数待统计；缺失ID不沿用旧值]
    E --> G[立即显示书籍卡片与可操作链接]
    F --> G
    G --> H[可见书目优先，单请求最多4本 manage-details]
    H --> I{同站后台详情扫描正在处理？}
    I -- 是 --> J[Busy，稍后重试，不并发扫描]
    J --> H
    I -- 否 --> K[仅缺摘要的书读取当版正文，检查本地索引/目录大小/时长/覆盖]
    K --> L{SQL修订仍一致？}
    L -- 否 --> M[丢弃旧详情，刷新目录]
    L -- 是 --> N[仅批量保存缺失的精确摘要，增量更新对应卡片]
    N --> O{仍有未统计书目？}
    O -- 是 --> H
    O -- 否 --> P[总数就绪，再检查远端可下载/旧语料转换状态]
```

| 条件 | 实现/判据 |
| --- | --- |
| 冷启动慢因 | 旧 `Shelf.ensure_canonical_views` 内存摘要为空时，对每一本完整书都执行 `canonical_snapshot`，即使磁盘 `library.json` 已保存完全一致的摘要。首屏还在 `_book_public` 同步遍历全部本地朗读目录、读取清单与覆盖率。 |
| 轻目录 | 统一 SQL 为权威；`directory_headers` 单只读事务，只取当前书和 `canonical_identity` 缓存，不读章节正文、不重算哈希或分句。无缓存不伪造/沿用旧ID；旧版 `/api/library/state` 不加参数保持原完整结构。 |
| 持久摘要命中 | 当前完整且稳定 `work_id`、`revision`、`book_id`、整书/文件/文本MD5、文件大小、`id_version=2`、MD5版本、分句版本/签名、章节摘要数量全部符合才复用。旧完整状态API同样命中，冷启动不必再解析已核实正文。 |
| 分批加载 | 只有目录响应已渲染后发 `GET /api/library/manage-details?ids=...`；可见优先，单请求最多4本；整站一个非阻塞扫描令牌；每批间短暂让出，隐藏页面停止后续查询，有对话框/后台扫描时自动刷新不重入。详情本地文件扫描不持 SQL/crawler 共享锁，单本缺失摘要才补算；写入精确摘要前再次核对当前修订，一批最多一次元数据写入。不访问合成模型或持有GPU资源。 |
| 显示/竞态 | 未核验的音色、大小、时长、覆盖/数量明确“待统计”，不假报0或全书就绪；统计失败可重试。刷新过程的同一版上次测量保留并标更新中；改变正文不继承旧测量。新目录代数丢弃旧请求，SQL修订再次确认，旧远端可下载状态亦不冒充当前修订。对应卡片增量更新，拖动与文本选区不中断。旧语料Update与朗读弹层仍可用。 |

**实测（同一实际书库只读SQLite快照，15本，20,943,069字）**：旧线上热态 `/manage` 3.4ms、原完整状态接口92.7/83.7ms；从真实生产SQLite以只读备份创建系统TEMP副本、复制 reader 元数据，在独立冷进程复现10.050s（15次全书snapshot）、热态0.082s（0次）。改造后同样真实副本的冷目录0.034s（0次snapshot，降99.66%）；4批全部本地详情0.097s（15本，0次snapshot）；旧完整兼容接口冷启动0.111s（0次snapshot），总字数保持一致。副本未复制正式音频，详情计时不代表大型朗读目录实际耗时；另用包含测试索引/文件的隔离fixture核对字节、时长、覆盖、音色与旧完整API完全一致。所有副本已清理。真实 Chromium 6本首屏145.85ms，在被阻塞详情请求返回前即显示并可搜索，4+2分批、统计中不显示假0。专项3项通过（4.140s）；旧朗读弹窗/深链接/统一书目/兼容状态9项通过（38.415s）。未启动GPU合成或写生产数据；未将隔离实测当成已部署的生产读数。

**业务实现定位**：`ebook_crawler/canonical.py:33 _snapshot`、`:99 directory_headers`；`reader_app/shelf.py:190 _verified_persisted_identity`、`:292 ensure_canonical_views`；`reader_app/manage_catalog.py:17 _row_inputs`、`:65 directory`、`:84 _confirm_summaries`、`:111 details`；`reader_app/server.py:1289 _book_public`、`:9407`/`:9414` 只读接口；`reader_app/web/manage.html:1549 updateAudioSummary`、`:1557 queueDetailCards`、`:1574 loadManageDetails`、`:1617 load`、`:2257 bookCard`；`tests/test_manage_catalog.py`、`tests/test_manage_corpus_loading.py`、`tests/test_local_book_identity_ui.py`、`tests/test_reader_db_bridges.py`、`tests/test_canonical_http_ui.py`。


### 原压缩语料跨服务同步（2026-12-26，现行）

```mermaid
flowchart TD
    A["同步：已固定当前文本及分句版本/音色"] --> B{"本地已有与章MD5及分块范围相同的已核验语料？"}
    B -- 是 --> C["原有物理文件/虚拟清单直接复用，不写盘"]
    B -- 否 --> D{"远端为独立句级压缩共享池，且当前章MD5匹配？"}
    D -- 否 --> E["明确提示先升级或执行 Update 迁移；不走旧下载方式"]
    D -- 是 --> F["每包装最多16块/32MiB，直接读取SQLite已发布refs与原压缩BLOB"]
    F --> G["对端核验书/章/音色/范围、包内容SHA256与采样几何"]
    G --> H{"一致？"}
    H -- 否 --> I["拒绝写入，不动原有数据"]
    H -- 是 --> J["SQLite事务写入实际缺少的pack/asset及本地owner引用"]
    J --> K["写虚拟manifest与章节索引；成功部分可断点恢复"]
    K --> L["阅读/试听时按需解码本机已有压缩语料，复用播放缓存"]
```

| 关键分支 | 实现及边界 |
|---|---|
| 来源/协议 | `GET /api/v1/reader/books/{book_id}/chapters/{chapter}/pool-transfer?voice=...&chunks=...&md5=...`；响应 ZIP_STORED，包含当前发布时间轴和已验证完整独立压缩 pack；不同块共用同一 pack 时包内只传一次。只读源池，不合成、不导出PCM。 |
| 目标持久化 | 接收包前核验当前本地/远端章MD5、音色和分块范围；包内逐BLOB核验SHA256、采样率、样本数及全部实际引用。原始压缩字节入本服务配置的共享SQL池，生成本地路径owner；同包重复导入不重复写入pack、引用或manifest。源端全局合成复用键不导入。发生同原始asset ID但不同压缩包时，建立独立确定性本地ID而不覆盖现有引用。 |
| 失败/断点 | 包上限16块/32MiB，目录4MiB。大包未返回的部分拆小再试。SQL事务先保证完整资产及引用，manifest持久发布后才记章节索引；中断后从已验证本地虚拟manifest补索引，不丢成功块；已下载且章身份匹配的旧实体仅复用播放，缺失数据不生成旧实体块。旧目标、未升级切分、仍有旧式语料或无法确认版本，明确升级/Update迁移，不静默回退逐块远程转码。旧实体重新同步时先迁移或明确清理，不自动删除原件。 |
| 本地播放 | 原压缩包按需解码/组装，不在同步中编解码。不同平台的Opus解码器可能在PCM整数舍入上不同；只对已由导入端验证原BLOB SHA并留下`imported_asset_proof`的便携manifest允许本地解码时这一差异，仍严格验证BLOB、采样几何和时间轴；普通本机生成、语料查重与合成复用的decoded_hash严格校验不变。Reader-only机器可选依赖 `requirements-pool-reader.txt`（NumPy、SoundFile、imageio-ffmpeg，不需模型或GPU）；没有依赖时提示安装，不自动降级旧下载。 |
| 删除 | 当前Reader配置池根和播放器一致。按本地路径owner+generation精确释放，其他书或音色引用仍然有效；只回收无引用资产，不重复存储压缩BLOB。 |
| 局域网 | 全部配置朗读地址（公网域名/IP、私网、localhost）明确直连。原压缩包下载拒绝重定向，不读取系统代理，不更改系统代理设置。 |

代码定位：`synthesis/src/novel_tts/services/corpus_transfer.py export/receive`，`api/reader.py chapter_pool_transfer`，`services/asset_pool.py read/_read_asset/materialize_manifest`，`reader_app/server.py _download_pool_chunks/_sync_one_chapter/_reader_pool_roots/_pool_backend/_release_removed_pool_manifests/_tts_bytes`。

**实测（Windows + Mac，2026-12-26）**：旧真实《遮天》仅下载，约33分钟161块，磁盘39MB、约19.5KB/s；新方案不再调用旧每块物化通道。直接LAN静态313,225B耗97ms，3.22MB/s；健康接口11ms；Mac原urllib配置对LAN没有代理绕过。真实Windows只读《遮天》第101章16块，201个独立压缩pack、1139.7秒音频，3,344,999B BLOB，完整ZIP 3,676,615B，在158.9ms内存导出，无生产BLOB写入、实际发送或转码。隔离Windows真实4块8片段原压缩导出3.5ms、导入11.3ms，原物化+manifest 364.2ms，旧流程为对照；Mac同样数据量导出1.6ms、导入3.3ms。真实Windows生成的11,729B测试包供Mac读取，4/4本机解码时间轴正确，源decoded_hash因平台编解码器不同而非逐采样一致；BLOB逐包SHA完全一致。覆盖旧实体续传不重复下载、精确SQL引用、错误MD5/损坏包拒绝、中断后重放、重复导入DB版本/清单mtime不变，删除一个仍保留另外一书的共享引用。未重启正式服务、未恢复已取消同步或用真实整本书测端到端吞吐；一次静态传输和测试环境数据不能当成全书耗时保证。


### Mac 局域网原压缩语料下载流水线（2026-12-26，现行 / 模拟远端已验证）

```mermaid
sequenceDiagram
    participant U as 下载任务唯一写入者
    participant N as 单网络预取线程
    participant S as 选定局域网服务
    participant DB as 本机共享SQL与清单
    U->>S: 当前章详情及首个精确16块以内原ZIP
    S-->>U: 原压缩包
    U->>N: 预约下一包；末包时预约下一章详情/首包
    par 网络只读预取
        N->>S: 下一个已固定书章/音色/MD5请求
        S-->>N: 最多一个32MiB ZIP
    and 当前包持久化
        U->>U: 重新核对本章缺块与固定身份、暂停/停止
        U->>DB: 校验SHA后单事务资产/引用
        DB-->>U: 已提交
        U->>DB: 原子manifest、章节索引
    end
    N-->>U: 精确匹配的下一包（错预测则弃用）
    Note over U,N: 暂停/取消拒绝新预取；已发只读请求自然收尾，不在后台发布
```

| 环节 | 实现、边界和异常 |
|---|---|
| 邻接请求 | 一个 `DownloadAhead` 对象跟随当前下载音色或单音色同步任务，单线程/单future。当前包已收到即启动下一16块请求，当前章末包预取下一章详情和预计缺失的首包；当前章没有新块也可转到下一章。后台不写池、不改变任务暂停/取消状态，不访问GPU。背景请求体按现有32MiB ZIP/4MiB目录上限，正在处理包之外最多一份已预取或在飞ZIP；部分返回的递归补缺保留原分割，仅处理缺项。 |
| 权威与旧数据 | 主线程重新核对本地文件、合法旧物理及虚拟清单、分块范围，预取书/本地章/远端章/MD5/音色/模式/块列表完全一致才使用；预测不同则仅丢弃未写入ZIP。音色与当前本机索引已固定版不符、远端缺失、书修订变化、损坏包或无旧版本支持时不覆盖、不重新转码。固定canonical ID在包发布前再次核验；预取出错不阻止已有正常包安全落盘。 |
| SQL批次 | 源端按当前块批量读取资产和压缩pack元数据（每次IN至多400），核验一致、明确包预算后才读BLOB并SHA；接收端对目标已存在pack精确字节逐一比较，批查原资产ID，确定性处理冲突，再在原单包事务内批量插入缺少的packs/assets/proofs/refs。不同书既有引用和合成全局键保持不动。相同包重新提交无SQL改变。 |
| 已提交与索引 | 只有任务 owner 线程执行完完整SQL事务、manifest原子发布后才计成功、写章节索引；每章仍fsync保留可靠断点。索引仅浅拷贝必要顶层字段并紧凑JSON原子写，章节及其他业务字段不变；不重复深拷贝已有全书块列表。取消及失败保留已成功项，下一次恢复时由可信清单/索引判定缺项。 |
| 暂停、停止 | 在当前包获取、发布和预取前检查任务状态。暂停停止新请求、恢复后沿原版继续；取消不会使用尚未发布的已预取包。已发HTTP只读请求按原网络超时自然收尾，预取worker关闭后才宣布任务结束，不额外启动真实合成、GPU或写任务。受限内存/超时为安全界限，不宣称网络故障下可立即结束TCP读取。 |
| LAN | 任何配置的朗读服务地址直接走统一 `direct_urlopen`（`ProxyHandler({})`），原包端点拒绝HTTP重定向；不读取环境或系统代理，不修改系统代理和网卡。Mac→Windows配置IP为192.168.0.120；无需经过1080等Internet代理。 |
| 可观测 | `job.pool_transfer`：`requests/failed_requests`、`wire_bytes`（已收到的原ZIP，含因预测差异弃用）、`committed_bundles/chunks/committed_wire_bytes`（实际完成本机发布的ZIP量，不代表去重后的物理新增磁盘字节）、`prefetch_hits`、`http_wall_ms`（含源构包及网络）、`persist_wall_ms`（本机校验/SQL/清单）、`index_wall_ms`、`failed_persists`、`wall_ms/wire_mib_s/committed_wire_mib_s`（自首包请求至最近采样，含暂停和等待）。阶段累计可以重叠，不能相加当总墙时；每真实包/索引一次更新，无逐句锁/每秒轮询。 |

定位（2026-12-26源码快照）：`reader_app/pool_download_pipeline.py DownloadAhead`；`reader_app/server.py:3742 _tts_bytes`、`:6642 _save_sync_index`、`:6730 _record_pool_transfer`、`:6742 _pool_prefetch_allowed/_assert_pool_sync_revision`、`:6777 _fetch_pool_chunks`、`:6796 _queue_pool_chapter`、`:6819 _download_pool_chunks`、`:6849 _sync_one_chapter`、`:6990 _run_readaloud_sync`、`:8268 _download_voice`；`synthesis/src/novel_tts/services/corpus_transfer.py:73 export/:202 _existing_rows/:211 receive`。原协议与远端版本兼容，Mac接收侧不依赖远端改造后才使用预取。

**真实本机已下载语料模拟远端实测**（MacBook Air，2026-12-26）：只读打开本机现有已证明Opus SQLite池（105,991原包，1,918,313,310 B压缩BLOB）；抽取23章181块、1,807真实引用、1,776去重压缩包（41,010,501 B）；原manifest路径owner、实际refs、SHA检查，构包使用实际export；用已经固定的书/章/音色元数据模拟源服务，随机高端口HTTP，固定每请求额外等待5ms模拟已测局域网往返量级。未向Windows发起真实原包下载或合成。每轮独立TEMP目的SQL池/文件；ABBA保持相同源、相同41,010,501 B压缩包和44,313,638 B ZIP实际网络内容、相同输出引用数；冷源首跑与暖源重复存在文件页缓存差异，不能将其解释为物理链路极限。

| 路径 | 实际任务墙时 | 原ZIP端到端吞吐（MiB/s） |
|---|---:|---:|
| 原串行首跑（优化前） | 1.672 s | 25.28 |
| 新版SQL/索引优化，流水关闭，两次 | 1.578 / 1.195 s | 26.78 / 35.38 |
| 同新版，单预取开启，两次 | 0.783 / 0.632 s | 53.98 / 66.89 |

同版对照平均墙时1.3865→0.7075秒，缩短49.0%，每轮22/23包预取命中，下载的原压缩包数、字节量及全部引用相同；本机持久化累计约0.44–0.47秒、网络请求与持久化重叠，实际端到端53.98–66.89 MiB/s（约453–561 Mbit/s，含协议和落盘），不是只统计socket吞吐。原始基线HTTP累计1.084秒，源构包0.735秒、本机接收0.510秒，其中SQL事务0.357秒，故首先消除等待串行，而非单纯增加并发。一份现有252章2,808块索引只读复制到TEMP：旧深拷贝/格式化写26.34/26.75ms，新紧凑原子fsync4.54/4.39ms，章节内容完全一致；磁盘JSON 1,023,692→687,148 B。源端批查询先预算再读取BLOB，接收批量SQL保留每包原子边界；没有增加编码/解码。

**真实LAN核实范围**：Mac执行不经代理的健康GET，实际remote IP 192.168.0.120、TCP连接4.779ms、首字节12.113ms、总17.014ms、路径en0；Mac本机健康GET 2.723ms，正式同步当时为空闲。用户指定用本机合法已下载语料模拟远端，故没有测真实远端大包或网卡最大带宽；上述模拟吞吐不能宣称生产LAN已经跑满或保证整本书速度，Windows源端负载、Wi-Fi实际吞吐与已有去重数据仍会影响表现。

**回归**：`python -B -m unittest tests.test_pool_download_pipeline tests.test_remote_manage_integration tests.test_reader_coverage_bulk tests.test_corpus_transfer -q` 17项中16通过、1项因Mac reader-only未装FastAPI跳过（9.634秒）。包括真实独立Opus压缩包跨章重叠/单写者/断点恢复、暂停阻止新包、取消在飞不写、20块部分包只补缺、坏包不中断其他章、同ID冲突回滚/确定性remap、旧实体拒绝回退、相同包重复无写、代理环境下LAN直连及302拒绝、实际隔离远端管理入口与合规音频播放。模拟源使用只读URI，不改变真实源池、书籍正文或已有语料；测试全部目的文件都在系统TEMP，未修改Windows、未重启本地生产服务、未启动用户同步任务。


多书共享写者、v2大包临时文件（均仅实验开启）、真实四书数据和量化A/B，见 [朗读语料下载接收端与持久化](pool-receive-performance.md)。下面是此前每任务独立连接历史实测，保留用于对照。

#### 全书大池真实下载复测与 SQLite 接收写入（Mac，2026-12-26；源码已实现 / 隔离验证）

**真实生产定位。** 用户在《遮天》下载中看到约55 Mbps。只读采样旧运行实例、未并发发起第二个下载：本机到192.168.0.120路由 `en0`，60.5秒内完成76章/935块，实际已提交203,808,097 B ZIP，端到端约3.21 MiB/s（26.9 Mbps）；HTTP新接收206,344,671 B/累计24.95秒，约7.89 MiB/s（66.2 Mbps，包含源端构包/连接/传输，非网卡峰值）；新完成79个包全部预取命中。Mac接收持久化累计60.59秒、索引1.44秒，两阶段与HTTP部分重叠。该时点真实池约3.12 GiB，155,523独立压缩包、165,436引用；监视表171,554键、10个事务触发器，WAL曾69 MiB、默认SQLite页缓存2MiB/1000页自动checkpoint、FULL同步。管理统计在旧版会重复全库详情扫描、登记监视键并获取写事务，与下载争抢；修复管理统计另见本篇11.3。不能把真实只有几十Mbps归咎于代理或单看网络；此次主等待是本机校验/SQL/发布，不能凭旧小池模拟的54–67 MiB/s推断生产可跑满。

```mermaid
flowchart TD
    A["当前任务单一owner收到已核验原ZIP"] --> B{"已有同一设备/inode的写连接？"}
    B -- 否 --> C["仅mode=rw打开；WAL+FULL+FK；64MiB页缓存"]
    B -- 是 --> D["复用连接，未保留未提交数据"]
    C --> E{"WAL≥128MiB？"}
    D --> E
    E -- 是 --> F["PASSIVE checkpoint：不等待旧读快照"]
    F --> G{"WAL≥256MiB 且仍有已钉住页？"}
    G -- 是 --> X["拒绝新包，保留已提交、可续传"]
    E -- 否 --> H["BEGIN IMMEDIATE；入库/冲突核验/引用"]
    G -- 否 --> H
    H --> I{"单包事务提交成功？"}
    I -- 否 --> J["rollback；不发布该包"]
    I -- 是 --> K["原子manifest，再更新章索引/进度"]
    K --> L{"本次任务或音色结束/取消？"}
    L -- 否 --> A
    L -- 是 --> M["关闭预取和写连接，尾部checkpoint单独计时"]
```

| 条件 | 现行规则和保护 |
|---|---|
| 连接与缓存 | `ReceiveWriter` 仅由当前同步任务owner延迟创建，单线程独占一个SQLite连接，网络预取不写SQL；每包 `BEGIN IMMEDIATE→commit` 或rollback，既有BLOB逐字节相等、SHA/分句/音色/引用核验、先提交后manifest不变。显式 `synchronous=FULL`、FK开启，64 MiB页缓存上限建议值，auto-checkpoint目标32MiB按实际页大小换算（生产4KiB=8192页），WAL可回收保留量64MiB。其他连接配置和全局系统设置不改；绝不关同步。 |
| WAL保护 | auto-checkpoint/保留量不是实时硬上限，旧读事务可能钉住WAL。每包开始前只检查一次WAL文件大小；≥128MiB使用PASSIVE checkpoint，≥256MiB且仍有未checkpoint页则以明确错误终止本次任务，已经提交的包保持可续传。阈值仅约束本下载任务开始新包，其他独立写者和一次有界包本身仍可能让文件超过阈值。数据库所在路径与设备/inode改变、连接不属于本线程或WAL模式不符同样拒绝继续。 |
| 不改为跨章多包事务 | 仍有16块/32MiB网络包和上一节单future预取；不增加GPU/网络线程，不为提高吞吐把多章进度变成未提交内存队列。暂停只停止新工作，已提交保留；连接无未提交数据，在任务/音色finally中关闭。无写连接时（单包直接调用）继续使用原 `pool._tx()`。 |
| 精确诊断 | 现有 `/api/library/sync/active` 与书任务状态 `job.pool_transfer` 增量：`http_timed_requests`、`http_headers_wall_ms`（请求/连接/源准备至收到响应头，非纯源耗时）、`http_body_wall_ms/http_body_bytes`（已成功取得ZIP的body读取，可能存在socket预缓冲）；`persist_zip_sha_wall_ms`、`persist_sql_begin_wall_ms`、`persist_sql_work_wall_ms`、`persist_sql_commit_wall_ms`（事务提交/回滚/旧连接退出）、`persist_manifest_wall_ms`、`persist_writer_close_wall_ms`（可能含尾部checkpoint），`persist_wal_guard_wall_ms/checks`（仅发生防护时，属于BEGIN耗时子集）。每真实包只记录累计一次，无逐句锁或额外轮询；没有观测值不代表0。`persist_wall_ms` 含各接收子阶段，`index_wall_ms` 与writer close独立。1 MiB/s=8.388608 Mbps；网络/SQL并行时累计不能相加成墙时。 |

**大池压力对照（同批现有合法语料，只读原源，隔离TEMP目的库）**：12个实际原Opus ZIP，18.16 MiB、83块；先做155,000无关模拟索引行（314.1 MiB，与真实索引数量接近，但不冒充真实3GiB BLOB池），旧每包连接1.900/2.084秒，单持久2MiB/64MiB连接1.911/1.914秒，仅持久64MiB+32MiB WAL含尾1.724秒。旧第一轮ZIP/SHA 44ms、SQL体987ms、commit812ms、manifest fsync33ms，绝大多数耗在SQL语句/提交而不是ZIP解压或编码。再以50,000关联索引和真实相同10触发器、171,554合成监视键复测；早期4包/8包事务比单包持久连接无稳定优势（分别1.228/1.178 vs1.181秒，含尾），故保留单包事务。最终真实代码ABBA如下：

| 隔离接收（无另一个实际远端下载） | 原ZIP接收+持久+末尾关闭墙时 | 吞吐 MiB/s |
|---|---:|---:|
| 旧每包新连接，两次 | 1.435 / 1.461 s | 12.65 / 12.43 |
| 任务持久FULL连接，两次 | 1.413 / 1.200 s | 12.85 / 15.13 |

平均墙时1.448→1.3065秒（-9.8%），SQL语句约801→661ms（-17.5%），逐包提交576→398ms，尾部关闭单独约114–255ms，已包含在总墙时。四臂压缩BLOB、资产、证明和目标时间轴合并SHA完全相同（`ba41d3e45baf590520143e9bd7853b8ade6599a9332e9cbacc4808f348d437eb`），新增801真实包/808引用。测试时正式下载仍运行，低优先级隔离实测存在磁盘争抢噪声。该结果和管理页避开活跃写任务的修复可减少写入阻塞，但还不能宣称物理LAN跑满；需下一次实际生产下载观察真实body与SQL阶段，旧运行中的任务不会热切换。Windows源及真实池未修改、未启动并行下载或重启服务。

代码定位（2026-12-26）：`synthesis/src/novel_tts/services/corpus_transfer.py:28 ReceiveWriter`、`:97 transaction`、`:313 receive`；`reader_app/pool_download_pipeline.py:44 receiver` / `:50 close`；`reader_app/server.py:3730 _tts_bytes`、`:6755 _fetch_pool_chunks`、`:6801 _download_pool_chunks`、`:6977 _run_readaloud_sync`、`:8256 _download_voice`（此处行号以函数为稳定锚点）。**回归**：`python -B -m unittest tests.test_pool_download_pipeline tests.test_remote_manage_integration tests.test_reader_coverage_bulk tests.test_corpus_transfer tests.test_network_proxy_policy -q`，27项26通过/1可选FastAPI跳过，22.824秒。新增真实SQLite前置读快照钉住WAL/释放后续传、故障触发器整包回滚后复用、FULL/缓存/FK确认、事务提交先于manifest、连接身份以及真实HTTP公开阶段指标测试。全部测试在TEMP，既有真实压缩原语料仅只读，不进行解码/合成，未改用户数据或Windows服务。


### 本项目 HTTP 代理隔离（Mac，2026-12-26，现行）

```mermaid
flowchart TD
    A["实际HTTP请求"] --> C{"外部小说网站的 Fetcher 抓取？"}
    C -- 是 --> P{"EBOOK_PROXY_URL 已配置？"}
    P -- 是 --> Q["HTTP/1.1 或 HTTP/2显式爬虫代理，不继承系统代理"]
    P -- 否 --> R["爬虫直连"]
    C -- 否 --> D{"阅读器浏览器是否连接另一个已登记朗读服务？"}
    D -- 是 --> B["同源 saved service_id + 固定API/方法；后端直连"]
    D -- 否 --> E["后端直连HTTP客户端或本机相对路径"]
    B --> F{"允许的服务ID、来源、路径、方法、体积？"}
    F -- 否 --> X["拒绝；不任意转发"]
    F -- 是 --> G["只连已存服务原地址、流式范围音频、禁止重定向"]
    E --> H{"模型/合成独立子进程？"}
    H -- 是 --> I["仅子进程清除代理变量并设置 NO_PROXY=*"]
    H -- 否 --> J["直接 opener 或 session，不修改父/系统环境"]
```

| 范围 | 现行网络规则、代码位置 |
|---|---|
| 爬虫网页请求 | `ebook_crawler/fetcher.py _session/_http2_client/_proxies` 是唯一使用 `EBOOK_PROXY_URL` 的入口；`service.py` 只将该配置注入Fetcher。配置代理失败沿原冷却重试、错误记录，不改爬取逻辑；详细见 [crawler.md](crawler.md)。 |
| 服务间HTTP | `synthesis/src/novel_tts/platform/net.py:98 direct_urlopen/:110 direct_session` 统一使用独立 `ProxyHandler({})` 和 requests `trust_env=False`、空proxies；公网/局域网/回环相同。`reader_app/server.py:3742 _tts_bytes/:8544 probe_service` 覆盖语料/章块/远端状态/管理探活，原包及其重定向仍拒绝；`ebook_crawler/book_sync.py remote`、`narration.py Narration.render`、`translator.py BmcxTranslator/BaiduTranslator` 同一直接session；两种在线简繁的旧 `proxy_url` 兼容参数即使传入，也忽略代理并明确日志。既有服务内部 `http.client.HTTPConnection`（TTS gateway、canonical、revision、迁移及清理）本身直连，无代理继承。 |
| 阅读器前端 | `reader_app/ds2V2.html:2122 configuredServiceId/:2129 serviceTransportBase/:2136 apiUrl/:2280 saveReaderService/:7738 readerLibraryServiceId` 将可见远端地址与实际通信分离。同源本地服务使用本页路径；异源已登记服务统一用 `/api/library/services/{id}/direct/…`，包括健康检查、语料状态/清单、实际音频、注册/生成、预取创建/查询/取消/音频。未登记地址必须由用户明确点击连接保存才可通信，后端不从查询参数获取任意远端地址；不静默回退到默认音色服务或浏览器直接请求。脱离书库的离线HTML仍可本地阅读，但未登记远端不能通过浏览器直连，需从电子书库打开。服务切换保存按顺序提交，已发旧会话保持原服务ID。 |
| Reader 受限直连通道 | `reader_app/service_transport.py:40 service_route`，由 `reader_app/server.py Handler._route` 及合并AdminServer的ReaderRequest分发。已登记id查到保存的http/https主机及前缀才连接；方法白名单仅真实Reader的健康/voice/config/shelf/状态/章块/音频/预取、明确注册/生成/停止和已存在的阅读器配置/压缩/删除动作。拒绝未知ID、内部管理路径、跨源来源、无同源Origin的写请求、任意URL/重定向/携带认证头；不给远端转发Cookie、Authorization、Proxy-Authorization、X-Forwarded-For等，远端Set-Cookie/Location不传给本页。 |
| 音频/限制 | JSON固定请求体最多32MiB，响应JSON最多64MiB、音频512MiB、错误1MiB；按128KiB流式转发，未知长度先有界临时spool校验，Range仅音频单范围并核对206实际长度/位置。Content-Type限制为JSON/text/plain/音频/二进制，nosniff；错误与超限在响应发布前拒绝，浏览器断连时关闭远端HTTP，预取仍走明确同源DELETE取消。无新增开放代理接口。 |
| 合成及模型 | `platform/net.py:120 direct_child_env` 仅复制给非爬虫子进程的环境，清除大小写各类_*proxy、设置 `NO_PROXY=no_proxy=*`；父进程/系统保持原配置。`reader_app/worker.py LocalSpeech.control`、本地TTS CLI监督/后台子进程、`cli/models.py download` 使用此环境。模型下载独立子进程启动SDK，显式旧 `--proxy` 返回错误提示，不启动下载；健康查询 `cli/main.py _health_ok/_lan_reachable` 与 `cli/doctor.py _port_status` 直连。未改推理/CUDA Graph。本次验收用假SDK，不联网下载模型。 |

此规则针对本项目自身发往其它服务的HTTP。浏览器访问本页的首次连接及系统的透明代理/VPN、用户在浏览器另外打开外站，不由本项目控制；没有修改浏览器或全局网络设置。已保存远端服务如果直连不可达，会按原界面给出失败，不使用爬虫代理补救。

**实际验收（Mac 2026-12-26）**：`tests/test_network_proxy_policy.py` 8项，注入大小写HTTP/HTTPS/ALL_PROXY及系统代理探测故障端，真实HTTP随机端口模拟公开域名/IP、回环、局域网服务；所有非爬虫请求均无一次访问故障代理，只有显式配置的爬虫HTTP/1.1与httpx请求访问专用代理；显式关闭爬虫代理同样直连。实际书籍同步/朗读/简繁、合并AdminServer（本机TTS worker停止仍能访问保存的远端）、探活、音频Range206/错误/非允许路径/非同源/认证头测试、模型假SDK子进程环境通过。真实Chromium故意不能解析远端测试域名，仍经保存service_id同源网关连接；用户新地址显式保存后按新ID连接，不请求浏览器远端URL。最终 `python -B -m unittest tests.test_network_proxy_policy tests.test_fetcher tests.test_urls_and_translator tests.test_rate_limit tests.test_pool_download_pipeline tests.test_remote_manage_integration tests.test_reader_coverage_bulk tests.test_corpus_transfer tests.test_book_sync_bidi tests.test_mock_tts tests.test_reader_canonical_register_ui tests.test_reader_canonical_browser -q` 75项，70通过/5个Mac可选依赖条件skip，29.040秒。正式Mac服务PID34127只读健康GET HTTP200 3.624ms、同步空闲/队列0；未重启、未改生产书库、未真实访问外网/下载模型、未更改Windows或系统代理。


## 11. 查看朗读服务：章节目录与已发布语料矩阵分离

```mermaid
flowchart TD
    A[管理页 / 查看朗读服务 / 选择一本书] --> B[只读 directory 请求]
    B --> C[Worker corpus?directory_only=true 取得章节和音色目录]
    C --> D[本机SQL目录和已核实持久章节摘要匹配]
    D --> E[显示所有章与音色；朗读统计明确待核验]
    E --> F[后台 matrix 请求，携带几何token与本机revision]
    F --> G{旧请求/修订已变化或审计忙？}
    G -- 修订变化 --> H[拒绝旧结果，提示刷新]
    G -- 忙 --> I[稍后重试，不叠加扫描]
    I --> F
    G -- 当前 --> J[Worker corpus?published_only=true，每音色仅一次已发布汇总]
    J --> K[仅目标本地书读索引一次，各章精确MD5核对]
    K --> L{当前远端几何、本机修订及音频索引是否均确认？}
    L -- 否 --> H
    L -- 是 --> M[每128行增量更新音色/章标签，保留勾选和滚动]
    M --> N[启用已核验的下载/仅下载/删除操作]
```

| 条件 | 规则 |
| --- | --- |
| 原选书慢因 | `browse_remote_book` 连续调用 status/voices/分音色status，随后 `identity_for_book` 重算目标整书，还调用 `local_books_brief` 对全部本地书摘要与音频目录扫描；Worker热态虽仅几毫秒，网关却阻塞整个右侧。 |
| 轻目录 | `GET /api/library/services/{id}/browse/{book_id}/directory?local_book_id={work}`；只读worker目录和本机当前SQL头；精确当前chapter摘要可复用，无正文/语料扫描。返回已验证章节位置、文字、音色名，音频大小/就绪未知，不能显示“还没有音频”或启用写操作。 |
| 已发布矩阵 | `GET /api/library/services/{id}/browse/{book_id}/matrix?local_book_id={work}&local_revision={revision}&geometry_token={token}`；单后台扫描令牌，其他请求返回busy并低频重试；worker `published_only=true` 仅查已发布 `variant_stats`（已有音色修订缓存、无重复status/voices），不查未发布断点、音频BLOB/解码或触发合成。仅所选本地书读取各音色索引一次。 |
| 版本安全 | geometry_token绑定服务书ID、整书MD5、规范work与revision、全章顺序/MD5/标题/大小；本机revision变更先拒绝再扫描，返回前再核对。章节仅接受确切MD5匹配（同序号有相同MD5优先，否则唯一摘要）；相同来源文件但旧分句不按章节序号冒充已对齐。旧本地语料章摘要与当前不一致、无可验证章/书摘要或索引读失败不计为已下载，提示待核验并限制操作；同源旧分句可按左侧显式同步当前正文并下载全部流程。 |
| UI并行 | 先显示全部章节和音色，后台精确统计时可搜索、勾选、切书；顺序/服务变化或关闭对话框终止旧读取（不取消下载任务）；请求代数隔离晚返回。逐128行更新，保留滚动/选择，未核验不可下载/删除。旧Worker或网关不支持新增模式则兼容原完整接口，不误报零。 |

**真机性能核验**：真实本机《遮天》1821章、1音色，正式旧右侧GET两次3.151s/3.416s，699,178B；同worker目录6.36ms、status6.55ms、voices2.73ms。对真实书库只读SQLite系统TEMP副本计冷态旧网关10.187s、15次全书snapshot；新网关目录0.023s、矩阵0.030s、0次全书snapshot，1,821章整书/章节MD5、本地对应章、所有已发布块数、总数、就绪、时长、字节与旧结果逐项一致。新网关比较以现有正式Worker只读已发布status实值适配成新增published响应，未将模拟新接口当作正式部署性能。临时副本仅书目元数据与正文数据库，未复制音频；另有真实隔离worker已发布音频/未发布断点验证与本地索引MD5真值测试。真实Chromium打开管理服务弹窗，270章69.85ms首屏；统计阻塞时切书并勾选、旧响应不覆盖、回切270章逐批更新、旧接口回退通过。最后专项2/2（3.126s），Worker发布/目录测试2/2、原管理首屏与弹窗5/5通过。未执行正式下载、删除、合成或重启。

**代码定位**：`reader_app/browse_catalog.py:20 _geometry`、`:57 _candidate`、`:74 _identity`、`:101 _align`、`:127 _local_cells`、`:174 directory`、`:186 matrix`；`reader_app/routes.py:14 ReaderRequest._route`；`reader_app/web/manage.html:4974 loadBrowseDetail`、`:5022 browseChapterMarkup`、`:5036 patchBrowseChapters`、`:5169 updateBrowseSelection`；`synthesis/src/novel_tts/services/library.py:7497 corpus_detail`、`api/reader.py:868 book_corpus`；`tests/test_manage_browse_loading.py`、`tests/test_corpus_sql_inventory.py`。


### 11.1 已选书刷新优先与跨机核验

- 现行 Windows 源码：在朗读服务已选书时，点击“刷新”或再次打开同一服务，先独立执行右侧目录/矩阵，返回后再后台更新左侧完整书单与可下载提示。左侧慢扫描不再挡在右侧的读取路径前。左侧书单新增/删除仍正常更新；请求代数核验阻止晚返回覆盖新选择，关闭弹层只停止读取，不中断下载任务。
- 本机已持久采用远端分句合同的书，轻目录缓存验证以这本书权威 `book_id_contract` 中的真实 MD5/分句版本、签名、ID、revision及摘要为准，不能强制按本机默认分句重算。缓存缺失不沿用旧摘要。
- 跨机旧版读取证据：从 Mac 真实服务通过已配置 Windows 服务查询《遮天》1821章，旧右侧3.7045s / 3.5569s（701,999B），旧管理状态496.3ms（15本）。Windows已实现并验证右侧优先；在新的 Windows 代码同步并启动到Mac之前，不宣称Mac线上已改好。
- Windows真实Chromium 270章73.83ms目录先显示，验证矩阵阻塞切书、全部逐行刷新、旧服务回退、点击刷新时故意延迟完整左书单仍能看到右侧更新。`tests.test_manage_browse_loading` 2/2；远端不同分句合同缓存、原下载升级及校验回归另测。定位 `reader_app/web/manage.html` `refreshBrowseRightFirst` / `loadBrowseDetail`；`reader_app/shelf.py:_verified_persisted_identity`；`ebook_crawler/canonical.py:directory_headers`；对应 `tests/test_manage_browse_loading.py`、`tests/test_remote_split_upgrade.py`。未中断或重启任何Mac服务。

### 11.2 Mac 读书与管理全链路阻塞修复（2026-12-26）

**范围与现状**：Mac 阅读/管理网关；第一阶段已运行验证，第二阶段本地虚拟朗读统计批量校验已实现并通过隔离及实库只读验证。Windows 未修改。旧路径兼容保留，但新页面只使用轻量接口，不让远端可下载提示或本地语料核验成为读书前置条件。

```mermaid
flowchart TD
  A[打开阅读器或管理页] --> B[原子JSON快照和SQL只读目录事务]
  B --> C[立即显示正文书目 / 进度 / 书签]
  C --> D{继续阅读还是查看朗读服务?}
  D -- 阅读 --> E[仅当前书header及SQL正文快照]
  E --> F[严格当前revision/MD5; 返回正文]
  F --> G[之后异步记录最近阅读/核验选书语料]
  D -- 朗读服务 --> H[一次远端book list + 本机精确书目匹配]
  H --> I[立即显示左书单; 未知语料明确待核验]
  I --> J[选书章节目录, 后台已发布语料矩阵]
  C --> K[后台本地朗读统计 1–4本]
  K --> L{传统块还是SQL虚拟清单?}
  L -- 传统 --> M[文件与索引实际存在]
  L -- SQL --> N[最多128清单一批元数据校验]
  N --> O{文件签名与DB/WAL版本完全一致?}
  O -- 是 --> P[短期复用已验证覆盖]
  O -- 否 --> N
  M --> Q[真实句区间覆盖]
  P --> Q
  Q --> R[累计墙时达2s后先返回本批已完成书; 余项递延]
  H --> S[连接失败/超时; 显式刷新重试]
  K --> T{统计忙或请求超时?}
  T -- 是 --> U[有限重试后统计未确认; 不显示虚假0]
  T -- 否 --> R
```

| 判断条件 | 现行处理与约束 |
|---|---|
| 局部读目录 / 已有写锁 | 原子替换的JSON和同一SQL读事务，不获取 crawler/reader 全局写锁，不写canonical cache。管理GET `/api/library/state?directory=1`；阅读HTML的boot，`/api/library/books?directory=1` 与 `/api/library/books/{work_id}?directory=1`。没有经过核验的身份统计明示待确认；不用旧revision。 |
| 阅读正文 | `/api/library/books/{work_id}/edition` 仅读目标work的SQL一致快照；已保存远端分句合同仍严格校验，一般缓存缺失可仅计算、不写缓存；不重新推送/合成。浏览器核对meta与edition revision。正文先响应，最近打开时间经单后台writer合并记录；进度/书签读取为独立原子快照，写入/迁移继续持锁。 |
| 远端窗口 | `GET /api/library/services/{id}/browse?directory=1` 只取已配置服务的一份book list和本机身份头；不调用全书 `local_books_brief`、不扫描音频、不请求所有远端corpus。未选书条目的 `downloadable_state=pending`、数量null，选书后由真实chapter matrix更新该书可下载提示。切换/关闭取消旧请求，书单请求18秒超时明确重试，旧服务完整接口兼容。远端available扫描每服务预检并读取一次catalog、每本书一次本地索引，避免全体public读锁与重复查列表，已完成书逐本发布。前台可见页面扫描中每5秒取状态；不从状态接口重复启动扫描。 |
| 本地统计 | 单guard防止重复多书扫描；每批最多4本，约2秒后先返回已完成书，`deferred` 仅列尚未开始的book ID；UI不标失败或0，对其继续排队。缺失衍生摘要仅计算目标书；确需写入身份缓存且写锁忙时返回可重试失败。已确认统计不会再被不必要的摘要维护写锁拖住。每请求20秒超时（冷态实库大书接近10秒，保留有界余量），忙时最多8次重试，终态“朗读统计失败/待确认，请刷新”，已确认项正常展示；刷新可恢复，不无限转圈。已不存在的旧同步任务404结束状态轮询，不取消或重启其它任务。 |
| SQL覆盖率 | `_corpus_audio_files` 中物理块只查实际目录；现代虚拟块按128份一批使用 `AssetPool.validate_manifests` 核验已存在owner/generation、资产采样几何及pack字节长度，仅SELECT元数据、不读取波形、不解码。历史无owner/generation特殊记录沿用原逐条校验。校验结果只供统计提示，不授权实际播放/删除。历史第二阶段在候选manifest全有效且文件mtime/ctime/size/inode+pool DB/WAL签名前后完全一致时进程内缓存64目录、60秒；该TTL策略已由§11.3持久、按依赖变化失效的索引替代。空WAL与不存在WAL均表示无新增提交，非空WAL纳入签名。 |

**旧版实际根因与实测**（Mac 15书，2026-12-26）：原 `/remote-availability` 本身只读扫描快照约17ms；真正阻塞的是完整 `/browse`（55s客户端超时）与共享写锁上的多书扫描。原本地目录8.681s，阅读HTML/meta/edition/进度/书签在独立检查均15s超时。已确认同一Windows远端原始book list仅56ms。因此不是网络连不上。新进程真实接口实测：本机目录15本0.212s、Windows远端目录15本0.494s；真实《昆仑 全集》HTML0.214s、目标header0.173s、精确309章/6.96MB edition 1.238s，MD5/ID/revision相符；进度0.001s、书签0.019s、采集台dashboard 1.142s（0任务）。这些均HTTP200。

**第二阶段实测与边界**：新进程本身已恢复阅读和目录，但本地音频统计guard仍被旧 `_corpus_audio_files→virtual_chunk→AssetPool.validate` 单块SQL验证耗住：实际6本共约9430虚拟块；进程采样主要在SQLite B-tree索引与页读取。真实《灵飞经》128份原逐条验证0.484s、128份批处理0.038s（同128全通过）。全书1462份，以相同实际目录及数据库只读元数据在单进程A/B：旧6.053s，新冷2.854s，热缓存0.006s；有效清单集合1462/1462完全一致。真实数据没有进行删除、迁移或音频重编码。第二阶段已在Mac运行并验证15本实际书籍全部统计就绪（没有重置真实语料）。

**隔离验收**：18项reader/manage/header/progress/书签联合通过（第一阶段，28.996s）；真实Chromium在远端故意挂起且另外线程占用全局写锁时，继续阅读270章161.25ms、HTTP HTML/header/edition共20.09ms，两个管理目录共4.99ms。6本管理首屏86.26ms、服务目录/270章首屏79.89ms、统计请求故意卡住8.0s后进入错误终态并可刷新成功；统计余项递延测试通过。另130份隔离真pool引用：现代清单按128+2批查询，不调用单条校验/解码；热缓存复用，释放任一引用、改变manifest立即使该块覆盖失效且保留其它引用。没有启动真实TTS或同步任务。

**实现定位**（当前行号快照 2026-12-26，函数名为准）：`reader_app/manage_catalog.py:66 directory`、`:86 reader_row`、`:97 book_header`、`:134 details`；`ebook_crawler/canonical.py:112 directory_headers`、`:126 reader_snapshot`；`reader_app/shelf.py:856 edition`；`reader_app/server.py:405 _virtual_coverage_names`、`:1233 _corpus_audio_files`、`:1663 _scan_remote_availability`、`:1767 boot`、`:2519 schedule_mark_opened`、`:4863 browse_service`；`reader_app/browse_catalog.py:57 local_directory`；`reader_app/web/manage.html:1574 loadManageDetails`、`:1676 loadRemoteStatus`、`:4825 browseListPhase`；`reader_app/ds2V2.html:3047 loadLibraryShelf`、`:3153 openShelfNovel`、`:8021 checkCanonicalEdition`。回归入口 `tests/test_manage_catalog.py`、`tests/test_manage_browse_loading.py`、`tests/test_reader_coverage_bulk.py`、`tests/test_reader_progress_read_only.py`。

**第二阶段上线校验（真实Mac 2026-12-26）**：15本通过9次单队列请求，9次分批共38.509s（含每批主动让出0.65s），15本全部 `detail_state=ready`、0错误/陈旧/遗漏。冷态《遮天》9.236s、《听雪楼》9.778s超过历史8秒UI限时，故将单请求限时调整到20秒，不影响书目首屏；《灵飞经》5.598s。真实书目目录0.070s、Windows服务15本书单0.110s；《昆仑 全集》目标header0.071s、HTML0.032s、309章edition 1.070s，真实MD5/revision一致；Windows章节目录0.046s、矩阵0.062s（远端309章统计已确认，目录geometry一致）。该书本地旧朗读索引属于不同分句版本，矩阵明确未核验，禁止把旧语料误认成当前分句数据。

20秒限时真实Chromium回归：故意不返回统计，20.04s后显示终态统计失败、总数保持未知而非0；手动重试模拟10.1s冷查询，10.18s正确就绪，未在历史8s限时错误中断。

### 11.3 持久朗读统计索引（Mac已部署；以下为首次实现隔离验证）

冷统计不是合成：它是读本地索引、计算物理文件大小与时长、核验分句区间是否覆盖全书、检查虚拟清单所引用的SQL资产及owner的真实发布位置。旧管理详情与远端可下载差异扫描各自重复执行这些操作，进程内60秒TTL还会无条件重新读清单、逐资产SQL。历史实测大书单次9秒以上。新机制按实际变化重建，不按时间失效。

```mermaid
flowchart TD
  A[书卡统计 / 远端可下载扫描] --> B[当前book_id revision splitter与章摘要]
  B --> C[每音色一次轻量文件stat指纹]
  C --> D{持久条目与身份/文件指纹一致?}
  D -- 否 --> F[同一音色singleflight 合并并发miss]
  D -- 是 --> E{受监控SQL owner或asset有真实变更?}
  E -- 否 --> G[复用SQLite已验证音色区间/时长/局部矩阵]
  E -- 是/日志不可信 --> F
  F --> H[解析当前索引及实际传统块/虚拟块]
  H --> I[虚拟块128批元数据及完整owner位置验证]
  I --> J{分句身份/资产/文件前后均可信?}
  J -- 否 --> K[明确未核验，不缓存不伪造全覆盖]
  J -- 是 --> L[原子写入派生stat-index]
  L --> G
  G --> M[按音色区间合并书籍统计与本地语料差异]
  M --> N[先返回已完成的书; 无额外TTS/GPU任务]
```

| 触发条件 | 处理和判定 |
|---|---|
| 首次/进程重启/同一书多音色 | `data/reader/reader-stat-index.sqlite3` 派生缓存按当前work、实际音色目录和版本键保存，不储存PCM、音频BLOB或电子书正文。每音色记录源revision、整书/章节MD5及文件meta签名、索引时长、真实有声块、已覆盖句区间、局部章/音色矩阵，最多4096个键。原子SQLite UPSERT。每书从这些既有音色摘要合并区间，不再重新解析清单。缓存不以TTL失效。 |
| 正文/分句或文件变化 | 仅对应书/音色的signature改变；目录/文件改名、增加、删除、原地改写（含恢复mtime）、硬链接数量等用文件dev/inode/mode/nlink/size/mtime/ctime检测。没有可信的持久文件事件日志时不能只看上级目录mtime（原地改写不会更新它），因此保留一次轻量`scandir/stat`指纹，而非再读清单内容或音频。核验前后指纹变化不缓存，不声称完整覆盖。 |
| SQL虚拟块 | 在本机现有pool内 idempotent 建立派生的 `reader_coverage_meta_v1`、`reader_coverage_watch_v1` 及触发器。只注册已经查过的owner和asset ID，最多500,000键；refs/asset/pack在SQLite提交中的实际增删改使相关已跟踪键版本更新，pack变化通过assets.pack索引传给引用该pack的asset。正常未跟踪新出版/下载不改变其他书的缓存；删除旧watch使日志instance轮换。不是无限增长的事件日志，也不自动删除他人可能依赖的watch。达上限不再登记新键，相关结果不作持久可信命中。 |
| 缓存验证 | 打开只读pool检查DB路径/inode、journal instance、当前epoch和触发器定义；若版本推进，只查revision更新的键并和该音色的依赖集合求交。无相交仍复用并推进水位。owner完整position→asset必须与recipe一致（不再只查owner存在），所有资产长度、采样率、pack几何及字节长度实际验证，仍不读音频BLOB、不解码。外部SQLite正常DML同样经过触发器；删除/改写共享引用只使消费者失效。pool替换、日志缺失/触发器变化、版本回退、同一不可变asset或pack被异常覆盖均不复用旧证明。已跟踪不可变资产异常覆盖标为待核验，不靠同长度假定音质一致。统计不是逐音频内容校验；直接修改SQLite原始页/同尺寸BLOB损坏并非本文所承诺的音质完整性验证。 |
| 并发、失败 | 同一work/voice及签名只允许一份在途校验，其他调用合并等待（最多16s），不持crawler/reader全局写锁。pool忙时写journal只等0.25s，若未能建立可信追踪，不持久复用虚拟结果；本次只读校验遇到pool版本变化或缺失owner/asset、旧分句、损坏索引，明确“朗读语料待核验”，不伪全覆盖、不缓存失败。如果旧音频仍在但旧版本身份不符，实际物理大小等仍可显示，不假装当前语料已准备完成。未下载章节是已确认的部分覆盖，可以持久保存，不等于核验失败。 |
| 其它等价周期任务 | 管理详情与remote-availability复用同一局部矩阵和统计索引，不再分别读本地所有index/SQL。远端发布状态可能从另一设备变化，保持原低频网络快照，不能把未查远端时的旧结果当新状态。只读Update检查也使用轻量SQL目录、相同文件指纹持久旧语料inventory，校验共享目录归属后才可复用；明确用户点击Update时的preview/实际转换仍走完整实时位置、分句及音质验证，不用统计缓存授权删除。少量旧版按需播放/预览接口的进程内virtual-name缓存也取消时间TTL，按文件和pool快照变更失效。 |

**验证数据（2026-12-26，真实实库仅只读）**：Mac 15本17,777个实际目录项的完整文件metadata指纹0.2659s；真实《灵飞经》1462份文件反复fingerprint 0.0060/0.0052s，签名一致，无正文或音频读取；真实pool首128条完整owner位置/几何128/128均通过。对512份隔离真实虚拟清单、同一temp SQLite pool，冷验证79.71ms、新Shelf持久热复用2.91ms（同时断言不再调用索引解析或pool校验）。4000条未跟踪ref事务插入测试中位8.01→10.95ms，新增2.94ms约0.74μs/条（仅SQLite元数据写入，不是完整下载端到端）。真实第一阶段历史9.236/9.778秒冷校验仍保留为基准；持久索引部署后应仅变化的音色重新承担冷校验。

**回归**：`tests.test_reader_stats_persistent` 6/6，通过新Python进程冷启动持久命中且禁止重新读index/SQL验证、不同音色/书籍精准失效、真实共享引用外部SQL删除单位置、恢复、无关新发布不失效、原地文件改变并恢复mtime、不可变资产改写、触发器丢失，及并发singleflight和旧语料inventory复用。最终persistent+reader bridge+progress+原bulk+迁移gateway联合17/17，通过。真实Chromium旧目录、继续阅读、20秒超时重试等回归全部通过；另可选真实合成worker迁移测试因Mac未安装uvicorn不能运行，不计为通过。没有在生产pool建立任何journal表/触发器或stats文件（只读sqlite_master核实），没有重启生产服务；待部署后观察book cache hits/misses和实际首/次更新。

**代码定位**（当前快照 2026-12-26）：`reader_app/stats_cache.py:43 folder_snapshot`、`:98 _cached`、`:120 _persist`、`:133 _virtual`、`:187 _singleflight`、`:220 _compute_variant`、`:285 inspect`、`:336 migration_inventory`；`reader_app/coverage_journal.py:19 _trigger`、`:73 watch`、`:123 current`、`:146 exact_refs`；`reader_app/server.py:1374 _book_public`、`:1643 _scan_remote_availability`；`reader_app/audio_migration.py:77 _catalogue`、`:92 _local_scan` 与原 `:234 preview_local`、`:259 start`；`tests/test_reader_stats_persistent.py`。


### 11.4 正在下载时管理卡片的朗读统计（2026-12-26；同步冷检已由11.5替代，其它规则保留）

现有持久统计必须与当前下载写入分离，不能因为一首长书的冷核验阻塞整个书架或把正常等待标记成失败。管理页显示上次核验的数据及时间和当前状态；真正播放、下载、删除仍经原完整身份/语料验证，不使用展示快照授予权限。

```mermaid
flowchart TD
    A["管理目录：精确书籍身份"] --> B{"同书同正文版本同朗读路径的上次核验快照？"}
    B -- 有 --> C["立即显示大小/时长及上次核验时间"]
    B -- 无 --> D["待核验，不显示虚假0"]
    C --> E{"本书正在下载/写入？"}
    D --> E
    E -- 是 --> F["等待任务结束；卡片既有任务进度独立更新"]
    E -- 否 --> G{"只读文件指纹和精确引用缓存命中？"}
    G -- 是 --> H["返回当前核验值，不等待冷检锁"]
    G -- 否 --> I{"其它朗读任务写入 / 冷检门忙？"}
    I -- 是 --> J["等待，不判失败；保留上次值"]
    I -- 否 --> K["单冷检门；先返回已经完成的书，余项随后处理"]
    K --> L{"真实核验通过？"}
    L -- 是 --> H
    L -- 暂时忙 --> J
    L -- 否 --> M["明确原因；上一有效快照不清空，旧正文不复用"]
```

| 条件 | 实际处理 |
|---|---|
| `state?directory=1`（管理页） | 只读当前目录，批量读取现有 `reader-stat-index.sqlite3` 中单独的卡片快照条目。快照仅保存上次确切核验的大小、时长、覆盖状态等标量及 `audio_checked_at`；key含稳定书ID，签名含当前正文revision/MD5/book ID、正文大小/修改日期及实际朗读路径。身份未确认、版本/路径改变时不沿用旧值。用于其它阅读/同步入口的纯目录仍不返回这些历史字段。 |
| `manage-details` | 同时请求1–4书。首先尝试只读快车道：文件metadata及变更journal精确时直接响应；空目录也能只凭目录确认没有语料。冷扫描独立串行，先返回可用结果，`deferred` 指本次未处理的其余书；单书因写入/冷检门/暂时SQL不可用进入 `detail_state=waiting`，`retry_after_ms=15000`，不是`error`。快车道不占冷检门，不为期望命中写journal或更新缓存token；已完整登记的watch集合读取验证，无需再预留pool写锁。 |
| 活动下载 | `active_audio_writers` 非阻塞读取sync运行任务。目标书不扫描不断变化的目录；其它书可只读复用当前缓存，但冷检统一推迟到写入结束。任务已有进度条继续显示实际下载和章节进度，不把当前尚未核验的片段当已发布语料。远端可用性后台活动期也只查有证据的非目标缓存，无局部确证则不取昂贵远端矩阵。 |
| 前端 | 每个请求最多20s；busy/waiting本次结束，不再每0.5s重查8次，不把暂时忙置红。已核验数据更新中/等待/真实失败仍显示上次核验时间、大小及时长；真正不同正文丢弃旧快照。30s静默轮询仅取目录/运行任务，不重新请求所有已返回统计的书；新书、改变正文、已到退避期的等待项或明确操作才触发对应统计。任务结束时仅目标书与之前等待的书重新检查。单卡“重试统计”只请求本书；全局手动刷新仍可显式核验全书架。后台目录仅更新变化的卡片，保护滚动及选区。 |
| 数据安全 | 上次核验快照不保证此刻文件仍在，也不用于授权删除/播放。外部未受本服务控制的文件或SQL修改，下一次确切核验时根据11.3真实依赖失效；静默目录轮询不冒充重新核验。写入期冷统计不会抢下载事务；旧版本未确认值不会伪装成完整覆盖。 |

**实库只读诊断**：当《遮天》后台下载处于running，真实15书目录返回39ms；无关《灵飞经》的旧版单书详情只耗2ms却返回`busy=true, books=[]`。服务访问记录出现每批4本同URL约0.5s连续8次重试，30s后重复全书架。旧持久索引实际17个条目（6个正向已核验）；原全局锁与前端回退把临时忙误显示成统计失败。新版未重启/未改变正在写入的实际数据库。

**隔离验证**：真实HTTP临时书库同时持有冷检门，书A正在写入、书B已核验、书C冷缓存，目录与三书混合请求6.64ms；A待核验且绝不扫其目录、B正常返回、C待核验且不冷检。修改B正文revision后不复用旧快照；释放写入后C成功核验。真实 Chromium 初始1次详情、执行静默30s轮询回调新增0次详情、单卡手动重试只查1本；真正失败保留上一有效大小及日期，旧有首次6卡198.96ms、20.07s超时终态与10.19s慢成功回归均通过。另用真实临时SQLite pool持有`BEGIN IMMEDIATE`竞争写锁，只读缓存命中+已登记watch复核共1.87ms、无深检或pool写保留；原精确依赖、外部SQL变更、重启复用与阅读入口13/13联合通过（本次512清单冷72.09ms、持久热3.54ms）。本次测试均在临时目录、隔离端口，不执行真实下载或停止服务。

**代码定位（2026-12-26）**：`reader_app/manage_catalog.py:66 directory`、`:145 active_audio_writers`、`:156 details`；`reader_app/stats_cache.py:107 _cached`、`:158 remember_card`、`:166 previous_cards`、`:344 inspect`；`reader_app/coverage_journal.py:73 watch`、`:135 current`；`reader_app/server.py:1374 _book_public`、`:1643 _scan_remote_availability`；`reader_app/web/manage.html:1549 updateAudioSummary`、`:1575 loadManageDetails`、`:1633 load`、`:2315 bookCard`；`tests/test_manage_catalog.py:95 test_active_writer_preserves_previous_and_unrelated_ready_without_cold_scan`、`:203 test_chromium_writer_waiting_previous_and_no_repeated_shelf_scan`。行号会随源码同步变化，以函数为准。


### 11.5 统计任务独立后台化（2026-12-26，Mac 源码已实现、隔离验证）

实机《遮天》约2万朗读块下载自然完成后，首次全量核验已超过25秒，原20秒HTTP统计限时不再合理：下载已完成不等于统计已完成。因此不继续增加HTTP超时时间，将**核验任务**与**状态查询**彻底分开。

```mermaid
flowchart TD
    A["/manage-details：当前书目轻目录 + task scope"] --> B{"同书/正文版本/朗读路径在途任务？"}
    B -- 是 --> C["立即返回原job_id和状态"]
    B -- 否 --> D{"当前书正在写入？"}
    D -- 是 --> E["waiting：保留11.4上次快照"]
    D -- 否 --> F["创建至多512书任务表，快检队列"]
    F --> G["独立单快检 worker：只读文件指纹/持久索引"]
    G -- 命中 --> H["ready：返回当前核验并持久化快照"]
    G -- 未命中且无写入 --> I["另一个单槽冷检 worker"]
    G -- 写入期未命中 --> E
    I --> J{"每128清单/SQL批、64章/1024watch条目有写入？"}
    J -- 是 --> E
    J -- 否 --> K{"当前正文和路径仍精确匹配？ 核验成功？"}
    K -- 成功 --> H
    K -- 版本或路径改变 --> L["stale：拒绝借用旧结果"]
    K -- 真异常 --> M["error：说明原因并保留上一有效数值"]
    C --> N["浏览器2.5s一次合并状态查询，最多64书"]
    E --> N
    H --> N
    L --> N
    M --> N
```

| 分支/契约 | 当前实现 |
|---|---|
| HTTP 请求 | `GET /api/library/manage-details?ids=...&refresh=1` 最多4书，只读取精确目录并登记任务；不遍历语料目录、不读取所有清单、不在HTTP内等待冷检。普通轮询 `&poll=1` 最大64书，读取已存在状态，不将轮询称作重新核验。`detail_job_id`、`detail_phase=fast/cold`、`detail_state=queued/running/waiting/ready/error/stale`、`detail_elapsed_ms`、`retry_after_ms` 区分排队、运行、终态。 |
| 任务范围与重入 | 以稳定书ID、当前revision/MD5/book ID、朗读路径及外部正文文件身份定scope，同scope在途任务，无论刷新或重新进入页面，都复用同一job ID。独立单快检槽可在大书冷检期间完成其他小书/缓存命中。最多512条任务，旧终态可淘汰，过期排队不会无限积累；异常 worker 捕获并返回明确终态。当前进程管理在途状态，关闭或刷新网页不取消它；服务重启中断的尚未核验工作由下次页面请求安全重新登记，已完成的书/音色统计仍在11.3和11.4持久索引中。 |
| 让出写入 | 下载写入开始时，活动目标书不查；快检只读不抢pool写锁，冷检在开始以及每128清单/引用批、每64章、依赖watch注册1024条边界非阻塞检查任务状态。已开始单次短事务可以结束或回滚，后续停检等待；共享已完成音色的有效统计不丢。自动远端可用性扫描仅请求已核验本地缓存，没有确证则不发每书昂贵远端矩阵；用户明确查看某本书的真实矩阵仍按原入口核验。 |
| UI | 初始批最多4书，后续合并轮询每2.5秒且页面不可见即停止轮询，服务端在途任务继续。`queued`/`running` 显示后台队列/长书核验和实际累计秒数，不显示虚假百分比。20秒只限制单次HTTP传输，传输未返回不判后台失败（有界退避后等待状态），真正后台error才显示明确未确认/失败；已有同版本快照始终保留。静默目录更新不触发全书架重检；任务全部终态后再发低频远端状态/迁移库存请求。 |
| 结果安全 | 完成前复核书籍revision和真实朗读路径；异版本拒绝旧结果，新登记不会重复消费旧任务。未确认覆盖不证明整书可播放。队列与快照均不修改正文/音频引用，用户播放及删除仍走真实校验。 |

**实测与回归**：真实现网旧《遮天》冷首检 >25s 为改造触发条件（此前新部署目录 78ms）。隔离真实HTTP在冷检线程阻塞期间，初次与重新连接均小于0.5s，另一本小书返回ready；真实Chromium故意让冷检持续20.5秒，显示“后台长书核验中”且无统计失败，重载页面及再次请求共享原job ID，实际深检仅1次；释放后变ready，真正后台异常才保留旧统计并显示“更新未确认”。异步管理+持久索引12/12通过；最终路径/revision核验、写入让出、旧持久索引以及读书/右侧目录联合回归15/15通过。当前源代码验证均为临时库，不在真实库执行测试写入。生产实例重载后应再直接以真实《遮天》验证 HTTP 快速返回、后台实际完成时间及完整性。

**代码位置（2026-12-26）**：`reader_app/manage_catalog.py:147 active_audio_writers`、`:180 _compute_detail`、`:233 _DetailJobs`、`:322 details`；`reader_app/stats_cache.py:185 _virtual`、`:357 inspect`；`reader_app/coverage_journal.py:73 watch`；`reader_app/server.py:1374 _book_public`、`:1643 _scan_remote_availability`、`/api/library/manage-details` 路由；`reader_app/web/manage.html:1575 loadManageDetails`、`:1650 load`、`:2332 bookCard`；`tests/test_manage_catalog.py:113 test_long_cold_worker_returns_immediately_and_deduplicates`、`:132 test_chromium_long_job_reload_and_true_failure_preserves_previous`。


### 11.6 管理卡片朗读大小的实际口径（2026-12-26，Mac 源码已实现）

单句 SQL/Opus 资产池的音频不存储在书目录。旧卡片将 `audio_size`（目录文件长度）写成“本地朗读数据总大小”，因此大型已同步图书显示几百 MiB 而实际引用的编码包达数 GiB。新卡片分开三种不可互换的口径，并额外列出目录内独立音频文件长度。

```mermaid
flowchart TD
    A["第11.5节后台统计任务"] --> B["已有文件metadata指纹：目录全部文件/独立音频文件"]
    A --> C{"已核验当前coverage缓存与引用token？"}
    C -- 新冷核验 --> D["原几何校验SQL同时返回 pack ID、实际字节、整包标志"]
    C -- 旧coverage缓存 --> E{"同证明的尺寸索引存在？"}
    E -- 是 --> F["仅复用标量尺寸，跨音色时合并持久pack集合"]
    E -- 否 --> G["后台一次性通过已核验owner/asset索引补尺寸，不重读原清单"]
    D --> H{"每次引用对应完整独立包且代际明确？"}
    G --> H
    H -- 是 --> I["累计实际压缩包字节 / 逐引用"]
    H -- 否 --> J["逻辑字节待确认；不假设切片线性压缩"]
    I --> K["按本书pack ID并集去重，保存在独立尺寸表"]
    J --> K
    F --> L["管理卡片：目录、逻辑及去重独立显示"]
    K --> L
    B --> L
```

| API及页面项 | 精确口径 |
|---|---|
| `audio_directory_bytes` / 旧兼容 `audio_size`（目录文件） | 本书朗读目录所有文件的 `stat().st_size` 总和，包含清单、索引、旧独立音频等；不包含SQL池，不是文件系统已分配块或可释放空间。 |
| `audio_directory_audio_bytes`（目录内音频） | 上述目录文件中现有 `.wav/.opus/.ogg/.mp3/.m4a/.flac` 等音频文件的实际长度，已包含在目录文件内，不再相加。物理旧音频同样真实计入。 |
| `audio_pool_logical_bytes`（SQL逻辑引用） | 已核验的语料清单所引用的完整独立编码包，按真实引用位置累计 `packs.bytes`，重复使用同一包会重复计入。原生整包的一部分、多个无法分辨的引用代际不具有精确独立压缩长度，此时 `null` 和 `audio_pool_size_reason` 明示原因，不用码率/时长猜测。 |
| `audio_pool_unique_bytes` / `audio_pool_pack_count`（SQL去重包） | 经验证的本书实际引用pack ID在全部音色中的并集，每个编码包仅计一次。其它书可以复用同包，所以**不可跨书相加为数据库大小，也不等于删除本书可释放字节**。不包括SQLite页、索引、WAL及未被这本书引用的包。 |

新冷核验的 `AssetPool.validate_manifests(payload_metadata=True)` 在原已存在的geometry查询上多读 `a.pack`，使用已读 `p.bytes/a.start/a.count/p.count`，并结合完整owner/generation/position核验累计实际包，不再第二遍SQL。不影响默认boolean接口或合成/播放。原有持久覆盖缓存没有此维度时，`stats_cache._cached` 的快车道将缺失标成异步补齐；冷任务直接复用当前已验证owner/asset依赖集合，查询元数据，前后都确认原依赖token，若原owner有多代则安全保留去重包但逻辑引用未知。普通阅读、远端目录、下载不发该尺寸任务。补全的尺寸标量和紧凑包ID集合保存到原派生库 `reader-stat-index.sqlite3` 独立表 `pool_size_entries`（同步coverage签名/事务失效，单书单音色正常暖命中仅查摘要列，不读取去重包集合；需要跨音色去重才合并记录）。该集合是包ID和长度的压缩元数据，不是音频BLOB、不是备份。引用或文件改变清除尺寸proof；缺失/统计异常不让有效覆盖变成朗读失败，不将未确认值置0。

**真实只读《遮天》实测**（20,778个当前虚拟清单、192,029个已验证唯一资产/包）：旧目录指标 **172,177,061 B（164.20 MiB）**，目录内独立音频 **0 B**；真实逐引用逻辑 **4,287,946,994 B（3.993 GiB）**，全书共享池去重 **4,235,815,008 B（3.945 GiB）**。旧index汇总 `bytes=4,366,509,720` 不可视为实际编码字节：抽样38.24秒清单上114,720 B为时长×码率的估计，实际10个独立包合计111,878 B。实库目录指纹183.13ms；本次仅从现有已核验证明做一次只读SQLite元数据补齐80.963秒，紧凑192,029包ID与长度记录6,675,262 B；该一次性任务在部署后走11.5节异步冷槽，HTTP不会等待它。原库没有人工改写，本次测量无音频BLOB返回、无解码。后续已有尺寸索引无需重复SQL；实际变更的冷校验直接附带包信息。

**隔离测试**：真实临时池重复引用、同书跨音色共享、跨书共享、外部SQL单引用删除精准失效、旧覆盖缓存不重读清单/索引且可补尺寸、暖命中不重新查pack，原生两句切片唯一包大小精确但逻辑值明确未知。新版冷核验可直接利用几何查询，不调用旧缓存补齐SQL；最终持久尺寸/管理/右侧目录联合15/15通过，真实 Chromium 验证三种容量标签、20.5秒后台核验重载及真实错误保留快照；JS语法与diff检查通过。显示文件长度及SQL三项独立，并注明跨书共享。未对生产音频、数据库或运行任务做任何人工修改。

**代码定位**：`reader_app/stats_cache.py:112 _size_record`、`:151 _backfill_size`、`:167 _cached`、`:206 _persist`、`:268 _virtual`、`:464 inspect`；`reader_app/coverage_journal.py:192 payload_sizes`；`synthesis/src/novel_tts/services/asset_pool.py:1251 validate_manifests`；`reader_app/server.py:1374 _book_public`；`reader_app/web/manage.html:2338 bookCard`；`tests/test_reader_stats_persistent.py:112 test_payload_dimensions_backfill_and_cross_voice_pack_dedup`、`:141 test_native_slice_unique_size_but_no_fake_logical_bytes`。行号为当日核对快照，以函数名称为准。


### 11.7 管理页本地朗读数据弹窗：本地与远端分离（2026-12-26，Mac 已完成隔离验证）

旧绿块弹窗虽已显示轻目录，但随后同步 `readaloud/corpora` 仍通过全局书库 `get_book_public`、重复本地索引和多次远端MD5匹配，将本地已经下载好的语料等待远端服务。真实《遮天》1821章的旧目录HTTP耗时1.59秒，后端日志随后无相应完整`corpora`返回；全局管理目录却只有44ms，当前下载任务为空。

```mermaid
flowchart TD
    A["点击本地朗读数据绿块"] --> B["当前书SQL头/已核验章节几何目录"]
    B --> C["默认章节标签立即显示虚拟滚动列表"]
    C --> D{"同当前几何的管理统计job有已验证局部矩阵？"}
    D -- 是 --> E["直接显示本地逐章/音色/实际已发布块数"]
    D -- 尺寸正在补齐 --> E
    D -- 否 --> F["复用同统计job；上次数据只读、状态轮询"]
    F --> E
    C --> G{"用户选择音色标签？"}
    G -- 否 --> H["不发远端语料查询"]
    G -- 是 --> I["按书/几何/服务独立单槽远端task"]
    I --> J{"远端核验成功？"}
    J -- 是 --> K["按精确章MD5合并可下载/合成判定"]
    J -- 否 --> L["明确远端未确认，本地信息与操作不受阻"]
    E --> M{"当前确证/无运行任务/章指纹已校验？"}
    M -- 是 --> N["允许明确选择的音色key与章节删除"]
    M -- 否 --> O["只读，不允许把旧统计当当前引用"]
```

| 条件 | 已实现行为 |
|---|---|
| `/readaloud/directory` | 精确当前工作ID、revision、MD5与预存章节摘要生成geometry token；不调用全库public、正文重解析/语料扫描/远端。身份缺失明确为待核验。旧metadata仅当前版本可用。 |
| `/readaloud/local-matrix?geometry=...` | 同第11.5节后台统计任务提供 `verified_local_map`，最多保留24本已验证矩阵的内存窗口；管理列表HTTP不附大矩阵。重新打开时只读确认现有缓存，必要时复用后台慢任务。已验证coverage但尚在补齐第11.6节尺寸，也立即先返回本地矩阵。上一确证值可在待更新时查看，不授权删除。旧几何返回409。 |
| `/readaloud/remote-matrix?geometry=...&service_id=...` | 仅切换音色标签触发，独立单后台槽、最多24个按书/几何/服务URL分组的job、在途去重。远端结果不会重新执行本地全库扫描；允许精确MD5关联，缺章按原上限逐批核对而非截断，真实远端错误不能冒充服务端无数据。浏览器切服务、切回章节、关闭对话框即取消自身请求/轮询，不取消已共享的后台工作。 |
| 章列表 | 两个列表用固定行高虚拟滚动，视口与overscan保有行，真实1821章不产生1821 DOM节点。查验中状态与实际无数据区分；键盘上下章、鼠标选择、全选与从此章至末尾均基于完整数据集合而非可见DOM。改变选择不重建整书；上次统计时保留选择/滚动。 |
| 操作 | 当前本地已验证、无写入及geometry精确才允许删除；批删按确认的本地key而不是模糊voice_id，服务端重新检查当前正文geometry及所有选中索引章MD5，缺失章不擅自按文件前缀删孤立数据。下载前重新验证当前geometry，原后端语料校验及同步任务仍保留。连通远端前下载按钮不可用，本地已验证删除不需等待远端。已发布章的索引bytes在展示中标注索引而非真实SQL占用。 |

**实际回归**：隔离真实1821章HTTP目录13.44ms（另一次14.18ms），本地暖矩阵0.129秒（另一次0.133秒）：断言不进入旧本地扫描、全库公开书目或远端网络。Chromium 点击绿块到目录89.02ms、到本地确认数据682.73ms（另一轮94.61/167.13ms），后端远端调用0次直到切音色；故意阻塞远端后依然能查看第1821章、可见列表最多80节点、全选1821与末章选1均正确，关闭重开共享同一远端job，远端真失败后本地仍可查看。SQL测试验证独立体积补齐尚在运行时本地矩阵已ready且共用同job，体积完成后正确更新。临时书库修改正文后旧geometry409拒删，未执行真实删除。联合本地弹窗、持久索引、右侧目录14/14通过。当前仅Mac源码验证，待服务自然空闲/正常重载后实机验证。

**实现位置**：`reader_app/voices_catalog.py:24 _context`、`:40 directory`、`:80 local_matrix`、`:105 _RemoteJobs`、`:150 remote_matrix`；`reader_app/manage_catalog.py:298 _DetailJobs.matrix` 与 `_compute_detail`；`reader_app/stats_cache.py:inspect`（verified_local_map/尺寸补齐分离）；`reader_app/web/manage.html:3714 renderVoicesChapterWindow`、`:3737 mergeVoicesData`、`:3767 loadVoicesCorpora`、`:3806 loadVoicesRemote`；`reader_app/server.py:2853 delete_readaloud_data`、`start_voices_sync`；隔离测试 `tests/test_voices_catalog.py`。行号为2026-12-26核对快照，以函数为准。


### 11.8 旧兼容读取入口审计（Mac，2026-12-26）

| 旧入口/调用 | 已实施的共享逻辑 |
|---|---|
| `/api/library/state`、`/api/library/books`、`/api/library/books/{id}` 默认GET | 与轻目录共用当前SQL头、精确身份及上次统计；保持书目字段，未知不伪造0，明确`directory_only`和`audio_stat`。纯reader `directory=1`继续不附旧覆盖数据。内部明确选择的单书`get_book_public`仍可计算实际统计，但移除整库ensure与全局锁。 |
| `/readaloud/corpora` 兼容HTTP、`/readaloud/matrix` | 同11.7 local/remote独立后台job合并返回，保持已就绪的矩阵结构；未完成显式`detail_state/local_state/remote_state`，不再同步扫描所有语料。真正同步任务内部仍使用当前书精准校验的完整计划，不依赖只读历史快照；本地覆盖调用共享持久索引，不重复读同一索引、全局public。 |
| `reader_app/web/batch.html`（Mac阅读服务旧批量页） | 已替换两处旧corpora同步查询以及全量state/books。先读纯章节目录，独立请求相同local/remote矩阵后台任务、精确章MD5合并，未核验百分比显示待核验，切书/服务取消上一请求，任务前附geometry指纹并保留真实后端校验。原`/tts/batch`和`/tts/corpus`已使用其worker的轻量directory/status/summary分支，与本地阅读SQL的旧corpora不是同一接口。 |
| `local_books_brief`、旧远端候选列表及右侧矩阵本地覆盖 | 候选只读SQL当前目录，不再全库扫描。默认`/services/{id}/browse`轻目录；只有显式`details=1`请求历史兼容完整诊断。右侧矩阵不再单凭索引中登记块数假定存在音频；本地缓存命中后才显示通过引用核验的块，冷统计复用同11.5管理后台job、独立补齐本地列，不重复请求远端完整矩阵。旧远端服务回退HTTP设明确限时。 |
| 正在热加载旧服务时的兼容提示 | 实际Mac旧服务对新版`local-matrix`和`remote-matrix`均HTTP404，旧通用读文件路由返回“文件不存在或共享语料不可用”；静态新版已被读取、后端进程尚未重载，不是书本丢失。前端识别该特定错误，明确提示后端版本尚未更新/需重启，远端未读取不把空列表当实际无音色。 |

**验收**：本轮第一次兼容联合16/17，唯一旧测试曾假设只有index登记、没有文件也算存在语料，改为真实发布文件fixture及冷检待核验；最终关键4/4通过（包含1821章目录13.85ms、暖本地矩阵0.127s，旧GET与原管理目录契约）。历史/current音频GET及services路由由独立阅读专项联合验证。没有在实际服务中执行修改、删除、任务启动，等待当前电脑后端正常重载后实测。

### 11.9 远端版本与接口错误的判别（Mac，2026-12-26）

管理窗的本地矩阵与远端矩阵仍独立核验，提示遵循以下分支：

```text
当前书籍目录 → 本地语料后台核验 → 章节页可立即查看
                     └── 切换音色页 → 远端接口
                          ├── 有效查询响应（包括明确的零命中）→ 已核验
                          ├── 整书MD5查询明确返回“没有匹配这个 md5 的电子书” → 继续章MD5匹配
                          ├── 必需远端路由 HTTP 404/405 → 远端版本未更新或远端接口不存在
                          ├── HTTP 200 缺少必需字段 → 远端版本未更新或响应不兼容
                          ├── 网络断开/超时/其它HTTP错误 → 远端请求未确认，保留具体错误
                          └── 本机矩阵代理路由 HTTP 404/405 → 本机后台尚未更新或本机接口不存在
```

- `reader_app/server.py:3855` `_matrix_remote_error` 和 `:3864` `_matrix_missing_field` 输出具体请求方式、API路径、HTTP状态或缺失字段；合法的整书查找404由 `:3883` `_remote_book_by_md5` 精确识别，不误报远端不支持。章匹配 `:3905` 和音色库 `:3867` 只对矩阵请求启用严格核验，`:4281` `readaloud_corpora` 实际调用。此前音色接口失败被吞掉后等同空列表、章匹配失败仍可能被判为远端可用；本轮均改为明确终态不可核验。
- `reader_app/voices_catalog.py` `compat_matrix` 只消费真实ready的远端结果；`reader_app/web/manage.html:3757` `voicesRequest` 单独识别本机代理404/405，`:3807` `loadVoicesRemote` 刷新时不继续标记旧远端音色为可下载。网络错误及版本接口错误均不覆盖已确认本地数据。
- 真机已在新后端运行中核验《遮天》：HTTP目录43ms、本地矩阵90ms（1821章均有中性·平稳语料），远端矩阵78ms（1821章匹配、1种已合成音色、12种服务端音色）。隔离真实Chromium点击绿色朗读数据：216ms章目录、413ms本地语料显示、切换音色75ms远端已核验。未启动合成/下载或删除操作。
- 隔离 `tests/test_voices_catalog.py:142` `test_remote_required_route_errors_not_empty_voice_catalog` 以实际HTTP模拟路由缺失、书籍未登记、405、响应结构缺失、连接断开、真实空音色和可用音色，并用Chromium核验提示、可用状态和本地音频不受影响。

### 11.10 当前 / 历史语料独立管理，新合成和下载（Mac，2026-12-26）

```text
打开朗读管理
├── 当前SQL书目ID、章MD5、分句位置
│   ├── 同当前书目分句 → 核验每个语料范围，按真实句覆盖（非块数）展示
│   │   ├── 部分句 → 可删除已核验范围，或补下载/合成
│   │   └── 全部句 → 对应音色已经齐全，无需重新生成
│   ├── 明确不同的旧MD5 → 不计入当前语料，也不阻塞当前操作
│   └── 其它未知/损坏 → 明确待核验，不能误认有效覆盖
├── 远端数据 → 当前章MD5精确匹配
│   ├── 已有音频 → 下载、目标原生语料目录与迁移目录隔离
│   ├── 部分已有 → 可仅下载已有；补齐必须确认新合成
│   ├── 远端无已合成数据、音色存在 → 可确认合成并下载
│   ├── 同一原文但新分句 → 原文SHA256 + 章节顺序/标题 + 合同/句边界/MD5/ID 全部核验
│   │   ├── 确认升级 → 重验远端revision、本地revision；仅修改分句布局，保留旧语料
│   │   └── 原文修改、旧分句降级、合同不符 → 不自动升级；当前精确匹配仍可用
│   └── 远端连接/接口/音色未确认 → 明确原因，不启动任务
└── 历史版本标签 → 独立旧范围清单 → 精确预览回收引用/空间 → 用户确认
    ├── 仍有其它/当前版本引用 → 保留共享资产
    ├── 旧范围独占 → 释放旧引用和不再被引用的资产
    └── 范围变化/活动写入/校验失败 → 拒绝、要求重新预览
```

- **为何此前两种操作都被锁死**：真实《大主宰_SHORT》当前SQL与Windows远端同一ID `bk_9fcdaab650e16977eaad89917f66d6df`、同一MD5 `b18d56bd7782d488f5755bd065622597`（1章78句）。Update后的62个当前单句块仍有效；根目录7个旧虚拟块为不同MD5 `086c5f5238f731dcf7113f9af10afd42`。旧分句使全目录核验标志为false，过去误用该标志禁止任何现行语料操作；远端实际没有该书已经生成的语料，但可选择已登记的音色合成下载。另一个错误是比较“本地块数 ≥ 远端块数”，迁移单句块和远端多句块并非同一种单位。
- **实现**：`reader_app/stats_cache.py:175`、`:415` 只持久缓存旧索引身份排除证明（不声称旧音频有效、不扫旧BLOB、不作为删除凭证）；`inspect` 约516行区分 `current_known` / 全范围统计，依据现有核验过的句区间计算每章 `covered_sentences/expected_sentences/complete`。管理详情 `manage_catalog.py:244` 和 `voices_catalog.py` 独立回传当前语料新鲜证明、历史范围计数。旧目录不再导致全书的当前按钮失效；尚未核验的当前范围不冒充合格。
- `server.py:4578` 远端分句合同只读预检；`start_voices_sync` 约7324行只在明确确认后重验和安装同一原文的新分句，`shelf.py` `adopt_remote_split` 检查本地修订，远端旧规则不降级。真正的合成入口 `_resolve_synth_book` 只接受当前章布局及书籍MD5/ID的实际登记结果，远端不一致立即报错。选择计划使用已验证同音色完整句覆盖；真正下载循环再次核实本目标的清单和分句，计划中的远端块数只是候选，不用不同块网格相减。 `server.py:5808` `_read_local_sync_index` 把不同MD5、迁移生成的单句网格和不相同的远端variant置于独立原生目录，不覆盖旧索引。
- `reader_app/web/manage.html` `loadHistoryScopes/deleteHistoryScope` 约4000行：独立历史标签、旧ID/MD5/音色/实体／虚拟块、旧范围精确预览；用户确认后调用历史删除API，明确保留共享引用及暂存未清理状态。 `voicesSelectionStats` 约4200行显示真实完整句覆盖，`startVoicesSync` 约4457行区分仅下载和合成并下载，后者再次人工确认。章页中当前音色已验证可单独删除，旧版只能走历史范围预览。闭合弹窗的延迟事件不再取消新打开的读取。
- 15本实际Mac书库只读索引盘点耗时0.305s：仅旧版《昆仑全集》(1974块)、《三体》(436)、《三体2黑暗森林》(899)；新旧共存《大主宰_SHORT》(旧7、当前62)、《三体3死神永生》(旧852、当前1425)；仅当前6本、无本地索引4本、没有不明MD5索引。盘点记录声明索引范围而非未验证音频。历史删除专项只读预览证实《大主宰_SHORT》旧70个引用中62个与当前迁移版共享，仅8个独占包440383字节可回收。未真实删除或启动合成。
- 隔离 `tests/test_manage_audio_scopes.py` 真实旧音频/Opus迁移、共享索引及HTTP：2/3句、2个单句块仍不算等于1个完整远端块，保留原迁移目录的原生下载计划，历史预览取消不删除，实际临时库清理不影响当前句子；同原文新分句合同在未确认时保持原ID，陈旧合同拒绝，确认后原文逐字节相同、任务固定新ID/章MD5。真实Chromium验证当前删除按钮、仅下载零成品明确禁用、合成并下载可选、历史预览及当前复查。
