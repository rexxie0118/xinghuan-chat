#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LLM WIKI 摄入校验器

用法:
    python3 ingest_validator.py <schema.yaml> <目标.md> [--check-naming]

校验规则（与 schema.yaml validation 一致）:
  1. 必须有 title 字段
  2. 必须有 date 字段，格式 YYYY-MM-DD
  3. tags 至少 1 个；每个 tag 形如 "维度/值"，值在 schema tag_system 枚举内
  4. 文件必须落在对应模块目录
  5. 文件名符合命名 pattern（--check-naming 时检查）

退出码: 0=通过, 1=校验失败, 2=运行错误
"""
import argparse
import os
import re
import sys

try:
    import yaml
except ImportError:
    sys.exit("[错误] 缺少 PyYAML，请先安装: pip install pyyaml")


def load_schema(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def parse_frontmatter(md_path):
    with open(md_path, encoding="utf-8") as f:
        text = f.read()
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return None, text
    fm = yaml.safe_load(m.group(1))
    return (fm or {}), text[m.end():]


def validate(schema, md_path, check_naming, root_dir):
    errors = []
    fm, body = parse_frontmatter(md_path)
    if fm is None:
        return False, ["缺少 frontmatter（--- 块）"]

    fields = {f["name"]: f for f in schema["frontmatter"]["fields"]}

    # 1. title
    if fields["title"]["required"] and not fm.get("title"):
        errors.append("缺少必填字段: title")
    # 2. date
    date_val = fm.get("date")
    if fields["date"]["required"]:
        if not date_val:
            errors.append("缺少必填字段: date")
        elif not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date_val)):
            errors.append(f"date 格式错误: {date_val}（应为 YYYY-MM-DD）")
    # 3. tags
    tags = fm.get("tags") or []
    if fields["tags"]["required"] and not tags:
        errors.append("缺少必填字段: tags")
    allowed = schema["tag_system"]
    for t in tags:
        dim, _, val = str(t).partition("/")
        if dim not in allowed:
            errors.append(f"非法标签维度: {t}")
        elif val not in allowed[dim]:
            errors.append(f"非法标签值（不在枚举内）: {t}")
    # 4. 目录归属（模块目录相对知识库根目录 root_dir 解析）
    abs_path = os.path.abspath(md_path)
    mod_dirs = [os.path.abspath(os.path.join(root_dir, m["dir"])) for m in schema["modules"]]
    if not any(d in abs_path for d in mod_dirs):
        rel_dirs = ", ".join(m["dir"] for m in schema["modules"])
        errors.append(f"文件不在任何模块目录下（模块: {rel_dirs}）")
    # 5. 命名
    if check_naming:
        fname = os.path.basename(md_path)
        if not re.match(r"^\d{2}-.+\.md$", fname):
            errors.append(f"命名不符合 pattern（{schema['naming']['pattern']}）: {fname}")

    return (len(errors) == 0), errors


def main():
    ap = argparse.ArgumentParser(description="LLM WIKI 摄入校验器")
    ap.add_argument("schema", help="schema.yaml 路径")
    ap.add_argument("md_file", help="待校验的 .md 文件")
    ap.add_argument("--check-naming", action="store_true", help="同时校验文件名命名")
    ap.add_argument("--root", default=None, help="知识库根目录（默认 schema 所在目录的上级）")
    args = ap.parse_args()

    try:
        schema = load_schema(args.schema)
        root_dir = args.root or os.path.dirname(os.path.dirname(os.path.abspath(args.schema)))
        ok, errors = validate(schema, args.md_file, args.check_naming, root_dir)
    except FileNotFoundError as e:
        print(f"[错误] 文件不存在: {e}")
        sys.exit(2)
    except Exception as e:
        print(f"[错误] 运行异常: {e}")
        sys.exit(2)

    if ok:
        print(f"✅ 校验通过: {args.md_file}")
        sys.exit(0)
    else:
        print(f"❌ 校验失败: {args.md_file}")
        for e in errors:
            print("   -", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
