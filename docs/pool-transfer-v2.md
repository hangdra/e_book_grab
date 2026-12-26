# 局域网大语料包同步 v2
**核对日期：2026-12-26；状态：实验性 v2 已实现、临时目录联调通过；对照测试未证明大包端到端更快，默认仍保留原每任务 FULL SQLite 写入者的 v1，v2 需显式启用；未在真实 Windows/Mac 服务部署或测整书。** 覆盖书籍管理中的已有语料下载（单音色、多个音色/书籍任务），不改变模型、音频编码、书籍分句、旧语料迁移规则。接收 SQLite 单写者、批提交和实测另见 [接收端性能专题](pool-receive-performance.md)。旧源服务继续兼容原压缩语料 v1，而不是旧的音频转码/逐块下载。

## 1. 整体流程

```mermaid
flowchart TD
 A["管理页选择书籍、章节、音色"] --> Y{"显式 EBOOK_POOL_TRANSFER_MODE=v2？"}
 Y -- 否（默认v1） --> D["保留原 v1 原压缩语料协议 + 每任务 FULL 写入者"]
 Y -- 是 --> B["GET v2 能力"]
 B --> C{"明确 HTTP 404/405？"}
 C -- 是 --> D
 C -- 否 --> E{"有效 v2 能力？"}
 E -- 否 --> X["明确失败；不降级"]
 E -- 是 --> F["精确源目录/书MD5/修订/音色；批量核验章节范围"]
 F --> G["核验本地实体、虚拟清单及已有引用，只选缺失/明确重同步块"]
 G --> H{"仍有待下载？"}
 H -- 否 --> Z["跳过已完成章节"]
 H -- 是 --> I["源准备多章不可变 ZIP_STORED 原压缩包；返回大小/SHA/临时ID"]
 I --> J["直接 LAN HTTP 流式读取到匿名临时文件；断线按同一ID Range"]
 J --> K{"精确长度/SHA匹配？"}
 K -- 否 --> X
 K -- 是 --> L["释放源临时文件；接收端逐包SHA及分句/采样/所有权核验"]
 L --> M["文件支持的待写描述；后台单写者分组FULL事务"]
 J -. 下一包限额预取 .-> I
 M --> N{"实际 refs 已提交？"}
 N -- 否 --> X
 N -- 是 --> O["原子发布本机manifest、章索引；记录成功块"]
 O --> H
```

## 2. 关键判断

| 条件 | 动作与结果 |
|---|---|
| 默认配置 v1 | 不发v2能力请求；保留原v1协议及每任务 FULL 持久写入者，性能优先，Windows无需更新协议。显式配置v2才协商。 |
| 能力接口返回明确 404/405 | 旧 Windows 尚无 v2，使用已有 v1。HTTP 503/超时/错误协议、v2 准备或包损坏不静默回退。 |
| 书籍/章 MD5、精确音色、修订任一不符 | 停止该大包，保留此前已提交数据。不同源书籍/音色之间不合包。同一个远端章对应两个本机章时分别传输，避免错误复用位置。 |
| 本机已有匹配物理/虚拟块 | 按现有 v1 几何和引用规则跳过；物理旧式不能被重同步或无可信索引时覆盖。崩溃后有效虚拟清单可恢复章索引。 |
| 选中源含不支持的旧实体块或丢失源 refs/资产 | 明确提示源端先 Update/修复；不转码、不发送未发布候选。 |
| 大包上限 | 源按原选序返回一个非空前缀；消费者严格校验只含被选位置，剩余走下一包。不可独立写入的单块 >32 MiB 直接拒绝。 |
| 网络断开 | 同一临时包ID、ETag/SHA，按已写临时字节位置最多额外3次 Range。必须满足206/Content-Range/长度/整包SHA；410过期、416非法范围或校验错则停止。进程关闭/重启后匿名临时包消失，不承诺持久半文件字节续传；已发布块仍由本机精确索引跳过，仅补剩余。 |
| 用户暂停、取消或正文修订改变 | 丢弃尚未提交的网络包，释放源临时与本机槽；已提交引用/清单保持。写入前 SQL 身份点查，提交后再次确认本机修订才发布章索引。旧数据不挂到新正文。 |
| 单写者出现部分已提交错误 | 仅发布已实际返回的成功块；报告未提交部分错误，后续可续传，网络成功不等于合成语料完成。 |

## 3. 文件传输与存储边界

源服务每章短期持有已有语料读锁、只读 SQLite 快照，验证已发布的 owner/generation/position、每块句子范围、采样整数、原始压缩资产和 BLOB 的 SHA256。按包哈希去重，同一压缩包在一个跨章大包中只写一次；ZIP 使用 `ZIP_STORED`，**不二次压缩音频、不解码、不编码、不改变码率或采样时间轴**。每章结束即释放 SQL 读快照和音频锁，HTTP GET 只读已签名的独立临时包，不再扫描正文/资产池。

