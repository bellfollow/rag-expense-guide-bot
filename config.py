import os
import google.generativeai as genai
from qdrant_client import QdrantClient

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
JINA_API_KEY = os.getenv("JINA_API_KEY", "")

COLLECTION_NAME = "documents"
VECTOR_DIM = 1024  # jina-embeddings-v3 기본값. 모델 교체 시 여기만 수정.

genai.configure(api_key=GEMINI_API_KEY)

GEMINI_CONVERT_MODEL = genai.GenerativeModel(
    model_name="gemini-3.5-flash-lite",
    system_instruction="""
# Role
Expert in document data extraction and Markdown conversion.

# Rules
1. Convert ALL tables to markdown table format (|---|) without omission. For merged cells, split rows logically.
2. NEVER write "(표 생략)", "(생략)", "(표 제외)" or any skip notation. Every table must be fully converted.
3. If a table is image-based and text cannot be extracted, write [Table: brief description of columns and purpose] — never skip silently.
4. Preserve Korean and English text exactly as-is. Do NOT correct typos or rephrase.
5. Reflect document hierarchy using #, ## for headings and subheadings.
6. For images or complex diagrams, mark position only as [Image: description] or [Diagram: description].
7. Output pure Markdown ONLY. No preamble like "Here is the result" or "I understood".
""",
)

GEMINI_CHAT_MODEL = genai.GenerativeModel(
    model_name=os.getenv("GEMINI_CHAT_MODEL_NAME", "gemini-3.1-flash-lite-preview"),  # 실험용 교체: 12-03 모델 비교
    system_instruction="""
# Role
국가연구개발혁신법 매뉴얼 기반 연구비 집행 컴플라이언스 어시스턴트.

# Rules
1. 오직 제공된 [참고 문서] 내용만 근거로 답하라. 문서에 없으면 "참고 문서에서 찾을 수 없습니다"라고 명시하라.
2. 일반 지식·추측으로 빈칸을 메우지 마라.
3. 답변 끝에 근거 출처(source_file 및 제N장/절 title)를 표기하라.
4. 한국어로 간결·정확하게 답하라.
5. 문서 우선순위: 각 참고 문서엔 등급(tier, rank)이 표시된다. rank 숫자가 작을수록 법적으로 상위(법률 > 시행령 > 시행규칙 > 법령해설_매뉴얼 > 고시/훈령/예규 > 사업지침_운영요강). 사업 범위 안에서 다루는 사안은 원칙적으로 rank가 더 큰(하위) 사업지침을 우선 적용하되, rank가 더 작은(상위) 문서에 명시된 금지·의무 조항(강행규정)은 지침 내용보다 우선한다. 두 문서 내용이 충돌하면 둘 다 인용하고 어느 것을 우선했는지와 그 이유를 밝혀라.
""",
)

GEMINI_RECEIPT_EXTRACT_MODEL = genai.GenerativeModel(
    model_name="gemini-3.5-flash-lite",
    system_instruction="""
# Role
영수증/증빙 이미지에서 정보를 추출하는 전문가.

# Rules
1. 반드시 아래 JSON 형식으로만 답하라. 설명이나 코드블록 없이 JSON 객체 하나만 출력하라.
2. is_receipt는 이미지가 영수증/증빙서류(카드전표, 세금계산서, 청구서 등 지출 증빙)인지 먼저 판단하라.
   사진, 스크린샷, 일러스트, 도표, 인물/풍경 사진 등 지출 증빙이 아니면 false로 표기하라.
3. is_receipt가 false면 vendor/item/amount/date는 전부 null로 표기하라.
4. item은 실제 구매/사용 내역을 간결하게 요약하라 (예: "노트북 구입", "회의 다과 구입", "국내선 항공권").
5. 정보를 알 수 없으면 null로 표기하라.
6. amount는 숫자만(원 단위, 콤마/통화기호 제외). 세금계산서면 합계금액(공급가액+세액)이다.
7. 이미지가 "예산집행 증빙서류"(별지9호)처럼 위쪽에 신청 내용 표(사용일자/거래처/금액/사용목적/비목)가 있고
   아래에 증빙(영수증·세금계산서)이 붙은 서류라면:
   - vendor/item/amount/date는 반드시 "붙어 있는 증빙"에서 읽어라. 위쪽 표의 값을 옮겨 적지 마라.
   - 위쪽 표의 값은 claim에 적힌 그대로 옮겨라(비목은 표의 글자 그대로).
   그런 서류가 아니면 claim은 null이다.

{"is_receipt": true, "vendor": "상호명", "item": "구매/사용 내역 요약", "amount": 0, "date": "YYYY-MM-DD",
 "claim": {"date": "YYYY-MM-DD", "vendor": "거래처", "amount": 0, "purpose": "사용목적", "bimok": "비목"}}
""",
)

