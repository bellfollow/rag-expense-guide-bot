"""2차 판정: 1차 라벨(retrieval_dev.txt)이 고른 조각 중 '핵심 조각' 1~2개만 다시 고르게 하는 Neon 묶음을 만든다.

1차 라벨은 주제만 비슷한 조각까지 포함(과포함)해 '하나라도 맞으면 적중' 지표가 부풀었다(12-06 검수).
출력: eval/grade_in/retrieval_core/batch_XX.md (gitignore). 결과: `did|핵심;핵심` -> eval/grade_out/retrieval_core.txt (확정 후 eval/retrieval_dev/labels/ 로 옮김)
사용: py -3.12 eval/retrieval_dev/export_core.py --qdrant <Qdrant 복사본 경로>
"""
import argparse, csv
from pathlib import Path
from qdrant_client import QdrantClient

PER_BATCH = 10
HEAD = """# 핵심 근거 조각 판정 ({i}/{n})

각 문항에는 질문, 정답 요지, 그리고 1차 판정에서 근거로 고른 조각들이 있다. 1차 판정은 주제만 비슷한 조각까지 넉넉하게 골랐다.
이번에는 그중 **질문에 직접 답하는 핵심 조각**만 고른다.
- 핵심 조각 = 그 조각 하나만 읽어도 정답 요지의 결론(가능/불가, 금액, 기한, 절차 등)이 바로 나오는 조각.
- 보통 1개, 같은 결론이 본문과 Q&A에 따로 있거나 결론이 두 조각에 나뉘어 있으면 2개. 최대 3개.
- 배경 설명, 비슷한 다른 항목, 표의 일부만 겹치는 조각은 고르지 않는다.
- 정답 요지가 틀렸다고 생각되면 핵심 조각은 조각 내용 기준으로 고르고, 줄 끝에 `|요지틀림`을 붙인다.

각 문항을 따로 판단하라. 출력: 문항마다 한 줄, `did|조각번호;조각번호` (예: `d013|n311`). 설명 없이 이 줄들만.
"""

p = argparse.ArgumentParser()
p.add_argument("--qdrant", required=True)
a = p.parse_args()
cli = QdrantClient(path=a.qdrant)
pts, off = [], None
while True:
    got, off = cli.scroll("documents", limit=256, offset=off, with_payload=True)
    pts += got
    if off is None:
        break
text = {("g" if pt.payload["source_file"].startswith("gui") else "n") + str(pt.payload["chunk_index"]): pt.payload["content"].strip()
        for pt in pts}

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
Q = {r["did"]: r["question"] or pool[r["source_qid"]]["question"]
     for r in csv.DictReader(open(Path(__file__).parent / "dev_questions.csv", encoding="utf-8", newline=""))}
rows = [l.strip().split("|") for l in open("eval/retrieval_dev/labels/retrieval_dev.txt", encoding="utf-8-sig") if l.strip()]
rows = [(d.strip(), ids.strip().split(";"), ans.strip()) for d, ids, ans in rows if ids.strip() != "-"]

out = Path("eval/grade_in/retrieval_core")
out.mkdir(parents=True, exist_ok=True)
chunks = [rows[i:i + PER_BATCH] for i in range(0, len(rows), PER_BATCH)]
for i, ch in enumerate(chunks, 1):
    body = HEAD.format(i=i, n=len(chunks))
    for d, ids, ans in ch:
        body += f"\n---\n\n## {d}\n[질문]\n{Q[d]}\n\n[정답 요지]\n{ans}\n\n[1차 근거 조각]\n"
        body += "".join(f"\n### {c}\n{text[c]}\n" for c in ids)
    (out / f"batch_{i:02d}.md").write_text(body, encoding="utf-8", newline="\n")
print(f"{len(rows)}문항, 묶음 {len(chunks)}개 -> {out}")
