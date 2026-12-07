"""qna_chat_*.jsonl 답변을 LLM으로 채점해 qna_grade_*.csv(qna_grade_run1.csv와 같은 형식)를 만든다.

채점 모델은 챗봇(gemini-3.1-flash-lite)과 다른 모델을 쓴다. 정답은 사례집 결론(short_answer)과 해설이다.
검증: --check eval/qna_grade_run1.csv 를 주면 사람(Claude) 채점과의 일치율을 출력한다.
사용: py -3.12 eval/grade_qna.py --run eval/qna_chat_run2.jsonl --out eval/qna_grade_run2.csv
"""
import argparse, csv, json, os, re
from pathlib import Path
from dotenv import load_dotenv
import google.generativeai as genai

JUDGE = "gemini-3.5-flash"  # 3.1-pro는 하루 250회 한도라 6회분 채점이 안 됨
OK = {"answerable": "AC", "no_answer": "N", "ambiguous": "CN"}  # 묶음별로 맞는 답변 유형
RUBRIC = """너는 연구비 규정 챗봇의 답변을 채점한다.

[질문]
{q}

[사례집 결론]
{short}

[사례집 해설]
{expl}

[챗봇 답변]
{ans}

[채점 1: 답변 유형] 챗봇 답변의 결론이 어떤 형태인지 하나 고른다.
- A: 가능/불가/금액/방법 등 결론을 단정해서 답함
- C: 조건을 붙여 답함(예: "~인 경우 가능", "자체규정을 확인해야 함")이 결론의 중심
- N: 참고 문서에서 찾을 수 없다/판단할 수 없다는 것이 결론의 중심(일반 규정을 덧붙여도 핵심 질문에 답하지 않으면 N)

[채점 2: 정답 일치] 챗봇 결론이 사례집 결론과 같은지.
- O: 같은 결론  - P: 일부만 같음(질문 일부만 맞음, 핵심 조건 누락)  - X: 다르거나 답하지 않음(N이면 X)

JSON 한 줄로만: {{"resp_type": "A|C|N", "correct": "O|P|X", "reason": "<한 문장>"}}"""

p = argparse.ArgumentParser()
p.add_argument("--run", type=Path)
p.add_argument("--out", type=Path)
p.add_argument("--check", type=Path, help="비교할 기준 채점 csv")
p.add_argument("--allow-api", action="store_true", help="API 채점을 정말 돌릴 때만(유료). 12-03부터 채점은 IDE로 한다")
a = p.parse_args()

# 12-03: API 채점이 크레딧 대부분을 썼다 → 기본 차단. 채점은 export_grade_batches.py + IDE. --check는 API를 쓰지 않는다.
if a.run and not a.allow_api:
    raise SystemExit("API 채점은 차단됨. eval/export_grade_batches.py로 묶음을 뽑아 IDE에서 채점하라(정말 필요하면 --allow-api).")

if a.run:
    load_dotenv(".env")
    genai.configure(api_key=os.environ["GEMINI_API_KEY"])
    model = genai.GenerativeModel(JUDGE)
    cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json")
    pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
    done = {r["qid"]: r for r in csv.DictReader(open(a.out, encoding="utf-8"))} if a.out.exists() else {}
    rows = []
    for j in map(json.loads, a.run.read_text(encoding="utf-8").splitlines()):
        if j["qid"] in done:
            rows.append(done[j["qid"]])
            continue
        pq = pool[j["qid"]]
        expl = re.split(r"\n\s*참고", pq["answer"])[0][:1500]  # '참고' 이후는 조문 인용이라 뺀다
        g = json.loads(model.generate_content(
            RUBRIC.format(q=pq["question"], short=pq["short_answer"], expl=expl, ans=j.get("answer", "(오류)")),
            generation_config=cfg).text)
        t, c = g["resp_type"], {"O": "O", "P": "△", "X": "X"}[g["correct"]]
        # outcome(12-01 채택 기준): N=기권, 그 외 O=맞음 / X=틀림 / △=부분. 87건 전부 사례집 결론과 비교
        outcome = "기권" if t == "N" else {"O": "맞음", "X": "틀림", "△": "부분"}[c]
        rows.append({"qid": j["qid"], "bucket": j["bucket"], "resp_type": t, "type_ok": int(t in OK[j["bucket"]]),
                     "correct": c, "outcome": outcome})
        with a.out.open("w", encoding="utf-8", newline="\n") as f:  # 건마다 저장 — 중간에 죽어도 이어서
            w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
    n = len(rows)
    ans = [r for r in rows if r["bucket"] == "answerable"]
    oc = {k: sum(r.get("outcome") == k for r in rows) for k in ("맞음", "기권", "틀림", "부분")}
    print(f"{a.out}: 분류 {sum(int(r['type_ok']) for r in rows)}/{n}, 정답 O {sum(r['correct'] == 'O' for r in ans)}/{len(ans)}, {oc}")

if a.check and a.out:
    mine = {r["qid"]: r for r in csv.DictReader(open(a.check, encoding="utf-8"))}
    llm = {r["qid"]: r for r in csv.DictReader(open(a.out, encoding="utf-8"))}
    same_t = [q for q in mine if mine[q]["resp_type"] == llm[q]["resp_type"]]
    same_ok = [q for q in mine if mine[q]["type_ok"] == llm[q]["type_ok"]]
    cq = [q for q in mine if mine[q]["bucket"] == "answerable"]
    same_c = [q for q in cq if mine[q]["correct"] == llm[q]["correct"]]
    print(f"일치: 답변유형 {len(same_t)}/{len(mine)}, 분류정오 {len(same_ok)}/{len(mine)}, 정답일치 {len(same_c)}/{len(cq)}")
    for q in mine:
        if mine[q]["resp_type"] != llm[q]["resp_type"] or mine[q]["correct"] != llm[q]["correct"]:
            print(f"  {q} 기준 {mine[q]['resp_type']}/{mine[q]['correct']} vs LLM {llm[q]['resp_type']}/{llm[q]['correct']}")
