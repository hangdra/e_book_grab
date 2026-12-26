# 中央共享池的原生 SQLite 暂存传输（ESC1 隔离实验）

状态：2026-12-26，用户明确选择保留现有单一中央 `pool.sqlite3`，取消此前生产直接挂载候选。该实验没有注册正式API、没有改变下载默认模式、没有改变用户实际数据库或Windows服务。最终是否采用以同一真实压缩语料、相同带宽、完整源构建和持久化输出的A/B为准；不以理论上省一次Python拷贝作为上线依据。

## 1. 业务流程

~~~mermaid
flowchart TD
 A["本机所需当前书/音色/章块"] --> B["源目录预核验：当前MD5/修订/真实已发布refs，精确pack SHA"]
 B --> C["本机比对真实已知pack；只请求缺失BLOB"]
 C --> D["源构造新临时ESC1 SQLite：原生packs/assets/refs，完整时间轴"]
 D --> E["原生ATTACH只读原中心池→INSERT SELECT，实际写入pack SHA逐个一次"]
 E --> F["结构quick_check、关闭独立数据库、整文件SHA，必要时独立key签receipt"]
 F --> G["HTTP/Range顺序写私有临时文件，流式SHA/fsync"]
 G --> H{"收件方文件/结构/身份、资产及句位均验证？"}
 H -- 否 --> X["拒绝；仅销毁本次临时失败包、不影响正式语料"]
 H -- 是 --> I["只读ATTACH到原中央pool，按本地真实owner/代号/CAS映射"]
 I --> J["本地事务INSERT SELECT唯一缺失packs和资产/refs；原子提交"]
 J --> K["发布现有兼容章块时间轴/index；释放已验临时包"]
~~~

普通未经认证接收方仍严格验证整个文件、白名单SQLite结构和每条实际BLOB。只有独立可信密钥验证源签名、源已对实际写入的每个pack做SHA、进程本次流式SHA/不可变临时inode的证明均有效，才有条件由接收方免除数学上重复的大量读取；不能仅凭同一HTTP所报SHA信任来源。接收端仍必须独立核对known本机包、当前位置/版本/资产映射、严格使用原中央事务/持久性；细节由独立接收端实现。任何错误不降级到缺少校验的写入方式。

## 2. 暂存文件的固定结构

- 协议 `reader-pool-central-stage-v1`，application_id=0x45534331 (ESC1)，user_version=1，4096B页、DELETE journal，无任何旁路文件、trigger/view/用户提供SQL，完整关闭后才发送。
- `packs(id,blob,rate,count,format,bitrate,bytes)`：与现有中央packs列顺序一致，仅实际缺失原压缩BLOB，SHA是包主键，不二次压缩或重新解码。
- `pack_meta(id,rate,count,format,bitrate,bytes)`：全部被引用pack的精确元数据，包括省略字节的已知pack；不能把未拥有的包当作已知。
- `assets(id,pack,start,count,raw_hash,decoded_hash,partial_hash)`：原中央表同列顺序，全部被引用资产。
- `refs(chapter,chunk,position,asset)`：每个已验证源块内有序语料资产位置，复合主键；**不传入源本机owner/path或本地全局keys/断点**。接收方用自己的实际路径及精确版本生成owner/generation并映射资产。
- `manifest(doc BLOB)` 恰一行JSON，只保存源book_id/book_md5/revision/variant、确选章节和章MD5、完整块配方/segments/时间轴、missing；pack/asset数据不再重复全量放JSON。refs与配方的有序部分必须一致，允许接收端通过本机键映射后set-based写入。
- 源每个输入候选块仍经已发布refs/章句位置验证，预检catalog精确SHA绑定原发布代号/实际选中前缀及完整元数据，无需读取任何压缩BLOB。实际构包再次核对同一catalog；源发生修订明确拒绝。目标96MiB/128MiB硬上限、最多4096唯一pack、512块、64章、16MiB清单、4源包容量及磁盘余量保护。

