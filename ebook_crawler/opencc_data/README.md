# OpenCC 繁简转换词典

本目录的词典来自 [OpenCC](https://github.com/BYVoid/OpenCC)，用于
`ebook_crawler/t2s_converter.py` 的离线繁体 → 简体转换。数据版本为
**opencc-data 1.4.2**（2026-12-19 从 jsDelivr 的
`opencc-data@1.4.2` npm 包获取），沿用 OpenCC 的 **Apache License 2.0**，
许可全文见同目录的 [LICENSE](LICENSE)。

## 转换流程与分支

```mermaid
flowchart TD
    A["输入文本"] --> B{"为空？"}
    B -- "是" --> C["原样返回"]
    B -- "否" --> D["CJK 兼容字规范化"]
    D --> E["TSPhrases 最大正向匹配分词"]
    E --> F["TW 词典组：按顺序短路匹配最长前缀"]
    F --> G{"命中简体词组？"}
    G -- "是" --> H["优先转换词组"]
    G -- "否" --> I["逐字映射；未命中字保持原状"]
    H --> J["按顺序拼接"]
    I --> J
```

采用 OpenCC `tw2sp`（台湾正体 → 大陆简体词组）的转换流程和以下词典：

- `CJK_Compatibility_Ideographs.txt`：CJK 兼容表意文字规范化
- `TSPhrases.txt`：分词，以及标准繁体的词组级转换/消歧
- `TWPhrasesRev.txt`、`TWVariantsRevPhrases.txt`、`TWVariantsRev.txt`：
  台湾用语 / 异体字 → OpenCC 标准繁体
- `TSCharactersExt.txt`、`TSCharacters.txt`：逐字转换
  （`TSCharactersExt.txt` 是少见的扩展区简体字，常见字体可能缺字）

词典文件保留 OpenCC 原始的文件头注释。上游项目作者与贡献者信息见
<https://github.com/BYVoid/OpenCC>。

## 实现方法与代码定位

以下行号为 2026-12-24 源码快照，开发后以函数名为准。所有实现都在 [../t2s_converter.py](../t2s_converter.py)，不依赖在线转换服务。

| 步骤 | 条件、逻辑与依据 | 代码 |
|---|---|---|
| 词典读取 | 读取UTF-8的键、候选值；空行/注释/无效词条跳过，多候选取第一个 | `_load_dictionary` L47；`TraditionalToSimplifiedConverter.__init__` L173 |
| 前缀匹配 | Trie从当前位置找最长有效词条 | `_build_trie` L68、`_match_trie` L83 |
| 分词 | 词组最大正向匹配，连续未命中文字保留为分段 | `_PrefixSegmentation.split` L143 |
| 台湾用语标准化 | 顺序词典组一旦命中便短路；无命中时原字输出 | `_Group.convert` L115 |
| 简体转换 | 按词组优先；中间未匹配区间逐字映射 | `_convert_ts_segment` L203 |
| 完整离线流程 | 兼容字规范化→分词→TW组→TS转换；空输入原样返回；默认实例加锁惰性初始化 | `TraditionalToSimplifiedConverter.convert` L223、`get_default_converter` L236、`traditional_to_simplified` L245 |

### 判断是否已经是简体

```mermaid
flowchart TD
    A["正文简体检测"] --> B{"为空白？"}
    B -- "是" --> C["判定简体"]
    B -- "否" --> D["超过120000字符取头/中/尾三段；否则用全文"]
    D --> D1["离线转换样本"]
    D1 --> D2{"转换前后相同？"}
    D2 -- "是" --> C
    D2 -- "否" --> E["按汉字计数比较；避免词组长度变化导致错位"]
    E --> E1{"原样本没有汉字？"}
    E1 -- "是" --> C
    E1 -- "否" --> F{"汉字数小于50？"}
    F -- "是" --> G{"存在被改写汉字？"}
    F -- "否" --> H{"被改写比例 >= 1%？"}
    G -- "是" --> I["非简体"]
    G -- "否" --> C
    H -- "是" --> I
    H -- "否" --> C
```

正文检测使用 `_sample_text_for_detection` L258、`is_simplified_text` L281；标题检测 `is_simplified_title` L313 用完整标题转换后比较。检测是启发式判定，不是语言学保证。判定结果不能作为未经用户授权覆盖原书的依据。

## 验证及维护

- `tests/test_t2s_converter.py` 覆盖 OpenCC 对照、词组消歧、台湾用语、兼容字、空/ASCII 和默认字典加载。
- `tests/test_t2s_fallback_file.py` 覆盖项目相关回退路径。测试依照根目录 [AGENTS.md](../../AGENTS.md) 的隔离数据规则。
- 词库升级属于未来独立改动：如升级版本，须保留许可证/上游归属，重新运行对应测试并对具有歧义写法的固定样本检查结果；不能仅替换版本号或假设新版本一致。不要清理、重建原书库或批量改写原文本。
