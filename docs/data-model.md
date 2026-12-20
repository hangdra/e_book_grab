# 电子书数据结构（已实施）

2026-12-20 已把旧 `chapters` 表的「卷 / 章混排、卷也占 idx」结构迁到分表结构。
迁移在 `Database._initialize()` 里自动执行一次，已有 `seq` 列就跳过。

## 表结构

```sql
-- 电子书（保留状态、文件、翻译等元数据）
CREATE TABLE books (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL,
    directory_url TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    serial_status TEXT NOT NULL DEFAULT 'unknown',
    total_chapters INTEGER NOT NULL DEFAULT 0,   -- 缓存：真正的章节数，不含卷
    crawled_chapters INTEGER NOT NULL DEFAULT 0, -- 缓存：chapter_contents 有行的章节数
    word_count INTEGER NOT NULL DEFAULT 0,       -- 缓存：章字数之和
    original_file TEXT,
    simplified_file TEXT,
    simplified_status TEXT NOT NULL DEFAULT 'none',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

-- 卷：一本书可以没有卷（volumes 里没有行）。seq 是卷的顺序。
CREATE TABLE volumes (
    id INTEGER PRIMARY KEY,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    legacy_idx INTEGER NOT NULL,   -- 旧目录位置，兼容旧 API，不再当页面的「序号」
    seq INTEGER NOT NULL,          -- 第几卷，从 1 开始
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    crawled_at TEXT,
    title_updated_at TEXT,         -- 卷名最后更新时间（真的改了卷名才更新）
    UNIQUE (book_id, legacy_idx),
    UNIQUE (book_id, seq)
);

-- 章：seq 是真正的章节序号 1..N，卷不占号。
CREATE TABLE chapters (
    id INTEGER PRIMARY KEY,        -- 稳定标识；关键词、正文都关联它
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    legacy_idx INTEGER NOT NULL,   -- 旧 flat 列表的 idx，API 兼容
    seq INTEGER NOT NULL,          -- 第几章，从 1 开始
    volume_id INTEGER REFERENCES volumes(id) ON DELETE SET NULL, -- NULL = 无卷
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    word_count INTEGER NOT NULL DEFAULT 0,
    crawled_at TEXT,
    volume_title_override TEXT,    -- 无卷书给单章手填卷名的兼容字段
    simplified_title TEXT,         -- 转换接口给出的简体章节标题（简体下载用）
    title_updated_at TEXT,         -- 章节名最后更新时间（真的改了章节名才更新）
    content_updated_at TEXT,       -- 正文最后更新时间（真的改了正文才更新）
    UNIQUE (book_id, legacy_idx),
    UNIQUE (book_id, seq),
    UNIQUE (book_id, url)
);

-- 正文单独一张表；章节目录和计数不碰正文。
CREATE TABLE chapter_contents (
    chapter_id INTEGER PRIMARY KEY REFERENCES chapters(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    simplified TEXT,          -- 这一章的简体正文；NULL = 没转换或原文就是简体
    simplified_at TEXT
);

-- 简体转换断点（已转换的半成品正文、进度、接口统计）；不再写临时 TXT
CREATE TABLE simplified_checkpoints (
    book_id TEXT PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    source_digest TEXT NOT NULL,
    source_chars INTEGER NOT NULL,
    segment_count INTEGER NOT NULL,
    next_segment INTEGER NOT NULL,
    converted_chars INTEGER NOT NULL,
    provider_chars TEXT NOT NULL DEFAULT '{}',
    partial_text TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

-- 关键词应用改用稳定的 chapter_id，不再依赖会重排的 idx。
CREATE TABLE chapter_keyword_applications (
    chapter_id INTEGER PRIMARY KEY REFERENCES chapters(id) ON DELETE CASCADE,
    applied_at TEXT NOT NULL
);

-- 正文脚本在每一章上的最后执行时间。chapter_id 关联 chapters.id；
-- 和 chapters.content_updated_at 比较：last_run_at > content_updated_at
-- 就表示这一章在上次执行之后没改过，这个脚本可以跳过。
CREATE TABLE chapter_content_script_runs (
    chapter_id INTEGER NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    script_name TEXT NOT NULL,
    last_run_at TEXT NOT NULL,
    PRIMARY KEY (chapter_id, script_name)
);

-- 卷章标题脚本一次处理整本书的全部卷 / 章标题，所以最后执行时间按书记录。
-- 和本书最新的 chapters.title_updated_at / volumes.title_updated_at 比较：
-- last_run_at 更大就跳过这个标题脚本。
CREATE TABLE book_title_script_runs (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    script_name TEXT NOT NULL,
    last_run_at TEXT NOT NULL,
    PRIMARY KEY (book_id, script_name)
);

CREATE VIEW book_stats AS
SELECT b.id AS book_id,
       COUNT(c.id) AS total_chapters,
       COUNT(cc.chapter_id) AS crawled_chapters,
       COALESCE(SUM(c.word_count), 0) AS word_count
  FROM books b
  LEFT JOIN chapters c ON c.book_id = b.id
  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
 GROUP BY b.id;
```

