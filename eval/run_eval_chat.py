"""/chat retrieval 채점 — Gemini 호출 없이 /search만 태운다.

정답은 답변 텍스트가 아니라 "정답 청크가 검색 top_k 안에 오는가"(hit@k, MRR)로만 잰다.
labels_chat.csv의 no_answer 행은 gold가 없으므로 채점 대상에서 빼고 top1만 관찰 기록한다.

사용:
  python run_eval_chat.py --api http://localhost:5000 --out chat_baseline_run1.jsonl --report chat_baseline_run1.md
  재채점만(앱·API 불필요):
  python run_eval_chat.py --score_only --out chat_h3split_run1.jsonl --baseline chat_baseline_run1.jsonl --report r.md
"""
import argparse, json, math
from pathlib import Path
import pandas as pd
import requests


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """이항 비율 95% Wilson 구간. n=20 같은 소표본에서 percentile bootstrap보다 커버리지가 정확하다."""
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / d, (c + m) / d


def mcnemar_exact(b: int, c: int) -> float:
    """같은 문항을 두 설정으로 잰 paired 비교. b, c = 한쪽만 맞힌 문항 수. 양측 exact p."""
    n = b + c
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2 ** n)


def parse_gold(raw) -> list[int]:
    if pd.isna(raw) or str(raw).strip() == "":
        return []
    return [int(x) for x in str(raw).split(";")]


def run(api, labels, out, top_k):
    df = pd.read_csv(labels, dtype=str)
    done, keep = set(), []
    if out.exists():
        for l in out.read_text(encoding="utf-8").splitlines():
            if not l.strip():
                continue
            d = json.loads(l)
            if "error" in d:
                continue
            done.add(d["id"])
            keep.append(l)
        out.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")

    for _, row in df.iterrows():
        if row["id"] in done:
            continue
        rec = {"id": row["id"], "question": row["question"], "style": row["style"]}
        gold_file = row.get("gold_source_file")
        gold_chunks = parse_gold(row.get("gold_chunk_index"))
        rec["gold_source_file"] = gold_file if isinstance(gold_file, str) else None
        rec["gold_chunk_index"] = gold_chunks
        try:
            r = requests.get(f"{api}/search", params={"query": row["question"], "top_k": top_k}, timeout=60)
            if r.status_code != 200:
                rec["error"] = f"HTTP {r.status_code}: {r.text[:200]}"
            else:
                d = r.json()
                rec["results"] = [
                    {"rank": i + 1, "source_file": h["source_file"],
                     "chunk_index": h.get("chunk_index"), "score": h["score"]}
                    for i, h in enumerate(d["results"])
                ]
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {e}"
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"{row['id']:5s} {'ERR ' + rec['error'][:60] if 'error' in rec else 'ok'}", flush=True)


