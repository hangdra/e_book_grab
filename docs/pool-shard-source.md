# 实验性 SQLite 语料分片：源端与局域网传输
**核对日期：2026-12-26。隔离实验已实现并实测，不改变生产默认协议，也未挂载新生产路由。** 适用于已有独立原压缩语料（Opus/WAV/FLAC）的多章选择，不涉及生成、改正文、重编码、导入历史实体音频或远程删除。

## 1. 整体流程

~~~mermaid
flowchart TD
 A["实验客户端明确选择分片协议"] --> B["GET capability；确认 ESB1/页大小/协议"]
 B --> C{"能力/书ID/修订/章节MD5/音色准确？"}
 C -- 否 --> X["停止；无隐式生产切换"]
 C -- 是 --> D["源核验已发布chunk/owner/refs和原压缩包元数据"]
 D --> E["仅缺失SHA的原BLOB写入新临时SQLite；全量引用目录+missing"]
 E --> F["关闭SQLite、整文件SHA/size；返回选中前缀及pack_ids/missing"]
 F --> G{"接收侧原子预约缺包；现有已校验SHA是否一致？"}
 G -- 不一致 --> H["释放旧源临时包；精确known重准备或等其他预约"]
 H --> D
 G -- 一致 --> I["直接HTTP GET/Range；按字节写一次TEMP文件"]
 I --> J{"完整大小/SHA/请求身份匹配？"}
 J -- 否 --> X
 J -- 是 --> K["释放源临时包；接收文件fsync"]
 K --> L["隔离接收器硬链接接管文件；只读schema/完整性/原BLOB/timeline校验"]
 L --> M["原子发布小索引owner/refs/唯一pack→物理shard定位"]
 M --> N["读取语料时按定位从只读分片取原压缩BLOB"]
~~~

## 2. 关键分支、安全与边界

| 条件 | 动作 |
|---|---|
| 未明确启用/源不支持 | 本实验不挂载生产路由。不从当前v1/v2生产路径自动调用；capability的404/405仅表示不支持，其他错误不冒充兼容。 |
| 已发布引用、真实章/书/音色或修订不符 | 立即拒绝分片。复用v2精确chunk和整数采样范围核验，旧式实体/未通过质检或错分句不导出。 |
| 已知SHA | known_packs只是本次源端**省略字节**的提示，必须是精确SHA列表，不接受布隆等概率命中。源仍保留全部资产/pack元数据。接收器必须复核本地确有相同SHA、实际字节和元数据；预约中的未提交SHA不能当已知。 |
| 同包被其他任务预约或源missing不等于本地实际缺失 | 接收器先拒绝，尚未GET大文件；释放旧源临时包，等待其提交或按真实已知SHA重新准备。不是直接把同一压缩文件再存一份。 |
| 超出容量 | 返回选中顺序的非空前缀。下一次请求未返回部分。无法独立满足旧v2单块安全容量约束的源块拒绝。 |
| HTTP 断线 | 当前进程内对同一临时包ID/ETag重试Range，最多额外3次。严格查206/Content-Range/Content-Length/整文件SHA。过期、Range不符、SHA错误明确失败；不静默退回缺少核验的方式。 |
| 暂停/取消/低磁盘/准备失败 | 不发布语料索引；只释放本试验自己持有的临时文件、源临时包和容量槽。成功接收也立即释放源包。源连接断开无法释放时由TTL保底。 |

## 3. 协议与物理文件结构

源包是独立、不可变、非生产数据库的SQLite文件，不传整个用户共享池。只允许两张表和SQLite隐式主键索引，数据从原共享池 mode=ro 按精确已发布引用读取。没有任意传入SQL、触发器、视图、其它表、主库全局复用索引或本地路径/凭证：

~~~sql
CREATE TABLE packs(
 id TEXT PRIMARY KEY, blob BLOB NOT NULL, rate INTEGER NOT NULL,
 count INTEGER NOT NULL, format TEXT NOT NULL, bitrate INTEGER NOT NULL, bytes INTEGER NOT NULL
);
CREATE TABLE manifest(doc BLOB NOT NULL);
~~~

