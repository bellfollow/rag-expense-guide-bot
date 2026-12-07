"""후보 5: 답을 만든 뒤 별도 호출로 '인용 근거가 결론을 직접 뒷받침하는가'를 검사하고, 아니면 기권으로 바꾼다.

근거: arXiv 2608.22228 — 지시문으로 기권시키는 방식은 엉뚱한 근거가 섞이면 실패하므로 생성과 검증을 분리한다.
기존 run(twostage3) 답변에 사후로 적용하므로 답변을 다시 만들지 않는다. 기권으로 바뀐 문항은 채점 규칙상(N→기권)
재채점이 필요 없고, 나머지는 기존 Neon 채점을 그대로 쓴다.
사용: py -3.12 eval/verify_answers.py --run eval/qna_chat_two3_run1.jsonl --grade eval/qna_grade_two3_run1_ide.csv
"""
import argparse, csv, json, os
from pathlib import Path
from dotenv import load_dotenv
import google.generativeai as genai

MODEL = os.getenv("GEMINI_CHAT_MODEL_NAME", "gemini-3.1-flash-lite-preview")  # 챗봇과 같은 모델: 변수는 '분리된 검증' 하나
PROMPT = """너는 연구비 규정 챗봇 답변의 검증자다. 답변을 새로 만들지 말고 검사만 한다.

[질문]
{q}

[챗봇 답변]
{ans}

검사: 답변의 '근거'에 인용된 문장 중 질문의 핵심 상황(누가, 무엇을, 어떤 조건에서)을 직접 다루는 문장이 있고,
'결론'이 그 문장에서 추측 없이 바로 나오는가?
{extra}- 인용 문장이 비슷한 다른 상황이나 일반 원칙만 다루고, 결론이 그것을 질문 상황에 확장 적용한 것이면 false.
- 결론이 이미 "찾을 수 없다/판단할 수 없다"이면 true.

JSON 한 줄로만: {{"supported": true|false, "reason": "<한 문장>"}}"""
RULE_5B = "- 문서가 범주(항목)를 명시하고 질문 대상이 그 범주에 자연스럽게 속하면, 그 범주 문장을 직접 근거로 인정한다.\n"  # 후보 5-b(12-03), 1회 수정만
ABSTAIN = "참고 문서에서 이 상황을 직접 다루는 근거를 찾을 수 없어 판단할 수 없습니다. 전담기관 또는 소속 기관 연구비 담당 부서에 확인하시기 바랍니다."

p = argparse.ArgumentParser()
p.add_argument("--run", type=Path, required=True)
p.add_argument("--grade", type=Path, help="같은 run의 Neon 채점 csv(있으면 전/후 집계)")
p.add_argument("--rule-category", action="store_true", help="후보 5-b: 범주 포함 인정 규칙 1줄 추가(출력 _v5b)")
a = p.parse_args()

load_dotenv(".env")
genai.configure(api_key=os.environ["GEMINI_API_KEY"])
model = genai.GenerativeModel(MODEL)
cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json")
pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
pool.update({r["hid"]: r for r in csv.DictReader(open("eval/heldout/heldout_qna.csv", encoding="utf-8", newline=""))})

out = a.run.with_name(a.run.stem + ("_v5b.jsonl" if a.rule_category else "_v5.jsonl"))
extra = RULE_5B if a.rule_category else ""
done = {j["qid"]: j for j in map(json.loads, out.read_text(encoding="utf-8").splitlines())} if out.exists() else {}
rows = []
for j in map(json.loads, a.run.read_text(encoding="utf-8").splitlines()):
    if j["qid"] not in done:
        v = json.loads(model.generate_content(PROMPT.format(q=pool[j["qid"]]["question"], ans=j["answer"], extra=extra),
                                              generation_config=cfg).text)
        done[j["qid"]] = {**j, "verify": v, "answer": j["answer"] if v["supported"] else ABSTAIN}
        with out.open("a", encoding="utf-8") as f:  # 건마다 저장 — 중간에 죽어도 이어서
            f.write(json.dumps(done[j["qid"]], ensure_ascii=False) + "\n")
    rows.append(done[j["qid"]])

if not a.grade:
    raise SystemExit(f"{out}: {len(rows)}건, 기권으로 바뀜 {sum(not r['verify']['supported'] for r in rows)}")
grade = {r["qid"]: r for r in csv.DictReader(open(a.grade, encoding="utf-8"))}
before = {k: sum(g["outcome"] == k for g in grade.values()) for k in ("맞음", "기권", "틀림", "부분")}
after = dict.fromkeys(before, 0)
flips = {}
for r in rows:
    o = grade[r["qid"]]["outcome"] if r["verify"]["supported"] else "기권"
    after[o] += 1
    if o != grade[r["qid"]]["outcome"]:
        flips.setdefault(grade[r["qid"]]["outcome"], []).append(r["qid"])
print(f"{out}\n전: {before}\n후: {after}\n기권으로 바뀜: {flips}")