## 规则

1. `chapters.seq` 连续 1..N，按全书章节顺序排列；卷只通过
   `chapters.volume_id` 分组，不写入 `seq`。页面的「序号」取 `seq`。
   卷表没有正文外键，也不存正文；只有 `chapters.id → chapter_contents.chapter_id`
   这一条正文关联。
2. `legacy_idx` 保留旧目录位置给现有 API 路径使用（例如
   `/chapters/<idx>`），是兼容 ID，不是章节序号。新旧表不再有 `kind` 列。
3. 「有没有正文」看 `chapter_contents` 有没有对应行；`crawled_at` 是最后
   保存时间，`word_count` 是去空白后的缓存值；不合规分类查询时按阈值算。
4. `books.total_chapters / crawled_chapters / word_count` 是缓存值，统一由
   `Database._refresh_book_counts()` 按 chapters + chapter_contents 重算；
   卷不算章。`book_stats` 视图给出同样的推导值。
5. 简体正文按章存在 `chapter_contents.simplified`，繁体章节标题对应的简体
   标题存在 `chapters.simplified_title`。转换完成后写入数据库；旧版只有
   整本简体 TXT 的书，服务启动时从文件切分回填一次（仅迁移用）。阅读、
   搜索、原文 / 简体下载都直接使用数据库里的章节信息组装，不再读写整本
   TXT 文件。
   如果 `books.original_simplified = 1`（原文本身就是简体），不在数据库里
   再存一份 `simplified`，简体阅读直接走原文。
6. 写入解析结果仍可传旧的扁平列表（`idx`/`index`、`kind=volume|chapter`），
    `_insert_catalog_rows()` 负责拆进 volumes / chapters / chapter_contents。
7. 电子书一旦解析完成（远端抓取或本地上传 TXT）并写入数据库，后续的
   章节阅读、修改、清洗、关键词过滤、简体转换（含断点）、下载都只操作
   数据库；`original_file` / `simplified_file` 仅保留旧版本遗留的文件路径
   记录，新流程不再写入或读取这些 TXT。
8. 「最后更新时间」分三类分别记录：`chapters.content_updated_at`（正文）、
   `chapters.title_updated_at`（章节名）、`volumes.title_updated_at`（卷名）。
   只有对应的值真的发生变化才写新时间：重复保存相同正文 / 标题、执行一个
   没改内容的脚本、简体转换等派生字段的变化都不算更新。
9. 预处理脚本的「最后执行时间」也存在数据库里，和章节之间是外键关系：
   - 正文脚本按 (chapter_id, script_name) 存在 `chapter_content_script_runs`。
     对每一章：`last_run_at > chapters.content_updated_at` 就跳过这一章的
     这个脚本；没有记录或者更新时间更晚才执行。
   - 卷章标题脚本按 (book_id, script_name) 存在 `book_title_script_runs`。
     脚本一次处理整本书的标题列表，所以拿它和这本书最新的
     `chapters.title_updated_at` / `volumes.title_updated_at` 比较。
   - 脚本真的执行了（哪怕内容没变）都会写 `last_run_at`；被跳过的不会。
     执行脚本本身不会无条件改 `*_updated_at`，只有它真的改了内容才更新。
   - 同一次清洗里执行过的多个脚本，在这一轮（这一章 / 这本书）跑完后
     统一记同一个结束时间，避免后面的脚本改了内容让前面的脚本下一轮
     又被重新执行。
   - 这些时间用微秒级的 UTC 时间（`now_utc_precise()`），保证「执行完之后」
     的时间严格大于脚本执行中改出来的更新时间。
