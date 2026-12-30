# 电子书项目数据模型与引用规约

本文先说明数据边界、业务分支与引用关系，再列主键、字段、判断依据及代码定位。**现行契约以源码为准；2026-12-20 已完成的历史迁移及测试数据保留在末尾。** 路径均相对项目根目录；行号按 2026-12-24 编写时源码定位，后续开发如移动代码须一并更新。任何写入真实数据库、修订或回收操作均遵守 [AGENTS.md](../AGENTS.md)，测试必须使用系统临时目录。

## 1. 整体关系图：统一正文权威，区分三个业务数据域

本机管理服务（默认8111）同时提供电子书工作台、阅读库及TTS代理；TTS由独立工作进程执行。三域职责独立，**唯一当前电子书正文在工作台 `library.sqlite3`，全部页面共享权威work_id及动态内容book_id**。阅读库为状态/索引/引用，TTS为派生音色语料；不能把两者旧TXT/章节缓存冒充当前正文。完整接口参阅 [canonical-books.md](canonical-books.md) 及 [reader.md](reader.md)。

~~~mermaid
flowchart TD
    A["爬取 / 工作台 / Batch / Reader / LAN同步"] --> B["唯一工作台SQL正文\n稳定 books.id = work_id"]
    B --> C["规范卷章正文 + authority revision CAS"]
    D["阅读库 library.json / reading.sqlite3\n引用、进度、书签、音频索引"] -.只引用当前work_id.-> B
    D -->|编辑 / 核验revision| C
    C --> F["统一分章 + canonical分句"]
    F --> G["sentence_md5 / chapter_md5 / book_md5"]
    G --> H["当前book_id = 内容摘要 + 分句版本签名"]
    H --> I["TTS派生章节、任务、音色版本"]
    I --> J["实际引擎片段 + 配置 + slot → part_key/reuse_key"]
    J --> K{"共享池有合格资产?"}
    K -->|有| L["已有压缩BLOB / 资产切片引用"]
    K -->|无| M["推理 → QC → 编码验证 + SQLite durable pending"]
    M --> L
    L --> N["完整块 virtual manifest + 正式 refs"]
    L --> O["实时朗读 stable live recipe"]
    N --> P["按需播放 / 导出 / 同步"]
    O --> P
~~~

### 1.1 实际落盘边界（合并启动默认路径）

| 数据域 | 位置 | 持久事实与缓存区别 |
|---|---|---|
| 工作台 DB | `data/library.sqlite3`（`EBOOK_DATA_DIR` 可配置） | 唯一电子书当前正文、books/卷章、canonical_aliases、canonical_identity、任务、清洗、简体断点等权威数据。TXT仅按需组装下载；简体派生不另建当前书。 |
| 阅读库 | `data/reader/library.json`、`reading.sqlite3`、`books/`、`progress.json`、`bookmarks.json`、`services.json` | library.json是canonical_ref、稳定work_id、旧alias及书架状态；reading.sqlite3为音频索引/编辑位置等。旧managed TXT和旧章段只保留到已验证迁移审计，当前读写均直接权威SQL，新编辑不创建历史TXT。 |
| TTS 书籍/任务 | `data/synthesis/readaloud/books.json`、各书目录 `book.json`、`voices.json`、`voices/<variant>/chapters/`、`job.json`、`batch_job.json` | index→书目录；book.json为权威SQL快照派生章节/指纹，不是权威正文；音色版本及合成设置独立；块 manifest/timeline 是正式出版事实；任务 JSON 记录任务状态而非音频内容。 |
| TTS 共享音频 | `data/synthesis/readaloud/asset-pool/pool.sqlite3` | 压缩 BLOB 一次存储、asset 切片、正式 refs、pending 与 staging 引用；SQLite/WAL 物理大小与逻辑片段统计不同。 |
| 实时朗读 | `data/synthesis/readaloud/asset-pool/live-recipes.sqlite3` | 仅记 live recipe、owner/generation/access，不另外存 WAV；音频仍在同一共享池。窗口状态是进程内临时数据。 |
| TTS 终末失败 | `data/synthesis/readaloud/reader-failures.sqlite3` | failures 与 revision_syncs；与 job JSON 独立，失败条目可分页和恢复，不是正文。 |
| 历史查找 | `data/synthesis/cache/reader-sentence-parts.sqlite3`（PartIndex）、旧 `partial/parts.sqlite3`、`readaloud/reuse-history/` | 历史 manifest/源文件的索引与偏移；索引无权修改源音频。旧 .part 只读兼容、新生产断点存共享池。 |
| 通用单句 TTS 缓存（非新实时预合成池） | `data/synthesis/cache/tts/index.db`、`audio/<hash-prefix>/...` | 旧/通用 API 的 L1 缓存与版本记录，可能存 WAV；不能当共享池 refs，也不是当前 Batch 的持久中间 PCM。 |
| 本机修订协调 | `data/local-revisions/<old-md5>-<new-md5>/canonical-journal.json`（旧流程 journal.json兼容） | 当前同一SQL修订的已确认位置、身份、同步状态、书签恢复依据；不保存成功历史正文，不是远端同步指令。 |

路径来源：`ebook_crawler/config.py` 的 Settings；`reader_app/server.py:678–712` 的 Library 初始化；`reader_app/worker.py` 的 LocalSpeech；`synthesis/src/novel_tts/platform/paths.py` 的 data_dir/readaloud_dir；`services/library.py:183–187,1969,3151` 的 _root/_index_file/_failure_file；`services/tts_cache.py:838` default_cache_root。以下 `services/...` 在 TTS 语境下均为 `synthesis/src/novel_tts/services/...`。

### 1.2 ID 与版本：不得混用

| ID / 字段 | 算法与语义 | 使用规则 |
|---|---|---|
| `books.id`（工作台） | 稳定数据库记录 ID（不等同内容 MD5）；`directory_url` UNIQUE | 抓取、清洗、目录编辑、下载，以本地记录 ID 路由。正文修订后该行仍可保留。 |
| `library.json.books[].id`（阅读库） | 统一work_id，即稳定权威books.id | 阅读进度、书签、音频索引附着其上；旧书架ID仅为alias，book_path仅来源兼容信息。 |
| `work_id` | 稳定权威逻辑书ID | 所有页面同一本本机书共用；不作为展示的内容书目ID，不替代精确内容校验。 |
| `file_md5` | MD5(文件原始字节) | 相同字节判断；不同编码/BOM/换行/格式改变可能不同。 |
| `text_md5` | MD5(UTF-8(normalize(整本解码文本)))；换行统一再 strip | 文本整体指纹，仍可能受标题/段落布局影响。 |
| `sentence_md5` | MD5(UTF-8(sentence.strip())) | 正文定位与核对；相同句子不代表相同语音。 |
| `chapter_md5` | MD5(UTF-8(所有规范句用 `"\n"` 连接))) | 章节正文变化校验。 |
| `book_md5` | MD5(UTF-8(章节规范句串用 `"\n\n"` 连接))) | 合成/阅读/工作台共享版本匹配；标题不单独参与该计算，章界、句界或正文变化会影响值。8位展示只是缩写。 |
| `book_id` / `tts_book_id` | 唯一 `identity.book_id_from_md5(book_md5)` 版本化签名：规范正文MD5 + MD5_VERSION + SPLITTER_VERSION + 默认分句长度阈值 | 正文或规则签名变化产生新ID，即使旧书实际分句未变也可独立变更规则ID；book_md5独立保留。旧`bk_<book_md5>`可作历史alias，旧资产不自动消失。 |
| `variant_id` | 合成书籍下的音色、速度等输出版本 | 各自 chapter manifest/任务/进度；不同声学设置须通过完整 config 匹配，不能只看 variant 名。 |
| `part_key / reuse_key` | 对实际输入、配置、角色/情绪、变体槽等做 SHA256 | 音频复用索引，独立于整书版本位置；不以裸 sentence_md5/标题作复用判据。 |
| `asset_id / pack.id` | 不可变音频资产标识；`pack.id` 为真实压缩字节 SHA256 | 资产可被多书、多章、多位置引用；不同内容/配置即使恰好同音频字节可物理共享，语义检索仍按键隔离。 |

