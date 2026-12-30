# 语料管理：压缩空间快照与无电子书索引清理

范围：本机 /tts/corpus 的共享语料池空间卡、手动刷新及显式清理。只统计中央压缩池 pool.sqlite3 内唯一 packs.bytes；不把同一音频的多个位置、音色版本、书籍引用或重复文件计为多份。旧实体音频文件、书籍正文、其它语音缓存和单独直属分片库不在这两项空间或清理范围内。不得用此功能删除登记书籍、历史书籍索引或其它书的语料；相应明确的逐书删除仍由原有管理流程完成。

## 业务流程

~~~mermaid
flowchart TD
    A["打开本机语料管理页"] --> B["GET 缓存快照，立即返回"]
    B --> C{"首次 / 到期空闲 / 手动刷新？"}
    C -- 否 --> D["显示缓存的统计时间与旧值"]
    C -- 是 --> E["只启动一个后台元数据扫描"]
    E --> F["书籍 manifest 索引与 SQLite 只读 WAL 快照"]
    F --> G["以唯一 pack 字节和 asset ID 汇总"]
    G --> D
    D --> H["用户点击清理无关联语料"]
    H --> I{"本机同源、任务空闲？"}
    I -- 否 --> J["409 明确阻止；等待活动结束"]
    I -- 是 --> K["预览精确候选及关联记录、5分钟确认 token"]
    K --> L{"用户确认？"}
    L -- 否 --> D
    L -- 是 --> M["取得 Reader 与 Worker 独占维护资格"]
    M --> N{"重新核验文件索引与 SQL 精确候选相同？"}
    N -- 否 --> J
    N -- 是 --> O["同一数据库写事务内释放 live refs，删除候选 keys/asset/pack/live 元数据"]
    O --> P{"所有删除行数与确认范围相符？"}
    P -- 否 --> J
    P -- 是 --> Q["提交，失效缓存，后台刷新；不执行 VACUUM"]
~~~

### 统计口径

| 字段 | 说明 |
|---|---|
| total.assets / packs / bytes | 中央共享池独立 asset、独立 pack 数量与唯一压缩字节；不读取音频 BLOB。 |
| unindexed.assets / packs / bytes | 已证实没有书籍引用的资产。含任何书籍/历史/未知所有者、不可核验旧索引、来源保护或直属分片 pin 的记录不计作已证实无书索引。只有整个 pack 的资产均无书索引且不受 pack 级 pin 时，其字节才能计入；混用 pack 不按比例摊算，仍可能有无书索引的单个资产。 |
| deletable.assets / packs / bytes | 在静态归属条件下可清理的精确集合；所有 pending 发生次数（含实时合成断点）、staged、质量审批/重生及 sense 检查保护。删除需另过活动任务和确认门禁。 |
| deletable.live_recipes / live_refs / keys | 将解除的有效实时合成 recipe 元数据行、发生次数引用和复用索引行。 |
| deletable.retained_shared_assets | 被解除实时引用但仍由书籍等其他来源保护的独立资产。解除实时引用不等于删除其音频。 |
| protected | 已确认无书索引但因持久断点或其它保护尚不可清理的部分（与无法确认书籍归属的数据不同）。 |
| db_file_bytes / wal_file_bytes | 数据库及 WAL 的当前文件大小，含结构、索引、空闲页面、事务数据，不等于压缩 BLOB 字节。 |

归属证据及不准删除的边界：

1. 正式 refs 的 owner 是基于规范路径的哈希，不从浏览器当前书籍列表或语料文本反推是否属于书；所有未严格证明为实时 recipe 的 refs，一律保护，包括未知 owner、历史版本、其它书和已提交尚未发布 manifest 的同步引用。
2. live recipe 必须满足 key/owner/generation 的哈希契约、recipe 的标准版本及资产 ID 次序，才允许解除实时引用。坏/不完整记录保守保留其引用及已知资产（不会仅凭 live 前缀删除）。清理可回收完全独立实时缓存，也可解除同时复用正式书资产的 live refs，但正式引用和共同使用的字节绝不删除。
3. 文件化虚拟语料清单仍可通过历史无 owner 的兼容读取路径使用音频，因此当前/旧 TTS 与 Reader 目录、历史版本以及登记目录中的实际虚拟清单资产也构成保护。无法核验相关清单时拒绝清理；只读取 metadata JSON，不读取书的正文或音频。首次核验完整扫描；每次预览与再次确认完整重新枚举目录并核验文件身份、尺寸、修改时间与状态时间。应用内原子替换、新文件和变化项必然重新解析，稳定文件复用已核验的紧凑 asset-id 投影；不使用浏览器缓存作删除依据。第三方手工篡改且强行伪造同一文件身份及所有元数据不在正常应用写入契约内。
4. 单个独立压缩 pack 可能包含多个 asset。即使移除其中无引用 asset，pack 仍有活跃成员就不会删除 BLOB；只有没有其它成员、没有外部 shard pin 的 pack 才能回收。相关 imported_asset_proof 依原有外键级联；复用 keys 只删目标资产对应行。不改书籍正文、清洗库、阅读记录、现有书籍注册或用户模型音色。
5. 正在生成的 staged/pending，历史 pending 恢复、sense_checks、质量审批及重生期望/结果，external_shard_pins 均保留；未知 schema 不尝试猜测删除。清理不调用全局 GC，不执行自动 VACUUM 或截断 WAL。逻辑压缩空间下降后 SQLite 可以复用已空闲页面，操作系统看到的文件空间未必立即下降。

## API 及并发