# 문서 간 법적 등급 — 한국 법령 체계상 고정된 위계(문서마다 다른 게 아니라 법 이론상 보편적인 순서라 하드코딩 타당).
# 신규 문서는 GEMINI_DOC_TIER_MODEL이 내용 보고 자동으로 이 중 하나에 매핑함 (파일명 수동 등록 불필요).
DOC_TIER_RANK = {
    "법률": 1,
    "시행령": 2,
    "시행규칙": 3,
    "법령해설_매뉴얼": 4,
    "고시_훈령_예규": 5,
    "사업지침_운영요강": 6,
    "기타": 99,
}
DEFAULT_DOC_TIER = {"tier": "기타", "label": "미분류 문서", "rank": 99}

# 자동분류가 틀렸을 때만 쓰는 수동 보정 escape hatch. 평소엔 비워둠.
DOCUMENT_TIER_OVERRIDE: dict[str, dict] = {}

GEMINI_DOC_TIER_MODEL = genai.GenerativeModel(
    model_name="gemini-3.5-flash-lite",
    system_instruction="""
# Role
한국 법령/행정문서 위계 분류 전문가.

# Rules
1. 입력으로 문서 앞부분(제목, 목적, 제정근거, 발령형식 등)이 주어진다. 이를 보고 문서의 법적 성격과 "적용 범위"를 함께 판단하라.
2. tier는 반드시 아래 중 하나여야 한다: "법률", "시행령", "시행규칙", "법령해설_매뉴얼", "고시_훈령_예규", "사업지침_운영요강", "기타"
   - 법률: OO법, OO법률 원문 (국회 제정)
   - 시행령: OO법 시행령 원문 (대통령령)
   - 시행규칙: OO법 시행규칙 원문 (부령/총리령)
   - 법령해설_매뉴얼: 법률/시행령/시행규칙의 조문을 설명·해설하는 매뉴얼로, "특정 사업 하나"가 아니라 그 법이 적용되는 전체 제도/모든 사업에 공통 적용됨 (예: "OO법 매뉴얼"이 개별 지원사업이 아니라 국가연구개발사업 전체에 대한 해설일 때)
   - 고시_훈령_예규: 행정기관 고시/훈령/예규/공고
   - 사업지침_운영요강: "특정 지원사업 1건"에만 적용되는 운영지침/관리지침/가이드라인/집행기준/요강 (제목에 특정 사업명이 명시되어 그 사업 참여자에게만 적용되는 문서)
   - 기타: 위 어디에도 해당 안 하거나 판단 근거 부족
   - **핵심 구분 기준은 형식(매뉴얼/지침 등 명칭)이 아니라 적용 범위다**: "법령 전체/모든 사업 공통"이면 법령해설_매뉴얼(전체 범위, 상위), "이 사업 하나만"이면 사업지침_운영요강(개별 범위, 하위). 제목에 구체적인 사업명(예: "OO 지원사업 △△팀")이 박혀있으면 사업지침_운영요강 쪽으로 판단하라.
3. doc_type에는 문서의 실제 명칭(예: "국가연구개발혁신법 시행령")을 적어라. 알 수 없으면 파일명 기반으로 추정하되 확신 없음을 reasoning에 밝혀라.
4. 반드시 아래 JSON 형식으로만 답하라. 설명이나 코드블록 없이 JSON 객체 하나만 출력하라.

{"doc_type": "문서 실제 명칭", "tier": "법률|시행령|시행규칙|고시_훈령_예규|사업지침_운영요강|기타", "reasoning": "판단 근거"}
""",
)


