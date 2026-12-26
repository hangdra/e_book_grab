# 实验：直接传输不可变 SQLite 语料分片与共享定位库

> 核对日期：2026-12-26。**仅系统TEMP独立实验，未接入正式Reader/TTS读写、未改生产schema或默认模式、未迁移/删除真实书籍语料、未重启真实服务。** 源准备与网络契约详见 [SQLite分片源与传输实验](pool-shard-source.md)；原生产v1/v2吞吐证据见 [朗读语料下载接收与持久化](pool-receive-performance.md)。

## 1. 整体流程：原压缩音频随完整 SQLite 文件传输

```mermaid
flowchart TD
    A["固定书ID / 内容MD5 / 修订 / 音色 / 章句位"] --> B["源prepare发布 exact selected、pack_ids、missing、文件SHA/字节"]
    B --> C{"本地已知pack真实BLOB SHA及元数据？"}
    C -- "本地known与源missing不一致" --> D["拒绝接入；释放旧source lease，按实际known重新prepare"]
    C -- "其他任务已预约相同缺包" --> E["等待该任务完成/取消再重新准备；不把未完成pack伪装为known"]
    C -- "精确符合" --> F["事务预约全部选中pack，missing独占claim"]
    F --> G["HTTP原文件流 → 私有临时文件；Range/完整字节/SHA/fsync"]
    G --> H{"暂停或中断？"}
    H -- "是" --> I["不写定位/句位；同包Range续传或取消预约/清理已知暂存"]
    H -- "否" --> J["仅同文件系统hardlink采用；不再复制/编码BLOB"]
    J --> K{"immutable只读SQLite/ESB1/精确2表/正文句位/严格或可信等价证明"}
    K -- "失败" --> L["拒绝接入；保留原库，回收本实验明确暂存"]
    K -- "成功" --> M["创建new shard已验证文件链接，fsync目录"]
    M --> N["中心索引 FULL+FK：shard / pack locator / asset / owner / refs，一事务"]
    N -- "成功" --> O["回执可读/可恢复；清理暂存链接"]
    N -- "失败" --> P["原索引rollback；journal记录未登记文件，可重试/恢复"]
    O --> Q["播放：句位→asset→pack SHA→不可变SQLite文件→原BLOB"]
```

对原已有压缩Opus“重新打包”为SQLite文件是封装/搬运，不是生成新的有损压缩。中心语料库只保存文件SHA和行定位、资产及引用关系，不重写这些压缩BLOB。下载网络接收完成不是句位可播放；必须在完整分片验证和中心事务提交后才返回成功回执。

## 2. 字节与分句身份契约

| 内容 | 原型规则 |
|---|---|
| 来源 | 配置远端prepare回执中的整文件SHA为传输完整性依据，非公钥签名。已获得本地可信选章计划、源书MD5/修订/音色是前提，不能用收到的manifest自行覆盖本地正文。原型没有增加公网远端身份认证机制。 |
| 文件容器 | 标识 `SQLite format 3\\0`；标准4096页，文件大小为整页、最大128MiB，write/read header均为DELETE回滚日志模式1，application_id `0x45534231`、user_version1；无WAL/SHM/journal旁路文件。严格只接受源协议规定两个表及隐式 `sqlite_autoindex_packs_1`；拒绝额外表、视图、触发器、生成列/表达式索引或不同DDL。 |
| SQL白名单 | incoming文件仅通过 `mode=ro&immutable=1` 打开，`query_only=ON`、`trusted_schema=OFF`、禁用扩展/ATTACH、authorizer只允许固定查询与必需只读PRAGMA/内建函数；长度/列数/SQL/执行时间限制、SQLite quick_check。**不ATTACH原始远端SQLite到中心库，不执行其schema中任意SQL，不把source路径/文件名当本机写入路径。** |
| 数据表 | `packs(id,blob,rate,count,format,bitrate,bytes)`：只包含本次协商缺失的独立压缩原包；`manifest(doc BLOB NOT NULL)` 恰好1行正则化JSON，最大16MiB，拒绝重复JSON键。 |
| manifest身份 | `protocol,book_id,book_md5,revision,variant,chapters,assets,packs,missing`；章ID→本地章ID由可信计划给出；每章MD5、确切选择块ID、first/count、segments、采样率/采样点配方与现有v1验证共用。至多64章、512块、4096唯一pack SHA。所有引用的pack/asset都在全量目录中，`missing`排序唯一且实际BLOB行只允许这些包，不允许未知、缺失、重复或无关包。 |
| 文件与原BLOB | 默认严格：网络校验整文件大小和SHA，接收采用后再次验证文件身份/SHA；逐SQLite BLOB读取并校验SHA与精确长度/codec/rate/sample_count，blobopen按1MiB读取，不加载整128MiB包。另一个独立实验仅在HMAC认证源证明+本机直播SHA+连续私有inode锁全部证明等价时跳过重复整文件SHA、quick_check及新BLOB再次SHA；轻量schema、签名manifest SHA、句位配方、行目录及精确长度仍本地核验。无签名/无key/重开失去连续证明仍严格；任何分支不丢原独立压缩语料或分句时间轴。 |
| 已有known | 每次预约只把本机已存在的精确pack SHA且元数据相同、实际定位文件身份及原BLOB字节SHA已验证的行告知源端；不能以“已预约”“等上传”替代已持久。源missing与当前本机状态不同则 `ReprepareRequired.known`，不创建重复实体。接入时对已知包重新核验，以防预约和入库间损坏。 |
| 原子缺包预约 | `reservations` 固定可信选章与完整SHA目录；`reservation_packs`覆盖新旧所有包，`claims(pack PRIMARY KEY)`独占缺失pack。两个并发选章只要相同缺包仍被另一任务预约，后一个整组拒绝/等待，不持部分claim造成相互等待。已有pack实际内容不符即失败，不覆盖已有值。 |
| 资产 | 同原BLOB SHA只拥有一个中心pack定位。asset沿用独立全包约束与原raw/decoded/partial hash；同asset ID不同元数据时使用现有导入确定性remap语义，保留原引用，不授予远端全局复用键。 |

