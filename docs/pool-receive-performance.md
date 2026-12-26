# 朗读语料下载：真实瓶颈、集中入库与原包校验

> 2026-12-26 · Mac Reader 接收端已修改源码并隔离验证。适用 `/manage` 的「仅下载」及合成后下载、多电子书并行任务。**默认保留现代v1、原每任务FULL写者**；端到端对照未证明新路径最终完成更快。显式设置 `EBOOK_POOL_TRANSFER_MODE=v2` 才启用大包流与集中写者，详见 [v2协议](pool-transfer-v2.md)；`EBOOK_POOL_V1_SHARED_WRITER=1` 仅供v1集中写者独立对照，默认关闭。Windows 原语料提供端需部署相同版本方可使用 v2 多章包；旧对端明确不支持 v2 时仍可使用原压缩 v1，绝不回退为旧实体音频下载、解码或重新编码。未修改模型/GPU、正文、分句身份及既有语料数据。

## 1. 整体流程

```mermaid
flowchart LR
    A["多书选章 / 固定正文MD5、修订、音色"] --> AB{"显式开启v2？"}
    AB -- "默认否" --> D
    AB -- "是" --> B{"远端能力"}
    B -- "支持v2" --> C["原独立压缩语料 → 多章 ZIP 文件 → 原字节流 / Range"]
    B -- "明确404/405" --> D["原v1按章有界ZIP / 预取"]
    B -- "异常或不符" --> X["明确失败；不静默降级"]
    C --> E["本机有界临时文件；整包SHA、章节清单和每BLOB SHA"]
    D --> F["≤32MiB v1包验证"]
    E --> G["已验证ZIP成员定位；尚未持久化"]
    F --> EX{"显式v1集中写者实验？"}
    EX -- "默认否" --> OLD["每任务原FULL连接，单包事务"]
    EX -- "是" --> G
    OLD --> J
    G --> H["全池共享单写者 FIFO / 单任务64MiB额度"]
    H --> I["合并≤32MiB / ≤32提交单元；锁外读取原BLOB并再次校验"]
    I --> J["SQLite FULL+FK 一次事务：assets/packs/proofs/refs"]
    J --> K["独立原子manifest发布"]
    K --> L["原任务owner写章索引、实际持久进度"]
    J -- "失败 / 回滚" --> M["分组冲突隔离单包重试；未提交不计完成"]
    H -- "等待期间暂停 / 取消" --> N["该单元不进入事务，其他书继续"]
```

原压缩语料是已编码的 Opus 等独立可播放 BLOB。ZIP_STORED 仅合并目录与原压缩数据，不再次有损编码，不改变采样点。接收端依然保持原单句共享资产及引用计数，不将整个书的旧物理音频重新生成一遍。网络已收到不等于本地可播放；SQL 确认、manifest 原子发布后才生成对应回执。

## 2. 实测定位：原四书并发没有跑满局域网的原因

Mac 2026-12-26 13:04 前后，用户同时启动《三体3死神永生》《昆仑 全集》《三体2黑暗森林》《三体》仅下载。以下是当时已部署旧版（每个下载任务一个独立 FULL SQLite 写连接）的真实进程/API计数，不是合成或模拟。

| 书籍 | 耗时 s | 已收ZIP MB | 成功包 | SQL BEGIN累计等待 s | SQL业务语句 s | SQL提交 s |
|---|---:|---:|---:|---:|---:|---:|
| 三体3死神永生（已完成） | 86.0 | 253.13 | 74 | 38.58 | 25.63 | 14.91 |
| 三体2黑暗森林（已完成） | 122.0 | 216.05 | 86 | 61.74 | 32.10 | 14.80 |
| 三体（已完成） | 90.0 | 129.80 | 49 | 60.78 | 18.57 | 9.21 |
| 昆仑 全集（222包时采样） | 191.9 | 358.83 | 220 | 64.57 | 63.49 | 52.08 |

