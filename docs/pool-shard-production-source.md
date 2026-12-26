# SQLite 直接挂载候选：源端与下载兼容

状态：2026-12-26 用户决定改为单一中央SQLite池，**直接挂载方案不进入生产**。下述是被保留的隔离历史实验，生产入口已精确撤回，开关不能在正式服务启用直接挂载；仅测试fixture显式装配。此前Mac源码候选。已通过隔离真实 HTTP 与实际下载书籍任务测试；默认业务路径不变；尚未用生产 Windows GPU/原书数据联调上线。源端协议保留 ESB1，后续接收端可创建与签名原始分片绑定的派生定位索引，原分片仍是权威，不在中心重新插入每个句子/BLOB。本专题只负责源端、传输和同步调度；接收持久化、播放、清理规则另见挂载提供者专题。

## 1. 分支流程

~~~mermaid
flowchart TD
 A["实际书籍/音色下载任务"] --> B{"明确启用 shard 且本机通过生产门槛？"}
 B -- 否 --> L["维持原 v1 默认；显式但未通过门槛则拒绝"]
 B -- 是 --> C["检查远端 capability"]
 C --> D{"源支持 ESB1 目录预核验？"}
 D -- 是 --> E["按当前书ID/整书MD5/repair revision + 章MD5获取准确块"]
 E --> F["源 catalog 只读已发布 refs/元数据；返回精确前缀与pack IDs / catalog SHA"]
 F --> G["本机注册当前 voice scope；跨中心池和已挂载文件预约真实缺包"]
 G --> H["源按同一 catalog SHA 验证版本，只构造缺失pack的SQLite"]
 H --> I["完整HTTP/Range流，边写边SHA，fsync；已配置密钥另验HMAC"]
 I --> J["原子挂载，确认当前本机正文修订，兼容index小投影"]
 J --> K["同一实际块重跑直接跳过；从权威源分片读取播放"]
 D -- 只明确404/405且无固定信任密钥 --> V["原v1 ZIP wire；严格校验原压缩BLOB和准确章合同"]
 V --> W["预约后仅缺失pack本地构造ESB1；严格挂载"]
 W --> J
 D -- 未知协议/错误/超时/受信origin无能力 --> X["明确失败，禁止静默降级"]
~~~

## 2. 源端

- Windows 合成 worker：`synthesis/src/novel_tts/api/app.py` 仅环境开关打开时注册 `api/corpus_shard.py`，既有 v1/v2 路由不变。复用精确已发布虚拟块与原压缩BLOB，不调用模型/编码器；用户之后将共享仓库代码同步Windows，当前Mac任务没有修改/启动Windows。
- Mac 无本机合成worker：`reader_app/tts_proxy.py` 仅源开关打开且无worker时委托 `shard_source_gateway.dispatch`。Reader-only source 依照当前规范SQL书ID/整书MD5/revision、本机管理目录实际音色索引、精确章块/已发布owner/refs，读取旧中心SQL单句语料或新挂载提供者，不自动导入正文/不向远程写业务、不合成。已挂载分片可重新作为ESB1或旧v1源。在同variant多种物理分块网格无法唯一确认时拒绝，不把旧分句贴在当前书上。
- Reader源目录列出明确本机数据的书并标识 `reader_source_only`，不是模型合成worker注册或合成能力；旧客户端可读现有语料但不能触发本机模型。中央池直接mode=ro查询，不构建/迁移中央Pool数据库；文件/SQL读取只在明确受支持的本机目录内进行。实际导出每句比对原句MD5、sentence_text、各part序号/数量及块采样时间轴；旧式实体音频、多句共享旧pack、缺失证明或错误正文不冒充原分片可下载。
- 目录预核验返回准确选中前缀、全部引用pack_ids、基于源已发布清单/代号/几何计算的 catalog_sha256，不读取任何压缩BLOB。之后实际 prepare 必须完全匹配该选中前缀/摘要，源端期间变化明确失败、重新发起新任务再查。在预核验后接收端先原子预约真实缺失SHA，已知SHA由接收端实际验证而非 Bloom 或口头声明，因此不会先重复构完整文件再重构缺包。
- 源端批量读取所需pack：中心池用有界批SQL，挂载提供者按实际物理分片分组批读；不在每个pack重新打开数据库。输出仅缺失原始独立压缩包字节，既有已知只传元数据。源逐个实际包摘要与样本约定、结构quick_check、完整文件摘要验证后发送。HTTP前已结束源SQL读锁；原始压缩字节不重编码。
- 目标96MiB，实际硬上限128MiB、最多64章/512块/4096唯一pack、16MiB清单与页数约束；容量预检保守按全缺包选择，所以即使已知共享很多也不承诺超出限制。源最多4临时包及5分钟TTL；接收最多4临时spool、2实际同时网络，完成/取消释放；普通断线同包固定ETag/Range恢复，异常后无错误降级。当前还没有基准证明更大分片必然更快。

## 3. 此次撤回的历史候选配置（仅隔离fixture，不是上线指引）