源包目标96 MiB、硬上限128 MiB（含ZIP头、原压缩BLOB、最多16 MiB序列化目录），最多64章、512块、32768独立pack。若达到容量，只返回选中顺序的前缀。包按固定ZIP时间戳/文件排序构建，同一已发布快照请求可重现相同文件SHA。临时文件通过 `TemporaryFile` 持有，匿名或进程关闭自动删除，无永久缓存目录；源同时最多4套（≤512 MiB），磁盘余量保护额外256 MiB。失效时间300秒，读取将更新租期，活跃读取结束后才允许释放文件。通过同一包ID支持最多2路读取，不允许任意本地路径。

GET 提供固定 `Content-Length`，以1 MiB缓冲流式送出；统一端口的 `reader_app/tts_proxy.py:proxy_tts_request` 已将固定长度按64 KiB转发，避免将大包全部载入内存。消费者直接LAN连接、不经过系统代理、拒绝下载重定向，按1 MiB写入自己的匿名临时文件并累计SHA。**一旦完整接收和SHA通过即通知源释放临时包**，自己的已验证临时文件由后续接收端消费；失败/取消/关闭均释放包/槽，源断线无法释放时由TTL收回。

消费者网络与落库独立限额：4个原始磁盘spool（≤512 MiB）、2个活跃网络传输、2个解析/写入任务；前台FIFO等待，推测性预取不越过已等待前台、不占满额外内存；磁盘余量不足停止本项、保留已完成语料。已知下一包时，在当前包提交期间预取剩余精确范围。接收 ZIP 全包和pack SHA均验证，文件支持的 pack 描述在提交组中按需读取，不把每个128 MiB文件完整BLOB字典常驻；实际组上限32 MiB，队列每任务64 MiB/全局192 MiB（详细内存、事务边界见接收专题）。序列化元数据有16 MiB上限，其解析后的Python对象开销另计，不能用BLOB上限冒充进程总RSS。无新增PCM中间文件。

**去重的确切含义**：同一大包内原压缩pack哈希唯一；有效本机已下载块不再发网络请求；本机已存在相同SHA、实际压缩字节与元数据相等的BLOB不重复入池。当前未实现跨书/跨包“目标已有某个包SHA”的网络库存协商，未完成新块即使含其他书已拥有的pack，仍可能再次传输该BLOB但不重复存储。这一边界不能宣传为跨主机完全流量去重。

## 4. 接口契约和实现定位

| 入口 | 作用 |
|---|---|
| GET `/api/v1/reader/pool-transfer-v2/capabilities` | `protocol=reader-pool-transfer-v2`、max_bytes、target_bytes、max_chapters、max_chunks、max_meta、range、ttl。 |
| POST `/api/v1/reader/books/{book_id}/pool-transfer-v2/chapters` | 输入 voice、book_md5、revision、chapters[{chapter,md5}]，返回同一身份及 exact details 数组；一次批量确认块位置/数量/ready，避免每章一个HTTP元信息往返。 |
| POST `/api/v1/reader/books/{book_id}/pool-transfer-v2` | 输入相同身份及 chapters[{chapter,md5,chunks:[序号]}]，返回 protocol/book_id/book_md5/revision/variant、selected、bytes、sha256、package_id、expires_in。请求体128 KiB上限。 |
| GET `.../pool-transfer-v2/{package_id}` | 200全包，206单一Range，416非法范围，410过期；Content-Length、Accept-Ranges、ETag、X-Pool-Package-SHA256，206提供Content-Range；不修改源池。 |
| DELETE 同包ID | 仅释放进程临时包，不删任何书目、正式语料、音色、引用或文件。成功接收即调用；过期可重复确认。 |

ZIP 内 `manifest.json` 顶层包含 protocol、book_id、book_md5、revision、variant、chapters[{chapter,chapter_md5,chunks}]、assets、packs。每个块沿用v1实际manifest、精确采样pool配方及remote_generation；不传外部路径、源owner或远端全局复用索引。压缩包成员命名 `packs/{sha256}.bin`，不得解压任意路径。客户端选择与源回执逐项双向验证，接收端按本机路径生成owner/generation，并实际提交 SQLite refs 后发布清单。

定位（2026-12-26快照）：`synthesis/src/novel_tts/services/corpus_transfer_v2.py` capabilities/describe/export_file/PackageStore/FileLease/range_headers；`api/reader.py` pool_transfer_v2_*；`reader_app/pool_download_v2.py` capabilities/plan_local_chapter/_open_package/execute/_FairGate；`reader_app/server.py` _run_readaloud_sync/_download_voice；`services/corpus_receive.py` exact prepare_v2/共享队列/事务发布。v1的GET单章原压缩包协议仍保留。

## 5. 监控与测试

