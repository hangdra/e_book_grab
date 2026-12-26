# 本机阅读库历史朗读范围清理（Update 后可选）

状态：2026-12-26 Mac Reader 路径已实现并通过隔离真实 HTTP/共享库验收；生产历史语料未删除。范围为 `/manage` 里历史版本的精确删除，不是当前版本章节/音色删除，不向远端 TTS 服务发出写请求。Update 仍然保留旧分句索引作为可选历史朗读；若用户不需要它，可单独确认清理。未明确确认时不自动删除仍有历史播放用途的资产。

## 1. 流程与关键判定

```mermaid
flowchart TD
  A["进入该书历史版本列表"] --> B{"本地有稳定工作ID对应的旧索引？"}
  B -- 否 --> C["不显示历史删除"]
  B -- 是 --> D["单独按旧book_id、book_md5、voice、scope列出"]
  D --> E["点击预览：当前权威身份、旧完整章/分句MD5、精确索引路径、每个文件SHA/inode"]
  E --> F{"当前版本、共目录、活动同步/迁移、缺失或歧义？"}
  F -- 是 --> G["409，原件与引用保持不变"]
  F -- 否 --> H{"只残留索引且所有声明文件缺失，pool owner也无引用？"}
  H -- 是 --> I["仅允许删除这一份历史索引"]
  H -- 否 --> J["完整历史范围可核验；计算目标引用、其他引用、独占资产/包"]
  I --> K["一次性5分钟预览token"]
  J --> K
  K --> L{"明确确认删除？"}
  L -- 否 --> C
  L -- 是 --> M["重新验证当前版本、精确文件stamp/SHA、目标与其他引用"]
  M --> N{"与预览完全一致且当前无任务？"}
  N -- 否 --> G
  N -- 是 --> O["在同目录暂存确切历史文件；保留所有其他子目录"]
  O --> P["短事务释放精确owner/generation引用，仅收回已确认无其他引用的目标资产/pack"]
  P --> Q{"事务成功？"}
  Q -- 否 --> R["回滚SQL与精确暂存文件位置；不覆盖其他新文件"]
  Q -- 是 --> S["逐个移除已授权暂存文件和临时记录；返回数量及逻辑BLOB回收量"]
```

| 触发条件 | 行为 |
|---|---|
| 旧 MD5 与当前 MD5 不同，旧 ID 也不是当前 ID，当前权威工作/修订完整 | 有资格预览。不以书名查询任何目录。 |
| 虚拟历史索引 | 完整旧版本按整书原句重算 MD5；部分旧版本只在可证稀疏位置、明确不完整标志或现代源书目/旧章证明成立时允许清理。旧章/块位置/voice、整型采样几何、完整 SQL owner/generation/position/asset 均须逐项验证。禁止额外同owner代次，禁止当前或其他版本的显式来源声明。 |
| 旧实体文件 | 清单/索引/物理文件路径、归属、长度、SHA、inode和硬链接数一致后才可删除。目录归其他书共享或同名替代文件歧义则拒绝。 |
| 仅剩旧 index.json | 所有索引声明的音频及清单均缺失，所有匹配的DB owner也无引用，可只删此旧索引（无资产释放）。声明文件实际丢失或有孤儿引用拒绝；与合法仅索引了部分已落盘旧块的中断/稀疏下载范围不同。 |
| 共享资产 | 仅解除选定旧版的位置引用；保留当前版、其他书、其他代次、staged/pending引用。只有失去所有引用的目标资产可回收，只有剩余资产都被安全清除的目标pack可回收；不运行全池GC/vacuum。 |
| 预览后正文、源文件、引用变更，任务活动、目录歧义、token过期/重复 | 无删除、409，重新预览。 |
| 进程/文件系统异常 | 正常异常回滚短SQL事务和暂存文件位置；不会覆盖外部新增文件。极端进程中断留仅有明确路径的隐藏暂存日志，由列表 `pending_cleanup` 提示，禁止自动清理。 |

## 2. 接口与存储

文件路径与 API：

- `reader_app/routes.py:ReaderRequest._route` 独立 `GET /api/library/books/{work_id}/historical-audio/scopes` 返回旧 scope_id、旧 book_id/book_md5、variant/voice、块/章节/物理字节、可预览原因和中断暂存。
- `GET .../historical-audio/preview?scope_id=...` 是本机只读预览。返回 `token,expires_at`（Unix秒），`asset_refs,unique_assets,shared_assets,reclaimable_assets,reclaimable_packs,reclaimable_blob_bytes,physical_files,physical_bytes,manifest_files,metadata_bytes,residual_only`。另有 `geometry_proof`（full_history / indexed_partial / residual_index）和 `partial_geometry`；部分旧范围只证明被索引的落盘块可独立清理，不授予历史全文播放资格。它不是当前章节覆盖数据或历史音频缓存身份。
- `POST .../historical-audio/delete` 要求本机回环/同源、application/json，body `{scope_id,token,confirm:true}`。返回 `released_refs,reclaimed_assets,reclaimed_packs,reclaimed_blob_bytes,preserved_shared_assets,removed_files,removed_bytes,cleanup_pending,cleanup_errors`。拒绝旧 token、错误书目、无确认或无法验证的状态。
- `reader_app/historical_audio_cleanup.py:listing/_proof/_db_report/Gateway.preview/Gateway.delete/_execute`：以 `historical_audio._candidates` 的稳定工作+精确旧范围身份作为范围入口，复用 `local_pool_migration._chapter_plan/_groups` 核验旧分句与元数据。精确scope stamp包含当前revision/ID/MD5、旧路径/ID/voice、文件SHA+属性、完整目标SQL引用和仍在使用或可能回收的资产/pack关系。SQL 使用有界目标 owner/asset/pack 临时表、索引驱动查询，不全池扫波形、未请求的文件或 Blob。
- `data/reader/readaloud/<书>.readaloud[/voices/<音色>]/index.json` 与索引声明的物理音频/清单是唯一候选。根目录即使同时存在 `voices/<新版>`，也绝对不递归删目录。共享语料池SQLite中仅访问确切 owner/generation；未授权的孤立可回收资产也不被全池GC处理。

