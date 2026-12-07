"""qna_set.csv 질문을 /chat에 태워 답변을 jsonl로 저장한다. 채점은 따로 한다(답변 3분류 + answerable 정답 일치).

이어 실행: 이미 jsonl에 있는 qid는 건너뛴다(실패 행은 다시 시도).
사용: python eval/run_qna_chat.py --api http://localhost:5000 --out eval/qna_chat_run1.jsonl
"""
import argparse, csv, json
from pathlib import Path
import requests

p = argparse.ArgumentParser()
p.add_argument("--api", default="http://localhost:5000")
p.add_argument("--out", type=Path, required=True)
p.add_argument("--set", type=Path, default=Path("eval/qna_set.csv"), help="문항 csv. question 열이 있으면 그 질문을 쓴다(held-out: eval/heldout/heldout_qna.csv)")
p.add_argument("--mode", default="baseline", choices=["baseline", "twostage", "twostage2", "twostage3"])
a = p.parse_args()

pool = {r["qid"]: r for r in csv.DictReader(open("manual/QnA/qna_pool.csv", encoding="utf-8-sig", newline=""))}
qset = [{**r, "qid": r.get("qid") or r["hid"]} for r in csv.DictReader(open(a.set, encoding="utf-8", newline=""))]
done = set()
if a.out.exists():
    done = {j["qid"] for j in map(json.loads, a.out.read_text(encoding="utf-8").splitlines()) if "answer" in j}

with a.out.open("a", encoding="utf-8", newline="\n") as f:
    for r in qset:
        if r["qid"] in done:
            continue
        q = r.get("question") or pool[r["qid"]]["question"]
        try:
            res = requests.post(f"{a.api}/chat", data={"query": q, "top_k": 5, "mode": a.mode}, timeout=180)
            res.raise_for_status()
            j = res.json()
            row = {"qid": r["qid"], "bucket": r["bucket"], "answer": j["answer"],
                   "sources": [s["chunk_index"] for s in j["sources"]], "source_files": [s["source_file"] for s in j["sources"]], "model": j.get("model"), "search_query": j.get("search_query"), **({"bimok": j["bimok"]} if "bimok" in j else {})}
        except Exception as e:  # 실패도 남겨서 원인 확인, 다음 실행에서 재시도
            row = {"qid": r["qid"], "bucket": r["bucket"], "error": str(e)[:300]}
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        print(r["qid"], "ok" if "answer" in row else row["error"][:80], flush=True)