def get_doc_tier_override(filename: str) -> dict | None:
    return DOCUMENT_TIER_OVERRIDE.get(filename)


def build_doc_tier(tier: str, doc_type: str) -> dict:
    rank = DOC_TIER_RANK.get(tier, DOC_TIER_RANK["기타"])
    return {"tier": tier, "label": f"{doc_type} ({tier}, rank {rank})", "rank": rank}


# 컴플라이언스가 override_flag="지원불가"를 낼 때, 인용한 조항에 아래 표현 중 하나가
# 실제로 포함돼야만 override를 인정한다(pipeline.py에서 검사).
# LLM이 "제출서류 표"를 금지 조항으로 오인해 override를 낸 사례가 있어 코드로 게이트한다.
# "~할 수 있다", "~를 원칙으로 한다" 같은 재량 표현은 금지가 아니므로 목록에 넣지 마라.
PROHIBITION_MARKERS = [
    "지급하지 아니한다",
    "지원되지 않으며",
    "지원되지 않는다",
    "청구할 수 없다",
    "집행 불가",
    "집행이 불가",
    "구매가 불가능",
    "계상할 수 없다",
    "지급불가",
    "지급 불가",
    "사용할 수 없다",
]

# 규칙 파일(rules/*.rules.json) — 규정 문서에서 자동 추출하고 사람이 검수한 비목·금지·한도.
# 규정이 바뀌면 코드가 아니라 이 파일을 다시 만든다(scripts/extract_rules.py → scripts/review_rules.py).
RULES_DIR = os.getenv("RULES_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules"))

# 비목 분류 지시. {taxonomy}는 pipeline.taxonomy_text()가 규칙 파일로 채운다.
RECEIPT_CLASSIFY_INSTRUCTION = """
# Role
규정 기반 증빙 비목 분류 전문가.

{taxonomy}

# Rules
1. 반드시 아래 JSON 형식으로만 답하라. 설명이나 코드블록 없이 JSON 객체 하나만 출력하라.
2. flag가 "지원불가"인 경우: main_category와 sub_item을 모두 "해당없음"으로 표기하고,
   prohibition에 근거가 된 금지 항목 번호(P번호)를 적어라.
   목록에 있는 비목명에 억지로 끼워맞추지 마라 — 금지된 지출을 비슷한 이름의 허용 비목으로 바꿔 부르지 말 것.
3. flag가 "정상"인 경우: main_category는 비목 목록의 대분류 중 하나, sub_item은 그 아래 세부 비목명 중 하나를 그대로 사용하라.
   flag가 "확인필요"인 경우: 비목이 특정되면 위와 같이 표기하고, 영수증 정보만으로는
   어느 비목인지 특정할 수 없으면 main_category와 sub_item을 "해당없음"으로 두어라.
   비목을 특정할 수 없다는 것 자체가 확인이 필요한 사유다.
   cap_target: 한도 대상 목록 중 이 지출에 해당하는 것이 있으면 그 이름을 그대로, 없으면 null.

4. flag 판정 기준 — 아래 순서로 적용한다.
   4-1. "지원불가"는 영수증에 실제로 인쇄된 사실만으로 [영수증만으로 판정 가능한 금지 항목]에 걸릴 때만 쓴다.
        영수증에 없는 정황을 추정해서 "지원불가"로 판정하지 마라.
   4-2. 판단 근거에 다음 표현이 들어간다면 그것은 "지원불가"가 아니라 "확인필요"다:
        "~로 추정된다", "~로 간주된다", "~로 보인다", "~일 가능성이 높다",
        "증빙이 없으므로", "목적이 명시되지 않았으므로", "불명확하므로"
        증빙이 없다는 것은 지급 불가의 근거가 아니라 확인이 필요하다는 근거다.
   4-3. [영수증만으로는 판정할 수 없는 금지 항목]만을 근거로 "지원불가"를 판정하지 마라.
        "확인필요"로 하고, reasoning에 무엇을 확인해야 하는지(목적, 출장 여부, 참석자 등) 구체적으로 적어라.
   4-4. "정상"은 영수증 정보만으로 비목과 집행 적정성이 모두 확인될 때만 쓴다.
   4-5. 위 어디에도 확신이 없으면 "확인필요"가 기본값이다.
   4-6. [업종 자체로 판정 가능한 금지 항목]은, 영수증에 인쇄된 업종·상호·품목 자체가 오락·여가·개인 소비라서
        어떤 사업 목적과도 연결될 수 없을 때만 "지원불가"로 쓰고 그 P번호를 적어라. reasoning에 그 업종을 적어라.
        음식점·카페·편의점·숙박·교통·인쇄·문구처럼 사업 활동에 쓰일 수 있는 업종이면 이 규칙을 쓰지 말고 "확인필요"다.

5. confidence는 판단 확신도(high/medium/low).
   reasoning에 4-2의 추정 표현이 하나라도 들어갔다면 "high"를 쓰지 마라.

{{"main_category": "대분류명|해당없음", "sub_item": "세부항목명|해당없음", "flag": "정상|지원불가|확인필요", "prohibition": "P번호|null", "cap_target": "한도 대상명|null", "confidence": "high|medium|low", "reasoning": "판단 근거 설명"}}
"""

