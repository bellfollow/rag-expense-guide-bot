"""질의 정리 실험의 풀링 편향 보정: 정리 질의 변형들이 top5에 올렸지만 라벨 풀(원 질문 후보) 밖이라 판정 안 된 조각을 Neon 판정 묶음으로 뽑는다.

새 조각만 보여 주면 '여기서 골라야 한다'는 쪽으로 너그러워질 수 있어서, 기존 핵심 조각(앵커)을 표시 없이 섞어 문서 순서로 보여 준다.
앵커를 다시 고르는 비율 = 판정 일관성 점검(낮으면 이 판정을 믿지 않는다).
입력: candidates_clean.jsonl(clean_eval.py가 씀), candidates_dev_questions*.jsonl, labels/
출력: eval/grade_in/retrieval_clean_extra/batch_XX.md (조각 본문 포함 — gitignore), extra_pool.jsonl (did, 앵커·새 조각 uuid)
결과: Neon이 `did|근거 조각 전부|핵심 조각` 줄을 eval/grade_out/retrieval_clean_extra.txt 에 이어 쓴다.
사용: py -3.12 eval/retrieval_dev/export_clean_extra.py --qdrant <Qdrant 복사본 경로>
"""
import argparse, csv, json
from pathlib import Path
from qdrant_client import QdrantClient

HERE = Path(__file__).parent
PER_BATCH = 6
HEAD = """# 검색 정답 라벨 추가 묶음 ({i}/{n})

너는 연구비 규정 문서의 정답 근거를 고르는 판정자다. 참고 문서는 「국가연구개발혁신법 매뉴얼(2025.04)」과 「창업탐색비 가이드라인」뿐이다.
각 문항마다 아래 후보 조각을 하나씩 읽고, **질문에 답하는 데 직접 필요한 근거**가 들어 있는 조각 번호를 모두 고른다.
- 같은 내용이 여러 조각(본문, Q&A, 표)에 반복되면 모두 고른다.
- 주제만 비슷하고 질문의 핵심(누가/무엇을/어떤 조건)에 답하지 못하는 조각은 고르지 않는다.
- 후보 중 근거가 하나도 없으면 `-`. 후보 전부가 근거일 수도, 하나도 아닐 수도 있다. 개수를 맞추려 하지 마라.
그다음 고른 조각 중 **핵심 조각**을 다시 고른다. 핵심 조각 = 그 조각 하나만 읽어도 결론(가능/불가, 금액, 기한, 절차)이 바로 나오는 조각. 근거가 없으면 `-`.

각 문항을 따로 판단하라. 출력: 문항마다 한 줄, `did|근거 조각 전부|핵심 조각` (예: `e001|n309;n314|n309`, 근거 없음은 `e002|-|-`). 설명 없이 이 줄들만.
"""


def rrf(*lists, k=60):
    s = {}
    for L in lists:
        for r, u in enumerate(L):
            s[u] = s.get(u, 0) + 1 / (k + r + 1)
    return sorted(s, key=lambda u: -s[u])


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
byid = {str(pt.id): pt for pt in pts}
code = {u: ("g" if pt.payload["source_file"].startswith("gui") else "n") + str(pt.payload["chunk_index"]) for u, pt in byid.items()}
uid = {c: u for u, c in code.items()}

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
Q, CA = {}, {}
for s in ("dev_questions", "dev_questions2"):
    for r in csv.DictReader(open(HERE / f"{s}.csv", encoding="utf-8", newline="")):
        Q[r["did"]] = r["question"] or pool[r["source_qid"]]["question"]
    CA.update({j["did"]: j for j in map(json.loads, open(HERE / f"candidates_{s}.jsonl"))})
CL = {j["did"]: j for j in map(json.loads, open(HERE / "candidates_clean.jsonl"))}
st = lambda x: set() if x == "-" else set(x.split(";"))
rd = lambda f: [[x.strip() for x in l.split("|")] for l in open(HERE / "labels" / f, encoding="utf-8-sig") if l.strip()]
K = {r[0]: st(r[1]) for r in rd("retrieval_core.txt")} | {r[0]: st(r[2]) for r in rd("retrieval_dev_questions2.txt")}

rows = []
for d, c in CL.items():  # 정리 변형 4개(의미·BM25·RRF·원+정리 RRF)의 top5 중 풀 밖 조각
    top = c["sem"][:5] + c["bm25"][:5] + rrf(c["sem"], c["bm25"])[:5] + rrf(CA[d]["sem"], CA[d]["bm25"], c["sem"], c["bm25"])[:5]
    new = sorted(set(top) - set(CA[d]["cand"]))
    if new:
        rows.append({"did": d, "anchor": sorted(uid[x] for x in K[d]), "new": new})
(HERE / "extra_pool.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

out = Path("eval/grade_in/retrieval_clean_extra")
out.mkdir(parents=True, exist_ok=True)
chunks = [rows[i:i + PER_BATCH] for i in range(0, len(rows), PER_BATCH)]
for i, ch in enumerate(chunks, 1):
    body = HEAD.format(i=i, n=len(chunks))
    for r in ch:
        body += f"\n---\n\n## {r['did']}\n[질문]\n{Q[r['did']]}\n\n[후보 조각]\n"
        cs = sorted((byid[u] for u in r["anchor"] + r["new"]), key=lambda pt: (pt.payload["source_file"], pt.payload["chunk_index"]))  # 앵커·새 조각 구분 숨김
        body += "".join(f"\n### {code[str(pt.id)]}\n{pt.payload['content'].strip()}\n" for pt in cs)
    (out / f"batch_{i:02d}.md").write_text(body, encoding="utf-8", newline="\n")
print(f"{len(rows)}문항, 새 조각 {sum(len(r['new']) for r in rows)}개 + 앵커 {sum(len(r['anchor']) for r in rows)}개, 묶음 {len(chunks)}개 -> {out}")
