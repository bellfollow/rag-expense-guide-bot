"""질의 정리(군더더기 제거) 실험: 원 질문 vs 정리한 질문으로 의미/BM25/RRF 핵심 조각 적중률(top-k) 비교.

정리는 Gemini(flash-lite, temperature 0)로 1회, clean_cache.jsonl에 저장(재실행 시 Gemini 0). QnA 채점 아님(검색 질의 전처리).
Gemini·Jina 호출은 fastapi 컨테이너 안에서(호스트 .env 키가 무효).
한계: 라벨은 원 질문의 후보 풀(의미15 ∪ BM25 15)에서만 나왔다. 정리 질의가 풀 밖 조각을 올리면 정답이어도 놓침으로 센다(정리 쪽에 불리).
사용: py -3.12 eval/retrieval_dev/clean_eval.py --qdrant <Qdrant 복사본 경로>
"""
import argparse, collections as C, csv, json, math, re, subprocess
from math import comb
from pathlib import Path
from qdrant_client import QdrantClient

HERE = Path(__file__).parent
CACHE = HERE / "clean_cache.jsonl"
MODEL = "gemini-3.5-flash-lite"
PROMPT = """다음은 국가 연구개발비 규정에 대해 사용자가 쓴 질문이다. 검색에 쓰도록 군더더기를 걷어 내라.
- 인사말, 사연, 감정 표현, 반복, 잡담은 지운다.
- 누가(대상·신분), 무엇을(비목·물품·행위), 얼마·언제(금액·기간), 어떤 조건(사업 종류, 기관 유형, 예외 상황)은 하나도 빠뜨리지 않는다.
- 규정 용어로 바꾸거나 질문에 없는 정보를 덧붙이지 않는다.
정리한 질문 한 문장만 출력한다.

질문: """


def docker_py(code, payload):
    out = subprocess.run(["docker", "exec", "-i", "fastapi", "python", "-W", "ignore", "-c", code], input=json.dumps(payload, ensure_ascii=False),
                         capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise SystemExit(out.stderr[-1500:])
    return json.loads(out.stdout)


def clean(qs):  # {did: 질문} -> {did: 정리}
    code = ("import os,sys,json,google.generativeai as g;g.configure(api_key=os.environ['GEMINI_API_KEY']);a=json.load(sys.stdin);"
            f"m=g.GenerativeModel('{MODEL}');c=g.types.GenerationConfig(temperature=0.0,max_output_tokens=512);o={{}};t=[0,0]\n"
            "for d,q in a['q'].items():\n r=m.generate_content(a['p']+q,generation_config=c);o[d]=r.text.strip();"
            "t[0]+=r.usage_metadata.prompt_token_count;t[1]+=r.usage_metadata.candidates_token_count\n"
            "print(json.dumps([o,t],ensure_ascii=False))")
    return docker_py(code, {"q": qs, "p": PROMPT})


def embed(qs):
    code = ("import os,sys,json,requests;qs=json.load(sys.stdin);"
            "r=requests.post('https://api.jina.ai/v1/embeddings',headers={'Authorization':'Bearer '+os.environ['JINA_API_KEY']},"
            "json={'model':'jina-embeddings-v3','task':'retrieval.query','dimensions':1024,'input':qs},timeout=120);"
            "r.raise_for_status();print(json.dumps([d['embedding'] for d in r.json()['data']]))")
    return docker_py(code, qs)


def bm25(docs, q, k1=1.5, b=0.75):  # build_candidates.py와 동일(그 파일은 import 시 본문이 실행돼서 복사)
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
code = {str(pt.id): ("g" if pt.payload["source_file"].startswith("gui") else "n") + str(pt.payload["chunk_index"]) for pt in pts}
docs = [pt.payload["content"] for pt in pts]

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
Q, sty, CA = {}, {}, {}
for s in ("dev_questions", "dev_questions2"):
    for r in csv.DictReader(open(HERE / f"{s}.csv", encoding="utf-8", newline="")):
        Q[r["did"]] = r["question"] or pool[r["source_qid"]]["question"]
        sty[r["did"]] = {"real_keit": "KEIT", "synthetic": "합성1", "synthetic2": "합성2"}[r["stratum"]] + "-" + r["style"]
    CA.update({j["did"]: j for j in map(json.loads, open(HERE / f"candidates_{s}.jsonl"))})
st = lambda x: set() if x == "-" else set(x.split(";"))
rd = lambda f: [[x.strip() for x in l.split("|")] for l in open(HERE / "labels" / f, encoding="utf-8-sig") if l.strip()]
K = {r[0]: st(r[1]) for r in rd("retrieval_core.txt")} | {r[0]: st(r[2]) for r in rd("retrieval_dev_questions2.txt")}
ev = [d for d in K if K[d]]
B = {r[0]: st(r[1]) for r in rd("retrieval_dev.txt")} | {r[0]: st(r[1]) for r in rd("retrieval_dev_questions2.txt")}  # 근거 조각 전부(너그러운 지표)
EX = HERE / "labels" / "retrieval_clean_extra.txt"  # export_clean_extra.py 추가 판정. 새 조각 판정만 더하고 기존 라벨은 그대로 둔다
if EX.exists():
    for d, b, c in rd(EX.name):
        K[d] |= st(c)  # 앵커는 원래 K에 있으므로 합집합이면 새 조각 핵심만 늘어난다
        B[d] |= st(b)
    print("추가 판정 반영:", EX.name)

cc = {j["did"]: j["clean"] for j in map(json.loads, open(CACHE, encoding="utf-8"))} if CACHE.exists() else {}
todo = {d: Q[d] for d in ev if d not in cc}
for i in range(0, len(todo), 50):  # 50건씩 저장
    part = dict(list(todo.items())[i:i + 50])
    o, t = clean(part)
    print(f"Gemini 정리 {len(o)}건, 입력 {t[0]:,} / 출력 {t[1]:,} 토큰", flush=True)
    with CACHE.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps({"did": d, "q": part[d], "clean": o[d]}, ensure_ascii=False) + "\n" for d in o)
    cc |= o

