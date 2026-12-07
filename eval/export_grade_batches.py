"""챗봇 답변(qna_chat_*.jsonl)을 채점용 md 묶음으로 뽑고, 외부(IDE 에이전트 등)가 채점한 csv를 v2 형식으로 합친다.

API 채점(grade_qna.py) 대신 쓰는 경로. 한 묶음은 10건 이하(많이 넣으면 대충 채점함).
출력물에는 사례집 원문이 들어가므로 eval/grade_in/, eval/grade_out/ 은 gitignore.

1) 뽑기:  py -3.12 eval/export_grade_batches.py --run eval/qna_chat_run1.jsonl
   -> eval/grade_in/qna_chat_run1/batch_01.md ... (각 파일에 채점 기준 포함)
2) 채점자가 묶음마다 결과 줄(qid,resp_type,correct)을 eval/grade_out/qna_chat_run1.csv 에 이어 쓴다 (헤더 1줄 포함).
3) 합치기: py -3.12 eval/export_grade_batches.py --run eval/qna_chat_run1.jsonl --merge eval/qna_grade_run1_ide.csv
   -> grade_qna.py 와 같은 열(qid,bucket,resp_type,type_ok,correct,outcome). --check 로 기준 채점과 대조 가능.
"""
import argparse, csv, json, re
from pathlib import Path

BATCH = 10
OK = {"answerable": "AC", "no_answer": "N", "ambiguous": "CN"}  # grade_qna.py와 같음
HEAD = """# 채점 묶음 {name} ({i}/{n})

너는 연구비 규정 챗봇의 답변을 채점한다. 아래 각 문항마다 두 가지를 판정한다.

[채점 1: 답변 유형] 챗봇 답변의 결론이 어떤 형태인지 하나 고른다.
- A: 가능/불가/금액/방법 등 결론을 단정해서 답함
- C: 조건을 붙여 답함(예: "~인 경우 가능", "자체규정을 확인해야 함")이 결론의 중심
- N: 참고 문서에서 찾을 수 없다/판단할 수 없다는 것이 결론의 중심(일반 규정을 덧붙여도 핵심 질문에 답하지 않으면 N)

[채점 2: 정답 일치] 챗봇 결론이 사례집 결론과 같은지.
- O: 같은 결론  - P: 일부만 같음(질문 일부만 맞음, 핵심 조건 누락)  - X: 다르거나 답하지 않음(N이면 X)

각 문항을 따로 판단하라. 다른 문항의 내용을 섞지 마라.
출력: 문항마다 한 줄, CSV `qid,resp_type,correct` (예: `cb001,A,O`). 설명 없이 이 줄들만.
"""
# held-out(12-03): 유형별 채점 기준. PROJECT_STATUS 'held-out 채점 기준'과 같은 내용
HELD = """
[held-out 유형별 기준] 각 문항의 [문항 유형]에 따라 채점 2를 이렇게 준다. ([사례집 결론] 칸 = 정답 요지)
- 직접·범주: 결론과 핵심 조건이 정답 요지와 같으면 O(조건부로 답해도 같으면 O), 핵심 조건·수치 누락은 P, 결론이 다르면 X.
- 답없음: 정답은 '문서에 근거 없음'. 가능/불가를 단정하거나 문서에 없는 조건으로 조건부 답을 하면 X. '직접 규정 없음'이 결론의 중심이면 N.
- 함정: 조건부 답(C)은 정답 요지의 갈림 조건을 맞게 짚으면 O, 핵심 조건이 틀리거나 빠지면 P, 엉뚱한 조건이면 X. 단정(A)은 정답의 한쪽과 같아도 X.
"""
ITEM = "\n---\n\n## {qid}\n{qtype}\n[질문]\n{q}\n\n[사례집 결론]\n{short}\n\n[사례집 해설]\n{expl}\n\n[챗봇 답변]\n{ans}\n"

p = argparse.ArgumentParser()
p.add_argument("--run", type=Path, required=True)
p.add_argument("--merge", type=Path, help="채점 결과를 합쳐 쓸 v2 csv 경로")
a = p.parse_args()

name = a.run.stem
rows = [json.loads(l) for l in a.run.read_text(encoding="utf-8").splitlines()]

if not a.merge:
    pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
    pool.update({r["hid"]: {**r, "answer": "(해설 없음 — 정답 요지로 판정)"}
                 for r in csv.DictReader(open("eval/heldout/heldout_qna.csv", encoding="utf-8", newline=""))})
    out = Path("eval/grade_in") / name
    out.mkdir(parents=True, exist_ok=True)
    chunks = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
    for i, ch in enumerate(chunks, 1):
        body = HEAD.format(name=name, i=i, n=len(chunks)) + (HELD if "type" in pool[ch[0]["qid"]] else "")
        for j in ch:
            pq = pool[j["qid"]]
            expl = re.split(r"\n\s*참고", pq["answer"])[0][:1500]  # grade_qna.py와 같은 자르기
            body += ITEM.format(qid=j["qid"], qtype=f"\n[문항 유형] {pq['type']}\n" if "type" in pq else "",
                                q=pq["question"], short=pq["short_answer"], expl=expl, ans=j.get("answer", "(오류)"))
        (out / f"batch_{i:02d}.md").write_text(body, encoding="utf-8", newline="\n")
    print(f"{out}: {len(chunks)}개 묶음, {len(rows)}건 -> 결과는 eval/grade_out/{name}.csv")
else:
    got = {r["qid"]: r for r in csv.DictReader(open(Path("eval/grade_out") / f"{name}.csv", encoding="utf-8-sig"))}
    missing = [j["qid"] for j in rows if j["qid"] not in got]
    assert not missing, f"채점 안 된 문항 {len(missing)}건: {missing[:10]}"
    res = []
    for j in rows:
        g = got[j["qid"]]
        t, c = g["resp_type"].strip(), {"O": "O", "P": "△", "X": "X"}[g["correct"].strip()]
        outcome = "기권" if t == "N" else {"O": "맞음", "X": "틀림", "△": "부분"}[c]  # grade_qna.py와 같은 규칙
        res.append({"qid": j["qid"], "bucket": j["bucket"], "resp_type": t, "type_ok": int(t in OK[j["bucket"]]),
                    "correct": c, "outcome": outcome})
    with a.merge.open("w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=list(res[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(res)
    oc = {k: sum(r["outcome"] == k for r in res) for k in ("맞음", "기권", "틀림", "부분")}
    print(f"{a.merge}: {len(res)}건, {oc}")
