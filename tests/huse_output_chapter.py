#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import os
import re


def match_method_n(input_file):
    pattern = re.compile(r'第(?:[一兩二三四五六七八九十零][十百千]?)+章')

    matched_lines = []

    with open(input_file, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.rstrip('\n\r')
            matches = list(pattern.finditer(line))
            for i, m in enumerate(matches):
                start = m.start()
                end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
                seg = line[start:end].rstrip()
                matched_lines.append(seg)
    return matched_lines

def match_method_1(input_file):
    pattern = re.compile(r'第(?:[一兩二三四五六七八九十零][十百千]?)+章')

    matched_lines = []

    # 一行一行读
    with open(input_file, 'r', encoding='utf-8') as f:
        for line in f:
            if pattern.search(line):
                matched_lines.append(line.rstrip('\n\r'))

    return matched_lines

def main():
    if len(sys.argv) > 4:
        print("用法: python script.py <输入文件路径> <(可选参数)截断模式输入任意都是行内截断多个>，参数过多")
        sys.exit(1)
    if len(sys.argv) == 1:
        print("用法: python script.py <输入文件路径> <(可选参数)截断模式输入任意都是行内截断多个>，参数过少")
        sys.exit(1)
    input_file = sys.argv[1]
    oneline_one_chapter = False
    if len(sys.argv) == 2:
        oneline_one_chapter = True

    if not os.path.isfile(input_file):
        print(f"错误: 找不到输入文件 {input_file}")
        sys.exit(1)

    # 输出文件放在输入文件所在目录
    # input_dir = os.path.dirname(os.path.abspath(input_file))

    full_path = os.path.abspath(input_file)
    input_dir = os.path.dirname(full_path)  # 目录
    filename = os.path.basename(full_path)  # 含扩展的完整文件名
    name_no_ext, ext = os.path.splitext(filename)  # 不含扩展名 / 扩展名

    output_path = os.path.join(input_dir, name_no_ext+"_chapter"+ext)

    if oneline_one_chapter:
        matched_lines = match_method_1(input_file)
    else:
        matched_lines = match_method_n(input_file)

    # # 匹配 "第 (数字)(单位? )+ 章"
    # # 数字: 一兩二三四五六七八九十零   单位: 十百千
    # pattern = re.compile(r'第(?:[一兩二三四五六七八九十零][十百千]?)+章')
    #
    # matched_lines = []
    #
    # # 一行一行读
    # with open(input_file, 'r', encoding='utf-8') as f:
    #     for line in f:
    #         if pattern.search(line):
    #             matched_lines.append(line.rstrip('\n\r'))

    # 输出
    with open(output_path, 'w', encoding='utf-8') as f:
        for line in matched_lines:
            f.write(line + '\n')

    print(f"共匹配 {len(matched_lines)} 行")
    print(f"输出文件: {output_path}")


if __name__ == '__main__':
    main()