实验的 `ExperimentalShardStore(root)` **只允许解析后位于系统临时目录的专用路径**，新增标识文件验证目录归属，拒绝非空未知目录/符号链接/正式项目目录；没有生产启动入口自动创建实验库。

### 2.1 可证明等价时，为什么可以不重复验新BLOB？

仅为隔离实验，双方分别配置同一随机不少于32字节的HMAC测试key（独立安全渠道传递，不出HTTP回执、试验key不持久化、没有生产默认key）。源端读取每个待传的原压缩包时已经校验其SHA与元数据、构建已知白名单ESB1 SQLite、核验源章句位和全部缺失行、执行一次quick_check、关闭DELETE SQLite后计算完整文件SHA；同时对原manifest字节SHA签名。

```mermaid
flowchart TD
    A["源端原BLOB已逐SHA校验并构建验证SQLite文件 P"] --> B["HMAC（文件SHA、字节数、精确身份、目录、manifest SHA）"]
    B --> C{"本机独立可信key验证签名及全部预约字段"}
    C -- "无key或无签名" --> S["严格路径：接收后整SHA+quick_check+逐新BLOB SHA"]
    C -- "签名错误或字段冲突" --> X["拒绝，不能静默降级为可信"]
    C -- "通过" --> D["HTTP流实际SHA(S)=SHA(P)，验证完成的私有spool ledger"]
    D --> E{"同一次下载的实际对象、guard fd、inode/size/mtime/ctime稳定"}
    E -- "无连续证明（如进程重开）" --> S
    E -- "对象/文件换过或证明伪造" --> X
    E -- "同一证明" --> F["同文件无拷贝采用，连续flock，签名manifest SHA / 轻量SQLite schema / 章块目录 / 长度"]
    F --> G["中央锁前后预约CAS + 文件身份和ctime，已知本地pack另外验证真字节"]
    G --> H["原FULL+FK定位与引用事务；新BLOB不重读第二次"]
```

在SHA256抗碰撞及HMAC认证的正常威胁假设下，源签名认证完整的文件P，传输实际字节流S的SHA等于签名文件SHA并且字节数相同，S就是经源验证的同一不可变文件；可信源已保证的新BLOB哈希与源文件结构没有必要在本机再次扫描。这里的数学等价不能仅凭来自同一个未经认证HTTP的裸SHA：任何人都能同时替换裸SHA和文件，故无独立key必须继续严格核验。

- 证明签名字段包括 `reader-pool-shard-proof-v1`、实际ESB1协议/版本/页大小、book_id/book_md5/revision/variant、package_id、bytes、sha256、已选择章MD5/块、pack_ids、missing和manifest_sha256；源/transport模块、registry独立验HMAC，当前本地可信选择和实际已预约全部匹配，否则失败。
- `ShardClient`完成的实际原文件字节摘要、全长度与私有spool stat会写入**进程内**已验证下载ledger，带弱引用的确切对象身份、字段及回执指纹；复制/伪造DTO、篡改receipt、任意传入本地同名文件不具备可信权限。同一次download从写入持flock、fsync后保留duplicate FD；registry `adopt_download`再独立核验签名和ledger，dup同一个开放文件描述、在连续私有锁下hardlink/chmod（允许操作本身导致ctime改变，保留原inode/size/mtime），记录新ctime和同guard证明。中央锁外进行轻量schema/manifest/目录后，再锁内比较完整预约/claims/journal CAS与fstat+路径stat+ctime稳定性。活动file flock也阻止另一store实例提前取消/删除。
- 其中只跳过**本次新SQLite文件**的磁盘整文件二次SHA、quick_check、逐新BLOB SHA；签名manifest原字节SHA、只读SQLite白名单、header/version/page、精确选择和每行id/类型/长度/codec/采样点仍需本地核验。源端省略的known pack不受本次文件SHA覆盖，registry依然逐已知本地pack验证实际BLOB和文件定位，再写入共享引用。
- 私有stream/guard证明只存在当前进程内，不写key或可信标记到生产或实验索引库。崩溃/重开失去连续guard时不沿用可信捷径，完整严格校验；显式错误签名、签名后的manifest/书修订不符、伪造本机流receipt、inode替换、正常方式修改私有文件导致ctime变化，一律拒绝该次接入。信任边界是已验证源和本机进程，不声称能抵御同用户任意恶意OS代码强行操纵文件描述符/内存。
- 每次接入回执会记录 `verification=trusted|strict`、`source_verify_ms`、`known_verify_ms`、`central_sql_ms`、`ingest_wall_ms`；可信分支不关闭FULL/FK、不改变定位/引用、去重、播放或混合压实/恢复的契约。

## 3. 持久化的数据关系

```mermaid
erDiagram
    SHARDS ||--o{ PACKS_LOCATORS : contains
    PACKS_LOCATORS ||--o{ ASSETS : "original SHA"
    ASSETS ||--o{ REFS : used_by
    OWNERS ||--o{ REFS : exact_occurrences
    RESERVATIONS ||--o{ RESERVATION_PACKS : pins
    RESERVATIONS ||--o{ CLAIMS : exclusively_missing
    RESERVATIONS o|--o{ JOURNAL_FILES : staged
    RETIRED_SHARDS ||--|| OLD_FILES : "pending exact cleanup"
```

