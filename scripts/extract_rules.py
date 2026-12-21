"""규정 마크다운에서 집행 규칙(비목·금지·금액 한도·비율 한도)을 뽑아 규칙 파일로 저장.

config.py에 손으로 적어 둔 RECEIPT_CATEGORY_TAXONOMY / ABSOLUTE_CAP_RULES / SETTLEMENT_CAP_RULES를
문서에서 자동으로 만들기 위한 실험. 항목마다 원문 인용을 붙이고, 인용이 문서에 글자 그대로
없거나 숫자가 인용 안에 없으면 버린다(LLM이 지어낸 조항 차단). 결과는 사람이 검수한다.

사용: py -3.12 scripts/extract_rules.py manual/output/guiideline.md [out.json] [--whole]
     기본은 제목 단위 분할 추출. --whole은 문서 통째 1회 호출(비교용).
     금액 한도는 표마다 따로 한 번 더 뽑고(행·열 칸 숫자를 코드로 대조), 표에서 온 기존 한도를 대체한다. --no-tables로 끔.
     --runs=N은 절마다 N번 물어 합친다(한 번에 빠지는 규칙 보완).
     --only=prohibitions는 금지 항목만 남긴다(상위 법령: 비목 체계는 사업지침이 정하고, 상위 문서는 금지만 더한다). 표 처리도 끔.
"""
import json
import re
import sys
from pathlib import Path

import google.generativeai as genai
from dotenv import load_dotenv

PROMPT = """아래는 지출·집행 규정 문서다. 증빙(영수증·세금계산서) 검토에 쓸 규칙을 뽑아라.

[규칙]
- 문서에 적힌 것만 뽑는다. 일반 상식이나 다른 규정으로 채우지 않는다.
- quote는 근거 문장을 문서에서 글자 하나 바꾸지 말고 그대로 복사한다. 한 문장 이내로 짧게.
  표 칸이면 칸 안의 글자만 복사한다(| 기호 제외).
- 금액은 원 단위 정수로 바꾼다(예: "300천원" → 300000). quote 안의 숫자 표기는 그대로 둔다.

[뽑을 것]
1. expense_items: 집행 가능한 비목 체계. {"category": 대분류, "item": 세부 비목, "quote"}
2. prohibitions: 집행 불가·불인정·청구 불가로 적힌 대상 전부(일반 원칙 포함).
   {"target": 무엇이 안 되는지, "receipt_checkable": 영수증에 인쇄되는 정보(가맹점 업종·상호·품목·결제수단·날짜)만으로
   해당 여부를 알 수 있으면 true, 목적·관계·승인 여부 등 영수증 밖 정보가 필요하면 false,
   "kind": 그 자체로 지원되지 않으면 "불가", 다른 비목·정액(예: 일비)에 이미 포함돼 따로 청구할 수 없으면 "다른항목포함",
   "covered_by": kind가 "다른항목포함"이면 포함된 비목·정액 이름(아니면 ""),
   "exception": 같은 곳에 적힌 예외(예: "심의위원회의 결정으로 구매 가능")를 문서에서 그대로 복사, 없으면 "", "quote"}
3. amount_caps: 금액 한도. {"target": 비목, "limit": 정수, "unit": "1회|1일|1박|월|총액|기타",
   "condition": 등급·지역·횟수 등 적용 조건(없으면 ""), "quote"}
   한 문장에 지역·등급별 금액이 여럿이면 금액마다 따로 한 항목(quote는 같은 문장, condition으로 구분).
   인원·건수·기간 같은 금액이 아닌 숫자, 심의·승인에 회부하는 기준 금액은 한도가 아니므로 여기 뽑지 않는다(5번으로).
4. ratio_caps: 전체 예산 대비 비율 한도. {"targets": [비목들], "type": "min|max", "ratio": 0~1 소수, "quote"}
5. review_thresholds: 이 금액 이상이면 심의·승인·회부 등 별도 절차가 필요한 기준. 금지가 아니다.
   {"target": 비목, "limit": 정수, "action": 필요한 절차(예: "심의위원회 회부"), "quote"}

JSON 객체 하나로만 답하라: {"expense_items": [...], "prohibitions": [...], "amount_caps": [...], "ratio_caps": [...], "review_thresholds": [...]}

[문서]
"""


def _norm(s: str) -> str:
    return re.sub(r"[\s|*․·ㆍ○※]", "", s or "").lstrip("-")  # 글머리표(※, -, ○) 유무로 같은 문장이 갈리지 않게


