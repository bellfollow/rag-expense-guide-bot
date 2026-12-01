"""casebook 87건(excluded 제외)이 인덱스로 답 가능한지 외부 판정자(Neon)에게 맡기고, 결과를 labels_qna.csv에 반영한다.

1) export  - question으로 top-5 검색(embeddings.embed_texts + search, /search와 같은 경로) 후
             eval/judge_in/<qid>.md 생성 (question, short_answer, 청크 id+전문, 판정 기준, 출력 JSON 스키마),
             eval/judge_retrieved.json에 qid별 retrieved id 5개 저장, labels_qna.csv의 art_match 계산.
2) (사람)  - Neon이 judge_in을 읽고 eval/judge_out/<qid>.json에 {"supporting": [...], "verdict": "Y|N_cov|N_ver", "evidence": "..."}를 쓴다.
3) import  - judge_out을 검증해 answerable_in_index / gold_chunk_ids / judge(=neon)를 쓴다.
             검증: (a) JSON 스키마 (b) supporting이 그 qid의 retrieved 5개 안 (c) Y인데 supporting 비어 있지 않음
             (d) evidence(공백 제거)가 supporting 청크 중 하나에 substring으로 있음 — N_ver는 retrieved 5개 전체, N_cov는 evidence가 "".
             청크 전문은 judge_in/<qid>.md에서 읽으므로 import에도 judge_in이 필요하다.
             걸리면 answerable_in_index="?"로 두고 qid·사유를 출력한다. judge_out 파일이 없는 qid는 건드리지 않는다.

  Y = 청크가 short_answer 뒷받침 / N_cov = 인덱스에 근거 없음 / N_ver = 청크가 short_answer와 반대

art_match = 예전 방식(해설이 인용한 조문이 청크에 있는지, Y/N/?). note가 아니라 별도 컬럼이다
(note는 label_qna.py가 다시 쓰는 칸이라 재실행 때 지워진다). label/status는 건드리지 않는다.
원본 pool(manual/QnA/*.csv)은 읽기만 한다. 조문 대조 단위는 조이고, 인용문 본문 속 내부 참조는 뽑지 않는다.
judge_in/은 Q&A 원문과 매뉴얼 전문이 들어 있으니 커밋 대상이 아니다.

실행:
  py -3.12 eval/link_qna_chunks.py export --qdrant <qdrant_data 복사본>   # qdrant-client, .env 키 필요
  python   eval/link_qna_chunks.py import                                  # 표준 라이브러리만

2차 판정 (1차가 N_cov인 행만): 6~15위 청크 10개로 다시 판정해 "근거가 인덱스에 있는데 top-5에 못 든 것"을 가린다.
  export2 - 같은 question으로 top-15 검색, 6~15위로 eval/judge_in2/<qid>.md, 순위는 eval/judge_retrieved2.json(qid -> [{id, rank}]).
            1차 Y 행의 gold_rank(supporting 중 최고 순위, 1~5)도 여기서 채운다.
  import2 - eval/judge_out2/<qid>.json을 1차와 같은 check()로 검증(supporting ⊆ 6~15위, evidence substring).
            cov_type: Y→retrieval_miss, N_cov→coverage_gap, ?(또는 검증 실패)→cov_unsure, N_ver→version_conflict.
            supporting은 gold_chunk_ids2, 순위는 gold_rank(2차 Y만). 1차 컬럼(answerable_in_index, gold_chunk_ids)은 건드리지 않는다.
  py -3.12 eval/link_qna_chunks.py export2 --qdrant <복사본>
  python   eval/link_qna_chunks.py import2
"""
import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

POOL = Path("manual/QnA/qna_pool_labeled.csv")
LABELS = Path("eval/labels_qna.csv")
FIELDS = ["qid", "label", "status", "answerable_in_index", "note", "gold_chunk_ids", "art_match", "judge", "judge_reason",
          "gold_chunk_ids2", "cov_type", "gold_rank"]
IN_SCOPE = {"사용기준", "혁신법", "시행령", "시행규칙", "표준지침"}

ART = r"제\s?(\d+)\s?조(?:의\s?(\d+))?"
LAW_RE = re.compile(r"(「[^」]{2,40}」|｢[^｣]{2,40}｣|사용\s?기준|혁신법\s*시행령|혁신법\s*시행규칙|혁신법|시행령|시행규칙|표준지침)")
CITE_RE = re.compile(LAW_RE.pattern + r"[」｣>)\s]*" + ART)
HEAD_RE = re.compile(r"^" + ART + r"\(", re.M)  # 줄 머리 조문 제목


