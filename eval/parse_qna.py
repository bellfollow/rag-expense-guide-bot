"""manual/QnA/의 외부 Q&A 두 개를 평가셋 후보 풀 하나(manual/QnA/qna_pool.csv)로 합친다.

- KEIT 연구비 집행 FAQ CSV (cp949, 컬럼: 구분/질문/답변)
- 정부연구비 사용 Q&A 사례집 PDF ("Qnn. 제목 ?" → 질문 → "A. 짧은 답" → 해설)

출력 컬럼: qid, source, category, title, question, short_answer, answer, page
라벨(gold chunk, answerable)은 여기서 붙이지 않는다 — 사람 검수 단계에서 붙인다.

사례집은 글꼴로 구간을 가른다 (pdfplumber):
- 섹션 제목("1 인건비")         Bold 15pt → category
- Q 제목 / A 짧은 답            Bold 12pt (여러 줄로 감길 수 있음)
- 질문 / 해설                   Light 12pt
- 해설 안에 인용된 매뉴얼 Q&A   Light 10pt → 새 질문으로 보지 않는다
pypdf는 표를 본문 뒤로 밀어내(Q48 표가 Q50 질문에 붙음) 읽기 순서가 깨져서 쓰지 않는다.
"""
import collections
import csv
import html
import re
import sys
from pathlib import Path

import pdfplumber

QNA_DIR = Path("manual/QnA")
OUT = QNA_DIR / "qna_pool.csv"
FIELDS = ["qid", "source", "category", "title", "question", "short_answer", "answer", "page"]

Q_RE = re.compile(r"^Q(\d+)\.\s*(.+)$")
A_RE = re.compile(r"^A\.\s*(.*)$")
SECTION_RE = re.compile(r"^\d{1,2}\s+(.+)$")
# 페이지 머리말 — 본문으로 섞이지 않게 버린다 (쪽번호는 현재 페이지 번호와 같을 때만)
RUNNING_HEADERS = {"정부연구개발비 집행관리 Q&A", "정부연구비 사용 Q&A 사례집"}


def clean_keit(s: str) -> str:
    # 원본 export에 HTML 엔티티(&lt;)와 soft hyphen(\xad)이 섞여 있다
    return html.unescape(s).replace("\xad", "").strip()


def parse_keit(path: Path) -> list[dict]:
    rows = list(csv.DictReader(path.open(encoding="cp949", newline="")))
    return [{"qid": f"keit{i:03d}", "source": "keit_faq", "category": r["구분"].strip(),
             "title": "", "question": clean_keit(r["질문"]), "short_answer": "",
             "answer": clean_keit(r["답변"]), "page": ""}
            for i, r in enumerate(rows, 1)]


def line_style(ln: dict) -> tuple[bool, int]:
    c = collections.Counter((ch["fontname"], round(ch["size"]))
                            for ch in ln["chars"] if ch["text"].strip())
    font, size = c.most_common(1)[0][0]
    return "Bold" in font, size


def parse_casebook(path: Path) -> list[dict]:
    lines = []  # (page_no, text, is_bold, size)
    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            for ln in page.extract_text_lines(return_chars=True):
                text = ln["text"].strip()
                if not text or text in RUNNING_HEADERS or text == str(pno):
                    continue
                lines.append((pno, text, *line_style(ln)))

    out, cur, category = [], None, ""
    for pno, text, bold, size in lines:
        sec = SECTION_RE.match(text)
        if bold and size >= 15 and sec:
            category = "".join(sec.group(1).split())
            continue
        m = Q_RE.match(text)
        if m and bold and size == 12:
            n, expected = int(m.group(1)), len(out) + (cur is not None) + 1
            if n != expected:
                raise ValueError(f"p.{pno}: Q{n} found, expected Q{expected}")
            if cur:
                out.append(cur)
            cur = {"n": n, "category": category, "page": pno, "state": "title",
                   "title": [m.group(2)], "q": [], "short": [], "a": []}
            continue
        if cur is None:
            continue
        a = A_RE.match(text)
        st = cur["state"]
        if st in ("title", "question") and a and bold:
            cur["short"].append(a.group(1))
            cur["state"] = "short"
        elif st == "title" and bold and size == 12:
            cur["title"].append(text)
        elif st in ("title", "question"):
            cur["q"].append(text)
            cur["state"] = "question"
        elif st == "short" and bold and size == 12:
            cur["short"].append(text)
        else:
            cur["a"].append(text)
            cur["state"] = "answer"
    if cur:
        out.append(cur)

    rows = []
    for c in out:
        title = " ".join(c["title"])
        rows.append({"qid": f"cb{c['n']:03d}", "source": "krf_casebook_2026",
                     "category": c["category"], "title": title,
                     "question": " ".join(c["q"]) or title,
                     "short_answer": " ".join(c["short"]),
                     "answer": "\n".join(c["a"]), "page": c["page"]})
        if not rows[-1]["short_answer"]:
            print(f"WARN {rows[-1]['qid']}: short_answer 없음", file=sys.stderr)
    return rows


def main() -> None:
    keit = parse_keit(next(QNA_DIR.glob("*자주묻는질문*.csv")))
    cb = parse_casebook(next(QNA_DIR.glob("*사례집*.pdf")))
    with OUT.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(keit + cb)
    print(f"keit {len(keit)}, casebook {len(cb)} -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