def _num_in(n, quote: str) -> bool:
    """limit/ratio가 인용 안에 숫자로 있는지(300000 ↔ 300,000 / 300천원 / 30만원 / 50%)."""
    q = quote.replace(",", "")
    if isinstance(n, float) and n < 1:
        return f"{round(n * 100)}%" in q.replace(" ", "")
    n = int(n)
    cands = {str(n)}
    if n % 1000 == 0:
        cands.add(str(n // 1000))  # 천원 단위 표
    if n % 10000 == 0:
        cands.add(f"{n // 10000}만")
    return any(c in q for c in cands)


def verify(rules: dict, doc: str) -> dict:
    """인용이 문서에 없거나 수치가 인용에 없는 항목을 rejected로 분리."""
    nd = _norm(doc)
    out, rejected = {}, []
    for key, items in rules.items():
        if key == "failed":
            out[key] = items
            continue
        kept = []
        for it in items if isinstance(items, list) else []:
            why = None
            if not it.get("quote") or _norm(it["quote"]) not in nd:
                why = "인용이 문서에 없음"
            elif key in ("amount_caps", "review_thresholds") and not _num_in(it.get("limit", 0), it["quote"]):
                why = "금액이 인용에 없음"
            elif key == "ratio_caps" and not _num_in(float(it.get("ratio", 0)), it["quote"]):
                why = "비율이 인용에 없음"
            if not why and it.get("exception") and _norm(it["exception"]) not in nd:  # 예외 문장도 원문 그대로여야
                it = {**it, "exception": "", "exception_dropped": it["exception"]}
            (rejected.append({"section": key, "reason": why, **it}) if why else kept.append(it))
        out[key] = kept
    out["rejected"] = rejected
    return out


def _ask(prompt: str):
    """Gemini JSON 응답. 깨진 JSON이면 한 번 더 묻고, 그래도 깨지면 ValueError(호출한 쪽이 '확인 필요'로 기록)."""
    model = genai.GenerativeModel("gemini-3.5-flash-lite")
    cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json", max_output_tokens=65536)
    for _ in range(2):
        try:
            return json.loads(model.generate_content(prompt, generation_config=cfg).text)
        except json.JSONDecodeError:
            pass
    raise ValueError("응답 JSON이 깨짐(2회)")


def _failed(where: str, err: Exception) -> dict:
    return {"where": where, "reason": f"{err} - 이 부분은 추출되지 않았으니 원문을 직접 확인할 것"}


def extract(doc: str) -> dict:
    j = _ask(PROMPT + doc)
    return j if isinstance(j, dict) else {}


def extract_by_section(doc: str, runs: int = 1) -> dict:
    """'#'/'##' 제목 단위로 나눠 뽑고 합친다(문서 통째로 넣으면 놓치는 규칙이 있음). 같은 인용·대상은 하나로.
    runs>1이면 절마다 여러 번 물어 합집합(한 번에 빠지는 규칙이 있음). 모든 회차가 깨진 절만 failed."""
    secs = [s for s in re.split(r"\n(?=#{1,2} )", doc) if s.strip()]
    merged, seen = {}, set()
    for sec in secs:
        gots, err = [], None
        for _ in range(runs):
            try:
                gots.append(extract(sec))
            except ValueError as e:
                err = e
        if not gots:
            merged.setdefault("failed", []).append(_failed("절: " + sec.strip().split("\n")[0][:50], err))
        for got in gots:
            for key, items in got.items():
                for it in items if isinstance(items, list) else []:
                    sig = (key, _norm(it.get("quote", "")), _norm(str(it.get("target", it.get("item", it.get("targets", ""))))),
                           it.get("limit"), _norm(str(it.get("condition", ""))))  # 한 문장에 지역별 금액이 여럿일 수 있음
                    if sig not in seen:
                        seen.add(sig)
                        merged.setdefault(key, []).append(it)
    if "prohibitions" in merged:
        merged["prohibitions"] = merge_same_quote(merged["prohibitions"])
    for key, field in (("amount_caps", "limit"), ("ratio_caps", "ratio"), ("review_thresholds", "limit")):
        if key in merged:  # 같은 문장·같은 수치인데 조건·대상 표현만 다른 회차별 중복
            merged[key] = list({(_norm(x.get("quote", "")), x.get(field)): x for x in reversed(merged[key])}.values())[::-1]
    return merged


def merge_same_quote(prohibitions: list) -> list:
    """같은 인용의 금지 항목은 하나로(회차마다 대상 표현만 달라 겹침). 영수증 판정 가능 여부가 엇갈리면 사람 검수로."""
    out = {}
    for it in prohibitions:
        q = _norm(it.get("quote", ""))
        if q not in out:
            out[q] = dict(it)
            continue
        if it.get("target") != out[q].get("target"):  # 한 인용에 규칙이 둘인 경우도 있어 표현은 남김
            out[q].setdefault("other_targets", []).append(it.get("target"))
        if out[q].get("receipt_checkable") != it.get("receipt_checkable"):
            out[q]["receipt_checkable"] = None
            out[q]["review"] = "영수증으로 판정 가능한지 회차마다 엇갈림 - 사람이 정할 것"
        if out[q].get("kind") != it.get("kind"):
            out[q]["kind_conflict"] = sorted({str(out[q].get("kind")), str(it.get("kind"))})
            out[q]["review"] = out[q].get("review", "") + " / 불가·다른항목포함이 회차마다 엇갈림"
    return list(out.values())


TABLE_PROMPT = """아래는 규정 문서의 표 하나와 그 앞뒤 설명이다. 표 칸에 적힌 금액 한도를 뽑아라.

[규칙]
- 금액이 적힌 칸 하나마다 한 항목. 한 행에 금액 칸이 여럿이면 각각 따로 뽑는다.
- row는 그 칸이 있는 행의 첫 칸 글자, column은 그 칸의 열 제목 글자를 표에서 그대로 복사한다.
- limit은 원 단위 정수(표 위에 "단위: 천원"이 있으면 1000을 곱한다). 범위(1,000～1,200)면 큰 값.
- "실비"처럼 금액이 없는 칸, 건수·기간·인원 같은 금액이 아닌 숫자는 뽑지 않는다.
- 금액 한도가 없는 표면 빈 목록.

JSON으로만 답하라: {"amount_caps": [{"target": 무엇의 한도인지, "limit": 정수, "unit": "1회|1일|1박|월|총액|기타", "condition": 등급 등 조건, "row": "...", "column": "..."}]}

"""


def find_tables(doc: str) -> list[dict]:
    """마크다운 표마다 {rows: 칸 목록들, context: 앞 설명 3줄 + 표 + 뒤 각주(*, ※)}."""
    lines, out, i = doc.split("\n"), [], 0
    while i < len(lines):
        if not lines[i].startswith("|"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].startswith("|"):
            j += 1
        before = [l for l in lines[max(0, i - 6):i] if l.strip()][-3:]
        after = []
        for l in lines[j:j + 6]:
            if l.strip() and not l.lstrip().startswith(("*", "※")):
                break
            after.append(l)
        rows = [[c.strip() for c in l.strip().strip("|").split("|")] for l in lines[i:j] if not re.fullmatch(r"[|\-\s:]+", l)]
        out.append({"rows": rows, "context": "\n".join(before + lines[i:j] + after)})
        i = j
    return out


def verify_table_cap(cap: dict, table: dict) -> str | None:
    """row·column이 가리키는 칸에 limit 숫자가 실제로 있는지 코드로 확인. 맞으면 None, 아니면 사유."""
    header, body = table["rows"][0], table["rows"][1:]
    col = next((k for k, h in enumerate(header) if _norm(cap.get("column")) and _norm(cap["column"]) in _norm(h)), None)
    row = next((r for r in body if r and _norm(cap.get("row")) and _norm(cap["row"]) == _norm(r[0])), None)
    if col is None or row is None or col >= len(row):
        return "표에서 행·열을 찾지 못함"
    nums = [int(x) for x in re.findall(r"\d+", row[col].replace(",", ""))]
    mult = 1000 if "천원" in table["context"].split("|")[0] else 1  # 표 위 "단위: 천원"
    if "만원" in row[col]:
        mult = 10000  # 칸 안 "30만원"
    if not any(cap.get("limit") in (n, n * mult) for n in nums):
        return "칸의 숫자와 금액이 다름"
    cap["quote"] = f"{row[0]} | {header[col]}: {row[col]}"
    return None


def extract_tables(doc: str) -> tuple[list, list, list]:
    """표 단위 금액 한도 추출. (통과한 한도, 버린 것, 처리한 표들, 응답이 깨진 표)"""
    kept, rejected, failed = [], [], []
    tables = [t for t in find_tables(doc) if re.search(r"\d", "".join(sum(t["rows"][1:], [])))]
    for t in tables:
        try:
            j = _ask(TABLE_PROMPT + t["context"])
        except ValueError as err:
            failed.append(_failed("표: " + " | ".join(t["rows"][0])[:50], err))
            continue
        caps = j if isinstance(j, list) else j.get("amount_caps", [])  # 빈 표에 [] 만 돌려주는 경우가 있음
        for c in caps:
            why = verify_table_cap(c, t)
            (rejected.append({"section": "amount_caps(table)", "reason": why, **c}) if why else kept.append({**c, "from_table": True}))
    return kept, rejected, tables, failed


def merge_table_caps(result: dict, caps: list, rejected: list, tables: list, failed: list = ()) -> dict:
    """표에서 온 한도로 교체: 기존 amount_caps 중 인용이 표 칸 안의 글자인 것만 뺀다(칸 단위 검증이 더 강함).
    표 앞 설명문·각주에서 온 한도(예: 숙박비 지역별 상한 각주)는 표 처리가 못 잡으므로 남긴다."""
    tnorm = [_norm("".join(sum(t["rows"], []))) for t in tables]
    result["amount_caps"] = [a for a in result.get("amount_caps", [])
                             if not any(_norm(a.get("quote")) in tn for tn in tnorm)] + caps
    result["rejected"] = result.get("rejected", []) + rejected
    result["failed"] = result.get("failed", []) + list(failed)
    return result


def _selfcheck():
    t = find_tables("[단위: 천원]\n\n| 구분 | 단기자문 (회당) |\n|---|---|\n| A 급 | 300 이하 |\n※ 각주\n본문")[0]
    assert t["rows"] == [["구분", "단기자문 (회당)"], ["A 급", "300 이하"]] and t["context"].endswith("※ 각주")
    assert verify_table_cap({"limit": 300000, "row": "A 급", "column": "단기자문"}, t) is None
    assert verify_table_cap({"limit": 250000, "row": "A 급", "column": "단기자문"}, t) == "칸의 숫자와 금액이 다름"
    assert verify_table_cap({"limit": 300000, "row": "B 급", "column": "단기자문"}, t) == "표에서 행·열을 찾지 못함"
    t2 = find_tables("| 구분 | 일비 | 식비 |\n|---|---|---|\n| A급 | 20,000 | 25,000 |")[0]
    assert verify_table_cap({"limit": 25000, "row": "A급", "column": "식비"}, t2) is None
    assert verify_table_cap({"limit": 20000, "row": "A급", "column": "식비"}, t2) == "칸의 숫자와 금액이 다름"  # 같은 행 다른 칸 숫자는 불가
    t3 = find_tables("| 수행률 | 추진비 |\n|---|---|\n| 50% 이상 | 30만원 지급 |\n* 숙박비 상한액 : 서울 70,000")[0]
    assert verify_table_cap({"limit": 300000, "row": "50% 이상", "column": "추진비"}, t3) is None
    merged = merge_table_caps({"amount_caps": [{"limit": 70000, "quote": "숙박비 상한액 : 서울 70,000"},
                                               {"limit": 300000, "quote": "50% 이상 | 30만원 지급"}]}, [], [], [t3])
    assert [a["limit"] for a in merged["amount_caps"]] == [70000]  # 각주 한도는 남고, 칸에서 온 것만 빠짐

    # 응답이 깨진 절·표는 멈추지 않고 failed에 위치를 남긴다
    global _ask
    real = _ask
    def fake(prompt):
        if "깨짐" in prompt:
            raise ValueError("응답 JSON이 깨짐(2회)")
        return {"prohibitions": [{"target": "유류비", "quote": "유류비는 지원되지 않으며"}]}
    _ask = fake
    try:
        r = extract_by_section("# 1장 깨짐\n본문\n# 2장\n유류비는 지원되지 않으며")
        assert [f["where"] for f in r["failed"]] == ["절: # 1장 깨짐"] and len(r["prohibitions"]) == 1
        v = verify(r, "유류비는 지원되지 않으며")
        assert v["failed"] == r["failed"] and v["rejected"] == []
        # 여러 회차: 회차마다 다른 규칙이 나와도 합치고, 한 회차만 깨진 절은 failed가 아님
        answers = iter([ValueError("깨짐"), {"prohibitions": [{"target": "유류비", "quote": "유류비"}]},
                        {"prohibitions": [{"target": "유류비", "quote": "유류비"}, {"target": "톨비", "quote": "톨비"}]}])
        def seq(prompt):
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return a
        _ask = seq
        r = extract_by_section("# 1장\n유류비 톨비", runs=3)
        assert "failed" not in r and [p["target"] for p in r["prohibitions"]] == ["유류비", "톨비"]
        _ask = lambda prompt: {"amount_caps": [{"target": "숙박비", "limit": 70000, "condition": "서울", "quote": "서울 70,000, 광역시 60,000"},
                                               {"target": "숙박비", "limit": 60000, "condition": "광역시", "quote": "서울 70,000, 광역시 60,000"}]}
        assert [a["limit"] for a in extract_by_section("# 숙박\n서울 70,000, 광역시 60,000", runs=2)["amount_caps"]] == [70000, 60000]
        m = merge_same_quote([{"target": "유류비", "quote": "유류비는 안 됨", "receipt_checkable": True},
                              {"target": "출장 유류비", "quote": "유류비는  안 됨", "receipt_checkable": False},
                              {"target": "톨비", "quote": "톨비", "receipt_checkable": True},
                              {"target": "톨비 영수증", "quote": "톨비", "receipt_checkable": True}])
        assert [(x["target"], x["receipt_checkable"], "review" in x) for x in m] == [("유류비", None, True), ("톨비", True, False)]
        assert m[0]["other_targets"] == ["출장 유류비"]
        _ask = fake
        kept, rej, tabs, failed = extract_tables("깨짐\n| 구분 | 금액 |\n|---|---|\n| A | 1,000 |")
        assert failed[0]["where"] == "표: 구분 | 금액" and kept == []
    finally:
        _ask = real

    v = verify({"prohibitions": [{"target": "노트북", "quote": "노트북 구매금지", "exception": "심의위 승인 시 가능"},
                                 {"target": "PC", "quote": "노트북 구매금지", "exception": "지어낸 예외"}],
                "review_thresholds": [{"target": "기타", "limit": 1000000, "quote": "100만원 이상 심의위 회부"}]},
               "노트북 구매금지. 심의위 승인 시 가능. 100만원 이상 심의위 회부")
    assert [p["exception"] for p in v["prohibitions"]] == ["심의위 승인 시 가능", ""] and len(v["review_thresholds"]) == 1
    doc = "| A급 | 300 이하 |\n유류비는 지원되지 않으며, 톨비를 낸다. 50% 이상 계상"
    r = verify({"amount_caps": [{"limit": 300000, "quote": "A급 | 300 이하"}, {"limit": 25000, "quote": "A급 300 이하"}],
                "prohibitions": [{"target": "유류비", "quote": "유류비는 지원되지 않으며"}, {"target": "x", "quote": "없는 문장"}],
                "ratio_caps": [{"ratio": 0.5, "quote": "50% 이상 계상"}]}, doc)
    assert len(r["amount_caps"]) == 1 and len(r["prohibitions"]) == 1 and len(r["ratio_caps"]) == 1
    assert [x["reason"] for x in r["rejected"]] == ["금액이 인용에 없음", "인용이 문서에 없음"]


if __name__ == "__main__":
    _selfcheck()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    src = Path(args[0])
    dst = Path(args[1]) if len(args) > 1 else src.with_suffix(".rules.json")
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    import os
    genai.configure(api_key=os.environ["GEMINI_API_KEY"])
    doc = src.read_text(encoding="utf-8")
    if "--whole" in sys.argv:
        try:
            raw = extract(doc)
        except ValueError as err:
            raw = {"failed": [_failed("문서 전체", err)]}
    else:
        runs = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--runs=")), 1)
        raw = extract_by_section(doc, runs)
    only = next((a.split("=", 1)[1].split(",") for a in sys.argv if a.startswith("--only=")), None)
    if only:
        raw = {k: v for k, v in raw.items() if k in only or k == "failed"}
    result = verify(raw, doc)
    if "--no-tables" not in sys.argv and not only:
        result = merge_table_caps(result, *extract_tables(doc))
    result["source"] = src.name
    dst.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print({k: len(v) for k, v in result.items() if isinstance(v, list)}, "->", dst)
    for f in result.get("failed", []):
        print("  [확인 필요]", f["where"], "-", f["reason"])