def law_of(name: str) -> str:
    n = re.sub(r"\s", "", name)
    if "사용기준" in n:
        return "사용기준"
    if "시행령" in n:
        return "시행령"
    if "시행규칙" in n:
        return "시행규칙"
    if "표준지침" in n:
        return "표준지침"
    if "혁신법" in n or n.strip("「」｢｣") == "국가연구개발혁신법":
        return "혁신법"
    return "기타:" + n.strip("「」｢｣")


def art(m_no: str, m_sub: str | None) -> str:
    return f"제{m_no}조" + (f"의{m_sub}" if m_sub else "")


def citations(answer: str) -> set[tuple[str, str]]:
    out = set()
    for m in CITE_RE.finditer(answer):
        out.add((law_of(m.group(1)), art(m.group(2), m.group(3))))
    for m in HEAD_RE.finditer(answer):
        laws = [law_of(x.group(1)) for x in LAW_RE.finditer(answer[:m.start()])]
        if laws:  # 직전 법명 마커를 따라간다 (예: <국가연구개발사업 연구개발비 사용기준> 아래 조문)
            out.add((laws[-1], art(m.group(1), m.group(2))))
    return out


def chunk_has(text: str, law: str, article: str) -> bool:
    n = re.sub(r"\s", "", text)
    base = re.escape(article).replace("제", "제", 1)
    pat = re.compile(r"(?<!\d)" + base + r"(?!의\d)(?!\d)")
    for m in pat.finditer(n):
        before = n[max(0, m.start() - 60):m.start()]
        if any(law_of(x.group(1)) == law for x in LAW_RE.finditer(before)):
            return True
        if m.start() == 0 or n[m.start() - 1] == "\n":
            if any(law_of(x.group(1)) == law for x in LAW_RE.finditer(n)):
                return True
    return False


JUDGE_IN = Path("eval/judge_in")
JUDGE_OUT = Path("eval/judge_out")
JUDGE_IN2 = Path("eval/judge_in2")
JUDGE_OUT2 = Path("eval/judge_out2")
MANIFEST2 = Path("eval/judge_retrieved2.json")  # qid -> [{id, rank}] (6~15위)
COV_TYPE = {"Y": "retrieval_miss", "N_cov": "coverage_gap", "?": "cov_unsure", "N_ver": "version_conflict"}
JUDGE_HUMAN = Path("eval/judge_human")  # 사람이 고친 판정. 있으면 judge_out보다 우선, 같은 스키마·검증
JUDGE_HUMAN2 = Path("eval/judge_human2")  # 2차용. 있으면 judge_out2보다 우선, supporting은 6~15위 안이어야 함
MANIFEST = Path("eval/judge_retrieved.json")  # qid -> {"retrieved": [chunk id x5]} — 읽는 쪽 검증 기준
VERDICTS = ("Y", "N_cov", "N_ver", "?")
JUDGE_NAME = "neon"

MD = """# {qid}

아래 [질문]과 [정답 요약], 그리고 검색된 청크 5개가 있다. **청크 내용만 보고** 판정하라. 일반 지식·추측은 쓰지 마라.

## 질문
{q}

## 정답 요약
{a}

## 판정 기준
- `Y`: 하나 이상의 청크가 정답 요약의 결론을 뒷받침한다. 뒷받침하는 청크 id를 `supporting`에 모두 넣는다.
- `N_cov`: 어떤 청크도 정답 요약을 뒷받침하지 못한다(근거 없음). `supporting`은 빈 배열.
- `N_ver`: 청크 내용이 정답 요약과 **반대되는** 결론이다. `supporting`은 빈 배열. `evidence`는 반대 결론을 담은 청크에서 복사한다.
- `?`: 위 셋 중 어느 것인지 확신할 수 없다(청크가 애매하거나 정답 요약이 불명확). `supporting`은 빈 배열, `evidence`는 빈 문자열 `""`. 억지로 고르지 말고 `?`를 써라.

## 청크 (top-5)
{chunks}

## 출력
`eval/judge_out/{qid}.json`에 아래 형식의 JSON **하나만** 쓴다. 설명·코드블록 없이 JSON만.
`supporting`에는 위 5개 청크의 id만 쓸 수 있다.
`evidence`에는 판정 근거가 된 문장 1개를 청크에서 **그대로 복사**해 넣는다(요약·의역·생략 금지). `Y`와 `N_ver`에서는 필수, `N_cov`와 `?`에서는 빈 문자열 `""`.

{{"supporting": ["<chunk id>", "..."], "verdict": "Y | N_cov | N_ver | ?", "evidence": "<청크에서 그대로 복사한 문장 1개>"}}
"""

