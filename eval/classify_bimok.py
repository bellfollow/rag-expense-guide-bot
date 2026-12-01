"""질문 -> 비목 분류 실험. LLM에 매뉴얼 비목 정의(bimok_definitions.md)만 주고 질문이 어느 비목인지 고르게 한 뒤,
사례집 category(정답)와 비교한다. 검색은 하지 않는다(분류 단계만 따로 잰다).

사용: py -3.12 eval/classify_bimok.py --out eval/bimok_run1.jsonl
  이미 jsonl에 있는 qid는 건너뛴다. 마지막에 정확도와 틀린 문항을 출력한다.
"""
import argparse, csv, json, os
from collections import Counter
from pathlib import Path
from dotenv import load_dotenv
import google.generativeai as genai

MODEL = "gemini-3.1-flash-lite-preview"  # /chat과 같은 모델
NONE = "해당 없음"
p = argparse.ArgumentParser()
p.add_argument("--out", type=Path, required=True)
a = p.parse_args()

load_dotenv(".env")
genai.configure(api_key=os.environ["GEMINI_API_KEY"])
defs = Path("eval/bimok_definitions.md").read_text(encoding="utf-8")
names = [l[3:].split(" (p.")[0] for l in defs.splitlines() if l.startswith("## ")]
labels = names + [NONE]
norm = lambda s: s.replace("․", "·").replace("･", "·")  # 사례집은 '연구시설․장비비'
gold_of = lambda c: norm(c) if norm(c) in names else NONE  # 연구혁신비처럼 2025판에 없는 비목은 '해당 없음'

PROMPT = """아래는 국가연구개발사업 연구개발비의 비목별 사용용도 정의다.

{defs}

[질문]
{q}

[지시] 이 질문이 다루는 비용·사안이 위 정의 중 어느 비목에 속하는지 하나만 골라라.
질문에 나온 물건이나 활동의 이름이 정의에 그대로 없어도, 그 성격이 정의에 포함되면 그 비목을 골라라.
어느 비목에도 속하지 않으면 "{none}"을 골라라.
JSON 한 줄로만 답하라: {{"bimok": "<{labels} 중 하나>", "reason": "<한 문장>"}}"""

model = genai.GenerativeModel(MODEL)
cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json")
pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
qids = [r["qid"] for r in csv.DictReader(open("eval/qna_set.csv", encoding="utf-8", newline=""))]
done = {j["qid"] for j in map(json.loads, a.out.read_text(encoding="utf-8").splitlines())} if a.out.exists() else set()

with a.out.open("a", encoding="utf-8", newline="\n") as f:
    for qid in qids:
        if qid in done:
            continue
        q = pool[qid]["question"]
        try:
            j = json.loads(model.generate_content(
                PROMPT.format(defs=defs, q=q, none=NONE, labels=" | ".join(labels)), generation_config=cfg).text)
            row = {"qid": qid, "gold": gold_of(pool[qid]["category"]), "pred": norm(j["bimok"]), "reason": j.get("reason", "")}
        except Exception as e:  # 실패는 기록만, 다음 실행에서 다시 하려면 해당 줄을 지운다
            row = {"qid": qid, "gold": gold_of(pool[qid]["category"]), "pred": "ERROR", "reason": str(e)[:200]}
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()

rows = [json.loads(l) for l in a.out.read_text(encoding="utf-8").splitlines()]
ok = [r for r in rows if r["pred"] == r["gold"]]
print(f"정확도 {len(ok)}/{len(rows)} ({len(ok) / len(rows):.0%})")
print("정답별 맞힘:", {g: f"{sum(r['pred'] == g for r in rows if r['gold'] == g)}/{n}"
                       for g, n in Counter(r["gold"] for r in rows).most_common()})
for r in rows:
    if r["pred"] != r["gold"]:
        print(f"  {r['qid']}: 정답 {r['gold']} / 예측 {r['pred']} — {r['reason'][:80]}")
