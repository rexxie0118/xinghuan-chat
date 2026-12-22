# -*- coding: utf-8 -*-
"""中文 KB 检索评测 v1。

TODO (eval gaps, see docs/backlog/task-evals-gaps.md):
  - scoring is keyword substring matching, not semantic judgement;
  - only 10 cases, no “should abstain” negative cases, and department
    isolation noise is mixed with real routing failures;
  - SQLite only, so the PostgreSQL path has no comparison baseline.
"""

EVAL_CASES = [
    {"id": "cn-001", "query": "年假有多少天", "expect_any": ["年假", "带薪休假"], "doc_hint": "年假"},
    {"id": "cn-002", "query": "年假申请流程怎么走", "expect_any": ["申请", "审批"], "doc_hint": "年假"},
    {"id": "cn-003", "query": "报销需要什么发票", "expect_any": ["发票", "报销"], "doc_hint": "报销"},
    {"id": "cn-004", "query": "报销流程的时限是多久", "expect_any": ["时限", "工作日"], "doc_hint": "报销"},
    {"id": "cn-005", "query": "迟到如何处理考勤", "expect_any": ["迟到", "考勤"], "doc_hint": "考勤"},
    {"id": "cn-006", "query": "入职需要准备哪些材料", "expect_any": ["入职", "材料"], "doc_hint": "入职"},
    {"id": "cn-007", "query": "会议室怎么预定", "expect_any": ["会议室", "预定"], "doc_hint": "会议室"},
    {"id": "cn-008", "query": "远程办公有什么规定", "expect_any": ["远程办公", "远程"], "doc_hint": "远程办公"},
    {"id": "cn-009", "query": "转正条件是什么", "expect_any": ["转正", "试用期"], "doc_hint": "转正"},
    {"id": "cn-010", "query": "加班调休如何计算", "expect_any": ["加班", "调休"], "doc_hint": "加班"},
]


def evaluate(retriever, top_k=6):
    cases = []
    total_rr = 0.0
    hit_count = 0
    for case in EVAL_CASES:
        hits = retriever(case["query"], top_k=top_k) or []
        hit = False
        rank = 0
        for i, h in enumerate(hits[:top_k]):
            text = (h.get("doc_title", "") or "") + (h.get("text", "") or "")
            if any(kw in text for kw in case["expect_any"]):
                hit = True
                rank = i + 1
                break
        if hit:
            hit_count += 1
            total_rr += 1.0 / rank
        cases.append({"id": case["id"], "query": case["query"], "hit": hit, "rank": rank})
    n = len(EVAL_CASES)
    if n == 0:
        hit_rate = 0.0
        mrr = 0.0
    else:
        hit_rate = round(hit_count / n, 4)
        mrr = round(total_rr / n, 4)
    return {"cases": cases, "hit_rate": hit_rate, "mrr": mrr}