| 方法与路径 | 合同 |
|---|---|
| GET /api/v1/reader/corpus/space | 直接返回进程内快照（state, cached_at ISO UTC, stale, error, stats）。空闲冷读取自动在后台计算；10分钟 TTL，忙碌合成/同步（包括首次）延迟自动刷新，有旧值时保留旧值并带 deferred 标记；不在 TTS 每句写入路径挂计数。 |
| POST /api/v1/reader/corpus/space/refresh | 本机同源 JSON；请求独立后台刷新；运行中合并到同一任务，保留上次有效值、状态与时间；暂时失败可重新刷新。仅空闲时冷清单扫描使用4路有界文件读取，新合成可中止自动扫描；用户主动忙时刷新采用单路读，仍不持写锁。 |
| POST /api/v1/reader/corpus/orphans/preview | 本机同源 JSON；只读精确审计，返回数量、唯一字节及5分钟一次性 token。不存在可清理记录时 token 为 null。 |
| POST /api/v1/reader/corpus/orphans/cleanup | 本机同源 JSON {token}，经内部本机密钥校验和维护资格后在写事务中重验一致指纹；过期、篡改、变化、忙碌均409并需重新预览/确认。 |

活跃实时窗口需在最后一次状态/音频请求的 TTL（当前180秒；硬上限30分钟）之后过期，**即便窗口被取消/已完成，也可能仍允许读取已经合成好的音频**，故有窗口就不清理。已有实时 lookup/generate/download 租约拒绝清理；清理期间新的实时请求返回可重试冲突。合成/维护占用、Reader 同步/等待、迁移及音频编辑/播放受既有活动闸门保护；新清理不会终止应用或任务。手动确认的写事务只在空闲时发生；背景统计只走只读快照、无写锁、无需编码/解码/GPU。文件核验与SQL审计共用单飞锁，冷刷新运行中不再并行开启第二次预览/清理；用户需待完成后重新预览。

同一 SQLite 连接 ATTACH 实时 recipe 数据库，在应用层 SQL 异常时两个库一起回滚。两个文件都使用 WAL，突发机器掉电时 SQLite 不保证跨文件提交严格全局原子；中断后未证明的残留 live refs 保守保护，失去有效引用的 recipe 不会被用于播放（原有 live lookup 会验证 owner 及资产）。已明确引用的其它书始终独立存在。清理后快照立即失效并刷新。网络响应丢失时不得自动再次执行删除；重新刷新核验后再显式预览。

## 实现定位

- synthesis/web/corpus.html：requestSpace、renderSpace、previewOrphanCleanup、executeOrphanCleanup；使用独立卡片/确认层，不重置书籍选择、滚动或既有管理页状态。
- synthesis/src/novel_tts/api/reader.py:609–658：corpus_space_summary、corpus_space_refresh、corpus_orphan_preview、corpus_orphan_cleanup。
- synthesis/src/novel_tts/services/corpus_space.py:135,189,289,301,371,410,464：_valid_live、_plan、read_counts、Snapshot、automatic_refresh_allowed、preview、cleanup。
- synthesis/src/novel_tts/services/corpus_manifest_pins.py:296：collect，兼容虚拟清单资产保护。
- synthesis/src/novel_tts/services/corpus_activity.py:22,49：operation、maintenance 实时操作与独占维护租约；live_synth.py、api/speech.py 捕获真实窗口、合成和音频下载边界。
- reader_app/tts_proxy.py:87：proxy_tts_request，public 8111 本机/同源验证、内部 authority token 注入及 Reader 现有同步/音频安全 guard。reader_app/worker.py:92 将主书库根目录 EBOOK_DATA_DIR 明确传给 worker，防止自定义合成目录时误判归属。
- asset_pool.py：现有 packs/refs/staged/pending/keys 外键及引用 GC 约束；本功能复用其数据关系，不调用会任意扩大删除范围的全局 GC。

## 验证与上线

隔离测试仅系统临时目录、随机高端口与合成 fixture；不对实际用户 corpus 执行删除、写入或自动重启。运行：
- .venv\Scripts\python.exe -B -m unittest tests.test_corpus_space tests.test_corpus_space_ui tests.test_pool_dashboard_stats tests.test_asset_pool -v
- 当前隔离后端组合回归 58/58 通过（包括资产池、实时预取/合成、历史 manifest pins、共享接收、旧逐书检查与新空间清理）。前端原管理页与新卡片 Chrome 回归 2/2 通过。独立验收 84/84（worker API 38、main proxy 17、manifest 保护 13、真实 Chromium 全链路 16）：真实浏览器点击经正式 public proxy、worker API 至临时 SQL，取消无写入，确认前新增书籍引用时409重新预览且需人工二次确认，最后仅删除精确3个应清资产，其它引用均保留；成功刷新只一次。另有混合 pack、未知引用、相同总量更换实际资产、两库事务异常回滚、缓存单飞与活动任务门禁检查。
- 历史真实只读性能样本（2026-12-29）：33,670个块清单、335,899个唯一清单资产；冷文件读取四路48.0秒（单路约82–86秒），暖完整身份核验约1.22秒。缓存 ID 投影约11.7MB，存为连续二进制；普通进页不重复扫描。另有历史只读池采样约7,087,369,875压缩字节/344,162包，仅作为动态大小和复杂度参考；真实用户正在生成或数据变更后应以新缓存和确认预览为准，不把历史样本当可删承诺。
- Windows 服务目前可能仍在执行用户任务；本次只交付源码，用户选择安全时机按正常流程重新启动服务后生效。尚未对真实语料执行新清理，也不承诺即时释放文件空间。实际空间值以部署后的新只读快照与用户确认预览为准。
