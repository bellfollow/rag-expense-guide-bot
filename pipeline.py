import json
import os
import re
import tempfile
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import google.generativeai as genai

from config import (
    GEMINI_CONVERT_MODEL, GEMINI_CHAT_MODEL, GEMINI_CONFIG, GEMINI_QUERY_CLEAN_MODEL, qdrant_client,
    GEMINI_RECEIPT_EXTRACT_MODEL, GEMINI_RECEIPT_COMPLIANCE_MODEL, RECEIPT_CLASSIFY_INSTRUCTION, RULES_DIR,
    GEMINI_DOC_MATCH_MODEL,
    GEMINI_DOC_TIER_MODEL, DEFAULT_DOC_TIER, get_doc_tier_override, build_doc_tier,
    PROHIBITION_MARKERS,
)
from chunking import clean_markdown, select_and_chunk, filter_chunks, extract_section_title
from embeddings import embed_texts, delete_chunks_for_file, store_chunks, search, hybrid_search, get_stored_files, set_doc_tier_for_file

RECEIPT_MIME_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".pdf": "application/pdf",
}


def _strip_json_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
    if text.endswith("```"):
        text = text.rsplit("```", 1)[0]
    return text.strip()

OUTPUT_DIR = Path("/app/manual/output")


def _log_raw_response(stage: str, text: str) -> None:
    """LLM 응답 원문을 파일로 남긴다 — 파싱 실패 시 모델이 틀렸는지 파서가 틀렸는지 구분하기 위함.
    로깅 실패가 기능을 막으면 안 되므로 예외는 전부 무시한다."""
    try:
        log_dir = OUTPUT_DIR / "raw_responses"
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        (log_dir / f"{timestamp}_{stage}.txt").write_text(text, encoding="utf-8")
    except Exception:
        pass


# ── PDF → Markdown ───────────────────────────────────────────

async def convert_pdf_to_markdown(file_content: bytes, filename: str) -> tuple[str, str]:
    """반환: (markdown_text, finish_reason). STOP=정상, MAX_TOKENS=잘림, 그 외(RECITATION 등)=내용 없음."""
    file_size_mb = len(file_content) / (1024 * 1024)
    print(f"📤 Uploading {filename} ({file_size_mb:.1f}MB) to Gemini File API...")

    with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
        tmp.write(file_content)
        tmp_path = tmp.name

    uploaded = None
    try:
        uploaded = genai.upload_file(tmp_path, mime_type="application/pdf")
        response = GEMINI_CONVERT_MODEL.generate_content(
            [uploaded, "Convert this PDF to Markdown."],
            generation_config=GEMINI_CONFIG,
        )
        candidate = response.candidates[0] if response.candidates else None
        finish_reason = candidate.finish_reason.name if candidate else "UNKNOWN"

        if finish_reason not in ("STOP", "MAX_TOKENS"):
            print(f"⚠️ NO CONTENT ({finish_reason}): {filename} — Gemini가 콘텐츠를 반환하지 않음")
            return "", finish_reason

        markdown_text = response.text
        if finish_reason == "MAX_TOKENS":
            print(f"⚠️ TRUNCATED (MAX_TOKENS): {filename} — output cut off by Gemini output limit")
        print(f"✅ Gemini conversion done: {len(markdown_text):,} chars (finish_reason={finish_reason})")
        return markdown_text, finish_reason
    except Exception as e:
        raise RuntimeError(f"Gemini 변환 실패: {e}")
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        if uploaded:
            try:
                genai.delete_file(uploaded.name)
            except Exception:
                pass


# ── 문서 등급 자동 분류 ───────────────────────────────────────

def classify_doc_tier(markdown_content: str, filename: str) -> dict:
    """문서 앞부분 내용을 보고 법적 위계(법률/시행령/시행규칙/고시/지침 등)를 자동 판정.
    수동 보정(DOCUMENT_TIER_OVERRIDE)이 있으면 그걸 우선 사용."""
    override = get_doc_tier_override(filename)
    if override:
        return override

    sample = markdown_content[:3000].strip()
    if not sample:
        return DEFAULT_DOC_TIER

    prompt = f"[파일명]\n{filename}\n\n[문서 앞부분]\n{sample}\n\n[지시] 이 문서의 법적 위계를 판정하라."
    try:
        resp = GEMINI_DOC_TIER_MODEL.generate_content(prompt, generation_config=GEMINI_CONFIG)
        result = json.loads(_strip_json_fence(resp.text))
        tier = result.get("tier") or "기타"
        doc_type = result.get("doc_type") or filename
        print(f"📑 doc_tier 분류: {filename} → {tier} ({doc_type})")
        return build_doc_tier(tier, doc_type)
    except Exception as e:
        print(f"⚠️ doc_tier 분류 실패({filename}): {e} — 기타(rank 99)로 폴백")
        return DEFAULT_DOC_TIER


async def reclassify_doc_tier(filename: str) -> dict:
    """이미 임베딩된 문서를 재임베딩 없이 재분류. OUTPUT_DIR에 저장된 변환 마크다운을 재사용."""
    md_path = OUTPUT_DIR / (Path(filename).stem + ".md")
    if not md_path.exists():
        raise RuntimeError(f"저장된 마크다운 없음: {md_path} (재변환 후 다시 시도)")
    content = md_path.read_text(encoding="utf-8")
    doc_tier = classify_doc_tier(content, filename)
    set_doc_tier_for_file(filename, doc_tier)
    return doc_tier


async def reclassify_all_doc_tiers() -> dict:
    results = {}
    for filename in get_stored_files():
        try:
            results[filename] = await reclassify_doc_tier(filename)
        except Exception as e:
            results[filename] = {"error": str(e)}
    return results