当前身份算法版本 **MD5_VERSION=4、SPLITTER_VERSION=5、默认单段上限160字符**；阅读器直接引入 TTS 后端分句，只有后端不可用时走前端共享兼容规则。章正文先按实际段落行拆成二维 `chapter_sentence_lines`，去空白行、规范句边缘，再平铺为 `chapter_sentences`；段落结构不是独立工作台 SQL 表。TTS/阅读章、句、part 索引以 0 为起点，工作台 seq 从 1 开始；不能跨这两套坐标直接复制数字。改变规则版本必须重新验证内容指纹，不能只改缓存标签。

源码：`reader_app/bookid.py:37,63,89,123,359`（版本常量/chapter_md5/book_id_for/parse_book_identity）；`services/book_import.py:270,287,291`（章/段/句登记）；`frontend/segment.py:14–17`（硬上限和版本）；`reader_app/portable.py:15–24`（work_id/revision）；`services/synth.py:1563,1766,1870`（streaming_config_signature/完整配置 hash/变体语义键）；详细机制及测试见 [TTS 性能优化](tts-performance.md)。

## 2. 工作台 DB：真实卷章正文与管理记录

~~~mermaid
erDiagram
    books ||--o{ volumes : book_id
    books ||--o{ chapters : book_id
    volumes o|--o{ chapters : volume_id
    chapters ||--o| chapter_contents : chapter_id
    chapters ||--o| chapter_keyword_applications : chapter_id
    chapters ||--o{ chapter_content_script_runs : chapter_id
    books ||--o| simplified_checkpoints : book_id
    books ||--o| book_keyword_applications : book_id
    books ||--o{ book_title_script_runs : book_id
    books ||--o{ tasks : "逻辑关联，非本表外键"
~~~

统一身份缓存与来源别名见 [canonical-books.md](canonical-books.md) 的 canonical_identity、canonical_aliases。

**表字段与索引**（完整 DDL：`ebook_crawler/database.py:295–476`；下表为实际字段的分组索引，不另造表）。

| 表/视图 | 主键、唯一约束、关键字段 |
|---|---|
| books | PK id；UNIQUE directory_url；source_url, title, author, intro, published_at, status, serial_status, total_chapters, crawled_chapters, word_count, original_file, simplified_file, simplified_status/error/progress/provider, original_simplified, error, created_at/updated_at/completed_at。 |
| volumes | PK id；FK book_id→books CASCADE；legacy_idx、seq 分别与 book_id 唯一；title, url, crawled_at, title_updated_at。 |
| chapters | PK id；FK book_id→books CASCADE、volume_id→volumes SET NULL；(book_id, legacy_idx)、(book_id, seq)、(book_id,url) UNIQUE；title, word_count, crawled_at, volume_title_override, simplified_title, title_updated_at, content_updated_at；idx_chapters_book_seq。 |
| chapter_contents | PK/FK chapter_id→chapters CASCADE；content NOT NULL，simplified、simplified_at。正文与目录 1:1。 |
| simplified_checkpoints | PK/FK book_id→books CASCADE；source_digest, source_chars, segment_count, next_segment, converted_chars, provider_chars(JSON字串), partial_text, updated_at。 |
| tasks | PK id；kind, status, book_id, source_url, title, serial_status, progress, message, error, created_at/updated_at/finished_at；idx_tasks_status_created 与 idx_tasks_book。book_id 是可空逻辑引用，DDL 没有声明 FK。 |
| blocked_keywords / keyword_settings / app_settings | blocked_keywords.id 自增 PK，keyword UNIQUE、created_at；settings 各自 key PK/value。 |
| book_keyword_applications / chapter_keyword_applications | PK/FK book_id 或 chapter_id（CASCADE），applied_at。 |
| chapter_content_script_runs / book_title_script_runs | PK (chapter_id,script_name) 或 (book_id,script_name)，对应 CASCADE FK、last_run_at。 |
| replacement_history | PK id；(mode,pattern,replacement) UNIQUE；note、last_used、use_seq UNIQUE，近期使用顺序独立于规则内容。 |
| book_stats (VIEW) | 以 books 聚合 chapters 与 chapter_contents 的 total_chapters/crawled_chapters/word_count。不是另一份正文。 |

### 2.1 抓取、编辑、清洗与转换：判断后才写

~~~mermaid
flowchart TD
    A["入库：目录/上传 TXT"] --> B["_insert_catalog_rows: 卷章拆表，正文有值才insert"]
    B --> C{"操作类型"}
    C -->|只看目录| D["chapters/volumes 元数据，不读整书正文"]
    C -->|阅读一章| E["chapter_contents 按 chapter_id 读取"]
    C -->|修改/清洗| F{"内容或标题实际变了?"}
    F -->|否| G["保留对应 *_updated_at"]
    F -->|是| H["保存正文/标题、计数，失效简体及相关断点"]
    C -->|简体转换| I{"原文本身简体?"}
    I -->|是| J["复用原文，不存第二份"]
    I -->|否| K["按章转换，断点校验 source_digest"]
    C -->|插入/删除章| L["稳定旧 chapter.id 尽可能保留，seq/legacy_idx 重排"]
    L --> M["清除受影响后续章脚本记录 + 全书标题脚本记录"]
~~~

1. 卷仅分组不占 `chapters.seq`；真正章节序号从 1 到 N 连续。旧 API 的 `/chapters/<idx>` 仍解析 `legacy_idx`，不能将它当成 stable chapter.id 或 TTS 0-based 章位置。卷表没有正文外键。有没有正文看 chapter_contents 是否存在对应行；crawled_at 为最后保存时间，word_count 为去空白缓存；不合规章按查询阈值分类。
2. `Database._refresh_book_counts()` 重算 books 的三项计数，卷不算章；book_stats 推导相同值。解析入口可接旧扁平 idx/index、kind=volume/chapter，_insert_catalog_rows 拆入新表。原张记录没有 kind 字段，兼容查询可合成逻辑 kind。
3. 后续阅读、修改、清洗、关键词过滤、简体转换和下载以数据库章节为权威。original_file、simplified_file 为旧文件路径记录；新流程不依赖整本 TXT。原文本身是简体时 `original_simplified=1`，简体阅读走原文，不重复存正文；否则简体正文存在 chapter_contents.simplified、简体章名存在 chapters.simplified_title。
4. 更新时间分三类：章正文 content_updated_at、章名 title_updated_at、卷名 title_updated_at；值不变时不更新（重复保存、无效果脚本、派生简体变化均不算）。脚本 last_run_at > 对应更新时间即跳过；全书卷章名脚本与全书最近标题修改比较。脚本真的执行（即使未改值）才更新 last_run_at，同一轮统一用微秒 UTC 结束时间，保证最后执行时间严格在本轮改动之后。
5. 清洗 `replace_chapters()` 重建目录行须携带稳定 chapter.id 并接回 chapter_content_script_runs，避免外键级联丢失历史；新行生成新 ID，必须重新处理。手动插入/删除章按目录重排 seq/legacy_idx；删除真正 DELETE chapters，正文、关键词及脚本关联级联。自删除位置/首个插入章起清除后续正文脚本执行记录，全书卷章标题脚本全部失效；失败章、已下载章、不合规章删除走同一路径。
6. 预处理新协议：get_target() 返回 title_level_1、title_level_2、content 字段列表；do_clean(lines) 输入点名字段 dict 列表。只处理卷时一卷一个条目；包含章标题/正文时一章一条，同卷的卷名重复；新协议必须返回相同数量和顺序，同卷返回 title_level_1 必须一致。旧 get_target 字符串扁平协议仍兼容，允许在拆章前做拆/删标题等结构变化。
7. 批量正文替换只在真实 changes 落库时记录 replacement_history（与正文写入同事务）；重复 mode/pattern/replacement 更新 last_used 与 use_seq，**保留用户 note**。GET 历史按 use_seq DESC，每页 50 项并提供 next 游标；备注单独更新不改变使用顺序。预测/查找不写替换历史；不应把历史规则误作用到没有选择的书。清洗后旧简体缓存需失效，备份路径可供回退。
8. Batch 页直接上传 TXT（兼容 TEXT/MD 纯文本）经工作台同一个 import_txt_book，标记 IP 上传来源；工作台数据库保存处理结果，再将处理后的原文登记 TTS。已由阅读/清洗共享来源打开时不是新 IP 上传。来源标签由 source_url 前缀推导，不是新增数据库列，也不是书籍内容 ID。

**源码定位**

- `ebook_crawler/database.py:911,1105,1381,1722,1856`：_insert_catalog_rows、_refresh_book_counts、replace_chapters、save_chapter、delete_chapter。
- `ebook_crawler/database.py:2533–2548,2611`：replacement_history_page、update_replacement_note、save_chapter_cleaning_results 与历史 UPSERT；`ebook_crawler/text_tools.py:215–220`：changes/history_rule、失效简体与备份。业务脚本协议及清洗详见 [crawler.md](crawler.md)。
- `ebook_crawler/service.py:4408,4802,4896,5063,5113`：replace_chapter、delete_chapter、import_txt_book、download_info、upload_source 公开标签。工作台共享入口见 `ebook_crawler/local_books.py:71` _scan_origins。

## 3. 阅读库状态、旧版迁移与本机共同修订

阅读库统一指向 authority books.id，当前正文和目录同工作台 SQL，不再因为改句/标题写第二份文本。保留辅助状态表；其中 editions/sections/corrections 是旧模型迁移兼容，不是当前正文主库。

| 数据表/字段 | 当前用途与保护 |
|---|---|
| reader/library.json | 当前权威work_id的书架视图、canonical_ref、legacy_ids、音频目录、身份缓存；同一本权威书只一个当前视图（其它旧音频目录可保留为历史引用）。 |
| reading.sqlite3.editions/sections | 旧reader及独立DB-first模式的章/段记录。实际合并服务统一SQL后不再写新当前正文到这两表；旧记录经迁移证明及状态检查后才列审计候选。 |
| corrections | 历史旧前后文本记录，只读兼容。新编辑不保存整章/整句历史副本。 |
| edited_positions | (book,chapter,position)主键，编辑位置标记，不保存正文。 |
| shelf_speech / shelf_sentence_audio | (book,asset) 与 (book,revision,chapter,position,original_asset) 主键，保留历史音频/本位置修复引用；同句资产不被重合成静默覆盖。 |
| clip_files / clips | (book,corpus,filename) 与实际资产键、起止ms，旧实体/合法虚拟块精确索引。 |
| progress.json / bookmarks.json | lib:<稳定work_id> 章/比例、书签ID及位置。旧reader key migration按新旧时间及ID合并，旧会话后端重映射。文件损坏返回503，不能覆盖为空。 |

~~~mermaid
flowchart TD
    A["阅读改句／工作台替换／Batch质检选中删除"] --> B["稳定work_id、当前revision / old MD5、精确位置或替换条件"]
    B --> C{"当前正文完整且版本匹配?"}
    C -->|否| D["拒绝，保留原状/等待重试"]
    C -->|是| E["权威SQL单事务CAS；重算实际章节及MD5"]
    E --> F["新内容ID，稳定work_id不变"]
    F --> G["各页面读取同一新正文，不生成历史TXT"]
    F --> H["旧 TTS 资产及历史引用可复用，不能以新ID伪读旧文"]
    G --> I["书签/进度、音频索引核验"]
~~~

- 读取和修改入口：`reader_app/shelf.py:271 ensure_canonical_views`、`:788 edition`、`:820 _canonical_edit`、`:843 _canonical_rename_heading`；`ebook_crawler/canonical.py:228 commit` 核验 revision，更新唯一SQL并失效派生简体/断点，不写整份旧正文备份。
- 质检失败句删除须明确勾选和预览确认，只按精确原句位置操作；工作台回环认证 `ebook_crawler/local_revision.py:21 request_commit`、`:114 _canonical_commit` 只需要 work_id、旧/新MD5和删除位置，不再要求新TXT来源。验证新MD5后用权威CAS，书签精准按删除位置调整、标记被删锚点并保留书签文字。metadata-only canonical-journal 支持错误/中断后的幂等重试，不把sync_pending冒充成功。旧双库协调仅为兼容过渡测试，不是生产当前模型。
- 旧reader迁移先从当前DB/文件安全恢复并验证完整回拼，逐章MD5、章卷标题与统一SQL一致才绑定别名；同一内容/已明确来源而非同名匹配。旧文本可能存在历史孤儿及任务引用，迁移成功不等于可直接删全部文件。七本reader副本实际隔离预演逐章/书MD5全部一致（10工作台 + 7reader中1匹配，新增6 → 16，原有10正文不变）；此结果不是生产迁移或正式清理。
- 清理只出dry-run审计：`scripts/reader_storage_audit.py --data-dir data`（见 [reader.md](reader.md)）核验现权威映射、迁移proof/原TXT SHA256、引用、旧状态，未知/任务/外部数据保留；系统TEMP测试执行才允许，生产另审批准确候选。旧 TTS 历史资产不属于电子书正文回收。

## 4. 共享语料池：逻辑片段不等于物理音频

语料管理页新增只读压缩空间快照与显式无书索引清理；独立口径、缓存、原子重验、归属保护、活动门禁与使用流程详见 [语料空间与安全清理](corpus-space.md)。该功能不替代逐书历史语料或整书删除。实时预取空可发音组与单条持久异常隔离详见 [实时预取故障隔离](live-prefetch-failure-isolation.md)。

~~~mermaid
erDiagram
    packs ||--o{ assets : pack
    assets ||--o{ refs : asset
    assets ||--o{ staged : asset
    assets ||--o{ keys : asset
    pending_chunks ||--o{ pending_parts : "owner + generation"
    assets ||--o{ pending_parts : asset
    live_recipes ||--o{ refs : "逻辑 owner/generation，跨DB"
    manifest ||--o{ refs : "逻辑 owner/generation/position"
~~~

`asset_pool.py:70–108` 是 `pool.sqlite3` 的实际 DDL；manifest 与 live_recipes 不在这张 DB 内，不存在跨文件 SQLite FK。

| 表 | 主键与重要字段 |
|---|---|
| packs | id TEXT PK（压缩 blob SHA256），blob BLOB、rate、count（实际解码采样数）、format、bitrate、bytes。**压缩字节只存这里。** |
| assets | id PK；pack FK→packs.id；start,count 为整数采样切片；raw_hash、decoded_hash、partial_hash（旧 PCM 断点量化口径），对应哈希索引。新独立句通常 start=0；旧原始 Opus 大块导入时可以有多个切片。 |
| refs | PK(owner,generation,position)，asset FK→assets，refs_asset 索引；一个资产可有多个逻辑位置，包括同一句在同块重复出现。 |
| staged | PK(token,asset)，asset FK；准备中资产的持久保护，发布或 discard 后释放。 |
| keys | PK(kind,key,asset)，asset FK CASCADE；kind 区分完整 key 与语义 reuse key。是可检索索引，不独自保护资产不被 GC。 |
| pending_chunks | PK(owner,generation)；scope,chapter,chunk,group_hash,config_key,rate,format,bitrate；pending_scope 索引。 |
| pending_parts | PK(owner,generation,sentence,part)；复合 FK→pending_chunks CASCADE；asset FK→assets，key/reuse_key,slot,seed,count,raw_peak；pending_asset 索引。已通过 QC 的实际引擎切片，写入压缩资产后事务化引用，不再新写 raw .part。 |
| live_recipes（独立 SQLite） | key PK、owner,generation,payload JSON,accessed,retiring；live_access。稳定内容/配置/上下文 key 去重实时配方，引用音频仍在 pool.sqlite3，不另存 WAV。 |

### 4.1 合成、断点、块出版与播放

~~~mermaid
flowchart TD
    A["规范句拆实际引擎 part"] --> B["完整 config/part key+slot 及已有 pending"]
    B --> C{"匹配当前或全库合格语料?"}
    C -->|有| D["复用真实 asset/现存切片"]
    C -->|无| E["GPU 合成、逐片 QC"]
    E -->|失败耗尽重试| F["记 failure occurrence；不造音频、不标成功"]
    E -->|合格| G["有界 CPU 队列：必要时压缩/校验，已有只复用 → pending refs"]
    D --> G
    G --> H{"已持久化的整块是否齐全?"}
    H -->|否| I["保留所有合格 pending；停止/异常后只补缺片"]
    H -->|是| J["整数 start/count、raw_peak gain、原顺序/停顿生成 metadata recipe"]
    J --> K["publish 正式 refs → manifest 原子写 → summary 成功"]
    K --> L["释放对应 pending refs"]
    K -->|异常| I
    J --> M["实时朗读：stable live owner → SQLite recipe → release pending"]
    L --> N["播放/导出按需 materialize"]
    M --> N
~~~

1. 变体上限默认 4（`NOVEL_TTS_SENTENCE_VARIANTS` 可显式配置，0 关闭语义复用）；不同 slot 区分采样种子和语气。只有缺失才合成。合并本次重复项使用 leader 实际输出回填多个 occurrence；保留全部独立位置，不能用 part key 覆盖同块重复出现序号。整书 MD5 更新并不自动让未变配置/句子失效。
2. 独立句资产压缩与实际采样数校验成功才持久化。生产者不再同步写长期原始 .part；新断点通过 SQLite pending_refs 保护，旧 .part 只读兼容、仅实际可验证的既有 PCM 可导入，不新建或重建旧文件。编码失败 / SQL 异常绝不回退偷偷写 raw .part，不把未提交 PCM 计作成功。编码队列有界、停止排空已提交工作，具体指标及默认值见 [tts-performance.md](tts-performance.md)。
3. 时间轴以整数采样数为依据。reusable_parts 保存实际读音 key/reuse_key/variant_slot/start/count，正式 manifest 的 segments 描述原句索引、part_index、正文和 pause_after_ms，配方保留真实 asset_id、gain、采样率、总样本数；句内停顿计入对应 part，句后 pause 独立。已合格的资产组装只用元数据，不重复解码、不制造空音频。只有实际播放/导出才按需读取并应用 gain。
4. `pool_corpus.prepare()` 先校验现有完整 recipe、发布正式 refs；manifest 与 summary 可靠落盘后才释放对应 pending。正式 owner/generation/position 与 pending scope 独立，共用 BLOB。失败需保留已合格的真实 refs，后续恢复按 group hash、config、句/片段位置、variant/profile 校验；待发布与已完成不可混为一谈。
5. 旧完整 Opus 能原始 BLOB 导入时 `import_legacy()` 不二次编码，按已验证原 manifest 的真实采样区间建切片，含必要 gap/tail。原格式完整 native recipe 可 `read_native()` 逐字节导出（SHA一致）；其他格式/组合按实际已存 PCM 解码再物化。无有效现存原件/清单/边界不能补造缺失音频。离线旧语料迁移的判断条件、体积及质量边界见 [narration.md](narration.md)。
6. 实时朗读冷窗口最多 32 个逻辑原句一次提交，真缓存可立即播，本轮新生成与 fresh alias 不算过去缓存；新句等待该窗口完成，不为每句发独立 HTTP。语义键同 Batch，实际相邻上下文与音色/engine/sampling/profile 一致才共享；位置未证实时不绑定伪造 book_id，可选同配置的其他合法现存 slot 并保留实际键。实时 live recipe 生命周期独立，TTL/软上限仅释放 live owner；稳定 key 防止每次滚动窗口新增同一 owner。
7. 通用 `tts_cache.index.db` 仍支持独立单句 API 的 cache_key、sentence_md5、text_normalized、voice_id、model_name、sampling_params_json、language、audio_path、duration_ms、status、created_at、updated_at、version、segments_json、voice_config_json、metadata_json；tts_cache_failures 单独记录缓存失败的音频/参数/原因。旧版本可回滚（默认保留 3 个历史版本配置），不等于本次正式 shared asset replacement。详见 `services/tts_cache.py:251–294,510,630,838`。

**源码定位**

- `services/synth.py:1563,1578,1870,1974,2102`：streaming_config_signature、synthesize_groups_streaming、语义键、metadata-only _assemble_group、_commit_part。
- `services/asset_pool.py:181,322,430,444,456,530,593,636,646`：prepare、checkpoint_put/compose/release、import_legacy/read_native、publish/read/lookup。
- `services/pool_corpus.py:67–107,126`：PendingChunk、prepare；`services/library.py:2970,4346` _previous_audio、_save_chunk。
- `services/live_synth.py:55,139,167,224,327`：live_recipes DDL、_publish_live、prune_live、live_synthesize、live_lookup；`services/live_prefetch.py` 是有界窗口调度（不持久保存音频）。
- `services/reuse_index.py:70–103,203`：历史 manifests/parts 索引及 occurrences/occurrence_scans；lookup_occurrences 保留同一旧 key 在同块不同采样偏移，不等同裸文本匹配。

### 4.2 引用删除与空间回收：不得删仍在使用的语料

~~~mermaid
flowchart TD
    A["显式删除正式音色/章/书，或live TTL退休，或取消准备"] --> B["确认对应owner+generation/作用域"]
    B --> C["只释放该引用（需确认新清单或删除已成功）"]
    C --> D{"资产仍有 refs / pending_parts / staged?"}
    D -->|有| E["继续保留真实BLOB，不动其他书"]
    D -->|无| F["该asset可回收"]
    F --> G{"整个pack仍有其他被引用asset?"}
    G -->|有| H["保留pack；旧原始大块可能仍需完整流"]
    G -->|无| I["GC dry-run计数；明确执行才事务删除并vacuum/checkpoint"]
~~~

- 日常 GC 默认 dry_run；在同一 SQLite 事务内只回收无正式 refs、无 pending_parts、无 staged 的资产，keys 不能阻止零引用资产回收。旧 native BLOB 的任一切片仍有引用则必须保留该 BLOB；不能为节省空间切掉压缩块还在读的片段。
- 统计需区分 **logical_reference_bytes**（每出现位置按实际切片采样数比例分摊压缩 bytes）、**unique_blob_bytes**、**unique_referenced_bytes**、**saved_reference_bytes**（逻辑减去已引用唯一字节，至少为0）、**db_physical_bytes**（DB+WAL）和 reclaimable assets/bytes。逻辑节省不是立即释放掉操作系统物理磁盘；SQLite 页仍可能空闲，执行 incremental_vacuum 与 WAL checkpoint 后才可能归还。零引用资产不能算作节省。
- 删除失败句是正文新版本流程，不等同物理删除 BLOB。单句修复只改具体 occurrence，不覆盖别人共享的同句资产。旧音频或历史索引不由池 GC 随意清理，历史迁移/旧源释放需额外验证、备份和用户授权。
- 源码：`services/asset_pool.py:629,667,674,717,741`（release/_collectable/stats/gc/materialize_manifest）；`services/library.py:6392,6439,6512,6732,6781`（delete_variant/delete_chapter/delete_book/delete_partials/delete_corpus）；`services/live_synth.py:167`。实际操作前重新核对当前实现及完整引用。

## 5. 失败、修订重试与同步记录

`reader-failures.sqlite3`（`services/failure_store.py:16–55`）：

- `failures.id` PK；book_id/book_name、variant_id、chapter/chapter_title、chunk、sentence_index、part_index、raw_text、text、reason/message、attempts/retry_count、failed_path、task_id/batch_id、status、first_seen/last_seen/resolved_at、detail、occurrences、book_revision/chapter_revision/sentence_md5、resolution、replacement_book_id、sync_id。status、书/章/句、task、batch、sync 分别有索引。
- `revision_syncs.sync_id` PK；request JSON 字串、result JSON 字串、status、created_at、updated_at。已确认删除的持久 intent 与失败条目绑定，允许本机协调中断后恢复。
- 同一旧版/同位置终末失败按稳定索引更新并累积 occurrences，不无限追加重复行；实际 QC 重试耗尽才进入终末列表（输入超长拒收可 attempts=0）。按 book_revision/chapter_revision/句子 MD5 校验，不能把重复文字误归到其他章/书。未生成真实音频时 failed_path 可为空，不伪造音频。
- 勾选重试只生成选中的缺失片段；未选中缺失句仍失败，不破坏正文或制造静音。已合格 pending 保留，成功可逐句解决失败记录；只有整块完整才正式出版。系统性错误（显存、驱动、数据库写入等）需安全停止、保留断点；不得无限拆批或当作所有普通句失败。
- 勾选删除先预览再确认，解析实际原位置；按第3节的本机协调流程产生新 ID。远端/不明引用不改。本机同步未完时保持 sync_pending，可用同一已确认 intent 继续，不用重新猜原句。只有成功才解决对应 failure IDs，写 resolution/replacement_book_id。
- 源码：`services/failure_store.py:57,92,107,155,164,185,197`（record/resolve_chunk/query/resolve_ids/prepare_sync/finish_sync/pending_syncs）；`services/library.py:3202,3268,3354,3416`（retry_failures/preview_failure_delete/apply_failure_delete/_record_group_failure）。

## 6. 后续维护必须逐项验收（待解决 / 未来展望）

以下为继续开发的验收标准，不代表已完全实施或已经在任意生产设备复测：

- **版本与引用一致性**：每次调整分章/分句版本，加入工作台/阅读库/TTS 同一真实输入的 MD5 回归；验证改一处旧 ID 保留、新 ID 迁移该本机引用、同名不同内容不改。跨 JSON/SQLite 非单一 ACID，继续补断电、同步 pending、跨进程竞争及 reader 打开旧版同时修订的故障注入；先临时库，不能以真实书作为破坏性验收。
- **共享池完整性**：校验所有正式 manifest、pending、live owner 的 asset/pack ref 是否存在、采样长度/哈希可验证。GC 前出引用与实际字节 dry-run 报表；崩溃恢复后确保不会漏 refs 或释放错误 generation。历史 Opus 迁移可验证原始码流 SHA、时长及播放导出兼容才可回收源；体积不可仅用语义重复数估算。
- **实时引用生命周期**：继续核对 live 退休标记/TTL、稳定 owner 去重、异常跨 DB 悬挂 final/pending refs 的安全巡检及回收（先 report；不能直接删不明引用）。实际长时连续阅读、跨章取消、多并发及高负载下验证窗口不会无界增长，并与正式 Batch 优先级隔离。
- **书签与进度**：删除锚点目前能保留原文字并校正合法范围，但 frac 是近似；未来可提供更精确的可验证位置映射，不虚构对应句。版本间书签与音色语料替换均须验证原位置/新位置不串书。
- 性能和 GPU 调度算法不在本数据契约内扩张；指标及未完成优化见 [tts-performance.md](tts-performance.md)。工作台、阅读器详细功能见 [crawler.md](crawler.md)、[reader.md](reader.md)、[narration.md](narration.md)。

## 7. 历史记录（已完成，不覆盖历史实测）

### 7.1 2026-12-20 旧卷章混排表迁移

- 已将旧 `chapters` 表的「卷/章混排、卷也占 idx」迁到分表结构；`Database._initialize()` 内 `_migrate_chapter_storage()` 自动执行一次，已有 seq 跳过（`ebook_crawler/database.py:104,295`）。
- 旧 kind='volume' → volumes，按出现顺序编 volumes.seq，保留旧 idx 为 legacy_idx、标题、url、crawled_at。
- 旧 kind='chapter' → chapters，按顺序编 seq（1..N），归到前面最近的卷（volume_id），保留旧 idx 为 legacy_idx。
- content IS NOT NULL 的章节正文搬到 chapter_contents；卷的 content 不进入正文表。
- 旧 chapter_keyword_applications(book_id,idx) 经旧 idx → 新 chapter_id 映射迁移，改为 chapter_id 主键。
- 重算 books 章节计数（卷不算章）；书卡片和管理目录总数一致。旧整本简体 TXT 的书启动时逐章回填 chapter_contents.simplified；原文已简体不回填，避免两份正文。
- **迁移在事务里，临时副本实测：4 本书、6,983 章、375 条卷、6,983 条正文、2,871 条关键词记录；PRAGMA foreign_key_check 为空；重复运行不重复迁移。**

### 7.2 打开一章的耗时（2026-12-20 实测，旧记录保留）

- 打开章节管理弹窗：一次 GET /api/books/<id>/chapters 拉全书目录元数据（约 0.96 MB JSON），**不是每翻一章重新拉全书目录**；热请求约 15–90 ms。
- 点「阅读」：GET /api/books/<id>/chapters/<idx> 只返回这一章，含原文、有简体版时的简体正文、前后章引用。热请求约 6–22 ms。
- 首次打开慢的根因是简体 TXT 切分：有卷时把卷标题数误算为章节数，回退逐行规范化 20 MB+ 整本 TXT（首次 0.5–1.6 秒）。修好顶头标题计数与正文边界后，临时副本首开 85–156 ms，之后 6–22 ms。
- 上述为当时实测，不推断当前任意机器/任意书籍的性能；新共享池、直播预合成及混合 GPU benchmark 另见 [tts-performance.md](tts-performance.md)。

### 7.3 语料管理：已发布块与已持久句片段（2026-12-25，现行）

```mermaid
flowchart TD
    A["/tts/corpus：选择书、音色和章节"] --> B{"当前文本已有发布清单？"}
    B -->|有| C["沿用旧文件或共享池块清单；显示发布块并支持原播放接口"]
    B --> D["读取该音色 SQL 断点元数据，不取音频 BLOB"]
    D --> E{"范围、当前块文本、句位、分片散列、资产元数据均匹配？"}
    E -->|否| F["不计为当前章可用朗读"]
    E -->|是且未被发布块覆盖| G{"慢速候选尚未定稿？"}
    G -->|是| H["计入持久片段和待择优数，不进入正常试听队列"]
    G -->|否| I["计入可试听片段，点击后只读该位置已存音频"]
    A --> J{"用户确认删除，且合成槽空闲、无块下载租约？"}
    J -->|否| K["取消或返回 409，不动数据"]
    J -->|是| L["只移除选定书 × 音色 × 章节的语料引用；保留书籍正文"]
    L --> M{"资产仍有最终、暂存或其他断点引用？"}
    M -->|有| N["保留共享资产"]
    M -->|无| O["启用回收时可删除无引用资产；库文件大小不一定立即下降"]
```

**为什么以前显示为零。** 原页面以 `chunks_done > 0` 决定是否展示章节音色和试听入口。逐句压缩提交后，十句块可能尚未发布，因此“0 个已发布块”与“已有可听的句片段”可以同时为真。书目和章节现在分别列发布块、已持久片段、其中可试听数与待择优数。音色覆盖按字符统计，含待择优，不等于可播放百分比；同一范围已发布后不重复计入断点；重合配置同一位置优先非待择优引用。字节量按引用计算为逻辑量，不是去重后的磁盘占用。旧式中间文件另列，不以 `.part` 的有无判断 SQL 语料。

| 入口 / 分支 | 现行实现与数据边界 |
|---|---|
| 书目与章级统计 | [`services/library.py`](../synthesis/src/novel_tts/services/library.py) `_corpus_voice_summary`、`corpus_overview`、`corpus_detail`（7090、7116、7158行）；[`corpus_inventory.py`](../synthesis/src/novel_tts/services/corpus_inventory.py) `_matches/state`（19、33行）。仅取本音色 scope；校验 owner/generation、原块散列和两种分片键，元数据 JOIN 核对样本范围、采样率与格式，过期或其他书的同文全局资产不算。按 scope 提交版本重用未变分块，60 秒强制复核，最多缓存14个范围；页面只在进入或手工刷新时读取，不挂在 GPU 每帧回调上。 |
| 点击章节音色的 ▶ | [`api/reader.py`](../synthesis/src/novel_tts/api/reader.py) `corpus_playlist/corpus_part_audio`（645、650行）。播放清单默认100项、上限200，后续按原句位+片位翻页；发布块继续用原块接口。断点点击时在同一只读事务复核当前书章、分片、代次、资产、待择优状态；原生整句 Opus/WAV/FLAC 校验哈希后直接返回；若需 WAV 或仅是共享包的一段，验证采样点数、解码哈希后只返回目标段。期间已发布/删掉/替换则需刷新，不向 GPU 补合成。[`corpus.html`](../synthesis/web/corpus.html) `renderChapters/nextPreview/startPreview`。 |
| 删除 | `library.delete_corpus/_delete_corpus_idle`（7304、7315行）及 `corpus_inventory.release_scope`（146行）。占用非阻塞合成槽，拒绝有活动块文件租约和目录归属不唯一的操作；只清所选范围，包括该范围的旧配置和未定稿断点。删除断点与其无引用资产在同一 SQL 事务完成；其他书、其他章节、其他音色或暂存中引用的音频不会被回收。旧块与正式清单继续各走原删除流程，跨文件和数据库不是单一事务；保留电子书登记，磁盘空间不是逻辑字节数的简单差。 |

**隔离验收。** Windows，系统临时数据库、独立浏览器配置及随机高端口，运行 `python -B -m unittest tests.test_corpus_sql_inventory tests.test_chapter_checkpoint_coverage tests.test_shared_pool_library tests.test_synthesis_pool_audio tests.test_pool_migration_apply tests.test_quality_issues -q` 共24项通过。覆盖书目/章级只读查询（拒绝 BLOB 读取仍可列出）、WAV 与原生 Ogg/Opus、错键/旧代/未定稿不可试听、同一范围发布后去重、游标翻页、活动任务拒删、按章/整音色删除、跨书共享存活和最后引用释放。无头 Chromium 从 `/tts/corpus` 点击章标签并实际加载音频到可播放状态，验证取消/确认删除及另一书的引用保留。测试不包含真实书库删除、GPU 重跑、生产服务器重启或主观音质评测。


### 7.4 朗读数据弹层与语料管理的目录先行（2026-12-25，现行）

**范围**：`/manage` → 电子书「朗读数据」弹层和 `/tts/corpus`。目录、语料覆盖率和动作分开加载；没有精确统计不是0%、不是没有语料，更不能据此删除。

```mermaid
flowchart TD
  A["打开页面/朗读数据弹层"] --> B["立即呈现容器"]
  B --> C{"入口"}
  C -- manage --> D["轻量章节目录：权威SQL修订头 + 匹配的身份摘要"]
  C -- corpus --> E["已登记书本/音色目录：不审核资产"]
  D --> F["展示目录；等待本地/远端矩阵，独立接回活动任务"]
  E --> G["展示书目录；当前书章节目录优先"]
  G --> H["单个精确统计请求队列：当前书明细→余书逐本汇总"]
  F --> I{"语料状态真实确认？"}
  H --> J["文本hash核对→批量元数据检验→持久句级覆盖"]
  J --> I
  I -- "成功" --> K["显示实际覆盖/时长/字节；允许原本合法操作"]
  I -- "未到/异常" --> L["统计中或失败；保持目录，禁用未知状态删除/试听/下载"]
  K --> M["点击试听时按精确引用加载音频；删除仍经原服务端校验"]
```

| 接口/分支 |实际执行与约束 |
|---|---|
| `GET /api/library/books/{id}/readaloud/directory` | 返回书籍及章节ID、标题、MD5、字句数，不扫描朗读目录、本地索引、远端服务或音频资产。正文暂时不可读取时保留原身份错误，不假装合格。 |
| `GET /api/library/books/{id}/readaloud/corpora` | 保持旧的本地语料与远端书/章MD5跨版本匹配、各音色、下载/删除能力；仅供朗读数据矩阵。规范书籍先读当前SQL权威revision，再要求已缓存摘要同时匹配revision、整书/文件/文本MD5、分句/MD5规则版本。命中直接使用，不重新render整书或分句；缺失、修订变动、不完整仍回退真实身份流程。不会改变任何书目、替换、更改内容或正文解析规则。 |
| `GET /api/v1/reader/corpus?directory_only=true` | 现有登记书本及音色基本元数据、数量、生成/删除忙状态。无完整块、断点、共享池审核，无旧正文身份迁移；`directory_only=true,stats_known=false`，不返回猜测的统计值。 |
| `GET /api/v1/reader/books/{id}/corpus?directory_only=true` | 仅当前书的已登记章节目录和音色身份，不检查发布块、语料候选、旧中间文件。 |
| `GET /api/v1/reader/books/{id}/corpus?summary_only=true` | 同一精确后端统计的单书汇总，不返回全章音色矩阵；进入页先明细当前书，再逐本回填。旧接口不带参数仍返回原完整精确结果；两种模式互斥。 |
| 未完成或失败的统计 | 前端明确显示「后台核对」「待核对」「统计失败」；书目总汇总仅在全部确认后显示，不把未获得状态写为零。此时未核对对象不允许危险动作；已经核对对象继续按原实际生成/维护权限。服务端原试听、下载、删除验证不变。跨书切换、刷新、弹层关闭后用请求代际和对象身份丢弃迟到响应；语料页后台精确读取单在途，不新增每帧轮询。旧后端忽略查询参数时仍可使用已返回的精确数据。 |

**精确发布块验证优化**：旧 `pool_corpus.valid` 每块分别连接两次SQL检查owner及每个资产几何。现在 `variant_stats` 每批最多128章节或累计512虚拟块后处理；先用章节/块正文hash和有效范围筛出正确候选，`valid_many` 继续复用原120秒、最多8192项的代际缓存；只有真实冷缺失才做 `AssetPool.validate_manifests`。每次SQL只验证最多128块，资产键按400个参数拆分，owner/generation用索引查真实引用；同一有界只读事务，核对版本、采样率、gain、位置、样本计数、资产和pack范围、SQL记录的BLOB长度与bytes，不取BLOB数据、不解码音频。保持旧合法/无效判据；无效、缺失、异常仍拒绝计算为覆盖。单独一个冷块仍调用原验证路径。写入线程不新增逐帧查询，只有原本需要确认的块走此验证。已持久/已发布互斥、待择优显示、按书章音色删除和共享引用生命周期保持7.3规则。

**源码定位**：
- [reader_app/server.py:4068–4082](../reader_app/server.py#L4068) `corpus_identity_for_book/readaloud_corpus_directory/readaloud_corpora`；[shelf.py:732](../reader_app/shelf.py#L732) `Shelf.corpus_identity_for_book`；[ebook_crawler/service.py:4899](../ebook_crawler/service.py#L4899) `canonical_summary` 使用 canonical SQL 当前修订头。 [manage.html:3419/3518/3544](../reader_app/web/manage.html#L3419) `openVoicesDialog/renderVoicesDirectory/loadVoicesCorpora`。
- [library.py:1203/1243](../synthesis/src/novel_tts/services/library.py#L1203) `_chunk_candidates/_valid_chunks`；[L5798](../synthesis/src/novel_tts/services/library.py#L5798) `variant_stats`；[L7405–7453](../synthesis/src/novel_tts/services/library.py#L7405) `_corpus_book_row/corpus_overview/corpus_book_summary/corpus_detail`；[pool_corpus.py:205](../synthesis/src/novel_tts/services/pool_corpus.py#L205) `valid_many`、[asset_pool.py:1118](../synthesis/src/novel_tts/services/asset_pool.py#L1118) `validate_manifests`。 [corpus.html:270/707/716/783](../synthesis/web/corpus.html#L270) `queueStats/renderDirectory/loadDetail/loadOverview`。

**实机及隔离验证**（2026-12-25，Windows，生产只读/未改实际任务）：

| 样本/口径 | 修改前 | 修改后 |
|---|---:|---:|
| 生产热缓存 `/tts/corpus` 旧全书汇总（7本） | 405 ms | 尚未重新部署；不冒称正式接口实测 |
| 生产《遮天》1821章旧 manage完整语料弹层接口（2.07 MB） | 3908 ms | 尚未重新部署；新版隔离浏览器见下 |
| 同书19,937,251字节的权威SQL身份读（真实mode=ro、已缓存，逐章MD5与字句数完全一致） | 全书render+parse 3025.20 ms | 当前修订头＋缓存摘要 1.11 ms |
| 同书512真实已发布块/5351句片引用，旧owner+validate vs 新有界批校验 | 941.42 ms | 166.17 ms（5.67倍，512/512相同） |
| TEMP实际SQLite 516个配方（含无效owner、count和rate） | 817.21 ms | 8.30 ms，全部判定相同；修改byte长度后仍拒绝 |
| 真实Chromium隔离页面，精确统计故意阻塞 | 旧入口等待完整统计才显示 | `/tts/corpus` 目录95.76 ms、`/manage` 点击后目录71.11 ms，活动任务和精确语料的阻塞解除之前即显示可定位章节 |

测试 [test_corpus_sql_inventory.py](../tests/test_corpus_sql_inventory.py) 真实API目录分支禁用校验和池访问、单书汇总与明细一致、旧语料/句片试听、待择优与删除安全；[test_manage_corpus_loading.py](../tests/test_manage_corpus_loading.py) 实际隔离网关及Chromium、权威书版变化后更新摘要再复用、无误显示未知数据、加载期间选章保持、等待中的活动任务不阻塞弹层。专项8/8通过（5.755s）；最终真实网关、语料覆盖/试听/删除/迁移、canonical及章目录联合回归53/53项通过（16.323s，重复实测Chromium目录99.69ms及管理弹层71.54ms，516配方815.54→8.44ms）；各次测试有重叠，不累计。所有测试数据为TEMP原创占位文本/波形；生产测量仅SQL mode=ro，不调用真实语料试听、删除、生成及服务重启。

### 7.5 数据库查看与历史版本的显式清理入口（2026-12-26）

后端权威归属、精确删除范围、事务、引用保护及性能索引见独立专题 [corpus-data.md](corpus-data.md)。本节只记录两个页面如何使用同一个接口，不再实现第二套删除逻辑。

```mermaid
flowchart TD
    A["语料管理 /tts/corpus · 查看数据"] --> B["按需分页读取数据库书目（每页50）"]
    H["批量合成 /tts/batch · 历史版本 · 删除"] --> T["携带真实历史注册 book_id 跳转同一清理弹窗"]
    T --> C["精确目标查询，只显示/预选目标，不选择其他书"]
    B --> V["先渲染轻量书目；未核验引用/数量未知"]
    C --> V
    V --> W["后台单并发精确书ID验证；历史优先，已核实行可用"]
    W --> D{"服务端确认有可删除范围？"}
    D -- "未知 / 当前规范书目 / 受保护" --> E["不可勾选，显示原因"]
    D -- "验证孤立、阅读/清洗均无引用" --> F["普通列表默认勾选已加载的安全项"]
    D -- "已验证同内容旧登记可删" --> G["普通列表默认不选；手动选或历史指定目标才预选"]
    D -- "已严格证明独立同源旧分句范围可删" --> GS["任何入口都不默认勾选；由用户手动选择"]
    GS --> I
    F --> I["按所选精确 book_id 请求删除预览"]
    G --> I
    I --> J{"全部身份/资格及双token从服务端确认？"}
    J -- 否 --> E
    J -- 是 --> K["列每书语料引用/资产/共享保护与总引用；尚未删除"]
    K -- "取消或改变选择" --> I
    K -- "用户显式确认" --> L["一次POST确认；等待服务器重新验证、执行"]
    L --> M{"已收到每条执行结果？"}
    M -- "确认/部分成功" --> N["显示逐书实际回收/保护结果；重新读取；可返回batch刷新"]
    M -- "网络/状态未知" --> O["禁止重发；先重新读取真实数据库再手动选择"]
```

| 页面字段/动作 | 实际规则 |
|---|---|
| `查看数据` 弹窗 | 仅点击才请求 `GET /api/local-books/corpus-data?page=1&page_size=50`；正常进入语料页不加载额外数据库书目。首个 GET 只渲染轻量目录：`verification_pending/counts_pending=true` 时行禁选、后台加载提示，尚不确定的数量用“—”，不是0；`active_blocked=null` 视为未确认空闲，暂不允许删除。按真实 book_id 单并发请求 `GET /api/local-books/corpus-data?book_id=...&verify=1`，历史归属优先，其次当前书的计数。精确核验返回行 identity(book_id,book_md5,work_id) 完全一致、数量/归属均已核实才更新选择资格；HTTP出错、对象变更、数量仍未知则保守禁选，显示原因，手动重新读取。关联语料是发布句片引用+SQL断点+传统音频部分的实际个数；独立资产及其他书/暂存/QC保护资产按每本书去重展示。 |
| 书库关系与可删除性 | `cleaning_relation/reader_relation` 按 `direct/same_content/same_source/historical/unknown/none` 分别显示直接引用、同正文旧ID、同源旧分句、历史关联、待核实、无引用；两个 `*_reference` 只表示直接关系。书籍真实引用不再与同源、同章节正文混淆。非直接引用仍可能受保护，必须独立按 `reference_status/eligible/default_selected` 判定；孤立状态却出现非none关系或存在direct关系均拒绝选择。 当后端额外证明原始独立源文件与当前SQL逐字节一致、旧登记归属及其删除范围安全，才可返回 `reference_status=same_source` 且 `eligible=true/default_selected=false`。此状态还须两库直接引用均明确false、关系仅为none/same_source且至少一项same_source；否则拒绝勾选。零语料/零资产不构成安全证明。旧接口只有歧义布尔值时显示“有匹配（旧接口未区分直接引用）”，不冒称直接引用。 |
| 选择 | 默认仅服务返回 eligible 和 default_selected 都为true、阅读及清洗引用明确为false、确认为孤立的可删项。已核实同正文旧重复登记可手动选择，但普通列表不默认勾；已严格核实独立同源旧分句可手动勾选，包括精确历史入口也不得预选（用户显式选择后允许预览）。当前书、未确认及受保护登记禁止选。分页显示已加载/总数/未加载，未加载项不加入操作；每次至多100本，超过需分批。刷新/重开保留相同身份的用户选择意图；未确认行先不选，后台核验完成后才根据原意图或未触碰的默认规则处理（全取消包括当前已加载但未核实的行）。预览期间暂停新核验、拒绝其迟到结果，选择范围固定；取消预览继续剩余核查。关闭/刷新/重开使旧核验代际失效：已发出的一个只读请求自然结束且丢弃旧代际结果，不再启动旧清单队列，避免浏览器Abort导致服务器仍扫描同时又发新请求。新目录立即渲染；选择修改使旧预览失效。 |
| 历史版本 | `/tts/batch` 历史行的“删除”只是跳转 `/tts/corpus?cleanup_book_id=精确历史注册ID&from=batch`。使用历史登记真实 book_id，而不是可能指向当前统一正文的 tts_book_id/别名或 work_id。目标目录 `GET /api/local-books/corpus-data?book_id=...` 之后后台 `&verify=1` 复核，仅对精确身份一致的结果操作；若返回其他ID或多条记录即拒绝；只能操作该目标；同源旧分句必须手动勾选，不自动预选。不加载其它书、不触发合成。可返回批量合成刷新历史清单，也可显式切换为全部数据；直接输入URL指定当前/未知ID同样受保护。 |
| 删除预览 | `POST /api/local-books/corpus-data/preview` 仅上传所选 book_ids，不执行删除。显示各书实际关联引用、独立、保护、预估回收及旧文件/正文占用，并列总关联引用。各书独立资产可能共享，若服务没有返回跨书去重合计则明确“不直接相加”；不会把逐书资产计数冒充跨书实际回收数。必须每条 eligible=true、原所选身份(book_id,book_md5,work_id)及两份服务token均完整一致才显示可操作确认。 |
| 显式确认和结果 | 唯一删除请求是 `POST /api/local-books/corpus-data/delete`，包含 confirm:true 与上一份预览的精确 book_id/work_id/book_md5/token/reader_token。等待长请求期间禁用再次点击、修改及关闭弹窗（不假造服务器实时进度、不按秒轮询）。逐书展示 completed/reason、实返回收资产、保留保护资产、移除索引键、音频包、数据库内语料字节和保留质检记录。部分结果失败需重新选择和预览，不自动延伸权限或重试；网络/不完整结果标记未确认，强制重新读取才允许新的选择，已尝试项不自动重新勾选。确认收到结果后按需刷新清单及语料目录。 |
| 共享、安全 | 删除资格及最终回收只由后端权威关系与真实引用判定。页面的“确认”不是按名称/MD5猜测，也不能单独授权当前正文、修改合成任务或删除共享音频。首屏目录与每项核查分离，后台最多单个核验请求，无定时轮询或音频BLOB读取，不增加合成热路径查询；关闭弹窗停止安排新核验。后台维护/合成忙或未确认空闲时禁止删除（核查/重新读取状态才恢复）。 |

**源码位置**：[`synthesis/web/corpus.html` L347/L374](../synthesis/web/corpus.html#L347) `rowDataSafe/applyDataChoice`；[L465/L533/L562/L566/L612](../synthesis/web/corpus.html#L434) `renderCorpusData/verifyNextCorpusData/closeCorpusDataRead/loadCorpusData/openCorpusData` 目录分页、串行核验、代际、显式默认及精确目标；[L648/L688/L722](../synthesis/web/corpus.html#L615) `dataExactPreview/previewCorpusDataDelete/executeCorpusDataDelete` 双token与确认结果。[`synthesis/web/batch.html` L1133–1154](../synthesis/web/batch.html#L1133) `renderHistoricalBooks` 只生成历史真实注册ID链接；返回页重新读取目录。[后端接口及实现](corpus-data.md)。

**实际验收**：
- [`tests/test_corpus_data_ui.py`](../tests/test_corpus_data_ui.py) 实际Chromium + 独立随机端口模拟API：初始语料页不触发清理查询，55条分页、173条规模及100本上限、保护/未知不勾选、同内容旧版手动选择、重新读取保留用户取消、预览变更/取消、唯一确认、部分失败和结果未知禁止重发、窄屏表格滚动；真实batch历史按钮使用实际注册ID（模拟 tts_book_id 指向当前书也不误选），确认后返回刷新，直接当前ID仍不可删。实际后端API与该浏览器组合11/11通过（4.302秒），既有语料/朗读弹层/canonical/batch页面11/11通过（49.293秒）；组合有重叠不累计。
- 同测试文件 `ActualCorpusDataBrowserTest` 使用实际AdminServer、实际FastAPI worker、真实SQLite与隔离TEMP文件：Chromium点击真实批量合成历史行→实际精确库存→真实只读预览（旧文件与登记仍存在）→显式确认→仅指定历史登记及TEMP源文件清理；当前规范SQL正文、对应当前worker登记及独立孤立书均存活；返回实际批量合成历史版本刷新。专项1/1通过（2.362秒），最终两浏览器与实际后端/注册联合20/20通过（6.478秒，含前述重叠注册回归）。此处确实执行删除，但**只针对本测试独立创建的TEMP数据库/原创文字**，未对真实用户数据库、文件或语料执行任何删除，没有重启正式服务。

**渐进加载回归（2026-12-26）**：已部署旧清理面板真实数据库首次 GET 曾耗时30.499秒，目录与完整归属证明/语料核查串在一起。以上规则替代此前一次GET等待全页的策略。新增 `CorpusDataUITest.test_progressive_verification_does_not_block_or_reselect` 真实Chromium及六书模拟API：故意挂起后台核验时目录76.3ms可见，未知计数不填0、已核实项目可发预览；预览冻结范围、取消继续、全取消后在飞核验不得自动重选、快速关闭重开旧响应无效、错身份及503均禁选、验证优先历史且峰值1个核验请求。与原分页/选择/确认回归2/2通过（3.992秒）。实际AdminServer和FastAPI worker/SQLite + Chromium 目标历史版本精确核验再确认删除TEMP，1/1通过（2.397秒；新目录返回空闲未知也不提前允许删除）。所有浏览器计时仅测试表现，真实数据库后台核查耗时与查询优化单独见 [corpus-data.md](corpus-data.md)；未删除生产数据或重启用户服务。

**书库关系显示回归（2026-12-26）**：旧版“有引用”曾把源指纹匹配与直接指向登记混在一起。上述关系字段分离后，浏览器回归覆盖两库直接引用、同正文的旧独立登记、同源但旧分句不同、历史关联、真正无引用、未知及旧API兼容；即使服务错误地将同源历史标为eligible孤立，也不会默认勾选或允许删除。前端仅改变展示并加强保护，不放宽预览/确认逻辑。Chromium 2/2项通过（3.915s），同样覆盖慢后台核验与分页。实际源字节及旧分句差异证据见 [corpus-data.md](corpus-data.md)。

**同源旧分句手动确认（2026-12-26）**：此分支替代此前对所有非直接引用同源登记一律禁选的保守前端策略；对通过后端严格证明的独立旧范围，普通与历史直接入口均只允许用户显式勾选、预览及确认。当前SQL正文和被引用的语料保持保护；实际删除token/source校验见 [corpus-data.md](corpus-data.md)。Chromium fixture回归2/2（3.933秒）：同源0资产但明确资格true可以手动选；未核查0资产、矛盾孤立状态、未知关系、错误默认勾选标记全部禁选；历史精确入口不自动勾选，手动后预览精确ID，取消不发送删除。前端单独测试未操作实际用户数据库。 进一步真实隔离AdminServer、FastAPI、SQLite与Chromium联合专项1/1（2.494秒）：创建原始TXT逐字节同当前SQL、旧切分句故意少标点的独立TEMP登记；历史精确入口核验后确实可手动选但默认未选，预览时文件仍存在，仅显式确认才删除目标TEMP旧源与登记；当前SQL正文、当前worker登记和独立孤立书均存活，返回批量合成刷新旧行。
