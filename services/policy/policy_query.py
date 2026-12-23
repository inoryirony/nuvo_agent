#!/usr/bin/env python3
"""公司规章制度查询（只读）。

数据：policy/data/chunks.json（304 条，来自 NK-QG-04 人事 / 07 消防 / 08 行政 三份制度，
2026-11-30 由 E:\\公司制度 的扫描 PDF OCR 后人工校对生成）。
用法：
  python policy_query.py list
  python policy_query.py search "宿舍 罚款" [--limit 8]
  python policy_query.py clause 12
  python policy_query.py doc 行政
输出：Markdown 文本（供机器人直接阅读）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DWS_POLICY_DATA") or (BASE / "data"))
CHUNKS = DATA / "chunks.json"


def load() -> list[dict]:
    with CHUNKS.open(encoding="utf-8") as f:
        return json.load(f)


def clip(text: str, n: int = 260) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def docs_summary(rows: list[dict]) -> str:
    by_doc: dict[str, list[dict]] = {}
    for r in rows:
        by_doc.setdefault(r["doc"], []).append(r)
    lines = [f"共 {len(by_doc)} 份制度、{len(rows)} 条条款："]
    for doc, items in by_doc.items():
        pages = [x["page"] for x in items]
        lines.append(f"- {doc}：{len(items)} 条，第 {min(pages)}–{max(pages)} 页")
    lines.append("")
    lines.append("覆盖范围：人事（NK-QG-04）、消防（07）、行政（08，含公章/钥匙/宿舍/阅览室/活动室/空调/工作服/食堂/财物赔偿/车辆/水电/垃圾分类）。")
    lines.append("未收录：编号 01、02、03、05、06 的制度；年假、调休、病假、加班费、社保、公积金等在现有三份里查不到（不是没搜到）。")
    return "\n".join(lines)


def cmd_list(rows: list[dict]) -> str:
    return docs_summary(rows)


def score(row: dict, terms: list[str]) -> int:
    text = row.get("text") or ""
    path = row.get("path") or ""
    label = row.get("label") or ""
    total = 0
    for t in terms:
        total += min(text.count(t), 6) * 3
        total += path.count(t) * 2
        total += label.count(t) * 1
    return total


def cmd_search(rows: list[dict], q: str, limit: int) -> str:
    terms = [t for t in q.replace("　", " ").split() if t]
    if not terms:
        return "请给出关键词，例如：宿舍 罚款、灭火器、公章。"
    and_hits = [r for r in rows if all(t in (r.get("text") or "") or t in (r.get("path") or "") for t in terms)]
    strict = True
    hits = and_hits
    if not hits:
        strict = False
        hits = [r for r in rows if any(t in (r.get("text") or "") or t in (r.get("path") or "") for t in terms)]
    hits.sort(key=lambda r: (-score(r, terms), r["doc"], r["page"]))
    if not hits:
        return (f"没有找到与「{q}」相关的条款。\n" + docs_summary(rows) +
                "\n提示：换同义词再试（如 罚金/处罚、宿舍/寝室），或告诉我具体场景，我按现有条款解释。")
    out = []
    if not strict:
        out.append(f"没有同时包含全部关键词的条款，以下是部分命中的 {min(limit, len(hits))} 条：")
    else:
        out.append(f"命中 {len(hits)} 条，列前 {min(limit, len(hits))} 条：")
    for i, r in enumerate(hits[:limit], 1):
        out.append(f"{i}. 【{r['doc']}】第 {r['page']} 页 · {r['label']}（{r['path']}）")
        out.append(f"   {clip(r['text'])}")
    out.append("")
    out.append("引用时请写清「制度名 + 页码 + 条款号」。OCR 文本个别字可能有误，正式发文/审计请按页码回原件核对。")
    return "\n".join(out)


def cmd_clause(rows: list[dict], cid: int) -> str:
    row = next((r for r in rows if int(r["id"]) == cid), None)
    if not row:
        return f"没有编号为 {cid} 的条款（有效范围 1–{max(int(r['id']) for r in rows)}）。"
    same = [r for r in rows if r["doc"] == row["doc"]]
    idx = next((i for i, r in enumerate(same) if int(r["id"]) == cid), None)
    out = [f"【{row['doc']}】第 {row['page']} 页 · {row['label']}", f"路径：{row['path']}", "", row["text"].strip()]
    if idx is not None:
        if idx > 0:
            out += ["", f"上一条：{same[idx-1]['label']}（{clip(same[idx-1]['text'], 120)}）"]
        if idx + 1 < len(same):
            out += ["", f"下一条：{same[idx+1]['label']}（{clip(same[idx+1]['text'], 120)}）"]
    out += ["", "正式引用请按页码回原件核对（OCR 可能有错字）。"]
    return "\n".join(out)


def cmd_doc(rows: list[dict], name: str) -> str:
    if not name:
        return docs_summary(rows)
    hits = [r for r in rows if name in r["doc"]]
    if not hits:
        return f"没有名称包含「{name}」的制度。" + "\n" + docs_summary(rows)
    doc = hits[0]["doc"]
    items = [r for r in rows if r["doc"] == doc]
    chapters: dict[str, int] = {}
    for r in items:
        top = r["path"].split(" / ")[0]
        chapters[top] = chapters.get(top, 0) + 1
    lines = [f"{doc}：{len(items)} 条，第 {min(r['page'] for r in items)}–{max(r['page'] for r in items)} 页", ""]
    for c, n in chapters.items():
        lines.append(f"- {c}（{n} 条）")
    lines.append("")
    lines.append("要某一条的全文，用 clause 加条款编号；要查具体关键词，用 search。")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not CHUNKS.exists():
        print(f"制度库文件不存在：{CHUNKS}")
        return 2
    rows = load()
    if not argv:
        print(docs_summary(rows))
        return 0
    action = argv[0]
    args = argv[1:]
    limit = 8
    if "--limit" in args:
        i = args.index("--limit")
        try:
            limit = int(args[i + 1])
        except (IndexError, ValueError):
            pass
        args = args[:i] + args[i + 2:]
    q = " ".join(args).strip()
    if action == "list":
        print(docs_summary(rows))
    elif action == "search":
        print(cmd_search(rows, q, limit))
    elif action == "clause":
        try:
            print(cmd_clause(rows, int(q.split()[0])))
        except (ValueError, IndexError):
            print("用法：clause 12")
    elif action == "doc":
        print(cmd_doc(rows, q))
    else:
        print("未知动作。可用：list / search / clause / doc")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
