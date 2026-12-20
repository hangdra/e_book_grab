#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
检查文本文件每行的"文字段落数"是否符合目标数量，并检测章节缺失。
用法: python check_paragraphs.py <文件地址> [目标段落数，默认2]

例如:
  python check_paragraphs.py novel.txt       # 默认目标 2 段
  python check_paragraphs.py novel.txt 3     # 目标 3 段
"""

import sys
import os
import re


# ---- 中文数字 → 整数 ----
def chinese_to_int(s):
    """中文数字转整数，支持到 亿，如 '一千八百七十四' -> 1874"""
    digits = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
              '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
              '壹': 1, '贰': 2, '叁': 3, '肆': 4, '伍': 5,
              '陆': 6, '柒': 7, '捌': 8, '玖': 9}
    units = {'十': 10, '百': 100, '千': 1000, '万': 10000, '亿': 100000000}

    result = 0
    section = 0
    number = 0
    for ch in s:
        if ch in digits:
            number = digits[ch]
        elif ch in units:
            unit = units[ch]
            if unit >= 10000:
                section = (section + number) * unit
                result += section
                section = 0
                number = 0
            else:
                if number == 0:
                    number = 1
                section += number * unit
                number = 0
        else:
            return None
    return result + section + number


# ---- 整数 → 中文数字（用于输出缺失章节） ----
def int_to_chinese(num):
    """整数转中文数字，支持到 万，如 1874 -> '一千八百七十四'"""
    if num == 0:
        return '零'
    digits = '零一二三四五六七八九'
    units = ['', '十', '百', '千']

    def four_digit(n):
        s = ''
        zero_flag = False
        for i, ch in enumerate(str(n).zfill(4)):
            d = int(ch)
            pos = 3 - i
            if d == 0:
                zero_flag = True
            else:
                if zero_flag and s:
                    s += '零'
                zero_flag = False
                s += digits[d] + units[pos]
        if s.startswith('一十'):
            s = s[1:]
        return s

    if num < 10000:
        return four_digit(num)
    high = num // 10000
    low = num % 10000
    result = four_digit(high) + '万'
    if low > 0:
        result += ('零' if low < 1000 else '') + four_digit(low)
    return result


def main():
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

    root, ext = os.path.splitext(file_path)
    output_path = root + "_error" + ext

    split_pattern = re.compile(r'[ \t\u3000]+')
    # 匹配行首的"第XXX章"，捕获章节号部分
    chapter_pattern = re.compile(
        r'^\s*第([零〇一二两三四五六七八九十百千万亿'
        r'壹贰叁肆伍陆柒捌玖]+)章'
    )

    errors = []        # [(行号, 实际段落数, 原始行), ...]
    chapters = []      # [(行号, 章节号, 原始行), ...]
    total_lines = 0

    with open(file_path, 'r', encoding='utf-8') as f:
        for lineno, line in enumerate(f, 1):
            content = line.rstrip('\r\n')
            total_lines = lineno

            if content.strip() == '':
                continue

            # 段落数检查（原有逻辑）
            parts = [p for p in split_pattern.split(content) if p]
            if len(parts) != target:
                errors.append((lineno, len(parts), content))

            # 章节标题行检查
            m = chapter_pattern.match(content)
            if m:
                num = chinese_to_int(m.group(1))
                if num is not None:
                    chapters.append((lineno, num, content))

    # ---- 章节缺失 / 重复分析 ----
    missing = []
    duplicates = []
    if chapters:
        seen = {}
        for lineno, num, _ in chapters:
            seen.setdefault(num, []).append(lineno)
        for num, linelist in seen.items():
            if len(linelist) > 1:
                duplicates.append((num, linelist))
        duplicates.sort()

        existing = set(seen.keys())
        min_num = min(existing)
        max_num = max(existing)
        for i in range(min_num, max_num + 1):
            if i not in existing:
                missing.append(i)

    # ---- 写出错误报告 ----
    with open(output_path, 'w', encoding='utf-8') as f:
        # 段落错误
        for lineno, count, content in errors:
            f.write(f"第{lineno}行 段落数={count} (应为{target}): {content}\n")

        # 缺失章节
        if missing:
            f.write(f"\n=== 缺失章节 ({len(missing)}个) ===\n")
            for num in missing:
                f.write(f"第{int_to_chinese(num)}章\n")

        # 重复章节
        if duplicates:
            f.write(f"\n=== 重复章节 ({len(duplicates)}个) ===\n")
            for num, linelist in duplicates:
                f.write(
                    f"第{int_to_chinese(num)}章 出现在行: "
                    f"{', '.join(map(str, linelist))}\n"
                )

    # ---- 终端提示 ----
    print(f"文件: {file_path}")
    print(f"目标段落数: {target}")
    print(f"总行数: {total_lines}")
    print(f"段落不符合的行数: {len(errors)}")
    print(f"章节总数: {len(chapters)}")
    if missing:
        print(f"缺失章节数: {len(missing)} -> 第{int_to_chinese(missing[0])}章"
              f" ~ 第{int_to_chinese(missing[-1])}章")
    if duplicates:
        print(f"重复章节数: {len(duplicates)}")
    print(f"错误报告已写入: {output_path}")


if __name__ == '__main__':
    main()