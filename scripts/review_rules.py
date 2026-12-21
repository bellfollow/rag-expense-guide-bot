"""추출된 규칙 파일의 검수: 요청 파일 만들기 → (IDE의 다른 모델이나 사람이 답 작성) → 답 반영.

사용:
  py -3.12 scripts/review_rules.py request rules.json 원문.md review_request.md
  py -3.12 scripts/review_rules.py apply rules.json review_answer.md out.json

답 형식: 한 줄에 `번호 | 판정 | 이유 (원문 N줄)`.
  A(판정 가능 여부가 엇갈린 금지 항목): 영수증가능 / 영수증불가 / 모름
  B(금액 한도): 유지 / 삭제 / 모름
  C(비목): 유지 / 중복:번호 / 삭제 / 모름
사람이 답 파일의 줄을 고쳐서 판정을 바꾼다. 모름은 그대로 두고 review 표시를 남긴다.
"""
import json
import re
import sys


def _a_items(r):
    return [p for p in r.get("prohibitions", []) if p.get("review")]


def request(rules: dict, doc_path: str) -> str:
    L = ["# 규칙 파일 1차 검수 요청", "",
         f"원문: `{doc_path}`. 아래 항목은 LLM이 원문에서 뽑은 규칙이다.",
         "인용(quote)이 원문에 글자 그대로 있는지는 코드가 이미 확인했다. 의미가 맞는지만 원문을 읽고 판단하라.", "",
         "## 답 형식", "항목마다 한 줄: `번호 | 판정 | 이유(원문 몇째 줄 근거)`. 판정은 아래 중 하나.",
         "- A절: `영수증가능` / `영수증불가` (그 금지를 영수증 한 장만 보고 판정할 수 있는가)",
         "- B절: `유지` / `삭제` (금액 한도가 맞는가. 인원·건수·기준선처럼 금액 한도가 아니면 삭제)",
         "- C절: `유지` / `중복:번호` / `삭제` (같은 비목이 이미 있으면 그 번호, 비목이 아니면 삭제)", "",
         "모르면 `모름`이라 적어라. 추측으로 채우지 마라.", "",
         "## A. 영수증으로 판정 가능한지 회차마다 엇갈린 금지 항목", ""]
    L += [f"A{i}. {x['target']} — 인용: {x['quote']}" for i, x in enumerate(_a_items(rules), 1)]
    L += ["", "## B. 금액 한도", ""]
    L += [f"B{i}. {x.get('limit')}원 · {x.get('target') or x.get('item')} — 인용: {x['quote']}"
          for i, x in enumerate(rules.get("amount_caps", []), 1)]
    L += ["", "## C. 비목", ""]
    L += [f"C{i}. {x.get('item') or x.get('name')} — 인용: {x['quote'][:120]}"
          for i, x in enumerate(rules.get("expense_items", []), 1)]
    return "\n".join(L) + "\n"


def apply(rules: dict, answer: str) -> dict:
    rows = {}
    for line in answer.splitlines():
        m = re.match(r"([ABC]\d+) \| ([^|]+?) \|", line)
        if m:
            rows[m[1]] = m[2].strip()
    a = _a_items(rules)
    need = [f"A{i}" for i in range(1, len(a) + 1)] + \
           [f"B{i}" for i in range(1, len(rules.get("amount_caps", [])) + 1)] + \
           [f"C{i}" for i in range(1, len(rules.get("expense_items", [])) + 1)]
    missing = [k for k in need if k not in rows]
    if missing:
        raise ValueError(f"답에 없는 항목: {missing} — 요청 파일과 같은 규칙 파일인지 확인할 것")
    for i, p in enumerate(a, 1):
        v = rows[f"A{i}"]
        if v in ("영수증가능", "영수증불가"):
            p["receipt_checkable"] = v == "영수증가능"
            p.pop("review", None)
    out = dict(rules)
    out["amount_caps"] = [x for i, x in enumerate(rules.get("amount_caps", []), 1) if rows[f"B{i}"] != "삭제"]
    out["expense_items"] = [x for i, x in enumerate(rules.get("expense_items", []), 1)
                            if not (rows[f"C{i}"].startswith("중복") or rows[f"C{i}"] == "삭제")]
    return out


def _selfcheck():
    r = {"prohibitions": [{"target": "택시", "quote": "택시", "receipt_checkable": None, "review": "엇갈림"},
                          {"target": "유류비", "quote": "유류비", "receipt_checkable": True}],
         "amount_caps": [{"limit": 5, "target": "인원", "quote": "5인"}, {"limit": 20000, "target": "일비", "quote": "20,000"}],
         "expense_items": [{"item": "교육비", "quote": "교육비"}, {"item": "교육 비", "quote": "교육 비"}, {"item": "활동비", "quote": "활동비"}]}
    assert "A1. 택시" in request(r, "x.md") and "A2" not in request(r, "x.md")
    ans = "A1 | 영수증가능 | 일비 포함\nB1 | 삭제 | 인원\nB2 | 유지 | 한도\nC1 | 유지 | -\nC2 | 중복:C1 | -\nC3 | 삭제 | 대분류\n"
    o = apply(json.loads(json.dumps(r)), ans)
    assert o["prohibitions"][0]["receipt_checkable"] is True and "review" not in o["prohibitions"][0]
    assert [x["limit"] for x in o["amount_caps"]] == [20000] and [x["item"] for x in o["expense_items"]] == ["교육비"]
    o = apply(json.loads(json.dumps(r)), ans.replace("영수증가능", "모름"))
    assert o["prohibitions"][0]["review"]  # 모름이면 검수 표시 유지
    try:
        apply(r, "A1 | 모름 | -\n")
        raise AssertionError
    except ValueError:
        pass


if __name__ == "__main__":
    _selfcheck()
    cmd, src, arg, dst = sys.argv[1:5]
    rules = json.load(open(src, encoding="utf-8"))
    if cmd == "request":
        open(dst, "w", encoding="utf-8").write(request(rules, arg))
    else:
        out = apply(rules, open(arg, encoding="utf-8").read())
        json.dump(out, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        left = [p["target"] for p in out.get("prohibitions", []) if p.get("review")]
        print({k: len(v) for k, v in out.items() if isinstance(v, list)}, "->", dst)
        for t in left:
            print("  [검수 남음]", t)