## 3. 实现定位与实际临时验证

- `synthesis/src/novel_tts/services/corpus_central_stage.py:describe_catalog/export_file/build_from_doc`：从已核验源目录收集，使用参数化固定SQL `ATTACH DATABASE ? AS origin` 只读原中心SQLite，`INSERT INTO main.packs SELECT ... FROM temp.wanted CROSS JOIN origin.packs ...` 逐项原生键查找、精确元数据和length谓词，**不将BLOB查询结果转成Python列表后再插入**。实际已写入stage的BLOB执行一次SHA并与主键匹配（而非在原库读一次、输出再重复一次），之后源结构quick_check及完整文件SHA；只有可丢弃临时stage构建使用放宽synchronous，真实中央收件事务仍需严格持久化。独立 `sign_receipt/verify_receipt` HMAC-SHA256签署协议/schema、整文件大小/SHA、manifest SHA、精确源书/MD5/revision/voice/选中块、全包及缺失目录/catalog SHA；密钥仅独立临时配置，不写源码/HTTP，不使用全局默认。
- `StageStore.prepare` 是仅隔离真实HTTP的临时lease实现，复用固定ETag、Range、5分钟TTL和释放；没有生产route mount。
- `reader_app/central_stage_transport.py:CentralStageClient`：独立capability/catalog/prepare；真实文件按1MiB流式写入，已完成且计入SHA的偏移用于Range206恢复，完整SHA/fsync；全局4暂存和2实际网络，异常只释放本实验的暂存文件。显式信任来源必须提供有效签名，不降级。认证POSIX保留同一open-file-description EX flock、精确文件stat和弱引用对象账簿 `is_verified_stage_download`，拒绝构造/修改DTO取得真实性证明，关闭即撤销，非认证默认严格接收。锁只防协作进程竞态，不声称抵挡已控制本机账号的恶意任意写入。
- `tests/test_corpus_central_stage_source.py`：实际独立Opus两章8块、3个唯一pack、16真实有序refs、系统TEMP，3项通过2.328秒。验证实际源native SQL未走原Python BLOB查询、压缩字节与真实源池相同，已知全部SHA后pack表为空而16refs仍在，同源目录摘要/metadata变化拒绝。实际随机高端口HTTP故意半包断开→206仅剩余字节、流SHA一致、签名防篡改、假DTO和坏字节拒绝，源及接收临时包清理。当前小样本预核验3.34ms、完整源生成5.97ms、实际SQLite53,248B；此前同样素材ZIP18,011B，源小包存在明显SQLite页/table/index固定开销，不能声称一定降低wire时间。

~~~sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest tests.test_corpus_central_stage_source.CentralStageSourceTest -v
~~~

## 4. 未完成与上线判据

需要同一批实际压缩BLOB/refs及同一既有大中央池索引规模、85/150Mbps等公平带宽的源生成+网络+验证+SQLite持久化和兼容manifest发布时间对照旧v1，不以单纯SQL内写入时间代替总时间。跨平台ATTACH只读URI、源临时失败cleanup、已知pack并发复用、接收事务/文件发布失败恢复、真实播放/删除/导出与旧版本兼容回归均通过后才能考虑生产挂载新传输route；如无真实整体改善，旧v1保持默认。此前直接挂载源/接收/sidecar保留作隔离历史实验，正式服务入口已撤回，不创建第二套生产存储。

## 5. 接收端实际实现与事务正确性

`synthesis/src/novel_tts/services/corpus_central_import.py` 是独立系统TEMP实验接收器，未接入正式路由。源/目的数据库均须在本次明确的临时范围；只读源连接核查ESC1的5张表结构和固定PK autoindex（无额外表、触发器、视图）、格式/应用ID/页长、源清单、独立原压缩包目录、章块first/count及native refs与配方的精确序列。源文件先SHA、文件锁/inode/size/mtime/ctime连续校验，固定参数化URI `mode=ro&immutable=1` ATTACH，再检查schema、主库事务内严禁修改incoming。可信路径仅在独立HMAC、实际客户端流式SHA、私有连续FD账簿均成立时省新包重复文件/新BLOB验证；不受信路径完整严格SHA+quick_check，中央已知但源未传BLOB须查中央实际SHA。

