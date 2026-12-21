"""규정 마크다운에서 집행 규칙(비목·금지·금액 한도·비율 한도)을 뽑아 규칙 파일로 저장.

config.py에 손으로 적어 둔 RECEIPT_CATEGORY_TAXONOMY / ABSOLUTE_CAP_RULES / SETTLEMENT_CAP_RULES를
문서에서 자동으로 만들기 위한 실험. 항목마다 원문 인용을 붙이고, 인용이 문서에 글자 그대로
없거나 숫자가 인용 안에 없으면 버린다(LLM이 지어낸 조항 차단). 결과는 사람이 검수한다.

사용: py -3.12 scripts/extract_rules.py manual/output/guiideline.md [out.json] [--whole]
     기본은 제목 단위 분할 추출. --whole은 문서 통째 1회 호출(비교용).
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
   해당 여부를 알 수 있으면 true, 목적·관계·승인 여부 등 영수증 밖 정보가 필요하면 false, "quote"}
3. amount_caps: 금액 한도. {"target": 비목, "limit": 정수, "unit": "1회|1일|1박|월|총액|기타",
   "condition": 등급·지역·횟수 등 적용 조건(없으면 ""), "quote"}
4. ratio_caps: 전체 예산 대비 비율 한도. {"targets": [비목들], "type": "min|max", "ratio": 0~1 소수, "quote"}

JSON 객체 하나로만 답하라: {"expense_items": [...], "prohibitions": [...], "amount_caps": [...], "ratio_caps": [...]}

[문서]
"""


def _norm(s: str) -> str:
    return re.sub(r"[\s|*․·ㆍ]", "", s or "")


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
        kept = []
        for it in items if isinstance(items, list) else []:
            why = None
            if not it.get("quote") or _norm(it["quote"]) not in nd:
                why = "인용이 문서에 없음"
            elif key == "amount_caps" and not _num_in(it.get("limit", 0), it["quote"]):
                why = "금액이 인용에 없음"
            elif key == "ratio_caps" and not _num_in(float(it.get("ratio", 0)), it["quote"]):
                why = "비율이 인용에 없음"
            (rejected.append({"section": key, "reason": why, **it}) if why else kept.append(it))
        out[key] = kept
    out["rejected"] = rejected
    return out


def extract(doc: str) -> dict:
    model = genai.GenerativeModel("gemini-3.5-flash-lite")
    cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json", max_output_tokens=65536)
    return json.loads(model.generate_content(PROMPT + doc, generation_config=cfg).text)


def extract_by_section(doc: str) -> dict:
    """'#'/'##' 제목 단위로 나눠 뽑고 합친다(문서 통째로 넣으면 놓치는 규칙이 있음). 같은 인용·대상은 하나로."""
    secs = [s for s in re.split(r"\n(?=#{1,2} )", doc) if s.strip()]
    merged, seen = {}, set()
    for sec in secs:
        for key, items in extract(sec).items():
            for it in items if isinstance(items, list) else []:
                sig = (key, _norm(it.get("quote", "")), _norm(str(it.get("target", it.get("item", it.get("targets", ""))))))
                if sig not in seen:
                    seen.add(sig)
                    merged.setdefault(key, []).append(it)
    return merged


def _selfcheck():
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
    result = verify(extract(doc) if "--whole" in sys.argv else extract_by_section(doc), doc)
    result["source"] = src.name
    dst.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print({k: len(v) for k, v in result.items() if isinstance(v, list)}, "->", dst)
