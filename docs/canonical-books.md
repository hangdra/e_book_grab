# 统一电子书正文与跨端接口规约

> 2026-12-24 实现定位快照。行号便于首次定位，后续应以函数名为准。本章说明当前正文身份、网关、LAN 的约束；GPU 合成、文件迁移和阅读进度细节分别见 [TTS 性能](tts-performance.md)、[数据模型](data-model.md)、[阅读](reader.md)。

## 1. 当前书籍流转

```mermaid
flowchart TD
    A[爬虫抓取 / 工作台上传] --> DB[(统一 crawler SQLite 正文)]
    B[阅读库上传] --> I[canonical_import]
    C[Batch TXT 上传] --> I
    D[LAN 接收] --> V{正文与声明 MD5/版本化ID一致?}
    V -- 否 --> E[409 拒绝写入]
    V -- 是 --> I
    I --> DB
    DB --> S[canonical_snapshot]
    S --> R[阅读库引用 / 进度 / 书签]
    S --> G[Batch 网关核对当前版本]
    S --> L[LAN 输出当前原文]
    G --> W[合成服务登记派生分句]
    W --> AP[(共享音频资产池与语料引用)]
    R --> M[修改正文]
    M --> CAS{expected revision 等于当前 SHA?}
    CAS -- 否 --> E
    CAS -- 是 --> DB
```

- 工作台的 crawler SQLite 章节正文是唯一当前书源；简体是派生导出，不能在同步/登记时替换原文。
- 阅读库只保存对统一书籍的引用及阅读业务状态；旧临时 TXT 不再作为正文权威。旧历史文件不属于自动删除范围。
- TTS 保留派生分句、已开始任务的输入快照和既有资产，合成结果不向正文反写。

## 2. 身份契约

| 字段 | 语义 | 修改正文后 |
| --- | --- | --- |
| `id` / `work_id` / `canonical_ref` | 本机稳定逻辑书籍 ID，用于业务引用 | 不变 |
| `book_md5` | 规范化分章后，按当前切分输出拼接的整书几何 MD5，不是 TXT 字节 MD5；切分输出变化时也可能变化 | 正文或实际分句输出改变则重新计算 |
| `book_id` / `tts_book_id` | `bk_` + MD5(版本化配置及几何摘要的规范 JSON)，公开内容/分句地址 | 随正文或切分版本/配置变化；禁止用旧 `bk_+book_md5` 拼接 |
| `revision` / `canonical_revision` | 规范原文、算法及书名等 SQL 修订状态的 SHA256 CAS 标记；不等于原文字节 SHA256 | 正文或算法/标题修改时变化 |
| `content_sha256` | SQL snapshot 真实 UTF-8 字节 SHA256；内部传输证明 | 按字节计算 |
| `file_md5` / `text_md5` | 文件字节/规范化文本辅助身份 | 不代替整书内容 ID |

中央 helper `identity.book_id_from_md5`（reader_app.bookid 复用）以 UTF-8 紧凑规范 JSON `["book-id-v2", book_md5, MD5_VERSION, SPLITTER_VERSION, {"max_segment_chars":DEFAULT_MAX_SEGMENT_CHARS}]` 再取 MD5。即便正文及切分几何摘要相同，版本或长度限定变化也产生新 ID；旧 ID/语料保留历史，不能静默改头换面。LAN 另一台机器可有不同本机逻辑 ID，但同样规范正文及相同分句逻辑时内容 ID 应相同。标题、文件名、来源标签、书架位置不得冒充正文身份。正文 MD5 一致但章节标题或卷次存在冲突时，已处理内容同步拒绝静默合并。

## 3. 导入、登记和列表分支

```mermaid
flowchart TD
    A[POST /api/v1/reader/import] --> B{canonical_ref 已提供?}
    B -- 否 --> C[解码 TXT，canonical_import source=batch]
    B -- 是 --> D[SQL snapshot，不使用浏览器缓存正文]
    D --> E{完整，expected_md5 一致?}
    E -- 否 --> F[409，刷新当前书籍]
    E -- 是 --> G[构造内部登记 ref/MD5/新版ID/revision/字节SHA]
    C --> G
    G --> H{合成服务可用?}
    H -- 否 --> I[503；数据库书目已保存，可重试]
    H -- 是 --> J[内部 HTTP 登记规范正文]
    J --> K{返回内容 ID / MD5 及 SQL 当前修订再次匹配?}
    K -- 否 --> L[拒绝确认，不污染新版本]
    K -- 是 --> M[建立已验证 TTS alias，返回当前登记]
```

