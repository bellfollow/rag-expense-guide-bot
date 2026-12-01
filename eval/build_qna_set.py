"""labels_qna.csv(사례집 판정 결과) -> qna_set.csv(평가셋). 질문을 세 묶음으로 나눈다.

  answerable  규정집에 근거 있음 (1차 Y, 2차 retrieval_miss)
  no_answer   규정집에 답 없음 (2차 coverage_gap)
  ambiguous   근거가 부분적·불확실 (사람 검수 '일부만 같다'/재확인 후보, 2차 cov_unsure, N_ver)

질문/정답 원문은 넣지 않는다(qna_pool.csv에서 qid로 조인). 실행: python eval/build_qna_set.py
"""
import csv
from collections import Counter
from pathlib import Path

LABELS = Path("eval/labels_qna.csv")
OUT = Path("eval/qna_set.csv")
# 2026-12-01 Notion 검수: '일부만 같다' 6건 + 검수 결과가 의심스러운 3건. 판정 라벨과 별개로 ambiguous로 보낸다
AMBIGUOUS_REVIEW = {"cb028", "cb030", "cb032", "cb041", "cb053", "cb066", "cb046", "cb063", "cb081"}


def bucket(r: dict) -> str:
    a, c = r["answerable_in_index"], r["cov_type"]
    if r["qid"] in AMBIGUOUS_REVIEW or a in ("?", "N_ver") or c in ("cov_unsure", "version_conflict"):
        return "ambiguous"
    if a == "Y" or c == "retrieval_miss":
        return "answerable"
    if c == "coverage_gap":
        return "no_answer"
    raise ValueError(f"{r['qid']}: 분류 불가 {a}/{c}")  # 2차 판정이 빠진 N_cov 등


rows = [r for r in csv.DictReader(LABELS.open(encoding="utf-8-sig", newline=""))
        if r["qid"].startswith("cb") and r["answerable_in_index"]]
out = [{"qid": r["qid"], "bucket": bucket(r),
        "gold_chunk_ids": r["gold_chunk_ids"] or r["gold_chunk_ids2"], "gold_rank": r["gold_rank"]}
       for r in rows]
with OUT.open("w", encoding="utf-8", newline="\n") as f:
    w = csv.DictWriter(f, fieldnames=list(out[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(out)
print(len(out), dict(Counter(o["bucket"] for o in out)))
