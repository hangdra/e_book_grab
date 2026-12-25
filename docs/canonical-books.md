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

### 3.1 本机共享目录、历史版本与工作台定位（现行，2026-12-26）

```mermaid
flowchart TD
    A["/api/local-books 来源行"] --> B{"实际 book_id 非空且没有矛盾 MD5？"}
    B -->|"否"| D["独立显示，待核对；禁止不安全操作"]
    B -->|"是"| P{"是否同MD5的旧格式 book_id？"}
    P -->|"否"| C["按精确 book_id 合并来源"]
    P -->|"是"| Q{"惟一当前 clean + SQL权威及有序正文几何证明？"}
    Q -->|"是"| R["归入当前正文组，显示原旧ID语料；不修改登记"]
    Q -->|"否"| D
    R --> E{"组内有当前 clean 来源？"}
    C --> E
    E -->|"是"| F["已在清洗书库；定位精确正文"]
    E -->|"否"| G["未在清洗书库；排在已有之前"]
    G --> H{"仅历史 TTS？"}
    H -->|"是"| I["只读历史身份；不自动导入、合成"]
    H -->|"否"| J["保留合规当前正文的加入操作"]
    K["/api/v1/reader/books"] --> L["books 当前目录可选"]
    K --> M["historical_books 独立折叠，只读不可选"]
```