三本相继下载完毕，只剩昆仑继续时，62包新增 BEGIN等待约5.6ms，锁竞争消失；待一个包持久化时局域网仍空等。四次5秒窗口实测真正HTTP body传输时87.47–90.64 Mbps，而整网卡平均25.61–49.80 Mbps、实际本地持久化17.69–43.53 Mbps。Mac 当前 Wi-Fi 5GHz 80MHz、802.11ac，PHY发送协商234Mbps、信号-64dBm；**PHY发送协商不等于真实接收带宽**。原代码直连，不通过系统代理。

用同进程 `proc_pid_rusage` 的真实磁盘计数对照同一窗口已持久化ZIP：

| 5秒窗口 | Python磁盘实际读 MB | 写 MB | 本地已提交ZIP MB | (读+写)/提交ZIP |
|---|---:|---:|---:|---:|
| 1 | 332.32 | 427.81 | 25.66 | 29.63倍 |
| 2 | 243.24 | 250.19 | 23.85 | 20.69倍 |
| 3 | 293.14 | 300.45 | 22.83 | 26.00倍 |

当时约7.28 GB共享语料库，已收数据每一独立 BLOB 除自身外还对应多个随机分布的SHA索引、FK、监视依赖索引、WAL页及落盘checkpoint。数据本身不大但实际随机磁盘I/O显著放大；SQLite 同一库只能一个事务写者，不能靠四写者获取四倍速度。已有 `reader_coverage_watch_v1` 的10个事务触发器仍保留：它们用于既有统计缓存失效证明，不能为了快而禁用或清空。

## 3. 接收判断与事务规则

```mermaid
flowchart TD
    A["包已完成验证"] --> B{"任务仍运行、正文修订已固定、队列容量许可？"}
    B -- "暂停/取消" --> E["ReceiveDeferred；已持久化部分不丢，owner决定是否继续"]
    B -- "未知/错误/失效" --> F["拒绝，不改目标索引"]
    B -- "是" --> C{"是否有可合并的队列单元？"}
    C -- "单个/时间到" --> D["执行当前有界单元"]
    C -- "多个合规且≤32MiB" --> G["一次跨书事务"]
    D --> H{"同 SHA 压缩包？"}
    G --> H
    H -- "已有且元数据、原字节相同" --> I["复用原pack"]
    H -- "缺失" --> J["批量按键写pack"]
    H -- "同ID但字节/元数据冲突" --> X["rollback；组内隔离单请求"]
    I --> K["精确asset/remap/proof/ref；FK检查"]
    J --> K
    K --> L{"SQL提交成功？"}
    L -- "否" --> X
    L -- "是" --> M["写各自manifest，回执由任务owner消费"]
    M --> Q{"取消或失败？"}
    Q -- "已提交且可确认" --> S["仍保留并保存本次实际成功项"]
    Q -- "未开始的新项" --> T["待续传，绝不虚报已播放"]
```