压缩 BLOB 的逻辑回收字节不等于即时磁盘文件缩小：SQLite可能保留可重用的空页，其他读任务可能阻止WAL checkpoint。严禁宣称回收整个共享BLOB中所有仍被引用的资产字节。Update 后未映射到新版的历史独占句将在用户明确确认删除时丢弃。

## 3. 已验证结果（实际本地只读与隔离真实操作）

- Mac 真实《大主宰_SHORT》旧根范围：旧 book_id `bk_2c30d90dd291c`，旧 MD5 `086c5f5238f731dcf7113f9af10afd42`；当前 book_id `bk_9fcdaab650e16977eaad89917f66d6df`，MD5 `b18d56bd7782d488f5755bd065622597`。旧范围1章7虚拟清单/无实体音频；仅旧 index 和7虚拟清单共92,703字节。70条旧资产引用为70独立资产；62个还被当前派生版本引用，8个旧独占，8个独占压缩包合计440,383字节。真实新版只读预览0.104秒；当前62个句子索引与其资产引用未改。预计旧范围删除后释放70旧位置引用、收回8个旧独占pack并保留62共享资产；不是已执行结果。
- `python -B -m unittest tests.test_historical_audio_cleanup -v`：9项隔离真实HTTP通过（6.372秒），含Update前实体源、Update后新旧共用资产，新版HTTP播放、仅残留索引、丢失文件但仍有DB owner阻断、活动任务阻断、目录共享歧义、文件变化和新增外部引用阻断、模拟暂存中途失败文件/SQL回滚。 
- `python -B -m unittest tests.test_historical_audio_cleanup tests.test_local_reader_migration tests.test_historical_readaloud tests.test_asset_pool tests.test_migration_codec_batch -q`：28项全部通过，17.730秒。所有实际删除/编码使用系统临时数据目录、随机高端口测试服务。
- 未对用户真实历史语料发出删除、转换、同步或生成请求；服务部署与实际用户确认独立进行。


## 4. Mac 全库只读核验及部分旧范围边界（2026-12-26）

对实际15本书按当前SQL身份核对旧scope，发现5本拥有旧范围、其余10本无旧范围（6本有当前朗读语料、4本未有语料）。对这5个范围均执行了原始文件完整SHA/几何/SQL owner的最终只读预检，总13.008秒，**5/5通过，无阻塞**；未实际删除。

| 书籍 | 旧范围类型/块数 | 可删旧实体字节 | 旧索引及清单字节 | 仅释放旧版引用 | 保留共享资产 | 独占BLOB可回收字节 |
|---|---:|---:|---:|---:|---:|---:|
| 三体 | 实体436块 | 169,097,259 | 4,149,943 | 0 | 0 | 0 |
| 三体2黑暗森林 | 实体899块 | 280,164,245 | 6,618,681 | 0 | 0 | 0 |
| 昆仑 全集 | 实体1974块 | 1,117,186,054 | 36,441,364 | 0 | 0 | 0 |
| 三体3死神永生 | 虚拟852块 | 0 | 9,282,305 | 8341 | 1425 | 199,073,392 |
| 大主宰_SHORT | 虚拟7块 | 0 | 92,703 | 70 | 62 | 440,383 |

所有实际旧范围都具备完整历史几何。另按新增加的显式源版本校验重读4168旧块清单（1.881秒），全部来源声明相容；不是全库删除。

对于未来的部分下载：旧索引声明本身、明确的稀疏句/章位置或不完整标志、完整现代来源证明可允许独立验证后删除已索引落盘块。若旧章/整书不一致却没有任何可靠不完整/来源证明，或清单明确声明归属当前/别的book_id/章MD5，仍拒绝。旧播放完整几何证明独立，不得根据 indexed_partial 播放错误章节。

追加测试命令 `python -B -m unittest tests.test_historical_audio_cleanup -q`，13项全通过、8.964秒：新增稀疏旧实体及虚拟范围删除（当前共享HTTP播放仍有效）、无来源的损坏旧章MD5拒绝、现代当前/外国来源拒绝。