CF = HERE / "candidates_clean.jsonl"  # 정리 질의 검색 결과. 있으면 재사용(추가 판정한 풀과 같은 결과로 채점해야 하므로)
if CF.exists():
    CL = {j["did"]: j for j in map(json.loads, open(CF))}
else:
    vec = []
    for i in range(0, len(ev), 64):
        vec += embed([cc[d] for d in ev[i:i + 64]])
    CL = {}
    for d, v in zip(ev, vec):
        s = bm25(docs, cc[d])
        CL[d] = {"sem": [str(h.id) for h in cli.search("documents", query_vector=v, limit=15)],
                 "bm25": [str(pts[i].id) for i in sorted(range(len(pts)), key=lambda i: -s[i])[:15]]}
    CF.write_text("".join(json.dumps({"did": d, **CL[d]}) + "\n" for d in ev), encoding="utf-8")


def rrf(*lists, k=60):
    s = {}
    for L in lists:
        for r, u in enumerate(L):
            s[u] = s.get(u, 0) + 1 / (k + r + 1)
    return sorted(s, key=lambda u: -s[u])


M = {"의미(원)": lambda d: CA[d]["sem"], "RRF(원)": lambda d: rrf(CA[d]["sem"], CA[d]["bm25"]),
     "의미(정리)": lambda d: CL[d]["sem"], "BM25(원)": lambda d: CA[d]["bm25"], "BM25(정리)": lambda d: CL[d]["bm25"],
     "RRF(정리)": lambda d: rrf(CL[d]["sem"], CL[d]["bm25"]),
     "RRF(원+정리 4개)": lambda d: rrf(CA[d]["sem"], CA[d]["bm25"], CL[d]["sem"], CL[d]["bm25"]),
     "RRF(원 의미+정리 BM25)": lambda d: rrf(CA[d]["sem"], CL[d]["bm25"])}
hit = lambda d, f, k: bool(K[d] & {code[u] for u in f(d)[:k]})
hitB = lambda d, f, k: bool(B[d] & {code[u] for u in f(d)[:k]})
groups = sorted({sty[d] for d in ev})
print("집단:", ", ".join(f"{g} {sum(sty[d] == g for d in ev)}" for g in groups))
for k in (5, 3):
    print(f"\n[핵심 조각 top{k}] 평가 {len(ev)}")
    for m, f in M.items():
        print(f" {m:20} 전체 {sum(hit(d, f, k) for d in ev):3} | " + " | ".join(f"{g} {sum(hit(d, f, k) for d in ev if sty[d] == g)}" for g in groups))
print("\n[근거 조각(너그러운) top5]")
for m, f in M.items():
    print(f" {m:20} 전체 {sum(hitB(d, f, 5) for d in ev):3} | " + " | ".join(f"{g} {sum(hitB(d, f, 5) for d in ev if sty[d] == g)}" for g in groups))
for base in ("의미(원)", "RRF(원)"):
    for m in M:
        if m == base:
            continue
        w = sum(hit(d, M[m], 5) and not hit(d, M[base], 5) for d in ev)
        l = sum(hit(d, M[base], 5) and not hit(d, M[m], 5) for d in ev)
        n = w + l
        pv = min(1, 2 * sum(comb(n, i) for i in range(max(w, l), n + 1)) / 2 ** n) if n else 1
        print(f" top5 {m} vs {base}: 이김 {w}, 짐 {l}, p={pv:.3f}")
out = sum(u not in set(CA[d]["cand"]) for d in ev for u in M["RRF(정리)"](d)[:5])
print(f"\nRRF(정리) top5 중 원 질문 후보 풀 밖 조각 {out}/{len(ev) * 5}" + (" (추가 판정 반영됨)" if EX.exists() else " (판정 안 됨 -> 놓침으로 계산)"))
