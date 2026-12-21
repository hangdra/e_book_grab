"""novel-tts: 本地中文小说朗读服务（音色工坊 + 朗读台）。

设计约束（见 PLAN.md §1.5）：
- 所有可变文件都在项目目录内，默认不写 C 盘；
- 主服务进程不 import torch，重活交给 engines 子进程（当前为 mock）。
"""

__version__ = "0.1.0"