- `shards/<file SHA256>.sqlite3`：确切独立分片实体，只读、匿名下载暂存文件采用为本地受限目录链接，不在中心SQL复制原BLOB。
- `index.sqlite3`：`shards(id,size,dev,ino,mtime)`、`packs(id,shard,rate,count,format,bitrate,bytes)`（**无blob列**）、`assets`、`imported_asset_proof`、`owners`、`refs`。同pack SHA只能有一条实体定位；`owners`保存确定性本地owner ID（scope、书MD5、修订、音色、本地章及块）以及经验证的manifest JSON，在中心事务内与refs同生效，不存在“SQL成功但另一个文件manifest未写”的缺口。
- `read_owner(owner)` 返回实际句位manifest；`read_asset(asset)` 返回原BLOB、asset与pack元数据，读取前定位文件身份/只读schema、原BLOB SHA再次核验；`read_pack(pack)` 同样读实际独立SQLite BLOB。实验播放实际用同一Opus decoder检验采样率与精确采样点数。
- 元数据-only分片（`missing=[]`）用于另一本书/章复用已知共享原包：中心仅新增owner/ref/必要资产元数据，临时源文件提交后清理，不留下第二份物理分片。实际HTTP fixture第二书16 refs完全复用第一书的3 pack locators和一份实体，系统TEMP中无额外已登记BLOB。

### 事务及暂存日志

| 状态/异常 | 动作 | 安全结果 |
|---|---|---|
| `receiving`：流中断、超时、暂停 | 不打开分片SQL；校验暂存inode，删除本实验创建的不完整文件后可重新预约/继续同包Range；已知预约可明确cancel释放。 | 未产生任何owner/refs/pack locator。 |
| `ready`：验证失败 | 严格拒绝；源文件、已完成其它书和当前旧引用不改变；取消/空闲recover只清理journal已证明的暂存。 | 不将未知数据计完成，不静默回退旧实体。 |
| `promoted`：已在最终名建立hardlink，SQL未成功 | 中心事务rollback，暂存及最终名通过journal识别；可retry同一精确inode，或空闲recover只解除不在中心登记的确定同SHA链接。 | 原索引不变，不覆盖任何已存在分片。 |
| `committed_promoted`：中心已成功，清理暂存前崩溃 | 恢复先核验中心登记和最终实体；如果最终链接意外消失但journal暂存仍为最后一份完整同SHA/inode文件，先恢复最终链接并fsync目录，再清理暂存。 | 已提交句位保留，不重新传输或丢弃最后一份。 |
| `committed_metadata`：全部known | 中心已确认refs，移除这次没有新BLOB的临时文件。 | 未新增实体BLOB副本。 |
| journal/文件身份含糊、未知文件 | 明确拒绝自动删除；`recover`报告blocked、unknown和unknown_shards，原样保留。 | 不误删同名/不明身份文件。 |

SQLite中心事务 FULL+FK，原包文件写完fsync/目录fsync、精确登记后提交，权限0400，无覆盖的排他hardlink；严格路径完整文件与逐原包验证不会在整个中央索引锁内串行，可信路径仅在等价证明成立时去除重复读取。进程内锁 + 索引文件flock覆盖索引更新、播放取包及压实；网络流和完整分片SHA、白名单schema/quick_check及逐包SHA均在中央索引锁之外，只持该暂存文件inode的独占flock，其他书可在此期间预约、采用和验证。入库前再次进入中央锁重新核验journal、reservation、claims 完全等于锁外快照（CAS），检查文件描述符与路径的size/dev/ino/mtime和验证期间ctime不变，再验证已有pack、提交定位/句位。其他Store实例的取消/恢复也必须获同暂存文件flock，不会移除验证中的文件。原型的恢复入口必须**确认没有其它正在预约/准备中的下载**后才显式调用，禁止将其挂成后台自动全库清理。未知临时文件、异常外部修改和独立进程非协作写入不假设可自动修复。

## 4. 精确删除与共享分片压实

```mermaid
flowchart TD
    A["确认 exact scope+book_md5+revision+variant"] --> B{"当前scope或其pack仍被同步预约？"}
    B -- "是" --> X["拒绝删除，等待同步结束"]
    B -- "否" --> C["计算目标owners/refs与只属于这批目标的孤立assets/packs"]
    C --> D{"其原分片还有其他存活pack定位？"}
    D -- "无" --> E["中心事务释放目标refs/assets/packs/shard，并登记退役精确文件"]
    D -- "有" --> F["制作新实验分片，只复制原文件仍存活的压缩BLOB，逐BLOB验证及整SHA"]
    F --> G["新文件hardlink+fsync；中心一事务切换全部仍存活locator并删目标refs"]
    G --> E
    E --> H{"事务提交成功？"}
    H -- "否" --> I["旧分片、旧定位及全部目标refs保留；日志回收未登记新文件"]
    H -- "是" --> J["只删除已退役且无任何locator、同SHA/inode的旧文件及暂存链接"]
```

删除不是根据书名推断；仅选定scope+MD5+revision+variant、对应的owner/refs。若同一asset仍被其它书或另一修订引用，该asset/pack不删；本次删除所涉及的任何pack若仍在同步预约中，保守拒绝。无活pack的分片可直接清除；含少量已删除pack与其它书存活pack的混合分片是不可变文件，不能直接在旧库删除一行后改变其SHA。实验先制作并校验仅存活原BLOB的新分片，中心唯一事务迁移这些locator并释放目标引用，提交前旧文件完整；新locator提交后才验证旧文件SHA、inode、无定位并unlink旧文件。旧文件清理失败留 `retired_shards` journal明确恢复，不虚报已回收。此行为在隔离真实Opus fixture 上实际验证了部分/全部共享、压实、新定位前后模拟崩溃与恢复。未实现正式书库管理UI、现有数据库迁移、旧版块文件关联清理或正式播放器并发接入。