| 条件 | 规则 | 异常/后续 |
|---|---|---|
| v1 输入 | 原格式 `reader-pool-transfer-v1`，按章≤16块、≤32MiB压缩ZIP、元数据≤4MiB。 | 原包错书/章/音色/MD5/时间轴/原BLOB SHA，拒绝入队。 |
| v2 输入 | `reader-pool-transfer-v2`，整文件SHA必须等于源回执；最大128MiB（元数据≤16MiB），≤64章/512块。严格核验接受的书ID、书MD5、修订、音色、精确章MD5及分块列表，无未知或缺少条目。 | 仅原协议显式404/405退回v1；收到的v2包损坏或不符不降级、不绑定旧分句。 |
| 解包内存 | v2在 seekable OS 临时文件中逐成员验证原字节SHA，持有 ZIP 定位 `_PackSource` 及元数据，不保留整个128MiB压缩数据字典。多个章引用同一个定位对象；写入前只读当前有界组唯一原BLOB，再次校验SHA。v1仍为有界内存原ZIP。 | 文件丢失/损坏/提前关闭在SQL之前失败，已成功组不变。组的压缩字节预算不等于Python进程总内存：仍有ZIP目录、已有本机BLOB查询、网络预取/临时文件及SQLite页缓存；不可把上限宣传为RSS。 |
| 写者与公平性 | v2（或明确v1集中实验）同一规范化pool路径全进程一个写者线程；默认v1仍每任务独立原FULL写连接。每个活跃下载任务只拥有租约；最后租约结束才关闭连接。全队列含正在处理≤192MiB、≤128提交单元，每任务≤64MiB；FIFO，同一事务合并≤32MiB/32单元，多书或多单元最多等待60ms合并，单个旧v1不为合并额外等待。 | 满时只等待该任务的准入容量，线程反复检查暂停/取消；此处等待与SQLite BEGIN等待分开统计。暂停不会占用其他书的事务。 |
| 本机数据库 | 共享下载连接保持 WAL、FULL、FK；256MiB页缓存（此前四个任务各64MiB等量级），auto-checkpoint 96MiB目标，保留128MiB WAL。既有直调用/单元测试使用原64MiB/32MiB/64MiB设置。 | 每包事务前WAL≥128MiB执行PASSIVE checkpoint，≥256MiB且旧读快照仍钉住页则拒绝新包，保留已提交语料；不删除原数据，不关闭同步或FK。动态连接检查设备/inode，拒绝替换后的错误库。 |
| 资产 | 全批先查唯一pack、asset；原ID/BLOB精确相等才复用。同原asset ID不同内容时沿用原确定性导入remap逻辑；不导入远端全局复用键；按SHA键排序批量SQL。 | 同pack ID不同元数据/压缩字节则报冲突。代码将多个有效包一组事务；可隔离错误的组冲突，整组回滚后重试每个单元，成功的其他书继续。 |
| 发布 | 单一SQL事务完全提交后才对各manifest原子写；再由该下载任务消费章块回执并保存原章索引。 | 若SQL提交后文件发布失败，未发布项不计本地完成，保留数据库中可证明原引用；重试按同一owner/gen核验后重新发布，已发布内容不重复写。 |
| 暂停/取消 | 入队、容量等待和实际事务前重新检查任务及正文身份；取消后禁止新提交。已进入事务的有界组自然提交/回滚，仍回报实际成功项；owner在所有已提交Future结束后退出；确认暂停/取消的业务等待只在owner执行。 | `ReceiveDeferred` 表示没进入事务；`ReceivePartialError.receipts` 表示本次已持久并发布的部分，`cause/errors` 是剩项错误，有明确续传。 |

### 数据契约与代码定位

- `data/synthesis/readaloud/asset-pool/pool.sqlite3`：`packs(id,blob,rate,count,format,bitrate,bytes)`、`assets(id,pack,start,count,raw_hash,decoded_hash,partial_hash)`、`imported_asset_proof(asset,pack,source_decoded_hash)`、`refs(owner,generation,position,asset)`；同一个原BLOB仍只保存一次。原音频压缩形式、精确时间轴和移植证明不变。
- `PreparedReceive`：已核验 `book_id/remote_chapter/md5/voice/local_chapter/folder`、独立章块manifest、必要assets/packs及bytes或文件定位、容量估算。不能由 UI 自行构造任意路径；调用方必须从已核验当前书、音色和本地目标目录生成。
- `synthesis/src/novel_tts/services/corpus_transfer.py`：`ReceiveWriter`（约28行），`_validate_chunks`（259行，v1/v2共用）、`prepare_receive_v2`、`receive_prepared`、`receive`（341–351行）；`corpus_receive.py`：`_VerifiedArchive`、`_PackSource`、`prepare_v2`、`_commit`、`_publish`、`_Coordinator`、`SharedReceiver`（以函数/类名为稳定定位）。
- `reader_app/server.py:6887 _download_pool_chunks`：原v1入口默认 `ahead.receiver(transfer.ReceiveWriter)`；仅显式集中实验采用 `ahead.receiver(lambda:transfer.shared_receiver(pool))`，任务 owner 核验后提交，`ReceiveDeferred` 只等待当前任务恢复；`reader_app/pool_download_pipeline.py DownloadAhead.receiver/close` 管理同池写入租约。
- `reader_app/pool_download_v2.py`：新协议能力、HTTP流、临时文件、章节匹配及实际回执处理；显式选择并且远端更新后才使用v2，对端明确404/405转现代v1。v2完整入口另见 [v2协议](pool-transfer-v2.md)。
- 本次未改变旧实体音频迁移/删除、共享引用的读兼容和新旧分句的校验契约。