| 对外接口 | 关键参数 / 响应 | 判定 |
| --- | --- | --- |
| `POST /api/v1/reader/import?filename=x.txt` | TXT 二进制；返回 work_id, book_id, tts_book_id, book_md5, canonical_revision | 新文件走统一预处理、去重；登记失败仍保留 SQL 书目 |
| `POST /api/v1/reader/import?canonical_ref=<work>&expected_md5=<md5>&expected_book_id=<当前ID>` | 允许空请求体；正文来自实时 SQL 快照 | MD5/当前版本化 ID（旧页面可暂不传该字段）/章节完整性校验失败为 409；浏览器提供的正文、修订编号不能覆盖 SQL |
| `GET /api/v1/reader/books` | `books` = 当前 SQL 书目；`historical_books` = 非当前内容 ID 的旧语料登记；`worker_available` | 只有 worker 版本化内容 ID、逻辑 ID、几何 MD5、SQL revision 全部匹配才 registered=true |
| `GET /api/v1/reader/books/{content_id}/ebook` | 当前规范原文 UTF-8 下载，未登记语料亦可下载 | 精确当前内容 ID 才从 SQL 返回；历史 ID 转既有 worker，不以新正文冒充旧身份 |
| `GET /api/local-books` | 来源路由 id（clean:/reader:/tts:）、canonical_ref、work_id、book_id、book_md5 | 来源路由不是正文身份；已验证当前 TTS 别名才可回到当前 SQL |
| `POST /api/local-books/open` | id + target | reader 目标只链接 SQL；tts 目标返回 canonical_ref/MD5，后续网关重新读取并校验 |

列表中的 `registered=false` 表示 worker 已响应但未确认当前修订；`legacy_registration=true` 表示有同内容 ID 的 worker 记录，但其工作 ID/SHA 未匹配，需要登记确认；`registered=null` 表示 worker 未能确认状态，不应被解释为零语料。历史登记不当作当前书籍。批任务始终用返回内容 ID 锁定已开始的输入，不随在线编辑切换；旧语料复用受实际分句及配置键约束。

## 4. LAN 同步

```mermaid
flowchart TD
    A[发送方 canonical snapshot] --> B[books-1 消息：当前原文 / MD5 / 新ID / splitter_signature]
    B --> C{接收方 MD5及内容ID校验}
    C -- 失败 --> D[409，不导入]
    C -- 通过 --> E[canonical_import source=sync]
    E --> F{已有同一规范内容?}
    F -- 是 --> G[复用本机 work_id]
    F -- 否 --> H[创建统一 SQL 书籍]
    G --> J{发送为阅读书?}
    H --> J
    J -- 是 --> K[link_canonical，重复链接不创建]
    J -- 否 --> L[已有工作台书目]
```

1. 握手及访问限制继续使用 books-1 协议；默认本机可用，LAN 页面需要已有的 LAN 权限。
2. 发送方选择当前权威原文，不自动替换成简体派生版本。新消息附 `book_md5`、`book_id`、`id_version=2`、`splitter_signature`；旧 crawler 兼容包仅有章节行时按工作台原文渲染规则处理。已有声明与正文不一致、分句签名不同或无法验证版本时拒绝。无版本的旧 books-1 消息仅允许可重算的旧几何 ID 兼容导入，导入后始终以中央 helper 生成新当前 ID；不映射为旧 TTS 当前注册。
3. 接收方 `canonical_import(source="sync")` 跳过二次预处理，以内容身份复用数据库记录，再按需要关联阅读库。不会为发送的书创建额外 TXT 或第二份阅读库正文。跨设备本机 ID 不覆盖。
4. 同一修订重复发送不增加书目。与现有书名相同但正文不同的内容不依据书名合并；同正文但结构冲突应返回拒绝确认。LAN 传输的是当前书籍快照，不代表跨设备持续实时同步或自动覆盖对方未确认修订。

## 5. 代码定位与验证