| 接收步骤/代码函数 | 实现与失败处理 |
|---|---|
| `verified_stage` | 校验明确书、MD5、音色、修订、选章及精确目录/文件；恶意额外SQL结构拒绝 |
| `_native_commit` | 主已有同SHA原BLOB及元数据冲突精确拒绝；源省略已知包须目标真实存在且SHA核验；原生 INSERT SELECT 缺失pack，不Python BLOB传回 |
| `_native_commit` + `_prepare_outputs` | TEMP asset_map精确同ID冲突重映射，native asset与原imported_asset_proof插入；根据本机准确路径/recipe建立owner/generation，native refs位置一致性、重复0新增 |
| `receive_file` | 原主库FULL/FK、事务原子提交；源read-only DETACH，原有 `corpus_receive._publish` 写本机manifest、回执；失败回滚，commit后发布中断的相同包或known-only重新接收恢复 |
| `tests/test_corpus_central_import.py` | 实际独立Opus：所有BLOB逐字节、所有refs位置完全一致；重复相同回执0新增，全部已知阶段无BLOB仍0新增；事务故障前全部rollback；提交后发布故障，重新接收已知包可恢复。恶意view和本地句位不符拒绝。初轮5项（含源2项）全通过2.173s。 |

验收示例：`PYTHONPATH=synthesis/src:. .venv/bin/python -B -m unittest -q tests.test_corpus_central_import tests.test_corpus_central_stage_source`。这里同一中央pool仍有实际B-tree、原来的所有索引与覆盖监视触发器、WAL和FULL；native不等于零写入、零事务，也不是直接挂载。

## 6. 同一真实数据的端到端A/B与明确决策口径

仅用Mac系统TEMP、四本模拟书（不复制用户电子书正文）、源真实只读选取3506独立Opus包67,172,229 B、3714位置引用，5%实际已知、相邻历史复用。目的库300k人工索引、180k覆盖监视。真实localhost HTTP共享85或150Mbps限速、每请求30ms延迟；v1原56 ZIP包，ESC1实际8个源SQLite阶段包含目录预核验、源原生读取pack实际BLOB构造、签名；源真实计算计入模拟响应。其间没有用户真实数据写入、没有Windows物理LAN测速、更不伪装成用户现有网速。

### 第一轮：原生直写但未修正跨库查询驱动

| 受控总链路 | 路径 | 全部持久/发布耗时 | 实际文件Mbps | 进程磁盘读/写MB |
|---|---|---:|---:|---:|
| 85 | 现行v1 | 7.990s | 75.79 | 430 / 959 |
| 85 | 原生strict初版 | 13.464s | 41.96 | 2389 / 897 |
| 85 | 原生trusted初版 | 13.319s | 42.41 | 2337 / 878 |
| 150 | 现行v1 | 8.547s | 70.85 | 813 / 849 |
| 150 | 原生strict初版 | 13.301s | 42.47 | 2231 / 937 |
| 150 | 原生trusted初版 | 12.528s | 45.09 | 2293 / 955 |

六臂3506原包/3714位置逐字节与全部源几何摘要 `f260923d3a8fa796618773a45a6b82b08d77d87355104f0df8391e469e7e3d26` 一致。ESC1实际70,615,040B vs ZIP75,693,374B（少6.71%）；源真实从大中央只读查询构建0.733s+预核验0.039s+签名2ms，原ZIP已有同样样本的内存组装0.114–0.119s（不是相同真实源冷盘负载）。严格接收验证334–353ms，可信259ms；原生SQL工作累计9.35–9.84s，commit5.48–6.78s，读取增加数倍。不能把省Python BLOB绑定当整体加速。