- application_id=0x45534231 (ESB1)，user_version=1，4096字节页，DELETE journal；文件关闭后不允许 -wal/-shm/-journal。
- packs每行原压缩BLOB完整独立、SHA=pack主键，采样率/采样数/格式/码率/字节数保留原值。本次实际缺失pack才写入表。同一分片多章引用相同pack只写一行。
- manifest恰一行 UTF-8 JSON BLOB：protocol=reader-pool-shard-v1、book_id、book_md5、revision、variant、chapters[{chapter,chapter_md5,chunks:[v1-public-manifest]}]、全量assets、全量packs、排序后的missing。块的原配方、时间轴、source generation不改变；不复制来源owner、全局复用键或断点。
- 源每章持已有语料读锁和只读SQLite快照。构建输出是全新临时SQLite，只对这个可丢弃文件使用放宽fsync的构造事务，不改变生产数据库持久性。关闭并检查旁路文件不存在后校验整文件SHA、大小和文件身份，才签发包ID；HTTP阶段无源SQL锁/快照。接收端按实际完整文件fsync和小索引的FULL事务保证持久性。
- 单包目标96 MiB/硬上限128 MiB（SQLite页数硬限制及最终实际文件长度二次确认），目录16 MiB，最多64章、512块、4096个不同pack。known列表最多4096个唯一SHA，HTTP请求最多512 KiB。容量预估包括SQLite页分配和目录，不把逻辑BLOB字节数当作实际文件大小。
- 源成功构建后将临时数据库打开为匿名文件（POSIX unlink后保留FD，Windows delete-on-close），最多4个活跃/暂存包、TTL300秒，活跃读取结束后释放；按需要GET续传。同一包固定Content-Length与整体SHA，局域网转发时无需把整包放内存。源/接收两侧分别做总量与磁盘余量防护。**源构造期间**SQLite需要具名临时文件；正常失败及正常关闭清理，如果进程被强杀在构造中途，系统TEMP可能留下仅本次ebook-shard-esb1-*.sqlite3未签名文件。没有全目录自动清理，不会从中恢复正式引用；未来生产需有专用目录、可核验启动收尾方案。此实验不删除其它TEMP或用户数据。
- 接收只把响应流一次写入实验专属系统TEMP，按1 MiB读取，整文件SHA和fsync完成才交给接收器。最多4个原始spool（≤512 MiB）、2个实际网络传输，前台FIFO。接收器可在同一文件系统硬链接接管已完整文件（无需复制BLOB），随后传输对象只删除自身原inode的暂存名称，保留接收器的链接。接收进程崩溃后不承诺持久半文件字节续传；原始文件未成功验证/发布不算完成。

## 4. 实验接口和操作

独立 FastAPI router 位于 synthesis/src/novel_tts/api/corpus_shard.py，**未被生产 reader.py 或服务 app 挂载**；测试可在随机高端口隔离实例 include_router。没有默认开关、没有实际部署，不能将以下接口当作已有8111业务能力。

| 方法与路径（前缀 /api/v1/reader） | 契约 |
|---|---|
| GET /pool-shard-v1/capabilities | protocol/app id/user_version/page_size、max_bytes/max_meta/max_chapters/max_chunks/max_packs/max_known_packs、range/ttl。 |
| POST /books/{book_id}/pool-shard-v1/chapters | 精确book_md5/revision/voice及chapters[{chapter,md5}]，返回同身份多章块目录，不读传输BLOB。 |
| POST /books/{book_id}/pool-shard-v1 | 上述身份及chapters[{chapter,md5,chunks:[序号]}]，可选known_packs。返回selected、全引用pack_ids、missing、bytes/sha256、package_id/expires_in及精确身份；所有catalog都在GET前提供以便原子预约。 |
| GET /books/{book_id}/pool-shard-v1/{package_id} | application/vnd.sqlite3，固定Content-Length、Accept-Ranges、ETag、X-Pool-Shard-SHA256，200/206；416错误Range、410过期、503容量忙。 |
| DELETE 同包ID | 仅释放本次临时传输文件。不会删除正式书籍、用户语料、源SQLite或已接入索引。 |

定位（2026-12-26快照）：synthesis/src/novel_tts/services/corpus_shard_v1.py:41 capabilities/:75 export_file/:235 ShardStore，api/corpus_shard.py:32–81实验router，reader_app/pool_shard_transport.py:138 ShardClient/:177 prepare/:201 download；实际接收器services/corpus_shard_store.py的selection_contract、ExperimentalShardStore.reserve/adopt/ingest/read_asset/read_owner。未改动当前生产v1/v2选择逻辑或阅读播放路径；生产集成需要单独批准并回归。

## 5. 隔离验收

~~~sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest tests.test_corpus_shard_source -v
~~~

真实Mac Reader-only环境，5项中4通过/1可选FastAPI router项因未装FastAPI跳过，2.898秒。使用系统TEMP真实独立Opus资产两章8块，**3个唯一压缩pack**，另重复引用同压缩包。结果：

- 源实际SQLite严格两张表/隐式索引、ESB1、固定页、单manifest、无旁路文件、quick_check；所有实际BLOB字节与源池相同，重复同输入整文件SHA相同，无源端引用变更、无编码/解码。
- 源完整分片28,672 B/构建6.10 ms，同样素材ZIP_STORED 18,011 B/3.35 ms。小样本已知全部SHA后pack表零行，但SQLite的4096字节页粒度导致文件仍28,672 B。**不能假称分片必然减少网络流量或源构包耗时。**
- 随机高端口真实HTTP，首次响应强制中断，客户端只Range读取剩余字节，整文件SHA通过；源临时包释放。取消在飞下载后无本地残留，容量槽全归还。
- 联完整实验接收器：第一书8块16 refs、3 pack定位、一个正式分片；同时另一书申请同一待提交pack被拒绝且零GET；第一书提交后另一书按确切known重准备，元数据分片无压缩BLOB行，第二书8块16 refs加入；总32 refs、3个独一pack、恰好一个物理分片文件。通过read_owner/read_asset读取原始BLOB逐字节相等。没有以“同名书/同段文字”代替实际SHA归属。
- 错误书/章MD5、错误修订、无效/重复known、包容量切分、构造异常、低磁盘均拒绝或安全缩小，异常清理只涉及本次TEMP。