| 职责 | 当前代码定位 |
| --- | --- |
| 统一 SQLite 原文、规范内容 ID、读快照、CAS 修改 | `ebook_crawler/canonical.py:81 summary`、`119 snapshot`、`173 import_book`、`223 commit` |
| 服务层唯一通道 | `ebook_crawler/service.py:4886 canonical_list`、`4890 canonical_snapshot`、`4894 canonical_import`、`4898 canonical_bind_alias`、`4906 canonical_commit` |
| Batch 入口与列表聚合 | `ebook_crawler/server.py:198 do_GET`、`366 _import_tts_txt_via_workbench`；`ebook_crawler/local_books.py:276 tts_catalog_rows` |
| 来源标签与本机打开 | `ebook_crawler/local_books.py:49 _origin_entries`、`167 catalog_rows`、`205 _selected_snapshot`、`248 open_book`（使用 SQL 缓存的身份，不回读旧 TXT） |
| LAN | `ebook_crawler/book_sync.py:85 export_book`、`114 receive`、`165 dispatch_sync` |
| 阅读库关联 / DB正文读取 | `reader_app/shelf.py:357 link_canonical`、`440 book_bytes`、`510 import_book_bytes`、`680 replace_book_text` |
| TTS 书目派生登记 / 任务快照 | `synthesis/src/novel_tts/services/library.py:5198 import_text_book`、`1599 _prepare_book_job`、`7372 list_books` |

### 验收记录（2026-12-24）

- Windows 实际项目环境、系统临时目录和动态 HTTP 端口；不写正式书库，不使用 GPU，不重启 8111。
- `tests.test_reader_db_bridges` 4 项通过（4.270 秒，最后一轮）。覆盖旧 TXT 移除后读取/共享来源/同步、同一内容从阅读/LAN/Batch 导入、正文修改后拒绝旧 MD5、无体登记、当前 vs 历史登记、同 MD5 但 revision 不匹配不算当前注册。
- `tests.test_book_sync` 3 项通过；真实两临时实例间 LAN 发送、再次发送幂等、原文/章节标题/整书 MD5 与内容 ID 一致、握手/访问守卫。
- `tests.test_local_upload.LocalTxtUploadApiTests.test_batch_txt_upload_reuses_workbench_and_registers_its_export` 通过；实际本地 HTTP 模拟 worker 回传内容 ID，验证服务不可用后的重试不新增工作台正文。上一合并运行 8 项全部通过（9.670 秒），其后严格 SHA 注册判定又独立通过上述 4 项。
- 尚未以此轮测试验证真实生产数据库迁移、运行中的任务与在线清洗同时变更、跨设备任意冲突自动解决、GPU 端到端吞吐。不得把测试库验证等同于生产迁移已完成。



### v2 版本化身份追加验收

- 版本化 ID 落地后，5 项 bridge（含 v2 LAN 版本不匹配拒绝和已验证旧包兼容）及 3 项双实例 LAN 测试通过；真实网关 + FastAPI 的 `tests.test_canonical_http_ui.CanonicalHTTPUITest.test_all_pages_same_current_book_and_old_content_pinned` 通过。
- 同次组合11项中另外2项旧测试断言需要适配新 ID 与原来源文案；纠正后隔离复跑2/2通过。真实 HTML/API 入口使用 system TEMP、动态端口、无 GPU。
- 修复 SQL revision（规则/书名相关 CAS）与实际 UTF-8 字节 SHA256 的混用：内部 worker 登记发送5项 `canonical_ref/expected_md5/canonical_revision/expected_book_id/content_sha256`，正文 bytes 校验独立。共享来源轮询不再重新解析canonical正文，测试确认重启后0次解析、清洗改变后一次更新、继续轮询无重复解析。

## 6. Reader 迁移与冗余正文审计

阅读库沿用原书签、进度、音频索引与旧ID别名；新当前正文 / 编辑只读写权威SQL。迁移时在书目建立 metadata-only `legacy_migrations` 记录，包含已确认的旧/新身份、章卷标题和逐章MD5、源文件SHA256（仅当前确实一致的reader/books本地文件）。无证明、内容冲突、未知路径和其它任务引用默认保留，不自动删旧文件或旧音频资产。

生产迁移完成后可运行只读审计：

```powershell
.\.venv\Scripts\python.exe -B scripts/reader_storage_audit.py --data-dir data
```

输出候选路径、SHA256、引用阻断、旧edition/sections状态和计划token。任何真实清理须按具体候选另行审核授权；工具中的执行演练仅对系统TEMP目录开放并复查token与路径/文件hash。真实副本隔离预演及状态迁移说明见 [reader.md](reader.md)，旧数据边界见 [data-model.md](data-model.md)。

来源定位：`reader_app/shelf.py:214 _migrate_reader_keys`、`:243 _migration_proof`、`:271 ensure_canonical_views`；`scripts/reader_storage_audit.py:75 audit`、`:195 execute_temp_plan`；`tests/test_reader_storage_audit.py`，`tests/test_canonical_reader_remote.py`（远端worker离线仍可按权威当前内容ID同步正文，不标音频ready）。