## 5. 代码与实际验收

| 实现 | 入口（函数名为稳定定位） |
|---|---|
| 安全读取/校验 | `synthesis/src/novel_tts/services/corpus_shard_store.py`：`_readonly`、`_rows_check`、`_blob_check`、`_validate_doc`，源SQL不被中心执行。 |
| 独占预约 | 同文件 `selection_contract`、`ExperimentalShardStore.reserve`。 |
| 原文件持久与读 | `stage`（真实流）、`adopt`（无拷贝hardlink但严格磁盘验证）、`adopt_download`（独立认证proof及连续stream guard，符合时trusted）、`ingest`（严格或已认证等价验证、完整中心事务）、`read_owner/read_pack/read_asset`。 |
| 精确删除及恢复 | `delete_scope`、`_new_compaction`、`_cleanup_committed`、`_retire`、`recover`。 |
| 源/网络原型 | `synthesis/src/novel_tts/services/corpus_shard_v1.py`、`reader_app/pool_shard_transport.py`，参见 [源与传输实验](pool-shard-source.md)。 |
| 真实测试 | `tests/test_corpus_shard_store.py`、`tests/test_corpus_shard_source.py`。 |

**实际回归（Mac、系统TEMP、随机端口）：**

`python -B -m unittest tests.test_corpus_shard_store tests.test_corpus_shard_source -q`；初轮13项、12通过、1个FastAPI可选依赖跳过，4.964s；最终加入锁外验证跨实例取消保护、索引实际关闭重开后的journal恢复及既有现代v1/v2回归，`python -B -m unittest tests.test_corpus_shard_store tests.test_corpus_shard_source tests.test_corpus_transfer tests.test_pool_download_pipeline tests.test_shared_corpus_receiver tests.test_corpus_transfer_v2 -q` 共41项，38通过、3个可选依赖条件跳过，13.922秒。真实两章8块/两次书作用域32 refs、3个独立原Opus pack、1个实体分片；已知复用重新prepare后零新增BLOB。实际HTTP强制断流Range续传、源lease释放、同inode hardlink采用和源暂存清理、不改变源数据。真实Opus播放样本精确采样点；原payload、错误SHA/错误章MD5/错误SQLite版本、恶意额外trigger/view/index、ATTACH或写SQL、符号链接及非TEMP入口严格拒绝。接收中断、占用预约、事务前/后崩溃模拟、最后完整暂存链接恢复、共享语料物理压实和定位切换前/后的故障恢复亦已通过。

实际小样本两章8块/3个原包：SQLite 28,672B源构包5.35–6.64ms，ZIP 18,011B/3.40–3.91ms；全部known的SQLite元数据-only文件仍28,672B（SQLite页粒度）。不能用此小样本宣称所有文件都比ZIP小；大包样本须另外实测。

## 6. 真实原压缩样本、300k索引隔离性能对照

本轮在与正式库相近的索引条目规模下只读抽取本机3506真实独立Opus压缩包（67,172,229 B），四个**模拟**书、3714精确句位引用，重复章间少量原包，约5%本机预存在相同原包。源书正文/时间轴为可信模拟几何（真实音频采样点、测试文本，不把用户真实书籍正文复制到新项目）。每臂系统TEMP独立索引，300,000模拟资产/pack/refs/proof、180,000监视键与原10个依赖触发器；中心分片基库617,279,488 B，旧v1单池基库630,468,608 B。虚拟基库元数据页规模接近，不是真实7GB BLOB池复制，实验期间不修改生产数据。

受控**真实localhost HTTP**，所有连接共享85/150Mbps总限速、每请求30ms延时，源包实际构建时间分别在请求中模拟加入，不模拟Windows冷库读盘、真实Wi-Fi或真实源服务额外负载。旧v1包含每章详情GET及ZIP GET、4个原每任务FULL连接，分片使用实际ShardClient能力检查、prepare回执、文件流、源临时release、真实本机exact reserve→hardlink→原型registry。准备好的测试源SHA目录作为已核验预选目录，真实集成测试另验证了实际known-only重新prepare；本大负载未计潜在初次未知目录reprepare的额外请求，是偏向分片的保守条件。所有分片源SQLite FULL真实构建/完整quick_check/SHA，源端构包时间约0.197秒/8文件，旧v1实际ZIP构包0.063–0.072秒/56原包。

| 受控网络 | 方式 | 端到端s | 实际文件/ZIP MB | 端到端Mbps | 本机进程写MB |
|---|---|---:|---:|---:|---:|
| 85Mbps | 旧现代v1 | 7.736 | 75.693 | 78.28 | 966 |
| 85Mbps | 强校验分片原型（较早全局串行验证） | 10.818 | 70.283 | 51.98 | 472 |
| 150Mbps | 旧现代v1 | 7.922 | 75.693 | 76.44 | 942 |
| 150Mbps | 强校验分片原型（较早全局串行验证） | 8.800 | 70.283 | 63.89 | 474 |

四个原测试臂的3506实际压缩BLOB逐字节、原SHA、3714refs、全部实际manifest几何及FK完全一致，统一摘要 `f260923d3a8fa796618773a45a6b82b08d77d87355104f0df8391e469e7e3d26`；物理pack ID全局唯一，无保留未知暂存。分片传输字节减少约7.15%，磁盘写减少约一半，但第一次严谨原型总耗时均未胜出。4书hardlink/中央准入等待累计4.454/7.676s（不等同真实link系统调用本身耗时），原因是全文件校验尚占着全局索引锁。针对该实测等待移至每个文件独立flock并保留最终CAS、完整验证强度，然后用同负载复测。