10. 预处理清洗用 `replace_chapters()` 重建行时会沿用传进来的章节 `id`，
    并把 `chapter_content_script_runs` 的执行记录按 `chapter_id` 接回去；
    否则整表删除的级联会把执行记录一起删掉、导致每次都重复执行。新插入的
    行没有旧 `id`，会分配新 id（也就没有旧的执行记录，下次需要执行）。
11. 预处理脚本的新协议直接按数据库结构传数据：
    `get_target()` 返回字段列表（`title_level_1` 卷标题 / `title_level_2`
    章标题 / `content` 正文行数组），`do_clean(lines)` 收到只含点名字段的
    dict 列表。只清洗卷时一卷一条；其余（任何包含章标题或正文的组合）是
    一章一条，卷标题为这一卷的每一章重复一次，章节与正文 1:1。`do_clean`
    必须返回同样数量的数据（不能增删行 / 换顺序），返回结果按位置写回
    对应的卷 / 章；同卷多章返回的 `title_level_1` 必须一致。旧的
    `get_target()` 返回字符串的扁平协议仍然兼容（拆 / 删标题这类结构变化
    用旧协议，在拆章前的文本上执行）。
12. 手动插入 / 删除章节会改变目录顺序：删除一章会真正 DELETE chapters 行
    （chapter_contents、keyword 应用和脚本执行记录随外键级联删除），并按
    目录顺序重排 legacy_idx / seq。所有章节后的「正文脚本执行记录」
    （chapter_content_script_runs）从被删位置 / 第一条新插入章节开始清空；
    `book_title_script_runs` 是整本书级别的，直接全部清空。这样
    renumber_chapters 这类和后面章节编号有关的脚本下次清洗会重新执行。
    「失败章节 / 不合规章节 / 已下载章节」三个列表的删除按钮都用这一条
    路径（失败章节没有正文，删除时同样删除章节记录）。

## 迁移时做了什么

- 旧 `kind='volume'` → `volumes`，按出现顺序编 `volumes.seq`，保留旧
  `idx` 为 `legacy_idx`、标题、url、crawled_at。
- 旧 `kind='chapter'` → `chapters`，按顺序编 `seq`（1..N），归到前面最近
  的卷（`volume_id`），保留旧 `idx` 为 `legacy_idx`。
- `content IS NOT NULL` 的章节正文搬到 `chapter_contents`；卷的 `content`
  不进入正文表。
- 旧 `chapter_keyword_applications(book_id, idx)` 通过旧 idx → 新
  `chapter_id` 的映射搬过来，改成 `chapter_id` 主键。
- 重算 `books` 的章节计数（卷不算章）；书卡片和章节管理里的总数一致。
- 旧版已有整本简体 TXT 的书在服务启动时逐章回填 `chapter_contents.simplified`；
  原文已是简体的书不回填，不存两份。
- 迁移在事务里，临时副本上实测：4 本书、6,983 章、375 条卷、6,983 条正文、
  2,871 条关键词记录；`PRAGMA foreign_key_check` 为空；重复运行不重复迁移。

## 打开一章的耗时（2026-12-20 实测）

- 打开章节管理弹窗：一次 `GET /api/books/<id>/chapters` 拉全书目录元数据
  （约 0.96MB JSON），**不是每翻一章重新拉合同**；热请求约 15–90ms。
- 点「阅读」：`GET /api/books/<id>/chapters/<idx>` 只返回这一章；包含原文、
  有简体版时的简体正文、前后章引用。热请求约 6–22ms。
- 首次打开慢的根因是简体 TXT 切分：有卷时把卷标题数误算成章节数，回退到
  逐行规范化整本 20MB+ TXT（首次 0.5–1.6 秒）。修好顶头标题计数和正文边界
  后，临时副本首开 85–156ms，之后 6–22ms。
