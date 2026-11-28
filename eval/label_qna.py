"""qna_pool.csv -> qna_pool_labeled.csv (원본은 덮어쓰지 않는다).

추가 컬럼:
- type:   keit=procedural, casebook=judgment
- label:  casebook만. short_answer를 규칙으로 가능/불가/조건부/안내/범위밖에 매핑, 규칙이 못 정하면 "?"
          keit는 판정형이 아니라 빈칸.
- status: 기본 active. 아래 STATUS_OVERRIDE만 예외 (사람이 지정).
"""
import collections
import csv
import re
import sys
from pathlib import Path

SRC = Path("manual/QnA/qna_pool.csv")
OUT = Path("manual/QnA/qna_pool_labeled.csv")
OUT_LABELS = Path("eval/labels_qna.csv")
STATUS_OVERRIDE = {"keit099": "deprecated", "keit124": "stale_check", "keit127": "stale_check"}
# 규칙보다 우선하는 수동 판정: qid -> (label, status|None, note). 적용된 행은 note가 manual로 시작한다.
LABEL_OVERRIDE = {
    **{q: ("안내", None, "manual") for q in ("cb015", "cb029", "cb032", "cb038", "cb058", "cb068", "cb075", "cb082")},
    "cb043": ("가능", None, "manual as_of=2026-05-06"),
    **{q: ("조건부", None, "manual") for q in ("cb044", "cb051", "cb054", "cb081")},
    **{q: ("조건부", None, "manual") for q in ("cb027", "cb062")},
    "cb083": ("가능", None, "manual double_question"),
    **{q: ("불가", None, "manual") for q in ("cb026", "cb089")},
    **{q: ("", "excluded", "manual") for q in ("cb034", "cb059")},
}
ASKS = re.compile(r"가능|할 수 있|되나요|되는지")  # 가부를 묻는 질문 — 안내 라벨과 어긋나는지 점검용
TYPE = {"keit_faq": "procedural", "krf_casebook_2026": "judgment"}

# 조건/단서가 붙은 가능 — "가능합니다"가 있어도 단순 가능이 아니다
COND = re.compile(r"조건부|가능합니다\.\s*단|경우|있다면|있으면|한하여|에 한|비영리기관은|후 가능|시 가능|까지 가능|내에서만|가능하나|가능하다면")
CAUTION = re.compile(r"가능합니다\.\s*단[^.]*유의")  # 조건이 아니라 주의사항
OWN_RULE = re.compile(r"자체\s*규정")
CAN = re.compile(r"수 있습니다|로 가능합니다")
# 안내 = 비목·절차·계산법을 알려주는 답 (가능/불가 판정이 아님)
GUIDE = re.compile(r"연구활동비|간접비|직접비|인건비|연구수당|연구혁신비"      # 비목
                   r"|협약변경|반납|회수|이체|계정대체|승인|절차|신청"           # 절차
                   r"|합산|범위 내|이내|이상|초과할 수 없|%|퍼센트|계상")        # 계산법


def label(short: str) -> tuple[str, str]:
    """(label, 적용한 규칙)"""
    s = short.strip()
    if not s:
        return "?", "empty"
    if re.fullmatch(r"가능합니다\.?", s):
        return "가능", "exact"
    if re.fullmatch(r"불가합니다\.?", s):
        return "불가", "exact"
    if CAUTION.search(s):
        return "가능", "caution_only"
    if OWN_RULE.search(s):
        return "조건부", "own_rule"
    if COND.search(s) and re.search(r"가능|지급할 수 있", s):
        return "조건부", "cond"
    if s.startswith("불가하며"):
        return "조건부", "cond"
    if CAN.search(s):
        return "가능", "can"
    if GUIDE.search(s):
        return "안내", "guide"
    return "?", ""  # 사람이 판정


def main() -> None:
    rows = list(csv.DictReader(SRC.open(encoding="utf-8-sig", newline="")))
    fields = list(rows[0]) + ["type", "label", "status"]
    for r in rows:
        r["type"] = TYPE[r["source"]]
        r["label"], r["_rule"] = label(r["short_answer"]) if r["type"] == "judgment" else ("", "")
        r["status"] = STATUS_OVERRIDE.get(r["qid"], "active")
        if r["qid"] in LABEL_OVERRIDE:
            r["label"], st, r["_rule"] = LABEL_OVERRIDE[r["qid"]]
            r["status"] = st or r["status"]
    assert set(LABEL_OVERRIDE) <= {r["qid"] for r in rows}, "LABEL_OVERRIDE qid 없음"
    missing = set(STATUS_OVERRIDE) - {r["qid"] for r in rows}
    assert not missing, f"STATUS_OVERRIDE qid 없음: {missing}"
    with OUT.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    # 커밋 대상: 라벨 요약 (본문 제외).
    # answerable_in_index/gold_chunk_ids/art_match/judge/judge_reason/gold_chunk_ids2/cov_type/gold_rank는 link_qna_chunks.py가 채운다 — 다시 돌려도 지우지 않는다
    # (note는 이 스크립트가 규칙 이름으로 다시 쓰는 칸이라 거기에는 두지 않는다)
    prev = {}
    if OUT_LABELS.exists():
        prev = {x["qid"]: x for x in csv.DictReader(OUT_LABELS.open(encoding="utf-8-sig", newline=""))}
    keep = ["answerable_in_index", "gold_chunk_ids", "art_match", "judge", "judge_reason", "gold_chunk_ids2", "cov_type", "gold_rank"]
    with OUT_LABELS.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["qid", "label", "status", "answerable_in_index", "note", "gold_chunk_ids", "art_match", "judge", "judge_reason",
                    "gold_chunk_ids2", "cov_type", "gold_rank"])
        for r in rows:
            p = prev.get(r["qid"], {})
            w.writerow([r["qid"], r["label"], r["status"], p.get("answerable_in_index", ""), r["_rule"],
                        *[p.get(k, "") for k in keep[1:]]])
    print("label", dict(collections.Counter(r["label"] for r in rows if r["type"] == "judgment")))
    print("status", dict(collections.Counter(r["status"] for r in rows)))
    print("[검사] 가부를 묻는 질문인데 label=안내 (자동 수정 안 함)")
    for r in rows:
        if r["label"] == "안내" and ASKS.search(r["question"]):
            print(f'  {r["qid"]} | Q: {r["question"][:70]} | A: {r["short_answer"][:50]}')
    print(f"{len(rows)} rows -> {OUT}, {OUT_LABELS}", file=sys.stderr)


if __name__ == "__main__":
    main()
