from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Literal, Protocol

if TYPE_CHECKING:
    from fastembed import TextEmbedding

LOGGER = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_ENTRIES = 500
DEFAULT_SIMILARITY_THRESHOLD = 0.90
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
MAX_SEMANTIC_QUESTION_CHARS = 1_000
EMBEDDING_FAILURE_COOLDOWN_SECONDS = 60

_ENTITIES = frozenset(
    {
        "java",
        "javascript",
        "python",
        "c",
        "c++",
        "sql",
        "postgresql",
        "fastapi",
        "aws",
        "groq",
        "render",
        "leetcode",
        "github",
        "node",
        "nodejs",
        "html",
        "css",
        "docker",
        "git",
        "linux",
        "react",
        "django",
        "flask",
    }
)

_EDUCATION_SYNONYMS = {
    "degree",
    "degrees",
    "pursue",
    "pursuing",
    "study",
    "studies",
    "studying",
}


def _entities(question: str) -> frozenset[str]:
    return frozenset(
        word for word in normalize_question(question).split() if word in _ENTITIES
    )


def _positive_int_setting(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive integer.") from error
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return parsed


def _similarity_threshold_setting() -> float:
    value = os.getenv("ADITYA_CACHE_SIMILARITY_THRESHOLD")
    if value is None:
        return DEFAULT_SIMILARITY_THRESHOLD
    try:
        parsed = float(value)
    except ValueError as error:
        raise ValueError(
            "ADITYA_CACHE_SIMILARITY_THRESHOLD must be between 0 and 1."
        ) from error
    if not 0 < parsed <= 1:
        raise ValueError(
            "ADITYA_CACHE_SIMILARITY_THRESHOLD must be between 0 and 1."
        )
    return parsed


class EmbeddingProvider(Protocol):
    def embed(self, text: str) -> tuple[float, ...]: ...


class LocalSentenceEmbedder:
    def __init__(self) -> None:
        self._model: TextEmbedding | None = None
        self._lock = threading.Lock()

    def embed(self, text: str) -> tuple[float, ...]:
        with self._lock:
            model = self._model
            if model is None:
                from fastembed import TextEmbedding

                model = TextEmbedding(
                    model_name=DEFAULT_EMBEDDING_MODEL,
                    threads=1,
                )
                self._model = model
            vectors = model.embed([text])
            vector = next(iter(vectors))
        return tuple(float(value) for value in vector)


@dataclass(frozen=True)
class CacheLookup:
    match: Literal["exact", "semantic", "miss"]
    answer: str | None = None
    embedding: tuple[float, ...] | None = None
    embedding_unavailable: bool = False


@dataclass(frozen=True)
class _CacheEntry:
    normalized_question: str
    semantic_question: str
    intent: str
    answer: str
    profile_version: str
    context_fingerprint: str
    document_scope: str
    entities: frozenset[str]
    word_count: int
    embedding: tuple[float, ...] | None
    expires_at: float


CacheKey = tuple[str, str, str, str]


def normalize_question(question: str) -> str:
    text = unicodedata.normalize("NFKC", question).casefold().replace("’", "'")
    text = re.sub(r"\bwon't\b", "will not", text)
    text = re.sub(r"\bcannot\b", "can not", text)
    text = re.sub(
        r"\b(can|did|do|does|is|are|was|were|has|have|had|could|would|should|must)n['`]t\b",
        r"\1 not",
        text,
    )
    text = re.sub(
        r"\b(can|did|do|does|is|are|was|were|has|have|had|could|would|should|must)nt\b",
        r"\1 not",
        text,
    )
    text = re.sub(
        r"\b(what|who|where|when|how|it|he|she|that|there)'s\b",
        r"\1 is",
        text,
    )
    text = re.sub(r"\b([\w+#]+)'s\b", r"\1", text)
    text = re.sub(r"[^\w\s+#]", " ", text)
    return " ".join(text.split())


def semantic_question(question: str) -> str:
    words = normalize_question(question).split()
    course_alias_allowed = not {
        "project",
        "projects",
        "deploy",
        "deployed",
        "certification",
    }.intersection(words)
    canonical: list[str] = []
    for word in words:
        if word in {"he", "him", "his"}:
            canonical.append("aditya")
        elif word in _EDUCATION_SYNONYMS:
            canonical.append("study")
        elif word in {"course", "courses"} and course_alias_allowed:
            canonical.append("study")
        elif word != "current":
            canonical.append(word)
    return " ".join(canonical)


def question_intent(question: str) -> str:
    words = normalize_question(question).split()
    if not words:
        return "other"
    interrogatives = {
        "fact" if word in {"what", "which"} else word
        for word in words
        if word in {"what", "which", "why", "how", "who", "where", "when"}
    }
    if len(interrogatives) > 1:
        intent = "mixed"
    elif interrogatives:
        intent = next(iter(interrogatives))
    elif words[0] in {
        "is",
        "are",
        "do",
        "does",
        "did",
        "can",
        "could",
        "has",
        "have",
    }:
        intent = "yes_no"
    elif words[0] in {"tell", "describe", "summarize"}:
        intent = "describe"
    else:
        intent = "other"
    negation_words = {
        "not",
        "never",
        "no",
        "without",
        "cannot",
        "none",
        "nothing",
        "neither",
        "nor",
        "except",
        "unable",
        "lack",
        "lacks",
        "lacking",
        "missing",
        "dont",
        "doesnt",
        "didnt",
    }
    has_other_than = any(
        left == "other" and right == "than"
        for left, right in zip(words, words[1:])
    )
    polarity = (
        "negative"
        if negation_words.intersection(words) or has_other_than
        else "positive"
    )
    return f"{intent}:{polarity}"


def cosine_similarity(
    left: tuple[float, ...], right: tuple[float, ...]
) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot_product = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return dot_product / (left_norm * right_norm)


class AnswerCache:
    """Per-process in-memory cache; it resets on restart and is not shared by workers."""

    def __init__(
        self,
        *,
        ttl_seconds: int | None = None,
        max_entries: int | None = None,
        similarity_threshold: float | None = None,
        embedder: EmbeddingProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
        profile_token_estimate: int = 0,
    ) -> None:
        ttl_seconds = (
            _positive_int_setting("ADITYA_CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS)
            if ttl_seconds is None
            else ttl_seconds
        )
        max_entries = (
            _positive_int_setting("ADITYA_CACHE_MAX_ENTRIES", DEFAULT_MAX_ENTRIES)
            if max_entries is None
            else max_entries
        )
        similarity_threshold = (
            _similarity_threshold_setting()
            if similarity_threshold is None
            else similarity_threshold
        )
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive.")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive.")
        if not 0 < similarity_threshold <= 1:
            raise ValueError("similarity_threshold must be between 0 and 1.")
        if profile_token_estimate < 0:
            raise ValueError("profile_token_estimate cannot be negative.")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.similarity_threshold = similarity_threshold
        self.profile_token_estimate = profile_token_estimate
        self._embedder = (
            embedder if embedder is not None else LocalSentenceEmbedder()
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._embedding_lock = threading.Lock()
        self._embedding_unavailable_until: float | None = None
        self._entries: OrderedDict[CacheKey, _CacheEntry] = OrderedDict()
        self._profile_version: str | None = None
        self._stats = {
            "total_questions": 0,
            "exact_hits": 0,
            "semantic_hits": 0,
            "cache_misses": 0,
            "groq_api_calls": 0,
            "estimated_tokens_saved": 0,
            "embedding_failures": 0,
            "ineligible_requests": 0,
        }

    def record_question(self) -> None:
        with self._lock:
            self._stats["total_questions"] += 1

    def record_groq_call(self) -> None:
        with self._lock:
            self._stats["groq_api_calls"] += 1

    def record_ineligible(self) -> None:
        with self._lock:
            self._stats["ineligible_requests"] += 1

    def _activate_profile(self, profile_version: str) -> None:
        with self._lock:
            if (
                self._profile_version is not None
                and self._profile_version != profile_version
            ):
                self._entries.clear()
            self._profile_version = profile_version

    def _purge_expired(self, now: float) -> None:
        expired_keys = [
            key
            for key, entry in self._entries.items()
            if entry.expires_at <= now
        ]
        for key in expired_keys:
            del self._entries[key]

    @staticmethod
    def _key(
        normalized_question: str,
        profile_version: str,
        context_fingerprint: str,
        document_scope: str,
    ) -> CacheKey:
        return (
            profile_version,
            context_fingerprint,
            document_scope,
            normalized_question,
        )

    def _new_embedding(self, question: str) -> tuple[float, ...] | None:
        normalized = semantic_question(question)
        if len(normalized) > MAX_SEMANTIC_QUESTION_CHARS:
            return None
        with self._embedding_lock:
            now = self._clock()
            if (
                self._embedding_unavailable_until is not None
                and now < self._embedding_unavailable_until
            ):
                return None
            self._embedding_unavailable_until = None
            try:
                vector = self._embedder.embed(normalized)
                if not vector or not all(math.isfinite(value) for value in vector):
                    raise ValueError(
                        "The local embedding model returned an invalid vector."
                    )
                return vector
            except Exception:
                with self._lock:
                    self._stats["embedding_failures"] += 1
                self._embedding_unavailable_until = (
                    now + EMBEDDING_FAILURE_COOLDOWN_SECONDS
                )
                LOGGER.exception(
                    "Local semantic embedding failed; using exact caching and Groq fallback."
                )
                return None

    def embed_question(self, question: str) -> tuple[float, ...] | None:
        return self._new_embedding(question)

    def lookup(
        self,
        question: str,
        *,
        profile_version: str,
        context_fingerprint: str,
        document_scope: str,
        enabled: bool = True,
    ) -> CacheLookup:
        self._activate_profile(profile_version)
        normalized = normalize_question(question)
        if not enabled or not normalized:
            return CacheLookup("miss")

        query_entities = _entities(question)
        query_word_count = len(normalized.split())
        key = self._key(
            normalized,
            profile_version,
            context_fingerprint,
            document_scope,
        )
        now = self._clock()
        with self._lock:
            self._purge_expired(now)
            exact = self._entries.get(key)
            if exact is not None:
                self._entries.move_to_end(key)
                self._record_hit("exact", exact.answer)
                return CacheLookup("exact", exact.answer)

            semantic_text = semantic_question(question)
            intent = question_intent(question)
            candidates = [
                (candidate_key, entry)
                for candidate_key, entry in self._entries.items()
                if entry.profile_version == profile_version
                and entry.context_fingerprint == context_fingerprint
                and entry.document_scope == document_scope
                and entry.intent == intent
                and entry.entities == query_entities
                and abs(entry.word_count - query_word_count) <= 3
            ]
            for candidate_key, entry in candidates:
                if entry.semantic_question == semantic_text:
                    self._entries.move_to_end(candidate_key)
                    self._record_hit("semantic", entry.answer)
                    return CacheLookup("semantic", entry.answer)

        if not candidates:
            with self._lock:
                self._stats["cache_misses"] += 1
            return CacheLookup("miss")

        query_embedding = self._new_embedding(question)
        if query_embedding is None:
            with self._lock:
                self._stats["cache_misses"] += 1
                cooldown_until = self._embedding_unavailable_until
                embedding_unavailable = (
                    cooldown_until is not None and self._clock() < cooldown_until
                )
            return CacheLookup(
                "miss",
                embedding_unavailable=embedding_unavailable,
            )

        best_key: CacheKey | None = None
        best_entry: _CacheEntry | None = None
        best_similarity = self.similarity_threshold
        now = self._clock()
        with self._lock:
            self._purge_expired(now)
            for candidate_key, entry in candidates:
                if self._entries.get(candidate_key) is not entry or entry.embedding is None:
                    continue
                similarity = cosine_similarity(query_embedding, entry.embedding)
                if similarity >= best_similarity:
                    best_key = candidate_key
                    best_entry = entry
                    best_similarity = similarity
            if best_key is not None and best_entry is not None:
                self._entries.move_to_end(best_key)
                self._record_hit("semantic", best_entry.answer)
                return CacheLookup("semantic", best_entry.answer, query_embedding)
            self._stats["cache_misses"] += 1
        return CacheLookup("miss", embedding=query_embedding)

    def _record_hit(self, match: Literal["exact", "semantic"], answer: str) -> None:
        self._stats[f"{match}_hits"] += 1
        self._stats["estimated_tokens_saved"] += (
            max(1, math.ceil(len(answer) / 4)) + self.profile_token_estimate
        )

    def store(
        self,
        question: str,
        answer: str,
        *,
        profile_version: str,
        context_fingerprint: str,
        document_scope: str,
        embedding: tuple[float, ...] | None = None,
        attempt_embedding: bool = True,
    ) -> None:
        normalized = normalize_question(question)
        if not normalized or not answer.strip():
            return
        self._activate_profile(profile_version)
        vector = embedding
        if vector is None and attempt_embedding:
            vector = self._new_embedding(question)
        key = self._key(
            normalized,
            profile_version,
            context_fingerprint,
            document_scope,
        )
        now = self._clock()
        entry = _CacheEntry(
            normalized_question=normalized,
            semantic_question=semantic_question(question),
            intent=question_intent(question),
            answer=answer,
            profile_version=profile_version,
            context_fingerprint=context_fingerprint,
            document_scope=document_scope,
            entities=_entities(question),
            word_count=len(normalized.split()),
            embedding=vector,
            expires_at=now + self.ttl_seconds,
        )
        with self._lock:
            self._purge_expired(now)
            self._entries.pop(key, None)
            self._entries[key] = entry
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._profile_version = None

    def stats(self) -> dict[str, int | float]:
        with self._lock:
            hits = self._stats["exact_hits"] + self._stats["semantic_hits"]
            misses = self._stats["cache_misses"]
            return {
                **self._stats,
                "cache_hit_rate": hits / (hits + misses) if hits + misses else 0.0,
                "entries": len(self._entries),
            }