# 2차 템플릿: 1차와 같고 청크 수·경로만 다르다
MD2 = (MD.replace("청크 5개", "청크 10개").replace("## 청크 (top-5)", "## 청크 (6~15위)")
         .replace("judge_out/", "judge_out2/").replace("위 5개 청크", "위 10개 청크"))


def load_chunks(c) -> list[tuple[str, str]]:
    chunks, off = [], None
    while True:
        b, off = c.scroll("documents", limit=200, offset=off, with_payload=True, with_vectors=False)
        chunks += [(str(p.id), p.payload["content"]) for p in b]
        if off is None:
            return chunks


def read_labels() -> list[dict]:
    return list(csv.DictReader(LABELS.open(encoding="utf-8-sig", newline="")))


def write_labels(rows: list[dict]) -> None:
    with LABELS.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def casebook_rows(rows: list[dict], pool: dict) -> list[dict]:
    return [r for r in rows if pool[r["qid"]]["source"] == "krf_casebook_2026" and r["status"] != "excluded"]


def art_match(answer: str, chunks: list[tuple[str, str]]) -> str:
    """예전 방식: 해설이 인용한 조문이 청크 어딘가에 있는가. Y/N/? (대상 인용 없거나 일부만 발견이면 ?)"""
    cites = {x for x in citations(answer) if x[0] in IN_SCOPE}
    found = {(l, a) for l, a in cites if any(chunk_has(t, l, a) for _, t in chunks)}
    if not cites or (found and found != cites):
        return "?"
    return "Y" if found else "N"


def export(args) -> None:
    from dotenv import load_dotenv
    root = Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env")
    os.environ["QDRANT_PATH"] = args.qdrant
    sys.path.insert(0, str(root))  # config.py, embeddings.py
    from config import qdrant_client  # 로컬 모드는 같은 폴더를 한 클라이언트만 열 수 있다
    from embeddings import embed_texts, search

    chunks = load_chunks(qdrant_client)
    pool = {r["qid"]: r for r in csv.DictReader(POOL.open(encoding="utf-8-sig", newline=""))}
    rows = read_labels()
    targets = casebook_rows(rows, pool)
    vecs = [embed_texts([pool[r["qid"]]["question"]])[0] for r in targets]  # 1개씩 — /search와 같은 방식(배치는 점수가 미세하게 달라진다)
    JUDGE_IN.mkdir(exist_ok=True)
    JUDGE_OUT.mkdir(exist_ok=True)
    manifest = {}
    for r, v in zip(targets, vecs):
        p = pool[r["qid"]]
        hits = search(v, top_k=5)
        blocks = "\n\n".join(f'<chunk id="{h.id}">\n{h.payload["content"]}\n</chunk>' for h in hits)
        text = MD.format(qid=r["qid"], q=p["question"], a=p["short_answer"], chunks=blocks)
        (JUDGE_IN / f'{r["qid"]}.md').write_text(text, encoding="utf-8", newline="\n")
        manifest[r["qid"]] = {"retrieved": [str(h.id) for h in hits]}
        r["art_match"] = art_match(p["answer"], chunks)
        r["answerable_in_index"] = r["gold_chunk_ids"] = r["judge"] = r["judge_reason"] = ""  # 조문 대조 시절 값은 폐기, 판정은 import가 채운다
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    write_labels(rows)
    print(f"export {len(targets)} -> {JUDGE_IN}/, {MANIFEST}; art_match", dict(Counter(r["art_match"] for r in targets)),
          file=sys.stderr)


def squash(t: str) -> str:
    return re.sub(r"\s+", "", t)  # 공백·줄바꿈 전부 제거


CHUNK_RE = re.compile(r'<chunk id="([^"]+)">\n(.*?)\n</chunk>', re.S)