- 共享列表的标题为 `清洗书库/阅读库/合成书库 · 书名`（仅列实际来源），同时显示整书 `book_md5` 和 `book_id`。普通情况按精确 `book_id` 合并：同名或仅相同 MD5 而不同 ID 不能无条件合并；旧 `bk_+book_md5` 唯有经服务端严格同正文证明才可在显示层归入当前正文组，保留独立旧ID语料身份，不修改数据库/音频索引。没有证明的同MD5旧ID仅标“同MD5正文已收录 · 旧ID待核对”，独立显示；同 ID 出现矛盾 MD5 亦保留独立记录并标待核对，不能自动加入。没有 ID 的现代响应亦标等待核实，旧接口保留原有按来源选择的兼容逻辑。“已在清洗书库”只由实际当前 clean 来源判断，不认历史 worker 缓存的旧 `origins` 标签。顺序为未在、待核对、已在；同组内按书名稳定排序。统一目录下已有正文不因打开共享区而再复制或导入。
- 批合成页面 `books` 仍是当前可勾选目录；`historical_books` 只显示独立折叠数量、书名/章数/身份、不参与全选、章节载入或启动任务。若旧 API 没有此字段则隐藏历史区。历史清单呈现不是新增正文复制，不删除旧语料，不允许从同名旧记录推断可合成。
- 管理页「前往工作台管理正文」及共享已收录行「定位正文」使用 `/#library?book_id=<精确当前ID>&work_id=<作品ID>`。工作台读取新目录后，只按准确内容 ID 匹配（必要时用 work_id 在同内容 ID 多记录中消歧），清除先前搜索一次，滚到对应卡片并绿色高亮。后续快照维持高亮、不反复强制滚动。无准确当前 ID 或目标已删除/改版，明确提示，禁止按书名或 work_id 悄悄跳向另一正文版本。导航是只读，不产生正文写入。
- 实现位置（本次核对）：[local_books.py L180 catalog_rows / L291 tts_catalog_rows](../ebook_crawler/local_books.py#L180)、[local-books.js L31 groupCatalog](../web/static/local-books.js#L31)、[L102 catalog / L122 visibleGroups / L140 workbenchLink / L149 load](../web/static/local-books.js#L102)、[app.js L3118 libraryTargetFromHash / L3128 setupLibraryFocus / L3138 applyLibraryFocus](../web/static/app.js#L3118)、[manage.html L2303 工作台深链接](../reader_app/web/manage.html#L2303)、[batch.html L1130 renderHistoricalBooks / L1180 loadLocalBooks](../synthesis/web/batch.html#L1130)。后端只新增显示证明字段，保留实际原 `book_id`、`historical`、`retired` 和语料引用，不创建 alias 或迁移。
- 实际只读对照（2026-12-26，8111）：共享 53 条来源行，精确分为 29 个正文身份（6组清洗/阅读、9组三库同ID、14组仅历史TTS）；批接口 15 条当前书目，另14条 `historical_books`，与共享历史 ID 集合完全一致。《遮天》8c9025ddc09d6710a13936f8a23fb5c4 对应 `bk_330f634ee9a889efd5a74de2e034d396`、1822章，仅在历史集合；当前三库同一 `bk_d41546c0c4c903f1d6c7ceab4b7b8d54`、MD5 `ec1e7cec37acd57db7c20c753eb72134`、1821章。不能据同名合并或擅自删历史登记。该证据只代表此次目录快照，并不证明历史正文或语料可无条件物理回收。
- 验收：隔离随机端口通过 [tests/test_local_book_identity_ui.py](../tests/test_local_book_identity_ui.py) `LocalBookIdentityBrowserTest.test_browser`（真实 Windows Chromium，8.278s）：18本当前、两种历史、冲突/未知共23组；精确三库来源合并、同名同MD5不同ID分开、排序及不可选/不安全操作、工作台和管理页真实跳转、桌面1280×800及390×844手机整卡高亮、轮询不跳回、旧ID不匹配、批全选仅当前18本、旧接口兼容。原当前身份登记/选择、章节渐进目录、管理旧语料迁移按钮三项回归通过；正式三个页面及共用静态 JS/CSS 仅只读核对，均HTTP 200并与磁盘字节一致。测试没有正式写入、导入、删除或GPU合成。

### 3.2 旧格式同正文证明及登记入口一致性（现行，2026-12-26）

**判定与性能**：只比较确为旧 `bk_+book_md5`、没有同MD5多当前候选、且存在当前完整清洗书目及其有效 v2 worker 快照的历史登记。`_tts_ordered_identity_proof` 按元数据路径、大小、mtime_ns 缓存 compact SHA256/三级MD5、章/句数，不缓存正文：逐章按索引，完整章节标题、原句顺序、边界及字符形成无歧义签名，重算实际分句几何MD5；`_verified_legacy_identity` 再核实旧/新内容ID、v2契约、current SQL revision、可用SQL file_md5/text_md5/规则签名，以及两份实际有序几何及哈希完全一致。缺正文、已退役、矛盾、重复候选、未知旧格式、版本过时或异常均无证明。仅向历史行添加 `same_current_book_id`、`same_current_work_id`、`same_content_evidence=legacy_id_geometry_v1`；前端再核实当前clean真实ID及work、MD5，一组展示原旧ID语料，不改变语料授权和历史引用。批全选始终只选择当前ID。

实际只读核实：原14个历史登记中，同MD5且旧格式、两份实际章句几何及全部文件/文本哈希一致的5条为《听雪楼(全集)》《震旦3·龙之鳞》《震旦2·星之子》《震旦1·仙之隐》《腥风血雨》。其中《震旦3·龙之鳞》7章7037句完全一致，旧 `bk_523a78c2450baefd0b0b390d89608ed5` 来自几何MD5旧格式；新 `bk_b40a5e13b0e8866f61d00a82668188f3` 来自 `book-id-v2`（MD5版本4、分句版本5、默认硬限160）；不是当前分句差异。其余9条不同MD5（包括上节不同正文的《遮天》）仍独立历史。初次对5对10个 `book.json` 的精确几何证明合计65.54ms，暖缓存0.10ms；最终代码还重算实际几何MD5并核对SQL哈希，此新增判定经隔离测试，不声称该初测等于最终生产延迟。每次列表只对候选匹配检查文件版本，热缓存不重读整书。原29个精确ID组中5个可按证明显示归属，而原14条历史真实语料登记保留不变；清理、迁移须单独授权与引用核验。

```mermaid
flowchart TD
    A["抓取/清洗上传 / 阅读库上传 / 双向同步"] --> B["canonical SQL 正文和 identity.book_id_from_md5"]
    C["批合成 TXT / 本机共享加入 / 当前书登记"] --> B
    B --> D["网关按 canonical_ref + MD5 + 版本化ID + revision + 正文SHA256"]
    D --> E["worker 用同一分句模块重算几何与v2ID；不符409/拒绝"]
    F["阅读页请求持久合成"] --> G{"本机托管？"}
    G -->|"是"| D
    G -->|"本机临时TXT"| H["离线/即时预览，用v2镜像；持久存储先加入书库"]
    G -->|"明确远端/独立服务"| I["兼容PUT，传当前v2ID和已核实句列表，返回ID/MD5不符即拒绝"]
```

实际入口审计：清洗上传 `ebook_crawler/service.py:4921 import_txt_book`、`canonical.py:33 _snapshot` 共享 `reader_app/bookid.py:355 parse_book_identity` 和 `synthesis/src/novel_tts/services/book_import.py:274 chapter_sentence_lines` → `frontend/segment.py`；阅读库 `reader_app/shelf.py:417 link_canonical`、`:570 import_book_bytes` 回到 canonical SQL；batch TXT/共享正文 `ebook_crawler/server.py:383 _import_tts_txt_via_workbench` 再读实时 SQL，worker `services/library.py:5536 import_canonical_text` 重算MD5及契约ID，校验传入修订和实际内容SHA256，返回时网关再次核对修订；`ebook_crawler/book_sync.py` 的接收路径（约L209）重新计算本机 v2 ID，旧peer只有重算几何一致才接受，落地仍为本机当前身份。直接 worker TXT/旧ZIP兼容也用 `identity.book_id_from_md5` 得到当前ID，低层外部显式PUT仍保留兼容，不能冒充当前SQL登记。

本次发现并修复：阅读器临时文件此前 `bookIdFor` 仍为旧 `bk_+MD5`，而托管书的登记兜底直接 PUT 浏览器句列表，可能产生未绑定SQL的 worker 登记。现 [sentence-splitter.js L370 bookIdFromMd5](../synthesis/web/sentence-splitter.js#L370) 是仅离线/独立预览的 v2 契约镜像，不另改分句；[ds2V2.html L1442 bookMd5For/L1446 bookIdFor](../reader_app/ds2V2.html#L1442)、[L3441 registrationContext / L3455 canonicalStatusMatches / L3467 ensureRegistered](../reader_app/ds2V2.html#L3441) 对本机同源及同端口回环别名走权威空POST，验证当前完整章节、v2、canonical_ref、revision、MD5、ID 后才认可；错误不降级PUT，切书/服务后抛弃旧响应。临时未托管TXT明确先加入书库才允许本机持久登记，保留即时朗读/预览；远程或独立旧API以当前v2地址兼容章节PUT，响应地址/MD5不符拒绝。不追加正文或历史数据库记录。

实现：[local_books.py L182 _tts_ordered_identity_proof / L221 _verified_legacy_identity / L262 _annotate_verified_legacy_identity / L286 catalog_rows](../ebook_crawler/local_books.py#L182)、[local-books.js L32 groupCatalog / L149 membershipBadge / L193 legacy alias](../web/static/local-books.js#L32)。验证 [test_legacy_catalog_identity.py](../tests/test_legacy_catalog_identity.py)：五项，真实有序几何、缓存命中、原ID保留、错序/错标题/缺句、错误版本/SQL哈希/旧格式、歧义、多候选、无快照均拒绝；[test_local_book_identity_ui.py](../tests/test_local_book_identity_ui.py)：真实Chromium已证实旧ID显示归入当前组、相同MD5无证据仍独立、批三历史不可选。最后7项联合（含真实阅读页与三页面）21.061s全部通过。[test_reader_canonical_register_ui.py](../tests/test_reader_canonical_register_ui.py) 验证中英混合/OCR/超长分句镜像与 Python 同ID、托管POST身份检查、拒绝及远程兼容、切书竞态；与已有分句一致性、实际HTTP当前统一书目、远程、双向同步及预取17项联合通过（13.099s）。[test_reader_canonical_browser.py](../tests/test_reader_canonical_browser.py) 隔离真实 Chromium 点击阅读页“生成后续20章”，只发空body精确规范POST，无浏览器PUT；打开临时TXT显示v2 ID且被持久语料权限门控，未向正式任务发请求。所有真实合成/迁移/删除均未执行。

### 3.3 已登记书目的 SQL 修订自动登记（现行）

```mermaid
flowchart TD
    A[清洗替换 / 工作台章节编辑 / 阅读修改 / QC确权删句] --> B[同一SQL正文事务失效 canonical_identity]
    B --> C{已有精确TTS别名绑定此work?}
    C -- 否 --> D[只修改SQL，未合成的书不自动登记]
    C -- 是 --> Q[同事务写 canonical_tts_sync，合并同work修订]
    Q --> W[一个低频后台登记worker]
    W --> E{当前SQL完整且无正在清洗或抓取?}
    E -- 否 --> R[保存失败原因，退避重试]
    E -- 是 --> F[单本章节目录查询，只核对精确身份]
    F --> G{内容ID MD5 work revision v2 均匹配?}
    G -- 是 --> K[不重新登记，仅确认最新SQL]
    G -- 否 --> H[按实时SQL快照与字节SHA登记派生新ID]
    H --> I{同ID已有快照且GPU或维护在途?}
    I -- 是 --> R
    I -- 否 --> J[仅元数据原子写入，不调用模型或扫描语料]
    J --> K
    K --> L{SQL仍为返回的精确修订?}
    L -- 否 --> Q
    L -- 是 --> M[绑定新alias，按当前修订条件删除待办]
    M --> N[目录标记同work旧ID为已过期修订；不删除历史语料]
    R --> W
```

| 分支 | 触发及边界 |
| --- | --- |
| 入队 | 原有 SQL 触发器使身份缓存失效时，只有真实 `source=tts`、格式完整的 `tts:bk_<32hex>` 已绑定该 work 才写一行持久待办；同一事务提交或回滚。未登记新书、无绑定独立旧源不自动登记，无需各页面手工调用或上传正文。无改动不触发。 |
| 合并/恢复 | 同 `work_id` 只一行，新的失效增加 generation、重置重试；始终读取最新正文/修订，不保留旧TXT任务副本。程序关闭/崩溃后保留待办。失败不阻塞正文操作、保留原因并指数退避（2→64s，上限120s），不会把旧RPC错误写到更新的generation。没有待办每1.5s仅查小表。 |
| 登记/并行 | 先按当前内容ID查询单本轻量 `/chapters`（不查语料覆盖、不读模型），已有精确版本只确认、不重新POST。若缺少或修订不匹配，发规范原文及5项身份凭据，`metadata_only=true`仅写派生元数据/索引；不同内容ID不干预已有任务快照；同一ID仅元数据变化时要求非阻塞取得引擎空闲令牌再写，保留原语料、避免在途覆盖。旧响应不会替换新版；当前SQL修订校验和别名确认之后才删除待办。 |
| 展示 | 工作台“本机共享书籍”、Batch 当前书目显示“新版本登记待同步/待重试”（hover原因）；有待办且可见时每10s只查 `/api/local-books/registration-sync`，仅状态变化才刷新目录，Batch任务运行时不重复拉取。已核实新ID实际登记且历史 `canonical_ref` 与同一 `work_id` 精确一致后才标 `superseded`；工作台归入同源组、独立列旧MD5/ID，Batch历史保持不可选。旧格式同正文身份仍遵循3.2严格几何证明，不能把不同正文说成同一内容。 |
| 保留/授权 | 不自动重建已有旧登记、退役/清除旧目录、旧TXT、音频/SQL资产或历史质检任务。不以书名猜测绑定。无可信 `canonical_ref` 的历史遗留只能单独核实，精准删除须按第7节确认范围后另执行。 |

真实旧数据只读核验：《灵飞经》旧 `bk_1e3689b249459c59eaac9bd38f92a862` 是无 canonical_ref 的遗留清洗库TXT登记（12月24日10:17），新版 `bk_b708a400cb703359e99623352aaa183d` / `book_md5=5b0358513051faf0507790655fd122af` 已绑定 SQL `a3da69145c1c46339c41945b35f318ee`（同日21:50）。两版UTF-8文件字节数均1,579,042；逐字符只有第17章一处 `（→《`，25章14,504个分句，14,497个相同；另6处历史分句与现行规则差异（旧正文用现行规则重新分句MD5为 `253b2a34d9e0384c287999eec0b0dc49`）。故新版确实已经登记，旧登记不是同一ID；旧scope无语料/未完成片段/质检，只有1,675,918B `book.json`、97B `voices.json`、单独1,579,042B旧来源TXT。新版19,830发布引用、19,377独立资产不受自动同步改动。历史无稳定work绑定，不自动按同名认领或删文件。原缺口为各正文更新只失效身份、下次阅读/选书才调用登记；本节统一触发消除今后同类未登记问题。

**实现定位：** `ebook_crawler/database.py:391–409` 持久表/触发器；`canonical_tts.py:42 matches`、`:51 _confirm`、`:69 register_snapshot`、`:85 pending_states`、`:94 RevisionRegistrationSync`、`:120 process_once`；`server.py:55` 启动、`:268` 轻量状态、`:394 _import_tts_txt_via_workbench` 复用登记；`local_books.py:290 catalog_rows`、`:416 tts_catalog_rows`；`services/library.py:5536 import_canonical_text`、`:6458 chapter_catalog`，`api/reader.py:690 import_book`；`web/static/local-books.js:32 groupCatalog`、`:171 watchPending`；`synthesis/web/batch.html:1103 renderLocalBooksVisual`、`:1131 renderHistoricalBooks`、`:1182 watchRegistrationSync`。

**验证：** `tests.test_canonical_http_ui` 真实本机网关和隔离 mock worker，阅读逐句修改、工作台替换、QC精确删句、两次连续修改、注册回执与新SQL并发、离线失败/延迟/重开DB恢复、无绑定书不入队、同内容恢复只GET、同ID元数据活跃锁、真实后台线程自动确认、原旧任务/QC数据及book.json字节不变均通过；真实Chromium `tests.test_local_book_identity_ui` 从工作台和Batch两页面测待重试显示、10秒轻量轮询恢复、同源修订安全归组及不可勾选、独立历史不归组，旧版不提供字段仍可用。原34项回归首次32项通过（两项测试模拟worker漏 v2/修订确认字段，被严格拒绝），按实际API契约补齐后两项和上述真实HTTP共3项通过（5.462s）。未改生产数据，不测试真实GPU/运行任务中实际合成，不执行旧语料迁移/删除。

## 4. LAN 双向正文同步（现行，2026-12-26）

入口：两台**可信局域网书屋**，在其中一台打开 `/static/sync.html`，输入另一台的内网 IPv4 和端口。连接后上方是「上传本服务电子书到目标服务」，下方是「下载目标服务电子书到本地」。本节不是「管理 → 朗读服务」的单向合成登记，也不是同步语料或持续双端镜像。

```mermaid
flowchart TD
    A["用户连接目标"] --> B{"同一实例 / 目标无双向能力 / 目录不可确认？"}
    B -- 是 --> Z["拒绝操作，提示重新连接或更新目标服务"]
    B -- 否 --> C["获取双方 SQL 当前书目摘要，按 book_md5 双向比对"]
    C --> D{"接收侧已拥有完整的同一正文？"}
    D -- 是 --> E["上传显示 远端已经拥有；下载显示 本地已经拥有。排末尾且不可勾选"]
    D -- 否 --> F{"源书完整并被勾选？"}
    F -- 否 --> G["未勾选不传；不完整只显示原因"]
    F -- 是 --> H["确认方向，再查接收侧；缺少才从源端读取指定正文"]
    H --> I{"源快照和接收方重算的 MD5 / 版本化 ID 匹配？"}
    I -- 否 --> X["报错，不导入新书；失败项保留选择"]
    I -- 是 --> J["接收侧锁内再次判重；缺少则 canonical_import，新阅读书关联 SQL"]
    J --> K["回执后刷新双端目录；重复项立即移至下方"]
```

| 条件 | 数据流与结果 |
|---|---|
| 握手 | 本机 `POST /api/sync/connect` → 对端 `hello`（books-1 + bidirectional-catalog-v1）→ `catalog`。返回 `books`（上传）和 `remote_books`（下载），不加载语料、不发送正文。 |
| 判定已有 | 两侧完整书目的有效 `book_md5` 对比。该值由规范分章、分句后的正文计算，不含音频、音色、语料数量、文件名和书名；不是音频或原文件 MD5。相同摘要不改写接收侧的自有书名/章标题/关联。相同书名但摘要不同，各自保留。未完成/无有效摘要不当作已拥有。 |
| 上传 | 本机 `send` → 远端 `owns`，已有直接返回；否则输出规范 SQL 快照 → 远端 `receive`。 |
| 下载 | 本机 `pull` → 先查本机摘要，已有不下载；否则向对端 `export` 请求**指定目录行及预期 MD5**，在本机按相同 `receive` 路径校验入库。不创建远程回连，无需对端反向访问当前主机。 |
| 校验及写入 | 新包仅含书名、作者、规范正文（含章卷标题）、书籍类型/内容 ID、MD5、分句签名及版本；不发送重复的章节正文副本。接收侧独立计算 `book_md5` 和当前 `book_id`，校验后在工作台锁内复查重复，调用 `canonical_import(source="sync")`，避免二次清洗或生成冗余 TXT。阅读别名只在需要时关联；不覆盖对方已有正文。 |
| 并发及失败 | 操作带有勾选时 MD5。源书变化、对端重启、签名错误、伪造包及超限响应不会作为成功；网络错误不等价于未拥有。逐项回执，单本失败不阻断其余。若完成后刷新目录失败则保留回执、禁止继续同步直到重新握手。握手有效期一小时；新连接替换旧连接。 |
| 兼容 / 边界 | 新页面要求两端更新并重启；旧目标 hello 无能力声明时提示「目标版本不支持双向目录比对，请先更新并重启目标服务」，两方向列表保持隐藏。旧 dashboard/reader 目录不是带实例与预期 MD5 校验的同步快照，不用它替代判重/下载契约，不对旧目标谎报“未拥有”。旧调用方与旧目标保留原推送模式；老式显式接收包（仅章行、旧可验证 ID）保留原验证与结构冲突保护。只接受局域网 IPv4（含回环）、HTTP、无重定向；非本机需允许 LAN 页面，不适合公网。正文导入上限 50 MiB，消息上限 96 MiB，远程目录响应上限 12 MiB。 |

**代码定位（2026-12-26）**：`web/static/sync.js:27 newPanel`、`:63 render`、`:116 transfer` 管理两个方向、末尾排序、筛选/全选、确认、进度和刷新；`ebook_crawler/book_sync.py:66 catalog`、`:91 compare`、`:105 compared_catalogs` 仅用 SQL 规范书目摘要；`:120 source_row`、`:147 export_book`、`:179 receive` 与 `:250 dispatch_sync` 分别校验源、输出正文、去重导入和分发操作。

**实测**：Windows、系统临时 SQLite、随机 loopback 端口；`python -B -m unittest tests.test_book_sync_bidi tests.test_book_sync tests.test_reader_db_bridges -v`，13/13 通过。其中真实 Chromium 从 `/static/sync.html` 连接两台隔离服务，点击两个按钮分别新增一本；共有书两侧标签/末尾排序/禁选正确，最终两端同为 3 本且均标已有。另测重名异文不合并、异名同文不重复传输、超过原 8 KiB 响应限制的正文下载、选后修订/重启、错误包、旧接口兼容。补充浏览器旧端兼容验收 2/2（3.703 秒）：模拟旧 hello，无目录或正文请求，明确提示升级、按钮禁用；旧单向客户端推送仍通过。未用两台物理设备跨网传书，未写生产书目或语料。

## 5. 代码定位与验证

| 职责 | 当前代码定位 |
| --- | --- |
| 统一 SQLite 原文、规范内容 ID、读快照、CAS 修改 | `ebook_crawler/canonical.py:81 summary`、`119 snapshot`、`173 import_book`、`223 commit` |
| 服务层唯一通道 | `ebook_crawler/service.py:4886 canonical_list`、`4890 canonical_snapshot`、`4894 canonical_import`、`4898 canonical_bind_alias`、`4906 canonical_commit` |
| Batch 入口与列表聚合 | `ebook_crawler/server.py:198 do_GET`、`366 _import_tts_txt_via_workbench`；`ebook_crawler/local_books.py:276 tts_catalog_rows` |
| 来源标签与本机打开 | `ebook_crawler/local_books.py:49 _origin_entries`、`167 catalog_rows`、`205 _selected_snapshot`、`248 open_book`（使用 SQL 缓存的身份，不回读旧 TXT） |
| LAN | `ebook_crawler/book_sync.py:147 export_book`、`179 receive`、`250 dispatch_sync` |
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


## 7. Historical derived-text retirement (2026-12-26)

```mermaid
flowchart TD
    A[Explicit historical book_id + work_id + MD5 confirmation] --> B{Local authority: not any current SQL content ID?}
    B -- No --> X[Reject without change]
    B -- Yes --> C{Authenticated loopback worker, idle, exact owned SQL-derived directory and pinned geometry?}
    C -- No --> X
    C -- Yes --> D[Atomically replace old book.json with geometry-only record]
    D --> E[Retain all existing audio manifests and SQLite asset references]
    E --> F[Historical audio only; no old ebook download or generation]
    F --> G[Verified current SQL import may restore exact same content ID]
```

The old worker snapshot is not a second canonical SQL book. The original worker implementation deliberately registered immutable complete derived `book.json` copies; deleting a work from the crawler only deleted its authoritative SQL records, leaving old worker registrations. The gateway then listed every non-current registration as `historical_books`.

- Explicit operation only: local POST `/api/local-books/retire`, body `{work_id,book_id,book_md5,confirm:true}`. Current SQL content IDs are protected under the authority lock. `ebook_crawler/retirement.py:explicit` forwards one exact request to authenticated local worker; `/api/v1/reader/internal/canonical-retire` is not publicly proxied. `synthesis/src/novel_tts/services/retirement.py:retire` requires an idle worker, proven canonical ownership, unique physical directory, matching immutable ID/MD5 and actual original chapter geometry. Independent legacy TXT, external sources, aliases and current content are never retired here.
- `book.json` becomes an atomic compact metadata record containing title, pinned work/book ID, original digest, chapter lengths and partition hashes, not the old text. No TXT backup, no audio/manifest, checkpoint, pool key or asset reference deletion. Published old chunk audio still verifies against retained geometry. `retired:true` means corpus only; whole ebook, generation and text export are rejected. Pending references are preserved; the old text is no longer available to revalidate missing speech parts, so their retained count is an audit snapshot, not live completion. Shared validated asset keys remain usable by current synthesis. A fresh content-verified canonical import can restore the same exact ID.
- Confirmed old-version audit: the former 1822-chapter `bk_330f634ee9a889efd5a74de2e034d396` (MD5 `8c9025ddc09d6710a13936f8a23fb5c4`, old work no longer present) is the sole proven SQL-derived retirement candidate among 14 historical registrations. Its `book.json` is 21,084,196 bytes; projected compact geometry is about 2,759,542 bytes, about 18,324,654 bytes reclaimed. It retains 32 chunk manifests (7 virtual, 25 older Opus), 3,715 pending part refs, 1,271 unique indexed/held assets, 67 also used by other scopes. No real history has been changed. Thirteen independent or unproven legacy records are excluded. The 1,821-chapter current SQL work remains unchanged.
- Implementation tests: `tests/test_canonical_retirement.py` exercises actual isolated Opus playback, shared SQLite pool lookup, current SQL protection, busy/incorrect identity rejection, injected atomic failure, independent TXT preservation, exact re-import, and real temporary two-service HTTP. Automatic edit/delete hooks are **not enabled**; explicit selection and confirmation are required. Future optional automated lifecycle coordination would require separate approval and an independently safe retry journal rather than implicit cleanup.


### 7.1 Explicit old-scope corpus cleanup (separately confirmed)

The user may explicitly choose to remove an obsolete SQL-derived revision and its now-unreferenced corpus, rather than keep a compact audio-only history. `POST /api/local-books/purge/preview` takes `work_id`, `book_id`, `book_md5`; it performs no mutation and returns the exact `token`, `reader_token`, protected reference counts and candidate-only bytes. `POST /api/local-books/purge` additionally requires `confirm:true`, the same tokens and exact identity. These local endpoints do not accept wildcard books and do not run at startup/edit/delete. An active/queued reader sync, generation, pool maintenance or historical playback lease blocks execution.

1. `ebook_crawler/retirement.py:_reader_plan,purge` protects all current SQL book IDs, checks old reader metadata, original path, audio path, clips, progress and bookmarks. Only a confirmed empty legacy reader view may be removed; real local files and unresolved or ambiguous references block cleanup. An incorrect worker token is rejected before removing the reader index.
2. `synthesis/src/novel_tts/services/retirement_purge.py:preview,_make_plan` verifies exact derived ownership, original MD5/geometry, each old manifest path/hash, published owner/generation and pending owner/generation. Unknown files, external file indexes and unsettled hard-retry/replacement queues block cleanup. `apply` persists an exact one-book journal, removes old derivative indexes, and only then removes the proven files; no recursive removal. The complete old `book.json` is replaced with a tiny no-text identity marker. An interruption preserves the journal for replay.
3. `_commit_assets` performs a single SQLite transaction for the proven old `refs` and `pending_chunks`. It revalidates other live published/pending references, staged pins, manual approval and regeneration references. `keys` is a derived lookup index, not an independent retention pin: normal lookup requires live occurrence refs or pending refs. Only the candidate assets with no remaining protected reference have their keys deleted, then their assets, then their exclusively unused packs. Other scope assets/keys and unrelated orphan packs are untouched. A receipt in the same transaction makes replay idempotent. No global GC or automatic VACUUM. Logical reclaimed BLOB bytes do not necessarily immediately shrink the SQLite file.
4. Existing diagnostic QC records/log audio remain retained; old unresolved diagnostics become resolved with `resolution=retired_source`, not synthesized success, and are no longer active retry targets. A real old-scope record that still refers to an asset through approval/regeneration prevents removal of that asset.

Read-only production preview of `bk_330f634ee9a889efd5a74de2e034d396` (2026-12-26): 21,084,196 B original `book.json`; 92 verified other old-scope files totaling 76,913 B; 7 published refs, 3,715 pending refs across 3,389 proven headers, 1,272 unique pool assets. 64 have other published-scope references and retain their 197 keys. 1,208 assets/packs (4,253,279 logical B) and 2,443 derived keys have only the old scope and may be removed after release. Five diagnostic records remain. Exactly one stale hidden reader view has no existing book or audio file, no clip/bookmark/progress row; it is separately included in the confirmed plan. No production cleanup was executed during implementation. The remaining 13 legacy history records and current books are out of scope.

`tests/test_retirement_purge.py`: isolated real Opus/PCM and SQLite references, other-scope/approval/unrelated orphan protection, SQL transaction fault and journal recovery, repeated receipt replay, actual two-service HTTP preview/confirmation, stale-token and reader-index preservation. This operation is not restoration of deleted audio; a later canonical import must regenerate missing unreferenced clips if needed.

### Remember the LAN sync destination (2026-12-26)

`/static/sync.html` remembers the last valid typed private/loopback IPv4 address (optional port and HTTP origin) in browser-origin localStorage `syncLastTarget`. Reopening pre-fills the exact address; old successful-address history `syncTargets` is a fallback. Invalid addresses and credentials/path/query/fragment are not saved; the page does not retain session tokens or auto-connect. Storage disabled is handled without preventing manual connection. Actual Chromium isolated tests in `tests/test_book_sync_bidi.py:test_real_sync_page_upload_and_download` cover reload prefilling, history fallback, invalid/credential refusal and explicit connection.
