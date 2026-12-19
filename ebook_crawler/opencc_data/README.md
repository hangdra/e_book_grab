# OpenCC 繁简转换词典

本目录的词典来自 [OpenCC](https://github.com/BYVoid/OpenCC)，用于
`ebook_crawler/t2s_converter.py` 的离线繁体 → 简体转换。数据版本为
**opencc-data 1.4.2**（2026-12-19 从 jsDelivr 的
`opencc-data@1.4.2` npm 包获取），沿用 OpenCC 的 **Apache License 2.0**，
许可全文见同目录的 [LICENSE](LICENSE)。

采用 OpenCC `tw2sp`（台湾正体 → 大陆简体词组）的转换流程和以下词典：

- `CJK_Compatibility_Ideographs.txt`：CJK 兼容表意文字规范化
- `TSPhrases.txt`：分词，以及标准繁体的词组级转换/消歧
- `TWPhrasesRev.txt`、`TWVariantsRevPhrases.txt`、`TWVariantsRev.txt`：
  台湾用语 / 异体字 → OpenCC 标准繁体
- `TSCharactersExt.txt`、`TSCharacters.txt`：逐字转换
  （`TSCharactersExt.txt` 是少见的扩展区简体字，常见字体可能缺字）

词典文件保留 OpenCC 原始的文件头注释。上游项目作者与贡献者信息见
<https://github.com/BYVoid/OpenCC>。