def check(d, retrieved: list[str], chunk_text: dict[str, str]) -> tuple[str, list[str], list[str]]:
    """judge_out JSON 검증. (verdict, supporting, evidence가 발견된 청크 id) — 걸리면 ValueError(사유)를 낸다.
    verdict가 ?(판정자가 모르겠다고 함)이면 ValueError("judge_unsure")로, schema 오류와 구분한다."""
    if not (isinstance(d, dict) and d.get("verdict") in VERDICTS and isinstance(d.get("supporting"), list)
            and all(isinstance(i, str) for i in d["supporting"]) and isinstance(d.get("evidence"), str)):
        raise ValueError("schema")
    if d["verdict"] == "?":
        if d["supporting"] or d["evidence"]:
            raise ValueError("schema: ?인데 supporting/evidence가 비어 있지 않음")
        raise ValueError("judge_unsure")
    if not set(d["supporting"]) <= set(retrieved):
        raise ValueError("not_in_retrieved")
    if d["verdict"] == "Y" and not d["supporting"]:
        raise ValueError("y_without_supporting")
    ev = squash(d["evidence"])
    if d["verdict"] == "N_cov":
        if ev:
            raise ValueError("schema: N_cov인데 evidence가 비어 있지 않음")
    else:
        # (d) evidence가 supporting 청크 중 하나에 그대로 들어 있어야 한다.
        # N_ver는 supporting이 빈 배열이라 retrieved 5개 전체를 대상으로 본다.
        pool = d["supporting"] or retrieved
        where = [i for i in pool if ev and ev in squash(chunk_text.get(i, ""))]
        if not where:
            raise ValueError("evidence_not_found")
        return d["verdict"], d["supporting"], where
    return d["verdict"], d["supporting"], []


def import_(args) -> None:
    out_dir = Path(args.judge_out)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    rows = read_labels()
    flagged, missing, dist, n_ver = [], [], Counter(), []
    for r in rows:
        qid = r["qid"]
        if qid not in manifest:
            continue
        f, judge = out_dir / f"{qid}.json", JUDGE_NAME
        if (JUDGE_HUMAN / f"{qid}.json").exists():
            f, judge = JUDGE_HUMAN / f"{qid}.json", "human"
        if not f.exists():
            missing.append(qid)  # 아직 안 쓴 문항은 기존 값을 건드리지 않는다
            continue
        md = JUDGE_IN / f"{qid}.md"
        texts = dict(CHUNK_RE.findall(md.read_text(encoding="utf-8"))) if md.exists() else {}
        try:
            verdict, sup, where = check(json.loads(f.read_text(encoding="utf-8")), manifest[qid]["retrieved"], texts)
            if verdict == "N_ver":
                n_ver.append((qid, where))
            reason = ""
        except (ValueError, json.JSONDecodeError) as e:
            detail = "bad_json: " + str(e) if isinstance(e, json.JSONDecodeError) else str(e)
            flagged.append((qid, detail))
            verdict, sup, reason = "?", [], detail.split(":")[0]  # CSV에는 사유 토큰만, 상세는 출력에만
        r["answerable_in_index"], r["gold_chunk_ids"], r["judge"] = verdict, ";".join(sup), judge
        r["judge_reason"] = reason
        dist[verdict] += 1
    write_labels(rows)
    print("verdict", dict(dist), file=sys.stderr)
    print(f"N_ver {len(n_ver)}건 (사람 검수용: evidence가 발견된 청크 id):", *(f"\n  {q}: {';'.join(w)}" for q, w in n_ver), file=sys.stderr)
    print(f"검증에 걸린 qid {len(flagged)}건:", *(f"\n  {q}: {why}" for q, why in flagged), file=sys.stderr)
    print(f"judge_out 없음 {len(missing)}건", missing[:10], "..." if len(missing) > 10 else "", file=sys.stderr)