# ── 핵심 파이프라인 ───────────────────────────────────────────

async def process_pdf(file_content: bytes, filename: str, raw_markdown: str | None = None) -> dict:
    """
    PDF 처리 파이프라인.
    raw_markdown 제공 시 Gemini 변환 스킵 (재임베딩용).
    """
    # 1. 변환
    if raw_markdown is None:
        print(f"[1/4] Converting {filename}...")
        raw_markdown, finish_reason = await convert_pdf_to_markdown(file_content, filename)
        if finish_reason != "STOP":
            raise RuntimeError(f"Conversion incomplete ({finish_reason}): {filename}")
    else:
        print(f"[1/4] Skipping Gemini conversion (pre-converted)")
        finish_reason = "STOP"

    # 변환 결과 저장 (품질 확인용)
    try:
        out = OUTPUT_DIR / (Path(filename).stem + ".md")
        out.write_text(raw_markdown, encoding="utf-8")
        print(f"💾 Markdown saved: {out}")
    except Exception as e:
        print(f"⚠️ Markdown save failed: {e}")

    # 2. 노이즈 제거
    print("[2/5] Cleaning markdown...")
    clean_content = clean_markdown(raw_markdown)

    # 3. 문서 등급 자동 분류 (법률/시행령/시행규칙/고시/지침)
    print("[3/5] Classifying doc tier...")
    doc_tier = classify_doc_tier(clean_content, filename)

    # 4. 청킹 (Tier 2/3 자동 선택)
    print("[4/5] Chunking...")
    split_at_level = 3 if filename == "guiideline.pdf" else None
    chunks, tier = select_and_chunk(clean_content, split_at_level=split_at_level)
    filtered = filter_chunks(chunks)
    print(f"  → {tier}: {len(chunks)} raw → {len(filtered)} filtered")

    # 5. 임베딩 + 저장
    print(f"[5/5] Embedding {len(filtered)} chunks via Jina cloud...")
    vectors = embed_texts(filtered, task="retrieval.passage")
    delete_chunks_for_file(filename)
    stored = store_chunks(filtered, vectors, filename, doc_tier)

    result = {
        "filename": filename,
        "file_size_mb": round(len(file_content) / (1024 * 1024), 1),
        "chunks_count": len(filtered),
        "vectors_stored": stored,
        "chunking_tier": tier,
        "embed_model": "jina-embeddings-v3",
        "doc_tier": doc_tier["tier"],
        "doc_tier_label": doc_tier["label"],
        "finish_reason": finish_reason,
    }

    try:
        _update_report(result)
    except Exception as e:
        print(f"⚠️ Report update failed: {e}")

    return result


# ── RAG Q&A ──────────────────────────────────────────────────

BIMOK_DEFS = Path(__file__).with_name("bimok_definitions.md").read_text(encoding="utf-8")
BIMOK_SECTIONS = {  # 비목명 -> 정의 블록("## 비목 (p.N)" 아래 원문)
    b.split("\n", 1)[0].split(" (p.")[0]: b.split("\n", 1)[1].strip()
    for b in BIMOK_DEFS.split("\n## ")[1:]
}
BIMOK_NONE = "해당 없음"


def classify_bimok(query: str) -> dict:
    """질문이 다루는 비목 1개를 고른다(허용 여부 판단은 하지 않음). 실험 결과: eval/classify_bimok.py 90%."""
    prompt = (
        f"아래는 국가연구개발사업 연구개발비의 비목별 사용용도 정의다.\n\n{BIMOK_DEFS}\n\n[질문]\n{query}\n\n"
        "[지시] 이 질문이 다루는 비용·사안이 위 정의 중 어느 비목에 속하는지 하나만 골라라. "
        "사용이 허용되는지는 판단하지 말고, 질문이 다루는 비용이 어느 비목의 범위인지만 골라라. "
        "질문에 나온 물건이나 활동의 이름이 정의에 그대로 없어도, 그 성격이 정의에 포함되면 그 비목을 골라라. "
        f"어느 비목과도 관련이 없으면 \"{BIMOK_NONE}\"을 골라라.\n"
        f'JSON 한 줄로만 답하라: {{"bimok": "<{" | ".join([*BIMOK_SECTIONS, BIMOK_NONE])} 중 하나>", "reason": "<한 문장>"}}'
    )
    cfg = genai.types.GenerationConfig(temperature=0.0, response_mime_type="application/json")
    j = json.loads(GEMINI_CHAT_MODEL.generate_content(prompt, generation_config=cfg).text)
    return {"bimok": j.get("bimok", BIMOK_NONE).replace("･", "·").replace("․", "·"), "reason": j.get("reason", "")}


CLEAN_PROMPT = """다음은 국가 연구개발비 규정에 대해 사용자가 쓴 질문이다. 검색에 쓰도록 군더더기를 걷어 내라.
- 인사말, 사연, 감정 표현, 반복, 잡담은 지운다.
- 누가(대상·신분), 무엇을(비목·물품·행위), 얼마·언제(금액·기간), 어떤 조건(사업 종류, 기관 유형, 예외 상황)은 하나도 빠뜨리지 않는다.
- 규정 용어로 바꾸거나 질문에 없는 정보를 덧붙이지 않는다.
정리한 질문 한 문장만 출력한다.

질문: """  # eval/retrieval_dev/clean_eval.py PROMPT와 같아야 함