def score(out, report, top_k, baseline=None):
    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    ok = [r for r in rows if "error" not in r]
    answerable = [r for r in ok if r["style"] != "no_answer"]
    no_answer = [r for r in ok if r["style"] == "no_answer"]

    def gold_rank(r):
        """gold_chunk_index 중 최상위 순위(1-indexed) 반환, 없으면 None."""
        golds = set(r["gold_chunk_index"])
        best = None
        for h in r.get("results", []):
            if h["source_file"] == r["gold_source_file"] and h["chunk_index"] in golds:
                if best is None or h["rank"] < best:
                    best = h["rank"]
        return best

    for r in answerable:
        r["_gold_rank"] = gold_rank(r)
        r["_mrr"] = (1.0 / r["_gold_rank"]) if r["_gold_rank"] else 0.0

    L = [f"# /chat retrieval baseline ({len(ok)}/{len(rows)}건 성공, top_k={top_k})\n"]

    def block(label, group):
        n = len(group)
        if not n:
            L.append(f"## {label} — 0건\n")
            return
        L.append(f"## {label} ({n}건)\n")
        L.append("| 지표 | 값 |\n|---|---|")
        for k in (1, 3, 5, 10):
            hit = sum(1 for r in group if r["_gold_rank"] and r["_gold_rank"] <= k)
            lo, hi = wilson(hit, n)
            L.append(f"| hit@{k} | {hit}/{n} ({hit/n*100:.0f}%, 95% CI {lo*100:.0f}~{hi*100:.0f}%) |")
        mrr = sum(r["_mrr"] for r in group) / n
        L.append(f"| MRR | {mrr:.3f} |\n")

    block("전체 (colloquial+formal)", answerable)
    block("colloquial", [r for r in answerable if r["style"] == "colloquial"])
    block("formal", [r for r in answerable if r["style"] == "formal"])

    L.append("## 문항별 상세 (colloquial+formal)\n")
    L.append("| id | style | gold rank | gold score | top1 청크 | top1 score |")
    L.append("|---|---|---|---|---|---|")
    for r in answerable:
        hits = r.get("results", [])
        top1 = hits[0] if hits else {}
        gr = r["_gold_rank"]
        gscore = None
        if gr:
            gscore = next(h["score"] for h in hits if h["rank"] == gr)
        L.append(f"| {r['id']} | {r['style']} | {gr or '미포함'} | "
                 f"{f'{gscore:.4f}' if gscore is not None else '-'} | "
                 f"{top1.get('source_file')}#{top1.get('chunk_index')} | "
                 f"{top1.get('score', 0):.4f} |")

    missing = [r for r in answerable if not r["_gold_rank"]]
    L.append(f"\n## 미포함 (top_{top_k} 안에 gold 없음) — {len(missing)}건\n")
    for r in missing:
        L.append(f"- `{r['id']}` {r['question']!r} — gold={r['gold_chunk_index']}, "
                 f"top1={(r.get('results') or [{}])[0].get('source_file')}"
                 f"#{(r.get('results') or [{}])[0].get('chunk_index')}")

    L.append(f"\n## no_answer 관찰 ({len(no_answer)}건, 채점 안 함)\n")
    L.append("| id | question | top1 청크 | top1 score |")
    L.append("|---|---|---|---|")
    for r in no_answer:
        top1 = (r.get("results") or [{}])[0]
        L.append(f"| {r['id']} | {r['question']!r} | {top1.get('source_file')}#{top1.get('chunk_index')} | "
                 f"{top1.get('score', 0):.4f} |")

    if answerable:
        avg_ans_top1 = sum((r.get("results") or [{}])[0].get("score", 0) for r in answerable) / len(answerable)
        L.append(f"\n answerable {len(answerable)}건 top1 평균 score: {avg_ans_top1:.4f}")
    if no_answer:
        avg_na_top1 = sum((r.get("results") or [{}])[0].get("score", 0) for r in no_answer) / len(no_answer)
        L.append(f"no_answer {len(no_answer)}건 top1 평균 score: {avg_na_top1:.4f}")

    if baseline:
        # 각 jsonl에 그 시점의 gold_chunk_index가 들어 있으므로 청킹이 달라도 문항 id로 짝지을 수 있다
        base = {r["id"]: r for r in map(json.loads, baseline.read_text(encoding="utf-8").splitlines())
                if r.get("style") != "no_answer" and "error" not in r}
        for r in base.values():
            r["_gold_rank"] = gold_rank(r)
        pairs = [(base[r["id"]], r) for r in answerable if r["id"] in base]
        lost = [b["id"] for b, r in pairs if b["_gold_rank"] == 1 and r["_gold_rank"] != 1]
        won = [r["id"] for b, r in pairs if b["_gold_rank"] != 1 and r["_gold_rank"] == 1]
        L.append(f"\n## baseline 대비 hit@1 paired 비교 ({baseline.name}, {len(pairs)}문항)\n")
        L.append(f"- 새로 맞힘 {len(won)}건 {won} / 새로 놓침 {len(lost)}건 {lost}")
        L.append(f"- exact McNemar p = {mcnemar_exact(len(won), len(lost)):.3f} (0.05 미만이 아니면 문항 표본으로 구분 불가)")

    err = [r for r in rows if "error" in r]
    if err:
        L.append(f"\n## 처리 실패 {len(err)}건\n")
        for r in err:
            L.append(f"- `{r['id']}` {r['error'][:120]}")

    report.write_text("\n".join(L), encoding="utf-8")
    print("\n" + "\n".join(L))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--api", default="http://localhost:5000")
    p.add_argument("--labels", type=Path, default=Path(__file__).parent / "labels_chat.csv")
    p.add_argument("--out", type=Path, default=Path("chat_baseline_result.jsonl"))
    p.add_argument("--report", type=Path, default=Path("chat_baseline_report.md"))
    p.add_argument("--top_k", type=int, default=10)
    p.add_argument("--baseline", type=Path, help="비교할 이전 run jsonl (hit@1 paired 비교)")
    p.add_argument("--score_only", action="store_true", help="API 호출 없이 기존 --out jsonl만 재채점")
    a = p.parse_args()

    if not a.score_only:
        try:
            requests.get(a.api, timeout=5)
        except Exception as e:
            raise SystemExit(f"앱에 연결 안 됨: {a.api}\n  {e}\n  앱이 떠 있는지 / 포트가 맞는지 확인.")
        run(a.api, a.labels, a.out, a.top_k)
    score(a.out, a.report, a.top_k, a.baseline)