def export2(args) -> None:
    from dotenv import load_dotenv
    root = Path(__file__).resolve().parent.parent
    load_dotenv(root / ".env")
    os.environ["QDRANT_PATH"] = args.qdrant
    sys.path.insert(0, str(root))
    from embeddings import embed_texts, search

    pool = {r["qid"]: r for r in csv.DictReader(POOL.open(encoding="utf-8-sig", newline=""))}
    rows = read_labels()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    only = set(args.only or [])  # 지정하면 그 qid만(1차 판정 대기 중이어도), 기존 judge_retrieved2.json에 병합, 다른 행은 안 건드린다
    targets = [r for r in casebook_rows(rows, pool) if (r["qid"] in only if only else r["answerable_in_index"] == "N_cov")]
    vecs = [embed_texts([pool[r["qid"]]["question"]])[0] for r in targets]  # 1개씩 — /search와 같은 방식
    JUDGE_IN2.mkdir(exist_ok=True)
    JUDGE_OUT2.mkdir(exist_ok=True)
    manifest2, drift = (json.loads(MANIFEST2.read_text(encoding="utf-8")) if only else {}), []
    for r, v in zip(targets, vecs):
        qid, p = r["qid"], pool[r["qid"]]
        hits = search(v, top_k=20)
        top5 = manifest[qid]["retrieved"]
        if [str(h.id) for h in hits[:5]] != top5:
            drift.append(qid)  # 배치 임베딩이 미세하게 달라 1차 때와 순서/구성이 바뀜
        # 1차 top-5는 고정하고 나머지에서 순서대로 10개 — 6~15위가 1차 top-5와 겹치지 않게 한다
        rest = [h for h in hits if str(h.id) not in top5][:10]
        blocks = "\n\n".join(f'<chunk id="{h.id}">\n{h.payload["content"]}\n</chunk>' for h in rest)
        (JUDGE_IN2 / f"{qid}.md").write_text(MD2.format(qid=qid, q=p["question"], a=p["short_answer"], chunks=blocks),
                                             encoding="utf-8", newline="\n")
        manifest2[qid] = [{"id": str(h.id), "rank": i} for i, h in enumerate(rest, 6)]
    MANIFEST2.write_text(json.dumps(manifest2, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    for r in ([] if only else rows):  # 1차 Y: supporting 중 가장 높은 순위(1~5)
        if r["answerable_in_index"] == "Y" and r["qid"] in manifest:
            ret = manifest[r["qid"]]["retrieved"]
            ranks = [ret.index(i) + 1 for i in r["gold_chunk_ids"].split(";") if i in ret]
            r["gold_rank"] = str(min(ranks)) if ranks else ""
    if not only:
        write_labels(rows)
    dist = Counter(r["gold_rank"] for r in rows if r["answerable_in_index"] == "Y")
    print(f"export2 대상(1차 N_cov) {len(targets)}건 -> {JUDGE_IN2}/, {MANIFEST2}", file=sys.stderr)
    print("1차 Y gold_rank 분포", dict(sorted(dist.items())), file=sys.stderr)
    print(f"검색 top-5가 1차와 달라진 qid {len(drift)}건(1차 top-5를 기준으로 고정, 순위는 그 뒤로 매김)", drift, file=sys.stderr)


def import2(args) -> None:
    out_dir = Path(args.judge_out)
    manifest2 = json.loads(MANIFEST2.read_text(encoding="utf-8"))
    rows = read_labels()
    flagged, missing, dist, human = [], [], Counter(), []
    for r in rows:
        qid = r["qid"]
        if qid not in manifest2:
            continue
        f = out_dir / f"{qid}.json"
        if (JUDGE_HUMAN2 / f"{qid}.json").exists():
            f = JUDGE_HUMAN2 / f"{qid}.json"
            human.append(qid)
        if not f.exists():
            missing.append(qid)
            continue
        ranks = {x["id"]: x["rank"] for x in manifest2[qid]}
        md = JUDGE_IN2 / f"{qid}.md"
        texts = dict(CHUNK_RE.findall(md.read_text(encoding="utf-8"))) if md.exists() else {}
        try:
            verdict, sup, _ = check(json.loads(f.read_text(encoding="utf-8")), list(ranks), texts)
        except (ValueError, json.JSONDecodeError) as e:
            flagged.append((qid, "bad_json: " + str(e) if isinstance(e, json.JSONDecodeError) else str(e)))
            verdict, sup = "?", []
        r["cov_type"], r["gold_chunk_ids2"] = COV_TYPE[verdict], ";".join(sup)
        r["gold_rank"] = str(min(ranks[i] for i in sup)) if verdict == "Y" else ""
        dist[r["cov_type"]] += 1
    write_labels(rows)
    print("cov_type", dict(dist), file=sys.stderr)
    print(f"judge_human2 적용 {len(human)}건", human, file=sys.stderr)
    print(f"검증에 걸려 cov_unsure가 된 qid {len(flagged)}건:", *(f"\n  {q}: {why}" for q, why in flagged), file=sys.stderr)
    print(f"judge_out2 없음 {len(missing)}건", missing[:10], "..." if len(missing) > 10 else "", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="top-5 검색 후 eval/judge_in/<qid>.md 생성, art_match 계산")
    e.add_argument("--qdrant", required=True)
    i = sub.add_parser("import", help="eval/judge_out/<qid>.json을 검증해서 labels_qna.csv에 반영")
    i.add_argument("--judge-out", default=str(JUDGE_OUT))
    e2 = sub.add_parser("export2", help="1차 N_cov 행만 6~15위로 eval/judge_in2/<qid>.md 생성, 1차 Y gold_rank 채움")
    e2.add_argument("--qdrant", required=True)
    e2.add_argument("--only", nargs="+", help="이 qid만 만들고 judge_retrieved2.json에 병합")
    i2 = sub.add_parser("import2", help="eval/judge_out2/<qid>.json을 검증해서 cov_type/gold_rank/gold_chunk_ids2 반영")
    i2.add_argument("--judge-out", default=str(JUDGE_OUT2))
    args = ap.parse_args()
    {"export": export, "import": import_, "export2": export2, "import2": import2}[args.cmd](args)


if __name__ == "__main__":
    main()
