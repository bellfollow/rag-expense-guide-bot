import math
import re
import uuid
from collections import Counter

import requests
from qdrant_client.models import (
    Distance, VectorParams, PointStruct,
    Filter, FieldCondition, MatchValue, FilterSelector, HasIdCondition,
)
from config import JINA_API_KEY, COLLECTION_NAME, VECTOR_DIM, qdrant_client, DEFAULT_DOC_TIER


JINA_EMBED_URL = "https://api.jina.ai/v1/embeddings"
JINA_MODEL = "jina-embeddings-v3"
_bm25 = None  # BM25 색인 캐시. 조각이 바뀌는 함수(저장·삭제·tier 변경)에서 None으로 비운다


def embed_texts(texts: list[str], task: str = "retrieval.query") -> list[list[float]]:
    resp = requests.post(
        JINA_EMBED_URL,
        headers={"Authorization": f"Bearer {JINA_API_KEY}", "Content-Type": "application/json"},
        json={"model": JINA_MODEL, "task": task, "dimensions": VECTOR_DIM, "input": texts},
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Jina 임베딩 실패: {resp.status_code} {resp.text[:200]}")
    return [d["embedding"] for d in resp.json()["data"]]


def init_collection() -> None:
    try:
        exists = any(
            c.name == COLLECTION_NAME
            for c in qdrant_client.get_collections().collections
        )
        if not exists:
            qdrant_client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=VectorParams(size=VECTOR_DIM, distance=Distance.COSINE),
            )
            print(f"✅ Collection '{COLLECTION_NAME}' created (dim={VECTOR_DIM})")
        else:
            print(f"✅ Collection '{COLLECTION_NAME}' already exists")
    except Exception as e:
        print(f"⚠️ Qdrant init error: {e}")


def get_stored_files() -> set[str]:
    try:
        result = qdrant_client.scroll(collection_name=COLLECTION_NAME, with_payload=True, limit=10000)
        return {p.payload.get("source_file", "") for p in result[0] if p.payload.get("source_file")}
    except Exception:
        return set()


def delete_chunks_for_file(filename: str) -> None:
    global _bm25
    _bm25 = None
    result = qdrant_client.delete(
        collection_name=COLLECTION_NAME,
        points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="source_file", match=MatchValue(value=filename))])
        ),
    )
    print(f"🗑️ Deleted chunks for {filename}: {result}")


def store_chunks(chunks: list[str], embeddings: list[list[float]], filename: str, doc_tier: dict | None = None) -> int:
    global _bm25
    _bm25 = None
    doc_tier = doc_tier or DEFAULT_DOC_TIER
    points = [
        PointStruct(
            id=str(uuid.uuid4()),
            vector=embedding,
            payload={
                "content": chunk,
                "source_file": filename,
                "chunk_index": idx,
                "char_count": len(chunk),
                "doc_tier": doc_tier["tier"],
                "doc_tier_label": doc_tier["label"],
                "doc_tier_rank": doc_tier["rank"],
            },
        )
        for idx, (chunk, embedding) in enumerate(zip(chunks, embeddings))
    ]
    qdrant_client.upsert(collection_name=COLLECTION_NAME, points=points)
    print(f"✅ Stored {len(points)} vectors for {filename}")
    return len(points)


def set_doc_tier_for_file(filename: str, doc_tier: dict) -> None:
    """재임베딩 없이 특정 파일의 기존 포인트에 doc_tier 계열 payload만 갱신."""
    global _bm25
    _bm25 = None
    qdrant_client.set_payload(
        collection_name=COLLECTION_NAME,
        payload={
            "doc_tier": doc_tier["tier"],
            "doc_tier_label": doc_tier["label"],
            "doc_tier_rank": doc_tier["rank"],
        },
        points=Filter(must=[FieldCondition(key="source_file", match=MatchValue(value=filename))]),
    )
    print(f"✅ doc_tier updated for {filename}: {doc_tier['label']}")


def search(query_vector: list[float], top_k: int = 5) -> list:
    return qdrant_client.search(
        collection_name=COLLECTION_NAME,
        query_vector=query_vector,
        limit=top_k,
    )


def _bigrams(text: str) -> list[str]:  # 형태소 분석기 없이 글자 2-gram (공백 낀 쌍 제외)
    text = re.sub(r"\s+", " ", text)
    return [text[i:i + 2] for i in range(len(text) - 1) if " " not in text[i:i + 2]]


def bm25_search(query: str, top_k: int = 15, k1: float = 1.5, b: float = 0.75) -> list[str]:
    """전체 조각에 BM25를 매겨 상위 top_k의 point id를 돌려준다. 조각 수백 개라 매번 전수 계산."""
    global _bm25
    if _bm25 is None:
        pts = qdrant_client.scroll(collection_name=COLLECTION_NAME, with_payload=True, limit=10000)[0]
        docs = [Counter(_bigrams(p.payload["content"])) for p in pts]
        _bm25 = ([str(p.id) for p in pts], docs, Counter(t for d in docs for t in d),
                 sum(sum(d.values()) for d in docs) / max(len(docs), 1))
    ids, docs, df, avg = _bm25
    qt, n = set(_bigrams(query)), len(docs)

    def score(d):
        dl = sum(d.values())
        return sum(math.log(1 + (n - df[t] + .5) / (df[t] + .5)) * d[t] * (k1 + 1) / (d[t] + k1 * (1 - b + b * dl / avg))
                   for t in qt if t in d)
    scores = [score(d) for d in docs]
    return [ids[i] for i in sorted(range(n), key=lambda i: -scores[i])[:top_k]]


def hybrid_search(query: str, query_vector: list[float], top_k: int = 5, pool: int = 15, k: int = 60,
                  extra: list[tuple[str, list[float]]] = ()) -> list:
    """의미 검색 top-pool과 BM25 top-pool을 RRF(1/(k+순위))로 합친다.
    dev 세트 200건 핵심 조각 top5: 의미 158 → RRF 168 (eval/retrieval_dev/rerank_eval.py).
    extra: 같은 질문의 다른 표현(정리한 질의 등) (텍스트, 벡터). 각각의 의미·BM25 순위도 같이 합친다.
    반환은 search()와 같은 ScoredPoint(score는 원 질의 벡터와의 코사인 유사도), 순서는 RRF 순."""
    sem = search(query_vector, top_k=pool)
    lists = [[str(h.id) for h in sem], bm25_search(query, top_k=pool)]
    for q, v in extra:
        lists += [[str(h.id) for h in search(v, top_k=pool)], bm25_search(q, top_k=pool)]
    fused = {}
    for ranked in lists:
        for r, pid in enumerate(ranked):
            fused[pid] = fused.get(pid, 0) + 1 / (k + r + 1)
    top = sorted(fused, key=lambda pid: -fused[pid])[:top_k]
    by_id = {str(h.id): h for h in sem}
    missing = [pid for pid in top if pid not in by_id]
    if missing:  # BM25로만 올라온 조각: 같은 질의 벡터로 코사인 점수를 받아 온다
        by_id |= {str(h.id): h for h in qdrant_client.search(
            collection_name=COLLECTION_NAME, query_vector=query_vector, limit=len(missing),
            query_filter=Filter(must=[HasIdCondition(has_id=missing)]))}
    return [by_id[pid] for pid in top]
