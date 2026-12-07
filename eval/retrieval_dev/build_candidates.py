"""검색 dev 세트: 문항마다 후보 조각(의미 검색 top-K ∪ BM25 top-K)을 모아 Neon 판정 묶음(md)으로 뽑는다.

Gemini 호출 없음. 질의 임베딩만 fastapi 컨테이너 안에서 Jina로(호스트 .env 키가 무효라서).
Qdrant는 서버가 잠그므로 복사본 경로를 받는다(storage/qdrant 를 통째로 복사).
출력: eval/retrieval_dev/candidates_<세트>.jsonl (did, 후보 uuid만 — 커밋 가능),
      eval/grade_in/retrieval_<세트>/batch_XX.md (조각 본문 포함 — gitignore)
사용: py -3.12 eval/retrieval_dev/build_candidates.py --qdrant <복사본 경로> [--set eval/retrieval_dev/dev_questions2.csv]
결과: Neon이 묶음마다 `did|근거 조각 전부|핵심 조각|정답 요지` 줄을 eval/grade_out/retrieval_<세트>.txt 에 이어 쓴다(확정 후 eval/retrieval_dev/labels/ 로 옮김).
1차 세트(dev_questions, 12-03)는 핵심 칸 없는 3칸 형식으로 판정했고 핵심은 export_core.py로 따로 받았다. 12-07부터 한 번에 받는다.
"""
import argparse, csv, json, math, re, subprocess, collections as C
from pathlib import Path
from qdrant_client import QdrantClient

K, PER_BATCH = 15, 3  # 후보 ~22개 x 조각 ~900자 x 3문항 ≈ 6만 자/묶음. 많이 넣으면 대충 판정함
HERE = Path(__file__).parent
HEAD = """# 검색 정답 라벨 묶음 ({i}/{n})

너는 연구비 규정 문서의 정답 근거를 고르는 판정자다. 참고 문서는 「국가연구개발혁신법 매뉴얼(2025.04)」과 「창업탐색비 가이드라인」뿐이다.
각 문항마다 아래 후보 조각을 하나씩 읽고, **질문에 답하는 데 직접 필요한 근거**가 들어 있는 조각 번호를 모두 고른다.
- 같은 내용이 여러 조각(본문, Q&A, 표)에 반복되면 모두 고른다.
- 주제만 비슷하고 질문의 핵심(누가/무엇을/어떤 조건)에 답하지 못하는 조각은 고르지 않는다.
- 후보 중 근거가 하나도 없으면 `-`.
그다음 고른 조각 중 **핵심 조각**을 1~2개(최대 3개) 다시 고른다. 핵심 조각 = 그 조각 하나만 읽어도 결론(가능/불가, 금액, 기한, 절차)이 바로 나오는 조각. 근거가 없으면 `-`.
마지막으로 고른 조각만으로 정답 요지를 한 문장으로 쓴다(근거가 없으면 `문서에 근거 없음`). 질문에 조건이 갈리면 갈림 조건까지 쓴다.

각 문항을 따로 판단하라. 출력: 문항마다 한 줄, `did|근거 조각 전부|핵심 조각|정답 요지` (예: `e001|n309;n314;n322|n309|연구활동비로 사용할 수 없다`, 근거 없음은 `e002|-|-|문서에 근거 없음`). 설명 없이 이 줄들만.
"""


def bm25(docs, q, k1=1.5, b=0.75):  # 형태소기 없이 글자 2-gram. ponytail: 한국어 형태소 분석 BM25는 효과 보이면 그때
    tok = lambda s: [s[i:i + 2] for i in range(len(s) - 1) if " " not in s[i:i + 2]]
    D = [C.Counter(tok(re.sub(r"\s+", " ", d))) for d in docs]
    avg = sum(sum(d.values()) for d in D) / len(D)
    df = C.Counter(t for d in D for t in d)
    qt = set(tok(re.sub(r"\s+", " ", q)))
    def score(d):
        n = sum(d.values())
        return sum(math.log(1 + (len(D) - df[t] + .5) / (df[t] + .5)) * d[t] * (k1 + 1) / (d[t] + k1 * (1 - b + b * n / avg))
                   for t in qt if t in d)
    return [score(d) for d in D]


def embed(qs):
    code = ("import os,sys,json,requests;qs=json.load(sys.stdin);"
            "r=requests.post('https://api.jina.ai/v1/embeddings',headers={'Authorization':'Bearer '+os.environ['JINA_API_KEY']},"
            "json={'model':'jina-embeddings-v3','task':'retrieval.query','dimensions':1024,'input':qs},timeout=120);"
            "r.raise_for_status();print(json.dumps([d['embedding'] for d in r.json()['data']]))")
    out = subprocess.run(["docker", "exec", "-i", "fastapi", "python", "-c", code], input=json.dumps(qs, ensure_ascii=False),
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout)


p = argparse.ArgumentParser()
p.add_argument("--qdrant", required=True, help="Qdrant 저장소 복사본 경로")
p.add_argument("--set", type=Path, default=HERE / "dev_questions.csv")
a = p.parse_args()

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
Q = [{**r, "question": r["question"] or pool[r["source_qid"]]["question"]}
     for r in csv.DictReader(open(a.set, encoding="utf-8", newline=""))]
cli = QdrantClient(path=a.qdrant)
pts, off = [], None
while True:
    got, off = cli.scroll("documents", limit=256, offset=off, with_payload=True)
    pts += got
    if off is None:
        break
code = lambda pt: ("g" if pt.payload["source_file"].startswith("gui") else "n") + str(pt.payload["chunk_index"])  # 사람이 읽는 번호
docs = [pt.payload["content"] for pt in pts]

vecs = []
for i in range(0, len(Q), 64):
    vecs += embed([q["question"] for q in Q[i:i + 64]])
rows = []
for q, v in zip(Q, vecs):
    sem = [str(h.id) for h in cli.search("documents", query_vector=v, limit=K)]
    s = bm25(docs, q["question"])
    lex = [str(pts[i].id) for i in sorted(range(len(pts)), key=lambda i: -s[i])[:K]]
    rows.append({"did": q["did"], "sem": sem, "bm25": lex, "cand": sorted(set(sem) | set(lex))})
(HERE / f"candidates_{a.set.stem}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

byid = {str(pt.id): pt for pt in pts}
out = Path("eval/grade_in") / f"retrieval_{a.set.stem}"
out.mkdir(parents=True, exist_ok=True)
chunks = [list(zip(Q, rows))[i:i + PER_BATCH] for i in range(0, len(rows), PER_BATCH)]
for i, ch in enumerate(chunks, 1):
    body = HEAD.format(i=i, n=len(chunks))
    for q, r in ch:
        body += f"\n---\n\n## {q['did']}\n[질문]\n{q['question']}\n\n[후보 조각]\n"
        cs = sorted((byid[u] for u in r["cand"]), key=lambda pt: (pt.payload["source_file"], pt.payload["chunk_index"]))  # 순위 숨김
        body += "".join(f"\n### {code(pt)}\n{pt.payload['content'].strip()}\n" for pt in cs)
    (out / f"batch_{i:02d}.md").write_text(body, encoding="utf-8", newline="\n")
n = [len(r["cand"]) for r in rows]
print(f"{len(rows)}문항, 후보 평균 {sum(n) / len(n):.1f}개(최소 {min(n)}, 최대 {max(n)}), 묶음 {len(chunks)}개 -> {out}")