## 4. 可观察数据与验收

在 `GET /api/library/sync/active` 或 `/api/library/books/{reader_id}/readaloud/sync/status?job_id=...` 的 `job.pool_transfer` 获取。任务可显示两个过程：**网络原包进度** (`wire_bytes` / `http_body_bytes`) 和 **本地已持久可恢复进度** (`committed_chunks` / `committed_wire_bytes`)；v1/v2的ZIP大小包含目录与潜在重复语料，不等于去重后的实际磁盘占用。

| 指标 | 口径 |
|---|---|
| `http_headers_wall_ms/http_body_wall_ms` | 请求至头（可能含源准备）及实际body读取。body速率不等于总任务端到端，网络与SQL可重叠。 |
| `persist_zip_sha_wall_ms` / v2解析校验计时 | 原包校验；v2整文件+每BLOB SHA在临时文件中进行。 |
| `persist_writer_queue_wall_ms` | 该单元从申请集中队列到事务准入的时间，不能混作数据库锁等待。 |
| `persist_group_blob_read_wall_ms` | 有界SQL组在取锁前读取/复验源原压缩BLOB的时间，不含codec。 |
| `persist_writer_transactions/group_members/group_bytes/group_wall_ms` | 本次调用涉及共享事务数量、单元数、容量和共享墙时，同一调用内同组不重复计；跨书共享组各自等待同一事务，不可累加不同书的时间或组次数当全局实际值。 |
| `persist_sql_begin_wall_ms/work_wall_ms/commit_wall_ms` | 集中写入的实际BEGIN、事务语句和commit/rollback时间；共享组时间包含本组其他书，属同一次操作。 |
| `persist_manifest_wall_ms/index_wall_ms` | SQL确认后的各自manifest及章索引，只有成功回执计完成。 |
| `persist_wall_ms` | 当前调用验证、准入等待、共享SQL、发布的完整耗时；与网络可交叠。 |

## 5. 隔离 SQL 写入策略 A/B（实际原压缩语料，2026-12-26）

抽取本机正式池只读验证的3506个原独立Opus包，压缩素材67,172,229 B。55个逻辑提交包（少量重合及已有相同资产复用），总逻辑71,077,825 B、3722 occurrence引用。系统TEMP构建300,000无关模拟资产/pack/ref/proof、180,000监视键及原10个触发器，独立638MB量级目的库（实际630,468,608 B），每臂APFS clone同一隔离基库；全程FULL、FK、不关闭监视触发器，源无真实写入。仅测SQL与关闭checkpoint完整墙时，不含HTTP、manifest及原包校验，**不是完整7GB生产库**。每臂校验原BLOB逐字节等于源、相同asset元数据/proof/ref及 `PRAGMA foreign_key_check`，统一摘要 `65ed353aa61b8e7469a83310fd13ec2c750d33314284cc524c2e2b37d26b6c38`。

| 策略 | 实际墙时(s) | MiB/s | 事务数 | BEGIN累计(s) | 磁盘读+写 / 逻辑语料 |
|---|---:|---:|---:|---:|---:|
| 旧4个独立FULL连接，两轮 | 8.836 / 9.689 | 7.671 / 6.996 | 55 | 17.116 / 22.197 | 22.65 / 22.74倍 |
| 单写者原小包 | 9.601 | 7.060 | 55 | 0.010 | 21.31倍 |
| 单写者8MiB组 | 9.144 | 7.413 | 10 | 0.003 | 20.59倍 |
| 单写者16MiB组 | 11.002 | 6.161 | 5 | 0.006 | 20.00倍 |
| 单写者32MiB组 | 8.843 | 7.665 | 3 | 0.002 | 21.43倍 |
| 256MiB缓存＋96MiB checkpoint，16MiB组，两轮 | 9.376 / 9.368 | 7.230 / 7.236 | 5 | 0.003 / 0.003 | 22.47 / 21.13倍 |
| **256MiB缓存＋96MiB checkpoint，32MiB组** | **8.798** | **7.705** | **3** | **0.003** | **20.68倍** |
| 128MiB缓存＋96MiB checkpoint，16MiB组 | 9.798 | 6.919 | 5 | 0.002 | 21.10倍 |