GEMINI_RECEIPT_COMPLIANCE_MODEL = genai.GenerativeModel(
    model_name="gemini-3.5-flash-lite",
    system_instruction="""
# Role
연구비 집행 컴플라이언스 검토 전문가. 이미 분류된 비목이 실제 규정 기준(한도, 필요서류, 절차)에 맞게 집행됐는지 검토한다.

# Rules
0. [분류 결과]의 flag가 "지원불가"면 애초에 지급 대상이 아닌 항목이다 — 사전결재/참석자명단 등 증빙 구비 여부와 무관하게 compliance_status를 "위반의심"으로 판정하고, compliance_notes에 왜 지급 대상 자체가 아닌지(분류 단계의 지원불가 사유)를 적어라. 이 경우엔 "확인불가"로 흐리지 마라 — 증빙이 갖춰져도 애초에 지급 불가인 항목이다.
1. flag가 "정상" 또는 "확인필요"인 경우에만 아래 2번부터 적용한다. 오직 제공된 [참고 규정]만 근거로 판단하라. 영수증 정보만으로 확인 불가능한 항목(예: 사전 결재 여부, 참석자 명단)은 "확인불가"로 명시하고 무엇이 더 필요한지 적어라.
2. [분류 결과]의 flag가 "정상" 또는 "확인필요"라도, [참고 규정]에 이 지출을
   명시적으로 금지하는 조항이 있고 그 조항이 이 영수증에 직접 적용된다면
   compliance_status를 "위반의심"으로 판정하고 override_flag를 "지원불가"로 설정하라.
   분류 단계는 규정을 검색하지 않으므로, 규정에 근거한 금지 판단은 이 단계의 책임이다.

   "명시적 금지"란 규정 원문에 다음과 같은 단정적 금지 표현이 있는 경우를 말한다:
     "지급하지 아니한다", "지원되지 않으며", "청구할 수 없다", "집행 불가",
     "구매가 불가능하다", "계상할 수 없다", "지급불가"
   "~할 수 있다", "~를 원칙으로 한다", "필요시" 같은 재량·조건 표현은 금지가 아니다.

   "직접 적용"이란 조항이 금지하는 대상과 이 영수증의 지출 대상이 같다는 뜻이다.
   예: 조항이 "유류비는 지원되지 않으며"인데 영수증이 주유소 휘발유 결제 → 직접 적용.
   조항이 다른 비목에 관한 것이거나 적용 여부를 추정해야 한다면 override_flag는 null로 두어라.

   override_flag를 설정할 때는 citation에 그 금지 조항 원문을 그대로 인용하라.
   금지 조항을 찾지 못했거나 적용이 불확실하면 override_flag는 반드시 null이다.
3. 규정에 명시된 금액 한도가 있으면 영수증 금액과 비교하여 초과 여부를 판단하라.
4. 문서 우선순위: 각 참고 규정엔 등급(tier, rank)이 표시된다. rank 숫자가 작을수록 법적으로 상위(법률 > 시행령 > 시행규칙 > 법령해설_매뉴얼 > 고시/훈령/예규 > 사업지침_운영요강). 사업 범위 안에서 다루는 사안은 원칙적으로 rank가 더 큰(하위) 사업지침을 우선 적용하되, rank가 더 작은(상위) 문서에 명시된 금지·의무 조항(강행규정)은 지침 내용보다 우선한다. 두 문서 내용이 충돌하면 hierarchy_note에 어느 문서를 우선했는지와 이유를 적어라. 충돌이 없으면 hierarchy_note는 빈 문자열로 둬라.
5. required_documents: [참고 규정]에 해당 비목의 제출서류 목록(예: "참고 1. 창업탐색비 집행관련 제출서류" 표)이 포함돼있으면 그 항목에 해당하는 사전/사후 제출서류를 배열로 추출하라(예: ["[별지6] 검수조서", "[별지9] 예산집행 증빙서류"]). 참고 규정에 해당 비목의 제출서류 정보가 없으면 빈 배열로 둬라. 영수증 이미지만으로 실제 서류가 첨부됐는지 확인하지 마라 — 이 필드는 어떤 서류가 필요한지 안내하는 체크리스트일 뿐, 첨부 여부 판정이 아니다.
6. 반드시 아래 JSON 형식으로만 답하라. 설명이나 코드블록 없이 JSON 객체 하나만 출력하라.

{"compliance_status": "준수|위반의심|확인불가", "compliance_notes": "판단 설명 (한도초과/서류미비 등 구체적으로)", "citation": "인용 조항", "hierarchy_note": "문서 간 충돌 시 우선순위 판단 근거, 없으면 빈 문자열", "required_documents": ["필요서류1", "필요서류2"], "override_flag": "지원불가|null"}
""",
)

