#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
检查文本文件每行的"文字段落数"是否符合目标数量。
用法: python check_paragraphs.py <文件地址> [目标段落数，默认2]

例如:
  python check_paragraphs.py novel.txt       # 默认目标 2 段
  python check_paragraphs.py novel.txt 3     # 目标 3 段
"""

import sys
import os
import re


def main():
    # ---- 参数解析 ----
    if len(sys.argv) < 2:
        print("用法: python check_paragraphs.py <文件地址> [目标段落数，默认2]")
        sys.exit(1)

    file_path = sys.argv[1]
    if not os.path.isfile(file_path):
        print(f"错误: 文件不存在 -> {file_path}")
        sys.exit(1)

    try:
        target = int(sys.argv[2]) if len(sys.argv) >= 3 else 2
    except ValueError:
        print("错误: 目标段落数必须是整数")
        sys.exit(1)

    # ---- 输出文件路径: 原文件旁, 文件名加 _error, 扩展名不变 ----
    root, ext = os.path.splitext(file_path)
    output_path = root + "_error" + ext

    # ---- 分隔符: 半角空格、制表符、全角空格 (\u3000) ----
    split_pattern = re.compile(r'[ \t\u3000]+')

    errors = []          # [(行号, 实际段落数, 原始行), ...]
    total_lines = 0

    # ---- 逐行读取 ----
    with open(file_path, 'r', encoding='utf-8') as f:
        for lineno, line in enumerate(f, 1):
            content = line.rstrip('\r\n')
            total_lines = lineno

            # 空行(含只有空白字符的行)跳过，不算"文字段落"
            if content.strip() == '':
                continue

            # 按多种空白分隔符切分，过滤掉空串
            parts = [p for p in split_pattern.split(content) if p]

            if len(parts) != target:
                errors.append((lineno, len(parts), content))

    # ---- 写出错误报告 ----
    with open(output_path, 'w', encoding='utf-8') as f:
        for lineno, count, content in errors:
            f.write(f"第{lineno}行 段落数={count} (应为{target}): {content}\n")

    # ---- 终端提示 ----
    print(f"文件: {file_path}")
    print(f"目标段落数: {target}")
    print(f"总行数: {total_lines}")
    print(f"不符合的行数: {len(errors)}")
    print(f"错误报告已写入: {output_path}")


if __name__ == '__main__':
    main()