### 锁外校验后的最后同条件复测

| 受控共享网络 | 现行v1默认旧连接 | 分片原型（锁外SHA/quick_check） | 相对v1端到端 | 原BLOB文件/ZIP | 本机进程实际写MB |
|---|---:|---:|---:|---|---|
| 85Mbps | 7.946s / 76.21Mbps | 10.973s / 51.24Mbps | 慢38.1% | 70.283 vs 75.693MB | 447 vs 994（-55.0%） |
| 150Mbps | 7.047s / 85.93Mbps | 8.202s / 68.55Mbps | 慢16.4% | 70.283 vs 75.693MB | 433 vs 1050（-58.8%） |

两轮每个网络各实测一组对照，非不同硬件的宣称，旧v1实际基线波动7.047–7.946s。分片源8个文件实际构建0.205s（记录于模拟prepare等待），源ZIP 56包总实际CPU打包0.074–0.082s。锁外检查后150Mbps分片墙时由8.800→8.202s（少6.8%），采用/中央准入累计由7.676→3.762s，85Mbps采用等待4.454→3.383s；**整体仍未优于原现代v1**。采用累计包含等待中央锁，非单系统调用耗时；所有并行阶段的累积不能直接相加成总墙时。锁外测试没有删除整文件SHA、SQLite完整性、单原包SHA或已知pack重验。真实BLOB逐字节、3506原包物理唯一、3714句位引用和相同时间轴摘要仍全通过；中央数据库无试验残留预约/暂存/孤立文件。本轮到此停止调参。

### 上线边界与实际结论

- 直接传SQLite分片，保存原Opus BLOB、中心只登记定位与引用、共享无重复物理库，**技术流程已在真实原包和真实HTTP隔离试验打通**；精确句位/旧引用、硬链接采用、崩溃恢复、删除及混合分片压实不是纸面方案。
- 当前强校验后的总耗时未有稳定收益，虽然传输量减少7.15%、本机写入减少约55–59%，额外读取/整包校验、中心索引写事务、网络首尾等待仍抵消优势。不要以“磁盘写少了”“单包传输快了”替代整个书实际可播放总耗时。
- **不将这项实验接入正式默认下载、不迁移7GB本机真实中央语料库、不运行生产删除，也不宣传已把用户50Mbps提高到其他数值。** 原项目v1默认、v2明确实验开关保持不变。Windows实际源未部署独立分片端点，受控85/150Mbps并非物理LAN测量；既有生产只读实际网络/body约87–91Mbps及SQLite 20–30倍I/O放大见 [之前完整诊断](pool-receive-performance.md)。正式双方是否存在独立裸文件/iperf链路上限，须以真实LAN临时合成数据源单独验证（不读取或改写用户书籍）。本次未在Windows执行该测试。

## 7. 数学等价校验去重的同一300k索引实测

沿用上文3506真实独立Opus原包（67,172,229 B）、四个模拟书、3714完全一致句位引用、300k模拟索引/180k监视、独立TEMP、真实HTTP所有连接共享85/150Mbps限速与30ms请求延迟。此次把源构包、各原BLOB SHA及句位目录验证、SQLite quick_check/整文件SHA和（可信臂）manifest SHA/HMAC真实计算成本都单独计量并加入对应的模拟源响应成本；SQLite文件实际8份，v1 ZIP实际56包。全部可信8包均走 `verification=trusted`，严格8包均走 `strict`，通过真实ShardClient和registry，不是仅将校验调用注释删除。没有实际Windows源冷读盘或物理LAN裸文件测量。

| 受控总网络 | 路径 | 端到端墙时 | 端到端文件/ZIP Mbps | 源构包/校验累计 | 本机源文件验收累计 | 本机中心SQL累计 | 实际进程磁盘写 |
|---|---|---:|---:|---:|---:|---:|---:|
| 85Mbps | 现行v1旧连接 | 8.101s | 74.75 | 121.5ms | 原v1 ZIP校验206.4ms | 原v1 SQL work/commit累计7.876s | 975MB |
| 85Mbps | 严格分片 | 10.775s | 52.18 | 251ms | 388.7ms | 4.978s | 473MB |
| 85Mbps | **签名可信分片** | **9.946s** | **56.53** | 275ms | **235.4ms** | 4.891s | 417MB |
| 150Mbps | 现行v1旧连接 | 8.273s | 73.19 | 118.0ms | 原v1 ZIP校验161.1ms | 原v1 SQL work/commit累计10.177s | 1042MB |
| 150Mbps | 严格分片 | 8.887s | 63.27 | 251ms | 376.3ms | 5.139s | 436MB |
| 150Mbps | **签名可信分片** | **8.080s** | **69.58** | 275ms | **226.8ms** | 5.038s | 437MB |

校验累计时间定义为每一个已经收到的分片，从整文件/轻量schema验证到所有新pack行元数据/必要SHA检查结束，含并行阶段；中心SQL为精确locator、asset/proof、owner和refs事务实际耗时，已有known验证另外计时（严格32.6/12.7ms、可信14.8/12.1ms）。不同书的上述累积可以交叠，不能直接相加为端到端墙时。旧v1多连接SQL累积与单中心分片重叠情况不同，不作相同资源利用率推断。