## 6. 未完成与上线条件

以上是实际功能/引用/传输恢复测试，不代表当前真实Windows-Mac链路能跑到某个Mbps，也不代表已全面兼容生产播放器、导出、迁移、删除、统计或Windows接收路径。真实大样本的端到端持久耗时、SQLite页开销/中心索引体积、物理写放大、分片随机播放和删除压缩/回收影响，应以独立接收器性能实验为准。真实现有v1/v2数据、数据库、运行任务不动。

未来若性能通过，不直接替换原共享池：以精确单一pack locator、真实引用/预约/恢复、只读不信任外来SQLite、完整播放/导出/索引清理测试为前置，源实验router在用户批准后接入；进行授权的相同LAN/语料A/B，确认完成且可播放的端到端吞吐确实优于原版，不以仅网络或磁盘阶段胜利替代真实完成时间。

## 7. 信任明确的源验证收据（隔离实验）

在原分片基础上，追加可选认证收据以去除数学上重复的**传输后整文件/BLOB校验**，并不是降低实际正确性要求。源码构建每个传输pack时已读取原BLOB并校验其SHA、精确章块/分句时间轴；新SQLite实际表目录和一次 `PRAGMA quick_check` 通过、关闭无旁路文件，随后一次整文件摘要。只有这一完整流程成功才可签发认证收据。

- `corpus_shard_proof.py:sign_receipt/verify_receipt`：HMAC-SHA256，规范JSON绑定协议、book_id/book_md5/revision/variant、package_id、整文件SHA/大小、选中章节MD5和块、pack_ids/missing、manifest原始BLOB SHA以及ESB1 schema/page版本。密钥必须通过独立可信渠道配置，至少32字节，不通过HTTP传输、不写入分片；仅同一明文HTTP返回SHA**不构成独立认证**。本实验没有默认密钥、没有持久用户凭证。
- `ShardStore(proof_key=key)` 明确启用签名；`ShardClient(base,trusted_proof_key=key)` 可提前验签。接收端必须独立验签，不能仅相信客户端标志。缺密钥或未签名按原严格路径；已配置独立密钥但签名/绑定错误需拒绝，而不是降级绕过。
- `ShardClient.download` 在每次按顺序完整写入的字节上更新同一个SHA256状态。Range连接中断只从已完整写入且计入摘要的位置续传，失败短写直接终止，不继续使用不明偏移。最终flush/fsync后比较关闭前后私有inode、大小和时间戳；整个接收流程不再额外读取文件算SHA。已认证POSIX临时文件保留同一open-file-description排他flock（guard_fd）及完整stat，通过接收器独立认证、稳定inode接管，防止协作进程争抢；非POSIX无该锁或重启后不继承快速证明，按接收端严格校验。同时 `is_verified_download` 只接受本进程成功认证/实际流SHA的原始下载对象，以弱引用账簿核对收据指纹、不可变文件身份、锁FD，关闭即取消证明；复制或构造DTO不获得证明。排他锁是协作机制，不能抵挡已控制本机账号的任意恶意写入。
- 新增实际HTTP测试：随机高端口，独立临时32字节密钥，故意断开半包再Range，签名/流SHA/manifest SHA/文件stat一致，排他锁保持；另一连接返回篡改的二进制数据，完整SHA拒绝；签名错误在GET前拒绝，篡改书/音色、大小、选中范围、pack目录、manifest摘要或错误密钥不能通过认证。源码及原始无认证strict路径联合6项5通过、1 FastAPI环境可选跳过（4.746s），另验证复制/篡改DTO不能取得快速证明。测试均系统TEMP，没有真实用户数据或生产操作。实际认证路径接收端消除的重复验证量、端到端速度以独立接收器实验为准。

### 后续候选接入（2026-12-26）

原始实验仍保留ESB1协议与严格两表文件。现追加明确配置才允许源开放、Reader-only只读源适配、无BLOB目录预核验、独立精确信任配置、实际统一下载任务与旧v1线协议转本机直接挂载的候选方案；默认生产仍不切换。详见 [SQLite直接挂载候选：源与同步](pool-shard-production-source.md)。

> 最新决定：用户选择保留单一中心pool.sqlite3，直接挂载生产候选已撤回；本实验及历史记录保留，不挂载生产路由。
