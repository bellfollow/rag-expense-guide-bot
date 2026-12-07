"""검색 방식 비교: 의미 / BM25 / RRF / 재정렬(Jina reranker)의 핵심 조각 적중률(top-k).

후보는 build_candidates.py가 저장한 의미 top-15 ∪ BM25 top-15. 재정렬은 쌍별 점수라 합집합을 한 번만 점수 매기고
부분집합(의미 15개만 등)은 그 점수로 다시 정렬한다. 점수는 rerank_cache.jsonl에 저장(재실행 시 API 안 씀).
Gemini 호출 없음. Jina 호출은 fastapi 컨테이너 안에서(호스트 .env 키가 무효).
사용: py -3.12 eval/retrieval_dev/rerank_eval.py --qdrant <Qdrant 복사본 경로> [--only e]   (--only: did 접두사로 제한)
"""
import argparse, csv, json, subprocess, time
from math import comb
from pathlib import Path
from qdrant_client import QdrantClient

HERE = Path(__file__).parent
MODEL = "jina-reranker-v2-base-multilingual"
CACHE = HERE / "rerank_cache.jsonl"


def rerank(q, docs):
    code = ("import os,sys,json,requests;a=json.load(sys.stdin);"
            "r=requests.post('https://api.jina.ai/v1/rerank',headers={'Authorization':'Bearer '+os.environ['JINA_API_KEY']},"
            f"json={{'model':'{MODEL}','query':a['q'],'documents':a['d'],'top_n':len(a['d']),'return_documents':False}},timeout=120);"
            "r.raise_for_status();j=r.json();print(json.dumps([j['usage']['total_tokens'],{x['index']:x['relevance_score'] for x in j['results']}]))")
    for wait in (10, 30, 60, 120, 0):  # 속도 제한(분당 토큰) 대비 재시도
        out = subprocess.run(["docker", "exec", "-i", "fastapi", "python", "-c", code], input=json.dumps({"q": q, "d": docs}, ensure_ascii=False),
                             capture_output=True, text=True, encoding="utf-8")
        if out.returncode == 0:
            break
        print("재시도:", out.stderr.strip().splitlines()[-1][:200], flush=True)
        if not wait:
            raise SystemExit(out.stderr[-1000:])
        time.sleep(wait)
    tok, s = json.loads(out.stdout)
    return tok, [s[str(i)] for i in range(len(docs))]


p = argparse.ArgumentParser()
p.add_argument("--qdrant", required=True)
p.add_argument("--only", default="", help="did 접두사(d/k/e)로 제한")
a = p.parse_args()

cli = QdrantClient(path=a.qdrant)
pts, off = [], None
while True:
    got, off = cli.scroll("documents", limit=256, offset=off, with_payload=True)
    pts += got
    if off is None:
        break
code = {str(pt.id): ("g" if pt.payload["source_file"].startswith("gui") else "n") + str(pt.payload["chunk_index"]) for pt in pts}
text = {str(pt.id): pt.payload["content"] for pt in pts}

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
Q, grp, CA = {}, {}, {}
for s in ("dev_questions", "dev_questions2"):
    for r in csv.DictReader(open(HERE / f"{s}.csv", encoding="utf-8", newline="")):
        Q[r["did"]] = r["question"] or pool[r["source_qid"]]["question"]
        grp[r["did"]] = {"real_keit": "KEIT", "synthetic": "합성1", "synthetic2": "합성2"}[r["stratum"]]
    CA.update({j["did"]: j for j in map(json.loads, open(HERE / f"candidates_{s}.jsonl"))})
st = lambda x: set() if x == "-" else set(x.split(";"))
rd = lambda f: [[x.strip() for x in l.split("|")] for l in open(HERE / "labels" / f, encoding="utf-8-sig") if l.strip()]
K = {r[0]: st(r[1]) for r in rd("retrieval_core.txt")} | {r[0]: st(r[2]) for r in rd("retrieval_dev_questions2.txt")}
ev = [d for d in K if K[d] and d.startswith(a.only)]

cache = {j["did"]: j["scores"] for j in map(json.loads, open(CACHE, encoding="utf-8"))} if CACHE.exists() else {}
used = 0
for d in ev:
    if d not in cache:
        tok, sc = rerank(Q[d], [text[u] for u in CA[d]["cand"]])
        used += tok
        cache[d] = dict(zip(CA[d]["cand"], sc))
        with CACHE.open("a", encoding="utf-8") as f:  # 건마다 저장
            f.write(json.dumps({"did": d, "scores": cache[d]}) + "\n")
print(f"Jina 재정렬 토큰 이번 실행 {used:,}")


def rrf(d, k=60):
    s = {}
    for lab in ("sem", "bm25"):
        for r, u in enumerate(CA[d][lab]):
            s[u] = s.get(u, 0) + 1 / (k + r + 1)
    return sorted(s, key=lambda u: -s[u])


by = lambda d, us: sorted(us, key=lambda u: -cache[d][u])
M = {"의미": lambda d: CA[d]["sem"], "RRF": rrf,
     "재정렬(의미15)": lambda d: by(d, CA[d]["sem"]), "재정렬(의미10)": lambda d: by(d, CA[d]["sem"][:10]),
     "재정렬(합집합)": lambda d: by(d, CA[d]["cand"])}
hit = lambda d, f, k: bool(K[d] & {code[u] for u in f(d)[:k]})
groups = sorted({grp[d] for d in ev})
for k in (5, 3):
    print(f"\n[핵심 조각 top{k}] 평가 {len(ev)}")
    for m, f in M.items():
        print(f" {m:12} 전체 {sum(hit(d, f, k) for d in ev)}/{len(ev)} | " +
              " | ".join(f"{g} {sum(hit(d, f, k) for d in ev if grp[d] == g)}/{sum(grp[d] == g for d in ev)}" for g in groups))
for m in list(M)[1:]:  # 의미 대비 짝 비교(부호검정)
    w = sum(hit(d, M[m], 5) and not hit(d, M["의미"], 5) for d in ev)
    l = sum(hit(d, M["의미"], 5) and not hit(d, M[m], 5) for d in ev)
    n = w + l
    pv = min(1, 2 * sum(comb(n, i) for i in range(max(w, l), n + 1)) / 2 ** n) if n else 1
    print(f" top5 {m} vs 의미: 이김 {w}, 짐 {l}, 양측 p={pv:.3f}")