数学上可证明等价的重复检查去除后，本机源文件验收累计实际减少85Mbps的39.4%、150Mbps的39.7%，总墙时分别减少严格分片的7.69%、9.08%。**没有弱化源原包与文件验证**，源源头负担增加约24ms（同一8文件、manifest SHA/HMAC，计算噪声也在此），本机重新扫描新包次数明确为0。可信分片的剩余中心SQL仍约4.9–5.0秒累计，加上多任务预约、采用准入/整包首尾、HTTP准备和本机文件处理，**瓶颈已不是单纯SHA校验**。

所有六臂验证3506独立原包逐字节同真实来源、物理唯一、3714引用相同、句位时间轴及源MD5同摘要 `f260923d3a8fa796618773a45a6b82b08d77d87355104f0df8391e469e7e3d26`。分片70,283,264 B文件，v1 75,693,374 B ZIP，少7.15%；可信分片的进程磁盘写量比该轮旧v1少约57–58%。85Mbps可信路径仍比旧v1慢22.8%；150Mbps可信路径该单轮比旧v1完成时间快2.33%，在之前两轮波动下不能宣传稳定胜出。这里同内容完成时间与文件Mbps不同：分片发送更少字节，即使结束更早其文件Mbps仍可能较低。

**决策：** 保留已验证的可信等价实验，而不默认部署或替换真实语料库。数学层面可以安全减少重复检查，实际减少的校验时间已定量证明；不通过降低FULL/FK、已知语料真实性或句位绑定来追求速度，不继续盲调。当前真实Windows源未部署实验端点，物理LAN能力仍须实际测；独立源认证/密钥部署和正式分片存储迁移均没有在本次实施。


## 8. 直接挂载源分片索引（2026-12-26，隔离原型）

> **仅TEMP独立实验，不是已部署存储。** 第二阶段仍重复向一个中央数据库写入每句资产/位置/引用；源分片已携带完整权威清单，用户指出无重叠时重复重建这些索引没有必要。因此新增直接挂载方案，生产仍使用原v1默认，不自动迁移既有书/语料。

### 8.1 数据路径与分支

~~~mermaid
flowchart TD
    A["本地已确认当前书/内容MD5/修订/音色及需要的章节句位"] --> B{"权威挂载目录有精确相同位置？"}
    B -- "全部已有" --> C["无需下载，不发包GET"]
    B -- "部分已有" --> D["只选缺失位置；相同版本、非重叠"]
    B -- "本地空" --> D
    B -- "身份、MD5或句位冲突" --> E["拒绝覆盖/重新规划，不误接旧语料"]
    D --> F["精确SHA目录+缺包预约（共享包只有一份）"]
    F --> G["源构造不可变SQLite分片，验证BLOB及源位置并签名"]
    G --> H["HTTP流式接收原文件、SHA，私有inode/锁"]
    H --> I{"可信签名+同一已验证流式inode？"}
    I -- "是" --> J["只验身份/清单/本地缺失和已有依赖；不重哈新BLOB"]
    I -- "否（无证明）" --> K["严格整文件、schema及各BLOB验证"]
    I -- "签名或数据冲突" --> E
    J --> L["硬链接采用原分片，FULL/FK事务登记文件+一个书作用域绑定"]
    K --> L
    L --> M["派生内存SHA/书句位定位；原源manifest为权威"]
    M --> N["阅读：按书/版本/音色/位置定位源清单，按pack SHA读取原BLOB"]
~~~

- 源ESB1文件保持同一协议：原Opus包和本源manifest一起存储，不重新编码，不把任何来源SQLite ATTACH到目标。其签名绑定完整文件摘要、身份、选择和manifest摘要。源一次真实逐包SHA/几何/SQLite quick_check，接收端流式SHA + 经认证的同一受保护inode链路；无有效认证严格验收，错误证明不自动降级。
- 文件自身的源清单就是位置、配方、源asset及pack元数据权威；中心不再保存每句/资产/refs副本，不重复写中央BLOB。中心书作用域/书内容MD5/修订/音色/源书ID、文件SHA与压缩的远端→本地章号映射，唯一决定具体句位从哪个文件读取。一次接收完成后才能发布挂载；数据库FULL/FK保留。
- 每个源文件有上限128MiB、64章节或512块，整书可由多份连续不重叠分片组成，而非无限制一个巨型文件。当前章MD5和准确first/count必须匹配本地下发选择。整本书完整与否以每个预期位置是否已挂载来判断，不能把「有一个文件」当成全书完成。
- 已有当前相同书/版本/音色的精确位置跳过，已有部分只返未覆盖片段；不同源ID、章节MD5、位置重叠/不同几何拒绝覆盖。源的已有语料验证契约不变；不宣称这项存储优化额外提供逐字ASR或消除历史语料质检问题。

### 8.2 存储、读写与生命周期

| 持久/派生 | 结构 | 用途 |
|---|---|---|
| 中心持久 | shards + file_meta | 一条文件身份、一条清单类型/摘要；不含BLOB |
| 中心持久 | bindings | 一个文件/书作用域绑定，书ID、正文MD5、修订、音色、章映射；不记录每句 |
| 中心临时/日志 | reservations、journal_files、retired_shards | 每次预约只保存有限目录/缺包JSON与一个文件日志；claims为TEMP内存表，阻止并发重复缺包 |
| 源SQLite | packs + manifest | 已有完整独立Opus BLOB（仅本次缺失SHA）和完整源位置/资产/配方/共享依赖权威 |
| 派生内存 | pack→shard、owner→binding/remote/local/chunk、章节覆盖、binding→distinct依赖 | 可按已登记文件重建，不向中央SQL写每句索引；最多4份源manifest缓存 |

阅读必须按 **owner/part位置** 读取语料，而非无上下文的某个源asset ID；不同来源同asset ID无需修改源清单。共享按实际原压缩包SHA唯一定位。一个没有新BLOB的分片也可能拥有不同位置清单，因此保留其独立元数据权威文件；不能因其packs表为空而丢失时间轴。相同元数据文件SHA可仅新登记书绑定，不重复物理存储。