def clean_query(query: str) -> str | None:
    """검색용 질의 정리. 실패하거나 원문과 같으면 None(원 질문만으로 검색)."""
    try:
        r = GEMINI_QUERY_CLEAN_MODEL.generate_content(
            CLEAN_PROMPT + query, generation_config=genai.types.GenerationConfig(temperature=0.0, max_output_tokens=512))
        q = r.text.strip()
    except Exception as e:
        print(f"⚠️ 질의 정리 실패, 원 질문만 사용: {e}")
        return None
    return q if q and q != query else None


async def chat(query: str, top_k: int = 5, mode: str = "baseline") -> dict:
    """mode="twostage"(실험): 비목을 먼저 판정하고 그 비목의 사용용도 정의를 참고 문서에 더해 답한다."""
    cleaned = clean_query(query)
    vecs = embed_texts([query] + ([cleaned] if cleaned else []), task="retrieval.query")
    query_vector = vecs[0]
    # 12-07: 의미 → RRF(의미+BM25) → 원 질문 + 정리 질의 4개 순위 RRF (dev 핵심 top5 158 → 168 → 175)
    hits = hybrid_search(query, query_vector, top_k=top_k, extra=[(cleaned, vecs[1])] if cleaned else [])

    if not hits:
        return {"query": query, "answer": "참고 문서에서 검색 결과가 없습니다.", "sources": []}

    context_blocks = []
    sources = []
    for i, hit in enumerate(hits):
        p = hit.payload
        context_blocks.append(
            f"[문서 {i+1}] (출처: {p['source_file']} [{p.get('doc_tier_label', '미분류 문서')}] / {p.get('title','')}, score={hit.score:.3f})\n"
            f"{p['content']}"
        )
        sources.append({
            "score": round(hit.score, 4),
            "source_file": p["source_file"],
            "title": p.get("title", ""),
            "chunk_index": p.get("chunk_index"),
            "doc_tier": p.get("doc_tier", "unknown"),
            "doc_tier_label": p.get("doc_tier_label", "미분류 문서"),
        })

    context = "\n\n---\n\n".join(context_blocks)
    instruction = "[지시] 위 참고 문서만 근거로 답하라. 문서에 없으면 없다고 말하라. 답변 끝에 근거 출처를 표기하라."
    bimok = None
    if mode in ("twostage", "twostage2", "twostage3"):
        bimok = classify_bimok(query)
        if mode == "twostage3" and bimok["bimok"] in BIMOK_SECTIONS:
            # twostage3(12-02) = twostage2 + 비목 사용기준 추가 검색: 제한·허용 조항이 top-5 밖에 있던 오답(cb039 11위 등) 대응
            seen = {h.id for h in hits}
            extra = [h for h in search(embed_texts([f"{bimok['bimok']} 사용기준 {query}"], task="retrieval.query")[0], top_k=8)
                     if h.id not in seen][:3]
            for h in extra:
                p = h.payload
                context += (f"\n\n---\n\n[문서 {len(sources)+1}] (출처: {p['source_file']} [{p.get('doc_tier_label', '미분류 문서')}] "
                            f"/ {p.get('title','')}, 비목 사용기준 추가검색)\n{p['content']}")
                sources.append({"score": round(h.score, 4), "source_file": p["source_file"], "title": p.get("title", ""),
                                "chunk_index": p.get("chunk_index"), "doc_tier": p.get("doc_tier", "unknown"),
                                "doc_tier_label": p.get("doc_tier_label", "미분류 문서")})
        if bimok["bimok"] in BIMOK_SECTIONS:
            context += (f"\n\n---\n\n[비목 정의] (출처: national_eval_rule.pdf / {bimok['bimok']} 사용용도)\n"
                        f"{BIMOK_SECTIONS[bimok['bimok']]}")
            # twostage2(12-02): 새로 틀린 8건 중 5건이 근거 없는 '불가' 단정 → 불가는 직접 금지 문장 인용 시만, 인용 먼저
            instruction = (
                "[지시] 위 참고 문서만 근거로 답하라. 아래 순서를 지켜라.\n"
                "1) 근거: 질문에 답하는 데 쓸 문장을 참고 문서나 [비목 정의]에서 그대로 인용하고, "
                "각 문장이 질문의 상황을 직접 다루는지(같은 대상·같은 행위인지) 한 줄로 확인하라. 직접 다루지 않는 문장은 결론에 쓰지 마라.\n"
                "2) 결론: 질문에 나온 물건·활동의 이름이 문서에 그대로 없더라도 그 성격이 [비목 정의]나 사용용도 정의에 포함되면 "
                "사용 가능하다고 판단할 수 있다. 정의는 '포함되는지' 판단에만 쓴다. "
                "'불가'는 질문의 상황을 직접 금지하는 문장을 1)에서 인용했을 때만 쓴다. 비슷하지만 다른 상황의 금지 조항으로 불가를 추론하지 마라. "
                "직접 근거가 없으면 문서에서 확인되지 않는다고 말하라.\n"
                "답변 끝에 근거 출처를 표기하라."
            ) if mode in ("twostage2", "twostage3") else (
                "[지시] 위 참고 문서만 근거로 답하라. 질문에 나온 물건·활동의 이름이 문서에 그대로 없더라도, "
                "그 성격이 [비목 정의]나 참고 문서의 사용용도 정의에 포함되면 그 정의 문장을 근거로 판단하여 답하라"
                "(예: '연구개발과제 수행에 필요한 경우 ○○비로 사용 가능'). 이때 어느 정의 문장에 포함된다고 보았는지 밝혀라. "
                "정의에도 문서에도 판단 근거가 없으면 없다고 말하라. 답변 끝에 근거 출처를 표기하라."
            )
    prompt = f"[참고 문서]\n{context}\n\n[질문]\n{query}\n\n{instruction}"
    response = GEMINI_CHAT_MODEL.generate_content(prompt, generation_config=GEMINI_CONFIG)
    out = {"query": query, "answer": response.text, "sources": sources, "model": GEMINI_CHAT_MODEL.model_name, "search_query": cleaned}
    if bimok:
        out["bimok"] = bimok
    return out