### 实际EXPLAIN QUERY PLAN：有依据的唯一针对性复测

同一TEMP目标/源实际只读EXPLAIN：

~~~
原refs检查：SCAN r (整个main.refs) -> SEARCH temp.local_chunks -> SEARCH temp.wanted_refs
修复后：SCAN c (有界temp.local_chunks) -> SEARCH r USING INDEX sqlite_autoindex_refs_1(owner=? AND generation=?) -> SEARCH wanted_refs
~~~

pack复制实际走incoming PK索引顺序+相关main PK探测，不增加大BLOB排序，也不把BLOB返回Python列表。pack/asset冲突原计划已走主PK；显式小incoming/TEMP驱动CROSS JOIN防止反转。复用原每任务持久FULL连接，同一连接每阶段包ATTACH/DETACH、清除TEMP表，不改变原目标索引、监视及持续耐久语义。设置分阶段计时：已有包检查、原生插入pack、asset映射和插入、本机Manifest计划、refs精确校验和插入。

### 第二轮：消除主refs全扫描 + 持久每任务FULL连接

| 受控总链路 | 路径 | 全部持久/发布耗时 | 实际文件Mbps | 进程磁盘读/写MB |
|---|---|---:|---:|---:|
| 85 | 现行v1 | 7.906s | 76.59 | 375 / 998 |
| 85 | 原生strict | 8.586s | 65.80 | 631 / 1117 |
| 85 | 原生trusted | 8.529s | 66.23 | 555 / 1039 |
| 150 | 现行v1 | 6.561s | 92.30 | 438 / 1069 |
| 150 | 原生strict | 6.644s | 85.03 | 588 / 1082 |
| 150 | 原生trusted | 6.071s | 93.05 | 551 / 1109 |

优化后同一摘要、3506原压缩包与3714引用全部一致，并且native只新增3330实际缺失pack/asset（176本机已有），全部约1GB真实进程写盘。读取量相比初版2.2–2.4GB降至0.55–0.63GB；源预核验38ms、源实际ESC1构建0.674秒、签名2ms。原生主库真正的 `INSERT packs SELECT` 累计510–844ms；asset映射/插入1.782–2.706s、refs验证及插入0.463–0.554s、主库commit2.033–3.136s，体现剩余既有B-tree/索引/WAL成本（并行累积不可直接相加为全流程时间）。

相对同轮现行v1，85Mbps严格慢8.6%，可信慢7.9%；150Mbps严格慢1.3%，可信快7.5%。虽然解决了确证的一次查询计划退化，**不构成两档稳定端到端增益**。可信路径8/8通过连续签名握手。此轮不继续盲调、不会默认切换；实际较大中央库隔离真实APFS克隆复验另作为决定依据。

## 7. 真实既有大中央库的独立克隆ABBA

另一个代理在实际服务空闲且WAL/文件身份稳定时，仅用系统TEMP APFS CoW克隆确切7.87GB原中心SQL（原库无写），同一真实公开发布位置取样：36章、291块、3005引用/2957独立真实Opus，原BLOB约65.33MB，592已知（20%）。同一复制种子删除本次精确取样位置/独占BLOB模拟缺失，并完整保留其他书共享资产与引用；旧v1与ESC1均使用每任务持续FULL连接、源真实构建、精确最终哈希校验。

| 隔离大库本机接收操作 | 第一臂 | 反序臂 | 结论 |
|---|---:|---:|---|
| 旧v1 | 4.899s | 5.575s | 平均5.237s |
| 原生全包严格 | 7.149s | 6.146s | 平均6.648s，慢26.9% |
| 原生20% known省略 | 6.352s | — | 比旧均值慢21.3%，传输59.376MB vs旧70.749MB（-16.1%） |
| 全known重复 | 原生0.519s / 4.69MB | 旧0.694s / 70.75MB | 两者0新增，元数据包省网络（不是整书已完成再重复任务的理由） |

