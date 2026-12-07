# eval/ — 평가셋과 측정 도구

영수증 판정 파이프라인을 채점하고, 실패 원인을 국소화하는 도구.

## 전제

앱이 떠 있어야 한다. 레포/venv/도커 구성과 무관하게 HTTP로만 호출한다.

```bash
curl http://localhost:5000/          # 앱
curl http://localhost:6333/collections  # Qdrant
```

## 파일

| 파일 | 역할 |
|---|---|
| `labels_prefilled.csv` | 31장 정답 라벨 (`file` 컬럼이 이미지 파일명) |
| `labels_nonreceipt.csv` | 비영수증 negative set 37장 정답 라벨 (`.venv`에 우연히 섞여있던 라이브러리 샘플 이미지) |
| `run_eval.py` | 채점. 다수결 베이스라인 · macro recall · 건별 판정 근거 출력. `is_receipt` 오탐(실제 영수증을 거절)도 함께 검사 |
| `run_eval_nonreceipt.py` | `is_receipt` 거절 채점. `run_eval.py`와 달리 `.venv`를 필터링하지 않고 인덱싱한다 |
| `variance_probe.py` | 같은 이미지를 N회 태워 **단계별 동일성** 비교. 분산이 어느 단계에서 시작하는지 국소화 |
| `survey_all.py` | 미검토 사진을 태워 분포만 확인 (평가셋 확장 여지 판정용) |
| `parse_qna.py` | `manual/QnA/`의 외부 Q&A(KEIT FAQ CSV + 정부연구비 사례집 PDF)를 `qna_pool.csv` 후보 풀로 합침. 라벨은 붙이지 않음. 의존성: `pip install -r eval/requirements.txt`, 실행: `python eval/parse_qna.py` |
| `label_qna.py` | `qna_pool.csv` → `qna_pool_labeled.csv`(로컬, 전체)와 `labels_qna.csv`(커밋 대상). casebook `short_answer`를 규칙으로 가능/불가/조건부/안내에 매핑하고 `LABEL_OVERRIDE` 수동 판정을 우선 적용(note=manual). 실행: `python eval/label_qna.py` |
| `link_qna_chunks.py` | casebook 87건(excluded 제외)이 인덱스로 답 가능한지 **Neon**에게 판정시키는 2단계. `export --qdrant <복사본>`(`py -3.12`)이 question으로 top-5를 검색해 `judge_in/<qid>.md`(질문·short_answer·청크 전문·판정 기준·출력 스키마)와 `judge_retrieved.json`을 만들고 `art_match`를 계산한다. Neon이 `judge_out/<qid>.json`을 쓰면 `import`가 스키마·supporting이 retrieved 안인지·Y인데 supporting 비었는지를 검증해 `answerable_in_index`(Y/N_cov/N_ver, 걸리면 `?`)·`gold_chunk_ids`·`judge=neon`을 채운다. `judge_in/`은 gitignore. **2차 판정**: 1차가 N_cov인 행만 `export2 --qdrant <복사본>`(`py -3.12`)이 같은 question으로 검색해 1차 top-5를 뺀 6~15위 10개로 `judge_in2/<qid>.md`와 `judge_retrieved2.json`(qid → [{id, rank}])을 만들고(1차 Y 행의 `gold_rank`도 여기서 채움), Neon이 `judge_out2/<qid>.json`을 쓰면 `import2`가 1차와 같은 검증(supporting ⊆ 6~15위, evidence substring)으로 `cov_type`·`gold_chunk_ids2`·`gold_rank`를 채운다. `judge_in2/`는 gitignore. `judge_human/<qid>.json`이 있으면 `judge_out`보다 우선 적용(`judge=human`). 스키마·supporting⊆retrieved·evidence 검증은 동일. 2차는 `judge_human2/<qid>.json`이 `judge_out2`보다 우선(supporting은 6~15위 안, 적용된 qid는 실행 출력에 표시) |
| `human_review_20261201.csv` | 미결 28건 사람 검수 원본(`qid,stage,choice`). 사례집 해설과 챗봇이 찾은 규정집 문장을 비교해 `same`/`partial`/`different` 중 하나를 고른 결과(검수자: 전직 실무자 1명, Notion에서 진행). `same`→Y, `different`→N_cov로 `judge_human*/`에 반영했고, `partial`은 `qna_set.csv`에서 ambiguous로 분류 |
| `classify_bimok.py` | 질문→비목 분류 실험. 레포 루트 `bimok_definitions.md`(매뉴얼 각 절 "가. 사용용도" 원문, 비목 10개. `/chat` twostage 모드도 사용)만 LLM에 주고 질문을 분류해 사례집 category와 비교한다. 결과는 `bimok_run*.jsonl`(gitignore) |
| `build_qna_set.py` | `labels_qna.csv` → `qna_set.csv`(`qid,bucket,gold_chunk_ids,gold_rank`). 사례집 판정 행을 `answerable`(1차 Y·retrieval_miss) / `no_answer`(coverage_gap) / `ambiguous`(?·N_ver·cov_unsure·사람 검수 불확실)로 나눈다. 원문은 넣지 않는다 |
| `run_qna_chat.py` | `qna_set.csv` 질문을 `/chat`에 태워 `qna_chat_run*.jsonl`로 저장(이어 실행 지원). 질문 원문은 로컬 `manual/QnA/qna_pool.csv`에서 읽는다 |
| `grade_qna.py`, `qna_grade_*_v2.csv` | LLM 채점(`gemini-3.5-flash`, run1에서 Claude 채점과 분류 정오 94%·정답 92% 일치). v2는 87건 전부를 사례집 결론과 비교해 `outcome`(맞음/기권/틀림/부분)을 매긴다. 채택 기준은 `document/PROJECT_STATUS.md` 12-01 '채택 기준' |
| `qna_grade_run*.csv` | 답변 채점(`qid,bucket,resp_type,type_ok,correct`). `resp_type` A=단정/C=조건부/N=자료에 없음, 정답 유형은 answerable→A·C, no_answer→N, ambiguous→C·N. `correct`는 answerable만 O/△/X(사례집 결론과 일치 여부) |
| `judge_out/`, `judge_out2/`, `judge_human/`, `judge_human2/` | 판정 원본(청크 id·verdict·evidence). 커밋 대상. `judge_in/`은 청크 전문이라 제외 |
| `labels_qna.csv` | 외부 Q&A 라벨 요약 (`qid,label,status,answerable_in_index,note,gold_chunk_ids,art_match,judge,judge_reason,gold_chunk_ids2,cov_type,gold_rank`). `answerable_in_index`·`gold_chunk_ids`·`judge`·`judge_reason`은 `link_qna_chunks.py import`가 채운다. `judge_reason`은 검증을 통과하면 빈칸, 아니면 사유 토큰(`judge_unsure`, `evidence_not_found`, `not_in_retrieved`, `y_without_supporting`, `schema`, `bad_json`)이고 이때 `answerable_in_index`는 `?`. `art_match`는 export가 해설 인용 조문 대조 결과(Y/N/?)로 채움. `gold_chunk_ids2`·`cov_type`·`gold_rank`는 2차 판정이 채운다. `cov_type`은 2차 Y→`retrieval_miss`(근거가 인덱스에 있는데 top-5 밖), N_cov→`coverage_gap`, ?(검증 실패 포함)→`cov_unsure`, N_ver→`version_conflict`. `gold_rank`는 근거 청크의 순위(1차 Y는 supporting 중 최고 순위 1~5, 2차 Y는 6~15). 2차 supporting은 1차 컬럼(`answerable_in_index`, `gold_chunk_ids`)을 덮어쓰지 않고 `gold_chunk_ids2`에 따로 둔다. `label_qna.py`를 다시 돌려도 이 컬럼들은 보존된다 |