# ── 영수증 비목분류 ──────────────────────────────────────────

async def _match_supporting_documents(
    required_documents: list[str],
    supporting_docs: list[tuple[bytes, str]] | None,
) -> list[dict]:
    """필요서류 목록과 첨부 증빙파일들을 LLM 1회 호출로 대조한다(M×N 루프 금지 — 모델이
    전체를 보고 배타적으로 배정하게 함). supporting_docs 없으면 매칭 자체를 스킵([]),
    required_documents가 없으면 그와 구분되는 별도 신호("(필요서류 목록 없음)" 1건)를 반환한다."""
    if not supporting_docs:
        return []

    if not required_documents:
        return [{
            "document": "(필요서류 목록 없음)",
            "status": "unclear",
            "evidence_file": None,
            "confidence": "low",
            "reason": "컴플라이언스 단계가 필요서류를 특정하지 못해 매칭을 수행할 수 없음",
        }]

    tmp_paths = []
    uploaded_files = []
    try:
        file_parts = []
        filename_lines = []
        for i, (content, filename) in enumerate(supporting_docs):
            suffix = Path(filename).suffix.lower() or ".jpg"
            mime_type = RECEIPT_MIME_TYPES.get(suffix, "image/jpeg")
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(content)
                tmp_paths.append(tmp.name)
            uploaded = genai.upload_file(tmp.name, mime_type=mime_type)
            uploaded_files.append(uploaded)
            file_parts.append(uploaded)
            filename_lines.append(f"{i+1}. {filename}")

        match_prompt = (
            "[필요서류 목록]\n" + "\n".join(f"- {d}" for d in required_documents) + "\n\n"
            "[첨부 파일]\n" + "\n".join(filename_lines) + "\n\n"
            "[지시] 위 필요서류 각각에 대해 첨부 파일 중 해당하는 것을 판정하라."
        )
        match_resp = GEMINI_DOC_MATCH_MODEL.generate_content(
            [*file_parts, match_prompt], generation_config=GEMINI_CONFIG,
        )
        _log_raw_response("doc_match", match_resp.text)
        parsed = json.loads(_strip_json_fence(match_resp.text))
        if "document_match" not in parsed:
            raise ValueError("document_match 키 없음")
        return parsed["document_match"]
    except Exception as e:
        return [{
            "document": d, "status": "unclear", "evidence_file": None,
            "confidence": "low", "reason": f"증빙서류 매칭 처리 중 오류: {e}",
        } for d in required_documents]
    finally:
        for p in tmp_paths:
            if os.path.exists(p):
                os.unlink(p)
        for uploaded in uploaded_files:
            try:
                genai.delete_file(uploaded.name)
            except Exception:
                pass


# ── 규칙 파일 ────────────────────────────────────────────────
# 비목·금지·한도는 규정 문서에서 추출·검수한 rules/*.rules.json에서 읽는다(규정 교체 = 파일 교체).
# 코드는 파일 형식과 계산 방법만 안다.

def _rnorm(s) -> str:
    return re.sub(r"[\s|*․·ㆍ○※]", "", str(s or "")).lstrip("-")


@lru_cache(maxsize=1)
def load_rules() -> dict:
    """RULES_DIR의 *.rules.json을 모두 읽어 목록끼리 합친다. 금지 항목에는 P1부터 번호를 붙인다."""
    merged = {"expense_items": [], "prohibitions": [], "amount_caps": [], "ratio_caps": [], "review_thresholds": []}
    files = sorted(Path(RULES_DIR).glob("*.rules.json"))
    if not files:  # 규칙 없이 돌면 금지·한도 검사가 조용히 빠진다 — 서버를 띄우지 않는다
        raise RuntimeError(f"규칙 파일 없음: {RULES_DIR}/*.rules.json")
    for f in files:
        r = json.loads(f.read_text(encoding="utf-8"))
        for k in merged:
            merged[k] += [{**x, "source_file": r.get("source", f.name)} for x in r.get(k) or []]
    for i, p in enumerate(merged["prohibitions"], 1):
        p["id"] = f"P{i}"
    return merged


def taxonomy_text(rules: dict) -> str:
    """분류 프롬프트의 비목·금지·한도 대상 목록. 내용은 전부 규칙 파일에서 온다."""
    cats: dict[str, list[str]] = {}
    for x in rules["expense_items"]:
        cats.setdefault(x.get("category") or "기타", []).append(x["item"])
    L = ["# 비목 목록 (아래 목록에서만 골라라. 목록에 없는 명칭을 지어내지 마라)"]
    L += [f"- {c}: {', '.join(items)}" for c, items in cats.items()]

    def line(p):
        why = f"{p['covered_by']}에 포함되어 따로 청구할 수 없음" if p.get("kind") == "다른항목포함" and p.get("covered_by") else "지원 불가"
        exc = f" (예외: {p['exception']})" if p.get("exception") else ""
        return f"- {p['id']}. {p['target']} — {why}{exc}. 원문: \"{p['quote']}\""
    L += ["", "# 금지 항목", "", "[영수증만으로 판정 가능한 금지 항목] 영수증에 인쇄된 사실로 해당하면 \"지원불가\"."]
    L += [line(p) for p in rules["prohibitions"] if p.get("receipt_checkable")]
    by_type = [p for p in rules["prohibitions"] if not p.get("receipt_checkable") and p.get("checkable_by_business_type")]
    if by_type:
        L += ["", "[업종 자체로 판정 가능한 금지 항목] 영수증의 업종·품목이 어떤 사업 목적과도 연결될 수 없으면(규칙 4-6) \"지원불가\", 아니면 \"확인필요\"."]
        L += [line(p) for p in by_type]
    L += ["", "[영수증만으로는 판정할 수 없는 금지 항목] 이것만으로는 \"확인필요\"."]
    L += [line(p) for p in rules["prohibitions"] if not p.get("receipt_checkable") and not p.get("checkable_by_business_type")]
    targets = list(dict.fromkeys(c["target"] for c in rules["amount_caps"]))
    L += ["", "# 한도 대상 (cap_target은 이 중에서만)", ", ".join(targets)]
    return "\n".join(L)