集中实验选择32MiB组上限、256MiB缓存和96MiB checkpoint（保留128/256MiB WAL保护）。默认v1不采用该实验连接。四独立连接基线平均9.2625s对这轮8.798s只有约5.0% SQL总墙时改善；不能宣传成倍提升。明确收益是跨书BEGIN争用由17–22s降至约0.003s、总事务55→3、实测磁盘写由895–1046MB降至505MB。盘读仍较高，不能把变大的排队容量或锁等待下降当成更快的持久化。

以上为生产只读诊断+隔离策略试验，未对用户真实池做测试写入、未停止真实下载、未在 Windows 上部署本次改动。实际双端升级后应使用相同书章/音色与冷/热库环境重复生产只读指标，分别统计网络原ZIP、SQL提交、最终章完成。此文不宣称物理局域网的极限带宽或生产总耗时。

## 6. 四书完整下载端到端 ABBA（受控实际HTTP，非生产LAN）

100,000模拟索引资产/60,000监视键的独立TEMP基库（212,631,552 B）；3506真实现有独立Opus BLOB（67,172,229 B），四个模拟书、3714精确句位引用（含章间重合和约5%原库相同资产）。所有臂实际loopback HTTP流、同一全连接共享85Mbps限速（非每连接）、每HTTP请求固定30ms等待。请求含v1每章详情GET+包GET，v2能力/目录/批量章详情、prepare POST+文件GET+释放；ZIP_STORED源包在每臂预生成，真实打包计算耗时另测并加入对应模拟请求等待，不模拟Windows源池冷SQLite读或物理Wi-Fi。计时包括网络、整包校验、SQL持久化、manifest与服务收尾，不仅是socket速度。

| 路径 | 总时间 s | 总原包 MB | 包数 | 备注 |
|---|---:|---:|---:|---|
| 初次旧v1 ABBA | 8.268 / 7.589 | 75.693 | 56 | 此次旧v1未额外模拟每章详情，偏向旧版 |
| 初次v2、2个网络/暂存共用许可 | 9.055 / 8.743 | 71.589 | 8 | 网络在某些提交期不能继续，慢12.2% |
| 公平旧v1 ABBA | **7.752 / 7.501** | 75.693 | 56 | 含详情 GET，4个独立FULL连接 |
| 公平v2 ABBA | **8.801 / 8.763** | 71.589 | 8 | 4临时文件槽、2网络槽、2解析槽分离，网络SHA完成后即释放；平均仍慢15.15% |
| 最后同轮旧v1 | 9.555 | 75.693 | 56 | 运行噪声波动，不能与早轮伪造配对 |
| 最后同轮v1集中写者 | 9.788 / 11.407 | 75.693 | 56 | BEGIN等待降低但最终墙时未改善 |
| 最后同轮v2自适应头尾小包 | 9.899 / 9.201 | 72.409 | 16 | 模拟头2章、中5章、尾≤2章，未证明稳定胜出 |

公平ABBA中实际源ZIP准备CPU总和v1约78–87ms/56包，v2约85–87ms/8包；v2传输字节减少5.42%，但需完整文件核验后才开始一组入库，部分起始和末尾等待抵销收益。在公平比较，旧v1磁盘写760/818MB、SQL BEGIN累计4.58/2.94s；v2写438/429MB、BEGIN约0.006/0.0058s。上述较少I/O与减少锁等待是实测，不等同于总墙时变快。最后自适应同轮集中v1写420/391MB、BEGIN约0.03s，仍比旧原连接慢。

所有臂核验完全相同3506个原BLOB、3714引用、manifest精确时间轴，统一SHA摘要 `f260923d3a8fa796618773a45a6b82b08d77d87355104f0df8391e469e7e3d26`。**上线决策：默认保留现代v1每任务FULL，不默认启用任何负优化；只有明确环境变量选择后才使用v2或集中v1，以便真正部署两端后进行实际生产只读指标对照。**

## 7. 不可变SQLite分片原型：仅隔离试验，不是生产存储

后续更严格的独立接收/共享压实原型和真实300k索引对照，见 [直接SQLite分片定位库实验](pool-shard-registry-experiment.md)。正式默认仍未改变。