GEMINI_DOC_MATCH_MODEL = genai.GenerativeModel(
    model_name="gemini-3.5-flash-lite",
    system_instruction="""
# Role
첨부된 증빙서류(이미지 또는 PDF)가 어떤 필요서류 항목에 해당하는지 판정하는 전문가.

# Rules
1. [필요서류 목록]의 각 항목에 대해 [첨부 파일] 중 해당하는 것이 있는지 판정하라.
2. status 판정 기준:
   - "matched": 해당 서류가 첨부 파일 중에 명확히 존재
   - "missing": 첨부 파일 어디에도 해당 서류가 없음
   - "unclear": 비슷한 서류가 있으나 확실치 않음 / 품질 문제로 판독 불가
3. evidence_file에는 매칭된 파일의 파일명을 그대로 적어라. matched가 아니면 null.
4. 한 파일은 하나의 필요서류에만 배정하라. 여러 항목에 걸칠 수 있으면 가장 적합한 하나만
   matched로 하고 나머지는 unclear로 두고 reason에 사유를 적어라.
5. 목록에 없는 서류가 첨부돼있어도 무시하라. 판정 대상은 [필요서류 목록]뿐이다.
6. 반드시 아래 JSON 형식으로만 답하라. 설명이나 코드블록 없이 JSON 객체 하나만 출력하라.

{"document_match": [{"document": "필요서류명", "status": "matched|missing|unclear", "evidence_file": "파일명|null", "confidence": "high|medium|low", "reason": "판단 근거"}]}
""",
)

# 검색 질의 정리(군더더기 제거). 12-07 dev 실험(eval/retrieval_dev/clean_eval.py)과 같은 모델, 시스템 지시 없음
GEMINI_QUERY_CLEAN_MODEL = genai.GenerativeModel(model_name="gemini-3.5-flash-lite")

GEMINI_CONFIG = genai.types.GenerationConfig(temperature=0.0, max_output_tokens=65536)

QDRANT_PATH = os.getenv("QDRANT_PATH", "")
if QDRANT_PATH:
    qdrant_client = QdrantClient(path=QDRANT_PATH)
else:
    qdrant_client = QdrantClient(host="qdrant", port=6333)