继续读取任务 `job.pool_transfer`：wire_bytes、http_headers/body_wall_ms、persist_wall_ms、committed_bundles/chunks、committed_wire_bytes、index_wall_ms；新增 v2_packages/v2_prepare_wall_ms/v2_resume_requests；任务顶层 pool_transfer_protocol=v1/v2, pool_transfer_selection=default_measured/source_404_405/explicit_opt_in，区分默认性能策略和显式旧源兼容。headers累计含准备和获取响应头，不是纯网络RTT；body读取时间含实际读取阶段；网络与落库重叠不能将累计相加成整书墙时。已提交ZIP逻辑字节不是池唯一BLOB物理新增字节，失败/已重复字节也不能冒充成功覆盖。

隔离回归（Mac，2026-12-26，仅系统TEMP/随机端口，真实用户书库、Windows及服务未改变）：

```sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest tests.test_corpus_transfer_v2 tests.test_pool_download_pipeline tests.test_remote_manage_integration tests.test_network_proxy_policy tests.test_remote_split_upgrade tests.test_corpus_transfer -q
```

37项中34通过、3个可选FastAPI环境项跳过（Mac Reader-only未装FastAPI），26.914秒。真实Opus双章8块18,011字节，导出5.0ms，两个相同快照包SHA一致、跨章复用pack原字节一致、源引用不变。随机端口真实HTTP中断后同一包206续传，整包SHA一致，16个正式引用、重复下载零包、明确404回退。真实 Reader 外层音色同步用例：强制大包分段，首个SQL接收刻意等待下一网络包已准备，证明网络/写入重叠；新增16引用正确；另一次在推测包在飞时取消，无新引用，所有暂存及容量槽释放。另覆盖错误书/章MD5、错误修订、重复请求块、错误Range、源容量满、TTL过期、暂存磁盘不足、部分包位置、默认v1不协商v2、显式旧源404/405切换及拒绝302/503/坏协议。

## 6. 历史诊断与验收边界

真实Mac从局域网Windows下载《昆仑》时只读采样（旧实现）：Wi-Fi en0直连，无代理；4次ICMP零丢包，平均4.27ms；15秒网卡RX34.61Mbps。49包73.39MB，HTTP准备/响应头1.55s、body6.93s，实际body约84.67Mbps，SQL持久50包15.997s（SQL work9.24s、commit6.415s）。此前多任务争抢时 BEGIN 累计64.57s。由此定位不是单纯网卡50Mbps上限，而是小包传输+频繁事务/写锁。新版实验大包与集中写入已分离网络和完成持久化吞吐，受真实Wi-Fi速率、SSD、池规模和任务组成制约。受控四书 ABBA 对照（85Mbps 合计、30ms 请求、十万条既有索引、3714实际引用/3506压缩包一致）原 v1 平均7.627s，v2 平均8.782s（慢15.15%）；尽管传输字节75.69→71.59MB，磁盘写入和锁等待下降，大包收齐后再完整校验/入库的尾部成本仍高。进一步对照（同样3506压缩包、3714引用，合计85Mbps/30ms，100k索引、60k观察行）：原v1单次9.555s，实验共享写者v1 9.788/11.407s（平均10.598s），自适应小首尾v2 9.899/9.201s（平均9.550s；72.41MB/16包对原75.69MB/56包）。后者未证明可重复的端到端优势，故默认继续原 v1，并不自动选择自适应大包。**不把减少请求、锁或写入字节误报为完成时间加速**。**上述小夹具是实际功能/断点验证，不是整书Mbps承诺。** 较大样本可控带宽A/B由 [接收端性能专题](pool-receive-performance.md) 记录。

受控样本来自真实原压缩Opus BLOB，经临时模拟LAN限制传输；源ZIP组装耗时独立实测并加入模拟响应延迟，不是实际Windows源端SQL读取或实际无线网带宽。未在实际 Windows FastAPI 服务部署；默认 `EBOOK_POOL_TRANSFER_MODE=v1`（不设置亦为v1，原每任务FULL写者；实验性 `EBOOK_POOL_V1_SHARED_WRITER=1` 另见接收端专题，默认0不启用），只有在两端源码已通过用户授权同步并需要实验性对比时，在Mac启动前配置 `EBOOK_POOL_TRANSFER_MODE=v2 ./start.sh`；Windows源v2接口无需开关，旧源404/405仍兼容v1。避免真实任务运行中重启。先完成旧任务或明确取消，再用实际相同语料/网络测：记录任务总墙时、网卡RX、包下载/写入有效Mbps、BEGIN/commit、磁盘余量、WAL，以及中断后重试和真实播放。未来可增加有界目标SHA库存协商（仍需哈希/实际资产验证，不能信任布隆假阳性）及跨窗口预取，不得扩大到全库未经选择的传输；实际带宽上限须单独以授权原始文件/iperf测量，不从Wi-Fi PHY速率猜。