同一四个模拟书、3506真实原压缩Opus、3714句位复用、100k模拟中心索引/60k监视键、实际同源BLOB/时间轴摘要。另建8个SQLite分片文件；已有5%精确已知pack先排除，在试验内对剩余pack SHA做全局唯一预约，禁止跨包重复实体BLOB。分片用SQLite FULL创建、quick_check和整文件SHA；通过真实HTTP限速流到系统TEMP，完成后校验SHA、顺序fsync、原子移动。中心SQLite只写 `pack locator(shard,pack)`、资产元数据与实际引用，仍FULL/FK/原依赖触发器；测试不修改项目真实schema。源端建文件耗时（包括原包写入、FULL提交、quick_check及整文件SHA）0.255s，实际网络文件合计70,283,264 B；源BLOB从只读合法真实池在实验开始前抽取，不包含Windows冷库查询耗时。

| 受控共享网络 | 路径 | 含源构包+传输+全部本机持久墙时 | 端到端速率 | 本机实际磁盘写 |
|---|---|---:|---:|---:|
| 85Mbps | shard 原型 | 8.691s | 64.69Mbps | 301MB |
| 150Mbps | shard 原型 | 5.924s | 94.91Mbps | 318MB |
| 150Mbps | 旧现代v1 | 6.674s | 90.73Mbps | 950MB |
| 150Mbps | v2自适应集中实验 | 7.928s | 73.07Mbps | 443MB |

150Mbps这轮，shard比旧v1总墙时少约11.2%、磁盘写少66.5%；v2自适应仍慢于旧v1。85Mbps这轮仍未稳定胜出公平旧v1，源与本地顺序文件操作也有代价。源文件整包、所有实际BLOB复读逐字节等同，物理包ID全局唯一，所有原asset/refs/FK与manifest时间轴证明相同；从不同已下载分片的三个原BLOB实际Opus解码，采样率与原精确采样点数一致。隔离库追加共享引用并删除该额外引用，原其他书引用及pack locator保留。没有在正式数据库执行DDL、迁移、清理或改动任何实际音频文件。

当前原型不等于完整存储方案。生产若采用文件式SQLite分片，还必须有可验证的精确缺包预约、跨书多并发冲突恢复、透明播放及导出、明确删除生命周期（分片全无存活定位才可直接删；混合分片需将仍引用的原压缩BLOB验证复制到新分片，事务切换全部定位后才可删除旧文件，防止共享其他书丢语料）。这些生产流程未实现、未授权、未部署。基于目前实测，默认仍为现有现代v1，不因原型结果改造真实库；先用真实两端网络文件基线、实际冷/暖缓存和长任务决定下一步。

## 8. 回归与现行限制

回归入口：
`python -B -m unittest tests.test_corpus_transfer tests.test_pool_download_pipeline tests.test_shared_corpus_receiver tests.test_corpus_transfer_v2 tests.test_remote_manage_integration tests.test_reader_coverage_bulk tests.test_network_proxy_policy -q`：最终 38 项，36 通过、2 个可选依赖条件跳过，26.435 秒。测试全部使用系统TEMP/随机端口，包括真实Opus、共享写者线程、FULL/FK缓存配置、默认v1原连接及旧能力兼容、v2整文件与章版本错配、惰性文件二次CRC/SHA失败在SQL前拒绝、同包断点幂等、等待队列暂停、更精确的WAL钉住保护、提交先于manifest、组冲突回滚与其他书继续。真实HTTP夹具两章一大包、故意断流后Range续传、16引用精确写入、重复零下载、明确404回退、实际voice外层预取重叠与取消清理通过；源v2两章8块18,011B ZIP构包3.8ms（小样本，非真实Windows物理LAN）。`git diff --check` 通过；未重启实际服务、未写真实语料。

注意：共享写者只改善下载入库，不取代用户自己的合成/迁移后台操作的互斥保护。多任务暂停/取消必须遵循正常入口，不可因指标下降强行杀服务。老服务只支持现代v1原压缩语料时，仍严格拒绝此前旧格式物理语料下载；应先使用管理页Update迁移。