删除指定本地书作用域 + 正文MD5 + 修订 + 音色，活动预约冲突拒绝；先计算其他挂载的**实际distinct pack依赖**。有其他绑定的源文件保持；无绑定但仍承载其他挂载用包的文件只压实活包到独立backing分片，原BLOB不变，FULL事务切换定位，随后精确删除旧文件；不再有任何使用者的分片才退役。源文件本身绝不就地修改。事务前故障保留旧绑定，提交后故障依据日志恢复，不先丢最后一个物理副本。恢复、重试、取消只操作本次精确journal记录、文件身份和SHA，未知文件保留。该实验只允许一个进程拥有派生目录，拒绝第二进程实例。

### 8.3 实现定位及复查

| 文件/函数 | 作用 |
|---|---|
| synthesis/src/novel_tts/services/corpus_shard_catalog.py · AuthoritativeShardCatalog.`reserve` (L177), `missing_contract` (L247) | 精确局部选择、重叠拒绝、已知共享包、TEMP预约 |
| 同上 · `_commit_verified` (L216), `_add_binding` (L195) | 重用上阶段严格/认证验收，文件登记+作用域绑定，提交后派生定位；无中央pack/asset/refs表 |
| 同上 · `_rebuild` (L93), `_document` (L125), `read_owner_asset` (L299) | 启动登记文件SHA与内存定位重建；按源清单读取，样本原包SHA核验 |
| 同上 · `delete_scope` (L326) | 绑定全量删除、共享依赖保护及活包压实；文件操作复用原journal |
| synthesis/src/novel_tts/services/corpus_shard_store.py · `ingest` (L734), `_find_packs`, `_commit_verified` (L680) | 共用接收验证、inode锁/CAS及日志；原第二阶段中央索引commit实现仍独立，正式服务未接入 |
| tests/test_corpus_shard_catalog.py | 真实Opus、HTTP Range认证、精确缺失计划、跨书共享/删除、故障、恶意schema/章MD5和启动重建 |

隔离验收：项目根运行 `PYTHONPATH=synthesis/src:. .venv/bin/python -B -m unittest -q tests.test_corpus_shard_catalog tests.test_corpus_shard_store tests.test_corpus_shard_source tests.test_corpus_transfer tests.test_pool_download_pipeline tests.test_shared_corpus_receiver tests.test_corpus_transfer_v2`，联合51项，48通过、3个可选依赖跳过，22.297秒；新的5项均通过。测试所有实际文件在系统TEMP，源真实业务数据未修改，不启动正式服务。

### 8.4 相同数据的第一轮端到端对照

与§7同四个模拟书、同3506份实际原Opus压缩包（67,172,229 B），3714个位置引用、56个v1 ZIP / 八个ESB1包（真实源文件原包/几何/SHA、SQLite FULL、quick_check及签名生成时间计算并加入模拟prepare）、模拟总链路85/150Mbps共享限速和30ms请求延迟。旧v1目的库300k语料索引、180k监视；直接目录背景为74个**人工合成不用于播放**的合法backing分片（300k唯一校验过的短模拟BLOB定位），加一份176实际已知原包分片。背景主要检验300k定位规模，不模拟全量既有300k真实语句清单开销；四本本轮新增均实际挂载且读位置/原包验证。纯TEMP，未测真实Windows冷读盘/物理LAN。传输阶段包括目录预约、实际HTTP prepare/GET/release、写入文件fsync、采用、FULL登记、端到端全部完成，不仅网络传输速度。启动、验证端到端数据正确性、实际样本播放另列，不计为本轮下载时间。

| 总受控链路 | 方式 | 端到端秒 | 实际文件/ZIP Mbps | 进程磁盘写入 |
|---|---|---:|---:|---:|
| 85Mbps | 现有v1 | 8.316 | 72.82 | 1004MB |
| 85Mbps | **直接挂载** | **7.423** | **75.75** | **73MB** |
| 150Mbps | 现有v1 | 7.805 | 77.59 | 967MB |
| 150Mbps | **直接挂载** | **4.598** | **122.28** | **73MB** |

第一轮85Mbps总墙时缩短10.7%，150Mbps缩短41.1%；写入下降92.5–92.7%。传输文件70,283,264 B、旧ZIP75,693,374 B（-7.15%）。八个挂载源实际构造/签名累计273ms，目标接收源文件验收累计230/214ms，已知包精确校验17/14ms，文件采用+登记和派生索引commit累计51/50ms（旧中央重复每句索引第二阶段约4.9–5.0秒，包含相应阶段不同口径，不能将99%阶段减少宣称为99%总流程）。仅新增24个中心持久登记行，不产生3714条中心句位引用/3506条中央包资产登记。每臂全部模拟书章节、3714原位置manifest/时间轴摘要一致、3506原包逐字节一致；每书固定首个真实包（非随机抽样）进行FFmpeg解码，4个样本时长/采样率完全一致。中心FK有效、物理SHA唯一、无预约或暂存残留。

300k定位背景75文件约118.55MB，中心目录初始100KiB（150文件/清单行），四书八挂载完成后中心文件348KiB。背景重建1.149–1.323s，下载后关闭再打开完整重建1.314–1.333s；已挂载块读取中位0.078–0.083ms、最慢冷清单25–28ms。内存与startup独立于传输完成时间；此背景缺少已挂载旧语句manifest的大规模实例，对真实7GB书库启动不作秒数承诺。

### 8.5 反序重复与最终选择