원본 Q&A(`manual/QnA/`)는 gitignore 대상이다. 재현하려면 원본 CSV/PDF를 `manual/QnA/`에 두고 `parse_qna.py` → `label_qna.py` 순서로 실행한다.

**영수증 이미지는 커밋하지 않는다.** 실물이라 개인정보가 들어 있다.
`--images`로 로컬 경로를 지정한다.

## 사용

```bash
# 채점 (1회)
python eval/run_eval.py --api http://localhost:5000 \
  --labels eval/labels_prefilled.csv --images <영수증 폴더>

# 분산 확인 — 같은 이미지 3회, 단계별 동일성
python eval/variance_probe.py --api http://localhost:5000 \
  --labels eval/labels_prefilled.csv --images <영수증 폴더> --ids r001 r002 r004

# 미검토 사진 분포 조사
python eval/survey_all.py --api http://localhost:5000 \
  --exclude eval/labels_prefilled.csv --images <영수증 폴더>

# 비영수증 거절(is_receipt) 채점 — .venv가 들어있는 폴더를 --images로 지정
python eval/run_eval_nonreceipt.py --api http://localhost:5000 --images <.venv 상위 폴더>
```

`run_eval.py`와 `survey_all.py`는 결과를 jsonl에 append하므로 중간에 죽어도 이어서 실행된다.
실패한 건은 재실행 시 자동 재시도된다.

## 판정 기준

**개선은 3회 반복으로만 인정한다.** 1회 측정 결과로 채택/롤백을 판단하지 마라.

```
채택 조건: 3회 최솟값 > 이전 3회 최댓값
```

동일 코드로 3회 돌렸을 때 macro recall이 48~82%로 흔들린 적이 있다.
그 34%p 안에서 네 번의 수정을 "개선/악화"로 잘못 판정했다.
(`document/FINDINGS_2026-08-28_variance.md` 참조)

## 보는 순서

```
1. 단일 클래스 수렴 검사   출력 종류가 1개면 붕괴. 정확도가 높아도 성능이 아니다
2. macro recall           클래스 불균형에 눌리지 않는 값. 판정은 이것으로
3. 클래스별 재현율         어느 클래스를 놓치는가
4. override 효과 / 게이트  분류가 맞춘 것과 컴플라이언스가 구제한 것을 분리
5. 판정 근거              집계값이 같아도 구성이 다르면 여기서 드러난다
```

`survey_all.py`의 모델 판정을 **정답 라벨로 쓰지 마라.** 후보 선별용이다.
모델 출력을 라벨로 쓰면 시스템이 자기 답을 채점하는 순환이 된다.