五臂相同335919最终packs/335919assets/354248refs/335849proof，全部真实样本与原其他书共享引用验证一致；原正式文件身份未变。真实首次单一大native提交的WAL约143.4MB，旧约36.9MB；native平均SQL体3.008s vs旧2.402s，commit+close3.346s vs2.592s。既有中央数据结构完全一致，少Python拷贝在这里未弥补更大事务的B-tree/WAL成本；真实旧版工作流下不能宣传native一定快。

### 最后一次针对事务粒度的实验

同一个大ESC1传输文件先完整驗收一次、只读ATTACH一次，内部按完整章块（禁止从中切断单句语料资产）和组内唯一原包字节预算作原生分组（8或16MiB，完整单块超预算独立处理）。TEMP selected_chunks/assets/packs精确限定固定本地view及原生INSERT SELECT，不重新发送源大包、不复制主库方案。每组主库仍FULL/FK，commit后立即发布原有manifest，后一组错误回滚本组并返回已完成前组回执；重新接收同阶段/known省略时精确既有refs不会重复。仅TEMP实验，保持现行模式。

入口 `receive_file(...,writer=ReceiveWriter(),group_bytes=8*1024*1024)`（16MiB可选），`_partition/_install_groups/_select_group`，每次完整块来源和组内实际唯一pack原字节预算可观察。真实小Opus专项强制多组，第二组事务故障确证前组已提交/发布、同文件全量重试精确完成、重复0新增。源+接收联合7项全通过（3.269秒）。实际大库8/16MiB结果完成后一起决定，不降低可靠性换取吞吐。


### 同一真实大库、同一 known-elided 大文件、8/16MiB组实测

| 路径 | 全部真实本机接收/持久+清单 | 目标WAL峰值 |
|---|---:|---:|
| 现行v1当次控制 | 6.441s（尾checkpoint1.253s波动） | 约37MB |
| ESC1同一59.376MB文件，8MiB/8组 | 5.579s | 44.94MB |
| 同文件16MiB/4组 | 5.878s | 42.21MB |
| 原ESC1整文件单大事务 | 7.149 / 6.146s | 约143.4MB |

分组确实限制了实测WAL和最后close成本，8/16MiB SQL体2.627/2.817s、commit2.663/2.777s、close约8ms。全部实际5组对照最终packs/assets/refs/proof数量、真实原压缩包逐字节与原共享引用SHA一致，真实正式库文件/WAL身份未改变，源/目的隔离测试临时文件已经正常清理。对照总口径：三次现行v1实际原中心克隆控制4.899/5.575/6.441s，均值5.638s；8MiB仅快约1.05%、16MiB慢约4.26%，无法稳定胜出。源真实预核验+ESC1构建1.525s，原方式0.456s，增加约1.07s，几乎抵消在85Mbps下同20%已知情况下传输字节的理论约1.07s节省。用户实际LAN不能用此次本机克隆/限速替代实测。

## 8. 最终决策

- 保留现行v1正式默认路径与既有单一 `pool.sqlite3`，不安装或启用ESC1新的生产路由；此前明确否决的生产直接挂载路径亦已撤回。现有可读语料、正文书库、索引、管理/删除功能无迁移、无新增正式存储schema，不需要为未采用的实验重启。
- 经过实际EXPLAIN优化和一次专门针对WAL的大包内部组提交，仍未在公平重复测试中证明稳定收益（含真实7.87GB克隆）；停止继续盲调。ESB1/ESC1实现及测试保留为系统TEMP隔离实验、文档保留真实性能结论，不能将其当成已部署功能。
- 已知精确SHA省传输本身有价值：真实复验全known阶段0新增、文件4.69MB vs旧70.75MB。但此收益与是否采用native ATTACH彼此独立；若未来另需改进，可先评估现有压缩包传输协议的known省略而保持原中央持久化。此次没有追加该实现。