第二轮反转路径次序（85先直接、150先v1），重新从相同隔离背景建立目的库并构建源包，测得：

| 总受控链路 | 现有v1（轮1 / 轮2） | 直接挂载（轮1 / 轮2） | 平均完成时间缩短 | 直接挂载实际完成速率 |
|---|---:|---:|---:|---:|
| 85Mbps | 8.316 / 8.130s | 7.423 / 7.448s | **9.58%** | 75.75 / 75.49 Mbps |
| 150Mbps | 7.805 / 7.828s | 4.598 / 4.691s | **40.58%** | 122.28 / 119.86 Mbps |

两轮每臂3506原包、3714位置及摘要 `f260923d3a8fa796618773a45a6b82b08d77d87355104f0df8391e469e7e3d26` 一致，直接挂载8/8分片均走签名可信验证。原v1进程磁盘写926–1007MB，直接挂载73MB（减少约92.1–92.8%）；接受的文件/ZIP **传输字节**不同，须比较同内容完成时间，不直接用两个网络Mbps代替效率。签名可信直接挂载全接受累计源文件验证162.5–229.9ms、已知包13.8–16.8ms、挂载事务及派生索引49.5–53.2ms；真实源包构建/校验/签名273–288ms（作为模拟服务端时间计入）。原始BLOB无需解码或压缩后重写。测量间波动不可由此推定物理LAN实际能力。

背景300,176个定位的新鲜启动RSS（第二轮第一臂，没有前面v1 Python内存分配复用）70.1→267.0MiB，增196.8MiB；另三臂进程内存复用条件RSS增39.7–148.3MiB不代表最低存储需求。背景75文件重建1.149–1.329s、83文件新书完成后重启1.314–1.387s，共约0.08ms块读取中位、冷清单最大16.3–28.1ms。这里300k物理定位、约118.55MB人工background，并非真实7GB/全历史位置清单；实际启动测试必须覆盖其数据体量与原书索引，不能假设1–2秒总是成立。

**方向决策：** 在相同工作量受控HTTP双轮中，只有取消中央每句/资产/refs重复持久化这项直接挂载方案显示两档稳定收益，因此它是值得进一步验证的路线。签名分片先前2阶段省校验但仍重建中央索引，未取得稳定收益；不单独上线该重建方案。现在依然仅实验，尚未成为正式Reader的播放/统计/同步/删除存储提供者，不迁移用户真实数据库。

### 8.6 真正接入正式服务前的门槛（尚未实现）

1. 源端建立明确可配的受信身份（独立共享密钥安全传递或等价认证），正式同源协议版本协商；Windows端必须部署匹配实现后才做真正物理LAN全流程对照。签名密钥只在本隔离测试临时生成，不能把普通HTTP SHA声称为身份认证。
2. 兼容现有中心语料池：按精确book_id/正文MD5/修订/音色和缺失位置判定；旧书已验证数据继续可读，不重复下载。新分片与老中央池的全局SHA定位和**跨提供者依赖保留**必须一致；已知共享包位于旧池时，未释放全部挂载引用前旧池GC不得删除。不能仅在新目录记录依赖而让既有删除逻辑不知道。
3. 正式Reader/语料页/管理与删除、更新、进度及统计、源导出等统一调用读取提供者，直接使用源位置清单，不为兼容又重建每句主表。源schema若从JSON清单进化为原生分块/资产索引，源端一次构造即可，受控评估内存/启动与冷读取。旧局部与新版身份冲突时应明确重分句/选择，不自动覆写。
4. 将预约/期满恢复、共享压实和跨提供者删除纳入正式任务锁及数据管理事务，明确整书完整/已下载可播放/部分失败语义。支持取消后保留已提交挂载，未完成只清理日志证明的暂存；避免任何隐藏生产删除。
5. 背景大库启动须实际测，内存预算、增量索引缓存或懒加载策略另测；不能凭模拟base推断7GB真实源。以真实LAN的相同新书数据全流程A/B，记录源生成、网络、fsync/登记、读取试听、删除/恢复、峰值内存，再决定是否显式新模式。未向Windows部署、未重启、未迁移和未修改用户真实数据。


## 9. 用户最终选择（2026-12-26）

在生产候选综合检查期间，实际Mac中心池并不为空：7,874,281,472字节，335,919压缩包/资产，357,903引用；另有已有书库与语料管理依赖。真实隔离直接挂载大规模查询/删除实测额外暴露维护复杂性：112文件、300,900定位、30,151块的540MB模型全量启动12.714–13.876秒、RSS峰约566MiB；随机位置元数据小样本p50约43ms、p95约75–80ms（4文件缓存易抖动），4并发随机查询旧候选p95约683ms。独占30k包/3000位置整书模拟删除约1.195秒、其它书读最大阻塞约1.183秒；共享真实Opus部分删除及压实另有正确性实测。批读同物理分片并复用PCM缓存的局部优化确实有效（真实10句约66s，逐句查询p50 10.907→批1.603ms，同样WAV逐样本相同），但不能替代统一读/删/查的全链路维护成本。

用户在15:01明确选择**保留现有中心pool.sqlite3结构**，分片只作临时传输文件，验证后原生批量入库。故本直接挂载生产候选停止，相关生产路由、Reader及中央GC接入精准撤回；未将真实旧数据移动/删除、未运行Windows部署，新代码仅历史TEMP实验，正式启用开关恒禁。大规模持久sidecar索引只是论证的后续方向，未集成生产且不再推进。已有正收益下载受控模拟不能覆盖读、删、查询、启动和维护负担。新的实验和实际结果见 [单中央pool原生SQLite暂存传输](pool-central-stage-experiment.md)；任何最终采用须以完整实测为准。