@lru_cache(maxsize=1)
def _classify_model():
    return genai.GenerativeModel(
        model_name="gemini-3.5-flash-lite",
        system_instruction=RECEIPT_CLASSIFY_INSTRUCTION.format(taxonomy=taxonomy_text(load_rules())),
    )


def gate_disallowed(classification: dict, rules: dict) -> dict | None:
    """분류가 고른 금지 항목을 찾아 붙이고, 근거 없는 지원불가를 막는다(코드로 확정 가능한 사실이라 게이트).
    지원불가는 '영수증만으로 판정 가능'한 금지 항목 번호를 근거로 달았을 때만 인정한다.
    아니면 확인필요로 내린다 — 프롬프트 4-2·4-3을 어기고 추정으로 지원불가를 붙인 사례가 있음(맥도날드 → '평일 점심 식대')."""
    m = re.search(r"P\d+", str(classification.get("prohibition") or "").upper())
    p = next((x for x in rules["prohibitions"] if m and x["id"] == m[0]), None)
    if p:  # 원문 인용과 예외를 판정 근거로 붙인다
        classification["prohibition_rule"] = {k: p.get(k) for k in ("id", "target", "kind", "covered_by", "exception", "quote", "source_file")}
    if classification.get("flag") == "지원불가" and not (p and (p.get("receipt_checkable") or p.get("checkable_by_business_type"))):
        classification["flag_before_gate"] = "지원불가"
        classification["gate_reason"] = (f"{p['id']}({p['target']})는 영수증만으로 판정할 수 없는 금지 항목" if p
                                         else "근거 금지 항목 번호 없음")
        classification["flag"] = "확인필요"
        return p
    return p


def check_absolute_cap(cap_target: str | None, amount: int | float | None, sub_item: str | None = None,
                       main_category: str | None = None, days: int = 1, rules: dict | None = None) -> dict:
    """규칙 파일의 금액 한도로 결정론적 판정. LLM에 묻지 않는다 — 금액 오독은 치명적.
    - 대상 이름이 같은(공백·글머리표 무시) 한도만 쓴다. 없으면 unknown — 아무 규칙이나 들이대지 않는다.
    - 조건 없는 한도를 넘으면 violation.
    - 조건(등급·지역·자문 유형 등)이 붙은 한도는 영수증으로 조건을 모르므로, 하나라도 넘으면 review.
      violation으로 단정하지 않는 이유: 조건 목록이 다 뽑혔는지 모른다(예: 숙박비 A급 실비는 표에 금액이 없어 빠진다).
    - ok는 같은 대상의 모든 한도 이내일 때만(예: 전문가 활용비 장기자문 월 120만 / 단기자문 회당 30만이 섞여 있으면 30만 기준).
    - 회부·승인 기준 금액(review_thresholds) 이상이면 review."""
    rules = load_rules() if rules is None else rules
    if amount is None:
        return {"status": "unknown", "rule": None, "limit": None, "actual": None,
                "reason": "금액 판독 불가 — 한도 판정 안 함", "citation": None}
    t = _rnorm(cap_target)
    caps = [c for c in rules.get("amount_caps", []) if t and _rnorm(c["target"]) == t]
    lim = lambda c: c["limit"] * (max(days or 1, 1) if c.get("unit") in ("1일", "1박") else 1)
    cite = lambda c: f"{c.get('source_file', '')} — \"{c['quote']}\""
    res = lambda status, c, reason: {"status": status, "rule": c["target"], "limit": lim(c), "actual": amount,
                                     "reason": reason, "citation": cite(c)}
    over_plain = [c for c in caps if not c.get("condition") and amount > lim(c)]
    if over_plain:
        c = min(over_plain, key=lim)
        return res("violation", c, f"{c['target']} 한도 {lim(c):,.0f}원 초과 — 실제 {amount:,.0f}원")
    over = [c for c in caps if amount > lim(c)]
    if over:
        c = min(over, key=lim)
        conds = " / ".join(dict.fromkeys(x.get("condition") or "조건 없음" for x in over))
        return res("review", c, f"{c['target']} 한도 중 일부 초과(조건: {conds}, 가장 낮은 {lim(c):,.0f}원) — 실제 {amount:,.0f}원. "
                                "등급·지역·유형 등 조건을 확인할 것")
    names = {_rnorm(x) for x in (cap_target, sub_item, main_category) if x}
    for th in rules.get("review_thresholds", []):
        if _rnorm(th["target"]) in names and amount >= th["limit"]:
            return {"status": "review", "rule": th["target"], "limit": th["limit"], "actual": amount,
                    "reason": f"{th['target']} {th['limit']:,.0f}원 이상 — {th.get('action') or '별도 심의·승인 대상'}",
                    "citation": cite(th)}
    if not caps:
        return {"status": "unknown", "rule": None, "limit": None, "actual": amount,
                "reason": f"'{cap_target or sub_item}'에 대한 금액 한도 없음(규칙 파일에 없거나 대상 특정 불가)", "citation": None}
    c = min(caps, key=lim)
    return res("ok", c, f"{c['target']} 모든 한도 이내(가장 낮은 {lim(c):,.0f}원) — 실제 {amount:,.0f}원")