| 环境变量 | 用途 |
|---|---|
| EBOOK_POOL_SHARD_SOURCE=1 | 源节点显式开放ESB1受控只读传输（worker或Reader-only；旧协议保留）。默认0。 |
| EBOOK_POOL_TRANSFER_MODE=shard | 接收节点显式选择直接挂载候选；不影响默认v1和原v2显式实验。 |
| EBOOK_POOL_SHARD_READER_ONLY=1 | 接收端明确只用于Mac Reader候选，不混入模型worker新写入路径。 |
| EBOOK_POOL_SHARD_PRODUCTION_READY=1 | 最终生产门槛；代码当前默认未打开，完整历史素材、播放器、清理、并发、性能和真实LAN验收后由部署方明确启用。 |
| EBOOK_POOL_SHARD_SIGNING_KEY_HEX | 可选独立配置的源端私有32字节密钥（64个小写hex字符）；不得由HTTP请求提供或写进共享仓库/返回。 |
| EBOOK_POOL_SHARD_TRUST_JSON | 接收端独立配置的 JSON：准确 scheme+host+port→对应私有hex密钥。没有全局默认可信源，不把不同端口、域名或scheme视为同一可信来源。 |

未配置密钥默认完整严格验证，受信来源必须返回有效HMAC签名；即使收到无签名或HTTP capability404/405，已配置可信源也拒绝降级。仅未配置可信密钥时，明确源capability404/405允许原v1 ZIP线协议。本机将已验证v1压缩BLOB按真实缺包构造ESB1，再严格挂载；此回退不是SQLite直接wire性能优势，没有改变或解码任何压缩源数据。普通默认v1仍按旧路由；若本机已存在相同SHA的挂载，旧中心writer不得静默产生第二份BLOB，应使用分片同步模式或明确解决冲突。关闭新下载开关应继续读取已提交挂载。

## 4. 真实隔离验证

~~~sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest tests.test_shard_reader_source.ReaderShardSourceTest tests.test_corpus_shard_source tests.test_corpus_transfer_v2 -v
~~~

全部用系统TEMP、真实独立Opus及实际随机高端口统一HTTP，不调用GPU、不操作用户实际书/音频：

- 真实Reader-only源：canonical SQL书单、status/章节→精确目录→只构造一次SQLite→下载BLOB逐字节相等；旧v1同源精确4块。
- 实际 `Shelf.download_all_from_service`：远端书单/正文导入，原文ID/整书MD5一致，后台任务结束done并挂载4块；无旧每块JSON/无中央BLOB新数据库。已修正只读SQLite连接产生空WAL误使统计缓存判变化的问题。
- 实际认证HTTP→ProductionShardCatalog挂载4块，重复同步零下载且物理文件数不变。目标可作为源再次导出v1原ZIP和认证ESB1，均是相同原压缩BLOB。
- 旧源明确capability404→实际v1 GET→本机构造仅缺包SQLite→同一生产候选提供者；零中心BLOB重复、同样4块和重跑不变，任务标记 v1/source_404_405_local_mount。
- 已知源预检无任何压缩BLOB SELECT，精确选中目录摘要变化拒绝；认证独立密钥来源的去签名和能力404攻击都在GET/写新数据之前拒绝；普通无密钥旧源仍通过。真实HTTP断流续传、数据损坏、取消、容量、旧v2回归继续覆盖。

## 5. 文件定位及剩余验收

- 源API：`synthesis/src/novel_tts/api/app.py` 的 source gate，`api/corpus_shard.py` 能力、catalog、prepare、GET/DELETE；`services/corpus_shard_v1.py` 的 `describe_catalog/export_file/ShardStore` 及 Reader provider read seam。
- Mac只读源：`reader_app/shard_reader_source.py:ReaderSource`、`shard_source_gateway.py:dispatch/catalog_overlay`、`tts_proxy.py:proxy_tts_request`；原v1精确compressed export为`_v1`。
- 接收调度：`reader_app/pool_download_v2.py:execute/plan_local_chapter` 共用事实；`pool_download_shard.py:execute`、`pool_shard_transport.py:ShardClient`、`pool_shard_legacy.py:receive_v1/adopt_local`，挂载写入/播放/清理由 `mounted_corpus.py` 统一provider。
- 已验收源候选仍须完整生产gate：Windows worker依赖FastAPI实际环境/平台的文件delete-on-close、实际LAN性能、真实大书冷统计/远端矩阵耗时、挂载后普通播放器/删除操作、后台作业暂停/取消/清理以及多书共享与旧中央数据混用。无生产写入或部署记录。Mac旧实体已移除不等于中央池空：独立只读实际盘点仍335,919 packs/assets、357,903 refs，物理7,874,281,472B、无空闲页，不能清空重建。平均原压缩pack20,588.75B，P50 18,706B/P95 43,168B/P99 61,983B；分片目标96MiB仍需用实测确认首包和稳态合适，不能以理论带宽或单阶段成绩代替端到端发布/可播时间。