async def classify_receipt(
    file_content: bytes, filename: str, top_k: int = 5,
    supporting_docs: list[tuple[bytes, str]] | None = None,
) -> dict:
    suffix = Path(filename).suffix.lower() or ".jpg"
    mime_type = RECEIPT_MIME_TYPES.get(suffix, "image/jpeg")

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(file_content)
        tmp_path = tmp.name

    uploaded = None
    try:
        # 1. 영수증 정보 추출 (Gemini vision)
        uploaded = genai.upload_file(tmp_path, mime_type=mime_type)
        extract_resp = GEMINI_RECEIPT_EXTRACT_MODEL.generate_content(
            [uploaded, "이 영수증/증빙 이미지에서 정보를 추출하라."],
            generation_config=GEMINI_CONFIG,
        )
        try:
            extracted = json.loads(_strip_json_fence(extract_resp.text))
        except (json.JSONDecodeError, ValueError) as e:
            raise RuntimeError(f"영수증 정보 추출 실패 (JSON 파싱 오류): {e}")
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"영수증 이미지 처리 실패: {e}")
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        if uploaded:
            try:
                genai.delete_file(uploaded.name)
            except Exception:
                pass

    if extracted.get("is_receipt") is False:
        return {"extracted": extracted, "classification": None, "compliance": None, "sources": []}

    # 2. 비목 분류 (규칙 파일의 비목·금지 목록 기반, RAG 없이 직접 판정 — 목록이 작고 완결돼있어 검색보다 안정적)
    classify_prompt = (
        f"[영수증 정보]\n"
        f"- 항목: {extracted.get('item')}\n"
        f"- 상호: {extracted.get('vendor')}\n"
        f"- 금액: {extracted.get('amount')}원\n"
        f"- 날짜: {extracted.get('date')}\n\n"
        "[지시] 위 영수증이 비목 목록 중 어디에 해당하는지 판단하라."
    )
    classify_resp = _classify_model().generate_content(classify_prompt, generation_config=GEMINI_CONFIG)
    try:
        classification = json.loads(_strip_json_fence(classify_resp.text))
    except (json.JSONDecodeError, ValueError) as e:
        raise RuntimeError(f"비목 판정 실패 (JSON 파싱 오류): {e}")

    # 3. 컴플라이언스 검토 (분류된 비목명으로 타겟 RAG 검색 — 법률용어 대 법률용어라 score 안정적)
    # flag=지원불가면 main_category/sub_item이 "해당없음"이라 그걸로 검색하면 무의미함 —
    # 대신 지원불가 근거(금지 조항) 자체를 검색어로 써서 컴플라이언스 단계가 인용할 근거를 확보한다.
    # "한도/사용기준"과 "제출서류"를 한 쿼리에 섞으면 그 두 단어가 각자 다른 참고표(불인정기준 표 vs
    # 제출서류 표)를 무관하게 끌어올려서 서로를 오염시킨다 — 목적별로 분리해 검색한다.
    prohibition = gate_disallowed(classification, load_rules())
    if classification.get("flag") == "지원불가":
        # flag=지원불가면 sub_item이 "해당없음"이라 검색 재료가 없다. 고른 금지 항목의 원문으로 그 조항을 찾는다.
        # 원문을 못 받았으면 영수증 품목으로 찾는다(조항을 못 찾을 수 있음 — 컴플라이언스가 확인불가로 둔다).
        queries = [prohibition["quote"]] if prohibition else [f"{extracted.get('item') or ''} 지원 불가".strip()]
    else:
        sub_item = classification.get('sub_item') or ''
        queries = [
            f"{sub_item} 한도 사용기준",
            f"{sub_item} 제출서류",
        ]
    sources = []
    context = ""
    if any(queries):
        per_query_k = -(-top_k // len(queries)) + 1  # 올림 나눗셈 — 쿼리 개수(1개/2개)에 맞춰 스케일
        seen = {}
        for q in queries:
            query_vector = embed_texts([q], task="retrieval.query")[0]
            for hit in search(query_vector, top_k=per_query_k):
                if hit.id not in seen or hit.score > seen[hit.id].score:
                    seen[hit.id] = hit
        hits = sorted(seen.values(), key=lambda h: h.score, reverse=True)[:top_k]
        context_blocks = []
        for i, hit in enumerate(hits):
            p = hit.payload
            context_blocks.append(
                f"[문서 {i+1}] (출처: {p['source_file']} [{p.get('doc_tier_label', '미분류 문서')}] / {p.get('title','')}, score={hit.score:.3f})\n"
                f"{p['content']}"
            )
            sources.append({
                "score": round(hit.score, 4),
                "source_file": p["source_file"],
                "title": p.get("title", ""),
                "doc_tier": p.get("doc_tier", "unknown"),
                "doc_tier_label": p.get("doc_tier_label", "미분류 문서"),
            })
        context = "\n\n---\n\n".join(context_blocks)

    compliance_prompt = (
        f"[영수증 정보]\n"
        f"- 항목: {extracted.get('item')} / 상호: {extracted.get('vendor')} / "
        f"금액: {extracted.get('amount')}원 / 날짜: {extracted.get('date')}\n\n"
        f"[분류 결과]\n{classification.get('main_category')} > {classification.get('sub_item')} "
        f"(flag: {classification.get('flag')})\n\n"
        f"[참고 규정]\n{context or '(검색된 규정 없음)'}\n\n"
        "[지시] 위 분류가 참고 규정의 사용기준(한도/필요서류/절차)에 맞게 집행됐는지 검토하라."
    )
    compliance_resp = GEMINI_RECEIPT_COMPLIANCE_MODEL.generate_content(compliance_prompt, generation_config=GEMINI_CONFIG)
    try:
        compliance = json.loads(_strip_json_fence(compliance_resp.text))
    except (json.JSONDecodeError, ValueError) as e:
        raise RuntimeError(f"컴플라이언스 검토 실패 (JSON 파싱 오류): {e}")

    # 2-1. 컴플라이언스가 발견한 명시적 금지를 분류 단계로 역전파(override)
    # LLM이 "제출서류 표" 등을 금지 조항으로 오인해 override를 낼 수 있어(r011 사례),
    # citation에 PROHIBITION_MARKERS가 실제로 있을 때만 인정한다 — 문자열 검사는
    # LLM 판단이 아니라 코드로 확정할 수 있는 사실이므로 게이트한다.
    if compliance.get("override_flag") == "지원불가":
        if classification.get("flag") == "지원불가":
            # 분류 단계가 이미 지원불가 — override는 뒤집는 게 아니라 재확인(Rule 0)이므로 게이트 불필요
            compliance["override_noop"] = "flag 변화 없음 — 게이트 미적용"
        else:
            citation = compliance.get("citation") or ""
            if any(marker in citation for marker in PROHIBITION_MARKERS):
                classification["flag_before_override"] = classification.get("flag")
                classification["override_reason"] = citation
                classification["flag"] = "지원불가"
                classification["main_category"] = "해당없음"
                classification["sub_item"] = "해당없음"
            else:
                compliance["override_rejected"] = f"citation에 금지 표현 없음 — 게이트 차단: {citation!r}"
                if compliance.get("compliance_status") == "위반의심":
                    compliance["status_before_gate"] = compliance["compliance_status"]
                    compliance["compliance_status"] = "확인불가"

    # 3-1. 절대금액 캡 결정론적 판정 (LLM 판단과 별개 — 금액은 코드가 직접 계산)
    # grade/region은 현재 추출 단계가 뽑지 않으므로 항상 None으로 넘긴다 — LLM에게
    # 추론시키지 않고, 없는 채로 보수적으로(가장 관대한 등급 기본값) 판정한다.
    if classification.get("flag") == "지원불가":  # 애초에 지급 대상이 아니면 한도 비교는 의미 없음
        compliance["absolute_cap"] = {"status": "unknown", "rule": None, "limit": None, "actual": extracted.get("amount"),
                                      "reason": "지원불가 항목 — 한도 판정 안 함", "citation": None}
    else:
        compliance["absolute_cap"] = check_absolute_cap(
            classification.get("cap_target"), extracted.get("amount"),
            sub_item=classification.get("sub_item"), main_category=classification.get("main_category"),
        )

    # 4. 증빙서류 첨부 여부 매칭 (supporting_docs 있을 때만 수행)
    compliance["document_match"] = await _match_supporting_documents(
        compliance.get("required_documents") or [], supporting_docs
    )

    result = {
        "extracted": extracted,
        "classification": classification,
        "compliance": compliance,
        "sources": sources,
    }
    if extracted.get("claim"):  # 별지9호: 신청 내용과 부착 증빙 비교
        result["claim_check"] = compare_claim(extracted["claim"], extracted, classification)
    return result


def _norm_vendor(s) -> str:
    return re.sub(r"\(주\)|㈜|주식회사|\s", "", s or "")


def _norm_bimok(s) -> str:  # "대분류 / 국내여비(식비)", "대분류\n재료비"(표 칸 두 줄) → 세목만
    return re.split(r"[/\n]", re.sub(r"\(.*?\)", "", s or ""))[-1].strip()


def compare_claim(claim: dict, extracted: dict, classification: dict | None) -> list[dict]:
    """별지9호 위쪽 신청 내용 vs 붙은 증빙. 증빙 쪽을 못 읽은 값(None)은 불일치로 세지 않는다.
    사용목적은 의미 판단이 필요해 비교하지 않는다."""
    out = []

    def add(field, claimed, evidence):
        out.append({"field": field, "claimed": claimed, "evidence": evidence})

    if claim.get("date") and extracted.get("date") and claim["date"] != extracted["date"]:
        add("date", claim["date"], extracted["date"])
    if claim.get("amount") is not None and extracted.get("amount") is not None \
            and int(claim["amount"]) != int(extracted["amount"]):
        add("amount", claim["amount"], extracted["amount"])
    a, b = _norm_vendor(claim.get("vendor")), _norm_vendor(extracted.get("vendor"))
    if a and b and a not in b and b not in a:
        add("vendor", claim.get("vendor"), extracted.get("vendor"))
    sub = (classification or {}).get("sub_item")
    if claim.get("bimok") and sub and sub != "해당없음" and _norm_bimok(claim["bimok"]) != _norm_bimok(sub):
        add("bimok", claim["bimok"], sub)  # 지원불가(해당없음)는 flag가 이미 알려주므로 제외
    return out


# ── 정산보고서 일괄 검토 ─────────────────────────────────────

def _check_settlement_caps(category_totals: dict, sub_item_totals: dict, total_budget: int, rules: dict | None = None) -> list[dict]:
    """규칙 파일의 비율 한도로 비목별 계상비율 초과 여부 검증. 대상 이름은 대분류·세목 어느 쪽이든 공백 무시로 맞춘다."""
    rules = load_rules() if rules is None else rules
    cat = {_rnorm(k): v for k, v in category_totals.items()}
    sub = {_rnorm(k): v for k, v in sub_item_totals.items()}
    violations, seen = [], set()
    for rule in rules.get("ratio_caps", []):
        if rule["type"] == "min":  # A-08: 'N% 이상 계상'은 예산 편성표 기준이라 영수증 누계로는 판정 불가 → 건너뜀
            continue
        keys = tuple(sorted(_rnorm(t) for t in rule["targets"]))
        if (keys, rule["ratio"]) in seen:  # 같은 한도가 다른 문장에서 두 번 뽑힌 경우
            continue
        seen.add((keys, rule["ratio"]))
        amount = sum(cat[k] if k in cat else sub.get(k, 0) for k in set(keys))  # 대분류 이름이면 대분류 합계, 아니면 세목 합계
        ratio = amount / total_budget if total_budget else 0
        if ratio > rule["ratio"]:
            violations.append({
                "rule": rule["quote"],
                "keys": rule["targets"],
                "type": rule["type"],
                "threshold_ratio": rule["ratio"],
                "actual_ratio": round(ratio, 4),
                "actual_amount": amount,
            })
    return violations


async def review_settlement(files: list[tuple[bytes, str]], total_budget: int | None = None, top_k: int = 5) -> dict:
    """정산보고서(영수증 여러 건) 일괄 검토. 각 영수증은 classify_receipt() 로직을 그대로 재사용.
    total_budget 제공 시에만 비목별 계상비율 한도(규칙 파일 ratio_caps) 검증."""
    lines = []
    failed = []
    for content, filename in files:
        try:
            result = await classify_receipt(content, filename, top_k=top_k)
            lines.append({"filename": filename, **result})
        except Exception as e:  # K-02: 한 장 실패가 배치 전체를 죽이지 않게 격리. 쿼터 소진(429)은 나머지도 실패하므로 바로 중단
            if any(str(x).startswith("429 ") for x in (e, e.__cause__, e.__context__) if x):
                raise
            failed.append({"filename": filename, "error": f"{type(e).__name__}: {e}"})

    category_totals: dict[str, int] = {}
    sub_item_totals: dict[str, int] = {}
    for line in lines:
        if line["classification"] is None:  # is_receipt=false — 집계 제외
            continue
        amount = line["extracted"].get("amount") or 0
        main_category = line["classification"].get("main_category") or "해당없음"
        sub_item = line["classification"].get("sub_item") or "해당없음"
        category_totals[main_category] = category_totals.get(main_category, 0) + amount
        sub_item_totals[sub_item] = sub_item_totals.get(sub_item, 0) + amount

    cap_violations = []
    if total_budget:
        cap_violations = _check_settlement_caps(category_totals, sub_item_totals, total_budget)

    # 중복 증빙: 서로 다른 별지9호 페이지에 같은 영수증이 붙을 수 있어 파일 해시 대신 증빙 내용으로 묶는다
    groups: dict[tuple, list[str]] = {}
    for line in lines:
        e = line["extracted"]
        key = (_norm_vendor(e.get("vendor")), e.get("amount"), e.get("date"))
        if line["classification"] is not None and all(key):
            groups.setdefault(key, []).append(line["filename"])
    duplicates = [g for g in groups.values() if len(g) > 1]

    flagged_count = sum(1 for line in lines if line["classification"] and line["classification"].get("flag") == "지원불가")
    violation_count = sum(1 for line in lines if line["compliance"] and line["compliance"].get("compliance_status") == "위반의심")

    return {
        "lines": lines,
        "failed": failed,
        "category_totals": category_totals,
        "sub_item_totals": sub_item_totals,
        "total_budget": total_budget,
        "cap_violations": cap_violations,
        "duplicates": duplicates,
        "summary": {
            "total_lines": len(lines),
            "failed_lines": len(failed),
            "flagged_disallowed": flagged_count,
            "compliance_violations": violation_count,
            "cap_violations": len(cap_violations),
            "claim_mismatches": sum(1 for line in lines if line.get("claim_check")),
            "duplicates": len(duplicates),
        },
    }


# ── 리포트 ───────────────────────────────────────────────────

def _update_report(result: dict) -> None:
    report_path = OUTPUT_DIR / "processing_report.md"
    records = {}
    if report_path.exists():
        for line in report_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("| ") and not line.startswith("| 파일명") and not line.startswith("| ---"):
                parts = [p.strip() for p in line.strip("| ").split("|")]
                if len(parts) >= 4:
                    records[parts[0]] = parts

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    records[result["filename"]] = [result["filename"], str(result["chunks_count"]), now, "✅"]
    total = sum(int(r[1]) for r in records.values() if r[1].isdigit())

    lines = [
        "# PDF 처리 현황 보고서", f"최종 업데이트: {now}", "",
        "## 전체 요약", "| 항목 | 값 |", "|------|-----|",
        f"| 총 문서 수 | {len(records)} |", f"| 총 청크 수 | {total:,} |",
        f"| 마지막 처리 | {result['filename']} |", "",
        "## 문서별 상세", "| 파일명 | 청크 수 | 처리 일시 | 상태 |", "|--------|---------|-----------|------|",
    ]
    for r in sorted(records.values(), key=lambda x: x[0]):
        lines.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} |")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"📊 Report updated: {report_path}")
