from __future__ import annotations

import hashlib
import io
import json
import math
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from docx import Document
from groq import APIError, APIStatusError
from starlette.datastructures import UploadFile
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["RATE_LIMIT_ENABLED"] = "false"

import My_Portfolio as portfolio
from answer_cache import (
    AnswerCache,
    CacheLookup,
    normalize_question,
    question_intent,
    semantic_question,
)


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    def embed(self, text: str) -> tuple[float, ...]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("Embedding model unavailable.")
        if text == "which study is aditya study":
            return (0.95, math.sqrt(1 - 0.95**2))
        if text.startswith("why "):
            return (1.0, 0.0)
        if text == "what is aditya study":
            return (1.0, 0.0)
        return (0.0, 1.0)


class AnswerCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.embedder = FakeEmbedder()
        self.cache = AnswerCache(
            ttl_seconds=10,
            max_entries=3,
            similarity_threshold=0.90,
            embedder=self.embedder,
            clock=self.clock,
        )

    def store(
        self,
        question: str,
        answer: str = "Aditya is pursuing B.Tech in CSE.",
        *,
        profile: str = "profile-v1",
        context: str = "empty-context",
        documents: str = "no-documents",
        embedding: tuple[float, ...] | None = (1.0, 0.0),
    ) -> None:
        self.cache.store(
            question,
            answer,
            profile_version=profile,
            context_fingerprint=context,
            document_scope=documents,
            embedding=embedding,
            attempt_embedding=False,
        )

    def lookup(
        self,
        question: str,
        *,
        profile: str = "profile-v1",
        context: str = "empty-context",
        documents: str = "no-documents",
        enabled: bool = True,
    ) -> CacheLookup:
        return self.cache.lookup(
            question,
            profile_version=profile,
            context_fingerprint=context,
            document_scope=documents,
            enabled=enabled,
        )

    def test_exact_repeated_question_is_a_hit(self) -> None:
        self.store("What is Aditya studying?")
        result = self.lookup("What is Aditya studying?")
        self.assertEqual(result.match, "exact")
        self.assertEqual(result.answer, "Aditya is pursuing B.Tech in CSE.")
        self.assertEqual(self.embedder.calls, 0)

    def test_capitalization_and_punctuation_normalize_to_same_key(self) -> None:
        self.store("What is Aditya studying?")
        result = self.lookup("WHAT IS ADITYA STUDYING!!!")
        self.assertEqual(result.match, "exact")
        self.assertEqual(
            normalize_question("What is Aditya studying?"),
            normalize_question("what is aditya studying"),
        )

    def test_normalization_preserves_meaningful_technical_symbols(self) -> None:
        self.assertNotEqual(normalize_question("C++"), normalize_question("C"))
        self.assertNotEqual(normalize_question("C#"), normalize_question("C"))

    def test_semantically_equivalent_question_hits(self) -> None:
        self.store("What is Aditya studying?")
        result = self.lookup("Which degree is Aditya pursuing?")
        self.assertEqual(result.match, "semantic")
        self.assertEqual(result.answer, "Aditya is pursuing B.Tech in CSE.")

    def test_education_course_alias_is_canonicalized_safely(self) -> None:
        self.assertEqual(
            semantic_question("What is Aditya studying?"),
            semantic_question("What is his current course?"),
        )
        self.store("What is Aditya studying?")
        self.assertEqual(
            self.lookup("What is his current course?").match,
            "semantic",
        )

    def test_course_alias_is_not_used_for_project_or_certification_questions(self) -> None:
        self.assertNotEqual(
            semantic_question("What is his course for the project?"),
            semantic_question("What is his study for the project?"),
        )
        self.assertNotEqual(
            semantic_question("What is his course certification?"),
            semantic_question("What is his study certification?"),
        )

    def test_technology_entities_prevent_semantic_collisions(self) -> None:
        self.store("What is Java used for?")
        self.assertEqual(self.lookup("What is JavaScript used for?").match, "miss")
        self.store("What is C used for?")
        self.assertEqual(self.lookup("What is C++ used for?").match, "miss")

    def test_negation_variants_are_normalized_and_detected(self) -> None:
        self.assertEqual(normalize_question("He cannot use Java"), "he can not use java")
        for question in (
            "He has none",
            "He has nothing",
            "Neither Java nor Python",
            "Anything except Java",
            "He is unable",
            "He lacks experience",
            "He is lacking experience",
            "The information is missing",
            "Other than Java",
            "He dont use Java",
            "He doesnt use Java",
            "He didnt use Java",
        ):
            self.assertTrue(
                question_intent(question).endswith(":negative"),
                msg=question,
            )

    def test_similar_topic_with_different_why_intent_does_not_hit(self) -> None:
        self.store("What is Aditya studying?")
        result = self.lookup("Why did Aditya choose CSE?")
        self.assertEqual(result.match, "miss")
        self.assertEqual(self.embedder.calls, 0)

    def test_compound_or_negative_question_does_not_share_a_cache_answer(self) -> None:
        self.store("What is Aditya studying?")
        compound = self.lookup(
            "What is Aditya studying and why did he choose CSE?"
        )
        negative = self.lookup("What is Aditya not studying?")
        self.assertEqual(compound.match, "miss")
        self.assertEqual(negative.match, "miss")

    def test_context_fingerprint_prevents_follow_up_reuse(self) -> None:
        self.store("Which database did he use?", context="project-a-context")
        result = self.lookup(
            "Which database did he use?",
            context="project-b-context",
        )
        self.assertEqual(result.match, "miss")

    def test_document_scope_prevents_cross_upload_reuse(self) -> None:
        self.store("What does the uploaded resume say?", documents="document-a")
        result = self.lookup(
            "What does the uploaded resume say?",
            documents="document-b",
        )
        self.assertEqual(result.match, "miss")

    def test_expired_entries_are_removed(self) -> None:
        self.store("What is Aditya studying?")
        self.clock.value = 11
        self.assertEqual(self.lookup("What is Aditya studying?").match, "miss")
        self.assertEqual(self.cache.stats()["entries"], 0)

    def test_capacity_evicts_least_recently_used_entry(self) -> None:
        self.store("First question")
        self.store("Second question")
        self.lookup("First question")
        self.store("Third question")
        self.store("Fourth question")
        self.assertEqual(self.cache.stats()["entries"], 3)
        self.assertEqual(self.lookup("First question").match, "exact")
        self.assertEqual(self.lookup("Second question").match, "miss")

    def test_profile_version_change_invalidates_existing_entries(self) -> None:
        self.store("What is Aditya studying?", profile="profile-v1")
        self.assertEqual(
            self.lookup("What is Aditya studying?", profile="profile-v2").match,
            "miss",
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    def test_environment_settings_are_applied_when_cache_is_created(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ADITYA_CACHE_TTL_SECONDS": "120",
                "ADITYA_CACHE_MAX_ENTRIES": "17",
                "ADITYA_CACHE_SIMILARITY_THRESHOLD": "0.87",
            },
        ):
            cache = AnswerCache(embedder=self.embedder)
        self.assertEqual(cache.ttl_seconds, 120)
        self.assertEqual(cache.max_entries, 17)
        self.assertEqual(cache.similarity_threshold, 0.87)

    def test_semantic_model_failure_falls_back_to_a_miss(self) -> None:
        self.cache.ttl_seconds = 100
        self.store("What is Aditya studying?")
        self.embedder.fail = True
        with self.assertLogs("answer_cache", level="ERROR"):
            result = self.lookup("Which degree is Aditya pursuing?")
        self.assertEqual(result.match, "miss")
        self.assertTrue(result.embedding_unavailable)
        self.assertEqual(self.cache.stats()["embedding_failures"], 1)
        calls_after_failure = self.embedder.calls
        self.assertTrue(
            self.lookup("Which degree is Aditya pursuing?").embedding_unavailable
        )
        self.assertEqual(self.embedder.calls, calls_after_failure)
        self.assertEqual(self.cache.stats()["embedding_failures"], 1)
        self.clock.value = 61
        with self.assertLogs("answer_cache", level="ERROR"):
            self.lookup("Which degree is Aditya pursuing?")
        self.assertEqual(self.cache.stats()["embedding_failures"], 2)
        self.store("Which degree is Aditya pursuing?", embedding=None)
        self.assertEqual(
            self.lookup("Which degree is Aditya pursuing?").match,
            "exact",
        )

    def test_exact_cache_remains_available_without_embeddings(self) -> None:
        self.store("What is Aditya studying?", embedding=None)
        self.embedder.fail = True
        self.assertEqual(
            self.lookup("What is Aditya studying?").match,
            "exact",
        )

    def test_clear_removes_entries(self) -> None:
        self.store("What is Aditya studying?")
        self.cache.clear()
        self.assertEqual(self.cache.stats()["entries"], 0)

    def test_cache_analytics_track_hits_calls_and_estimated_savings(self) -> None:
        self.cache.record_question()
        self.cache.record_question()
        self.cache.record_groq_call()
        self.cache.record_ineligible()
        self.store("What is Aditya studying?", answer="An answer.")
        self.lookup("What is Aditya studying?")
        self.lookup("What projects has Aditya built?")
        stats = self.cache.stats()
        self.assertEqual(stats["total_questions"], 2)
        self.assertEqual(stats["exact_hits"], 1)
        self.assertEqual(stats["groq_api_calls"], 1)
        self.assertEqual(stats["ineligible_requests"], 1)
        self.assertGreater(stats["estimated_tokens_saved"], 0)
        self.assertEqual(stats["cache_hit_rate"], 0.5)

    def test_profile_token_estimate_is_added_to_each_hit(self) -> None:
        cache = AnswerCache(
            embedder=self.embedder,
            clock=self.clock,
            profile_token_estimate=120,
        )
        cache.store(
            "What is Aditya studying?",
            "An answer.",
            profile_version="profile-v1",
            context_fingerprint="empty-context",
            document_scope="no-documents",
            attempt_embedding=False,
        )
        cache.lookup(
            "What is Aditya studying?",
            profile_version="profile-v1",
            context_fingerprint="empty-context",
            document_scope="no-documents",
        )
        self.assertGreaterEqual(cache.stats()["estimated_tokens_saved"], 121)

    def test_concurrent_access_is_thread_safe_and_bounded(self) -> None:
        self.cache = AnswerCache(
            max_entries=50,
            embedder=self.embedder,
            clock=self.clock,
        )

        def operate(index: int) -> str:
            question = "Concurrent question"
            self.store(question, answer=f"Answer {index}")
            return self.lookup(question).match

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(operate, range(40)))
        self.assertTrue(all(result == "exact" for result in results))
        self.assertLessEqual(self.cache.stats()["entries"], 3)


class FakeGroq:
    calls = 0
    content = "RELATED\nAditya is pursuing B.Tech in CSE."
    failure: str | None = None
    finish_reason = "stop"
    last_messages: list[dict[str, object]] = []

    def __init__(self, **_: object) -> None:
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    async def __aenter__(self) -> FakeGroq:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def create(self, **_: object):
        type(self).calls += 1
        type(self).last_messages = _.get("messages", [])
        if type(self).failure == "api":
            raise APIError(
                "Groq request failed.",
                request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
                body={"error": "failed"},
            )
        if type(self).failure == "token_limit":
            request = httpx.Request(
                "POST",
                "https://api.groq.com/openai/v1/chat/completions",
            )
            response = httpx.Response(400, request=request)
            raise APIStatusError(
                "context_length_exceeded",
                response=response,
                body={"error": {"code": "context_length_exceeded"}},
            )

        async def chunks():
            if type(self).failure == "partial_api":
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="RELATED\nPartial answer"),
                            finish_reason=None,
                        )
                    ]
                )
                raise APIError(
                    "Groq stream interrupted.",
                    request=httpx.Request(
                        "POST",
                        "https://api.groq.com/openai/v1/chat/completions",
                    ),
                    body={"error": "stream interrupted"},
                )
            content = type(self).content
            for index in range(0, len(content), 9):
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=content[index:index + 9]),
                            finish_reason=(
                                type(self).finish_reason
                                if index + 9 >= len(content)
                                else None
                            ),
                        )
                    ]
                )

        return chunks()


class ChatCacheIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.previous_cache = portfolio.answer_cache
        self.previous_groq = portfolio.AsyncGroq
        self.previous_api_key = os.environ.get("GROQ_API_KEY")
        self.cache = AnswerCache(embedder=FakeEmbedder())
        portfolio.answer_cache = self.cache
        portfolio.AsyncGroq = FakeGroq
        os.environ["GROQ_API_KEY"] = "test-key"
        FakeGroq.calls = 0
        FakeGroq.content = "RELATED\nAditya is pursuing B.Tech in CSE."
        FakeGroq.failure = None
        FakeGroq.finish_reason = "stop"
        FakeGroq.last_messages = []

    def test_forwarded_client_ip_uses_the_first_address(self) -> None:
        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/chat",
                "raw_path": b"/api/chat",
                "query_string": b"",
                "headers": [
                    (b"x-forwarded-for", b"203.0.113.8, 10.0.0.4"),
                ],
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            }
        )
        self.assertEqual(portfolio.get_client_ip(request), "203.0.113.8")
        self.assertEqual(
            portfolio.sanitize_filename("../../resume\tprivate.txt"),
            "resumeprivate.txt",
        )

    def test_profile_is_delimited_from_the_instruction_prompt(self) -> None:
        prompt = portfolio.build_system_prompt()
        self.assertIn("MASTER INSTRUCTIONS FOR ADITYA AI", prompt)
        self.assertIn("OBJECTIVITY AND EVIDENCE-BASED EVALUATION", prompt)
        self.assertIn("Identify both strengths and weaknesses.", prompt)
        self.assertIn(
            "Never assume skills or experience from technology names alone.",
            prompt,
        )
        self.assertIn("<profile>", prompt)
        self.assertIn("</profile>", prompt)
        self.assertNotIn("# 14. MASTER INSTRUCTIONS", portfolio.Myself)
        self.assertNotIn("Only use documents approved", prompt)
        self.assertEqual(
            prompt.count(
                "I don't have that information about Aditya. "
                "You can ask him directly."
            ),
            1,
        )

    def test_academic_records_are_present_once_and_consistent(self) -> None:
        prompt = portfolio.build_system_prompt()
        academic_facts = (
            "Class 10 (CBSE): 87.2%.",
            "Class 12 (CBSE): 92.2%.",
            "1st Semester TGPA: 9.11",
            "2nd Semester TGPA: 9.65",
            "Current CGPA: 9.42",
        )
        for fact in academic_facts:
            with self.subTest(fact=fact):
                self.assertEqual(portfolio.Myself.count(fact), 1)
                self.assertEqual(prompt.count(fact), 1)

    def test_contact_and_competitive_profiles_are_present_once(self) -> None:
        prompt = portfolio.build_system_prompt()
        profile_details = (
            "Email: akkhantwal12@gmail.com",
            "LinkedIn: https://www.linkedin.com/in/aditya-khantwal-374b72382/",
            "Codeforces: adityaKhantwal — https://codeforces.com/profile/adityaKhantwal",
            "CodeChef: adi_0320 — https://www.codechef.com/users/adi_0320",
            "LeetCode: Aditya_Khantwal20 — https://leetcode.com/u/Aditya_Khantwal20/",
            "AtCoder: algo_07 — https://atcoder.jp/users/algo_07",
        )
        for detail in profile_details:
            with self.subTest(detail=detail):
                self.assertEqual(portfolio.Myself.count(detail), 1)
                self.assertEqual(prompt.count(detail), 1)

    def test_age_is_fixed_at_20_without_date_of_birth(self) -> None:
        with patch.dict(os.environ, {"DATE_OF_BIRTH": "not-a-date"}):
            prompt = portfolio.build_system_prompt()

        self.assertIn("Current stated age: 20 years.", portfolio.Myself)
        self.assertIn('answer directly: "Aditya is 20 years old."', prompt)
        self.assertNotIn("Age is not available", prompt)
        self.assertNotIn("DATE_OF_BIRTH", prompt)

    def tearDown(self) -> None:
        portfolio.answer_cache = self.previous_cache
        portfolio.AsyncGroq = self.previous_groq
        if self.previous_api_key is None:
            os.environ.pop("GROQ_API_KEY", None)
        else:
            os.environ["GROQ_API_KEY"] = self.previous_api_key

    async def request(
        self,
        messages: list[dict[str, str]],
        files: list[UploadFile] | None = None,
    ) -> list[dict[str, object]]:
        response = await portfolio.chat(
            request=Request(
                {
                    "type": "http",
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/api/chat",
                    "raw_path": b"/api/chat",
                    "query_string": b"",
                    "headers": [],
                    "client": ("127.0.0.1", 12345),
                    "server": ("test", 80),
                }
            ),
            messages=json.dumps(messages),
            files=files,
        )
        parts = []
        async for part in response.body_iterator:
            parts.append(part.decode() if isinstance(part, bytes) else part)
        events = []
        for event in "".join(parts).split("\n\n"):
            if event.startswith("data: "):
                events.append(json.loads(event[6:]))
        return events

    async def test_exact_cache_hit_does_not_call_groq_again(self) -> None:
        messages = [{"role": "user", "content": "What is Aditya studying?"}]
        first = await self.request(messages)
        second = await self.request(messages)
        self.assertEqual(FakeGroq.calls, 1)
        self.assertEqual(
            "".join(str(event.get("token", "")) for event in first),
            "Aditya is pursuing B.Tech in CSE.",
        )
        self.assertEqual(
            "".join(str(event.get("token", "")) for event in second),
            "Aditya is pursuing B.Tech in CSE.",
        )
        self.assertEqual(self.cache.stats()["exact_hits"], 1)
        self.assertEqual(self.cache.stats()["groq_api_calls"], 1)

    async def test_exact_cache_hit_does_not_require_groq_api_key(self) -> None:
        messages = [{"role": "user", "content": "What is Aditya studying?"}]
        await self.request(messages)
        os.environ.pop("GROQ_API_KEY", None)
        events = await self.request(messages)
        self.assertEqual(FakeGroq.calls, 1)
        self.assertIn("Aditya is pursuing", str(events[0].get("token")))

    async def test_semantic_cache_hit_does_not_call_groq_again(self) -> None:
        await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        events = await self.request([
            {"role": "user", "content": "Which degree is Aditya pursuing?"}
        ])
        self.assertEqual(FakeGroq.calls, 1)
        self.assertEqual(self.cache.stats()["semantic_hits"], 1)
        self.assertIn("Aditya is pursuing", str(events[0].get("token")))

    async def test_contextual_follow_up_bypasses_global_cache(self) -> None:
        history = [
            portfolio.ChatMessage(role="user", content="Tell me about Aditya's project."),
            portfolio.ChatMessage(role="assistant", content="A prior project answer."),
            portfolio.ChatMessage(role="user", content="Which database did he use?"),
        ]
        system_prompt = portfolio.build_system_prompt()
        self.cache.store(
            "Which database did he use?",
            "Private project answer.",
            profile_version=hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
            context_fingerprint=portfolio.conversation_context_fingerprint(history),
            document_scope="no-uploaded-documents",
            embedding=(0.0, 1.0),
            attempt_embedding=False,
        )
        events = await self.request([message.model_dump() for message in history])
        self.assertEqual(FakeGroq.calls, 1)
        self.assertNotIn(
            "Private project answer.",
            "".join(str(event.get("token", "")) for event in events),
        )
        self.assertEqual(self.cache.stats()["cache_misses"], 0)
        self.assertEqual(self.cache.stats()["ineligible_requests"], 1)

    async def test_upload_answers_are_not_cached_between_requests(self) -> None:
        system_prompt = None
        for document in (b"Private resume A", b"Private resume B"):
            await self.request(
                [{"role": "user", "content": "What does this resume say?"}],
                [
                    UploadFile(
                        filename="../../resume.txt",
                        file=io.BytesIO(document),
                    )
                ],
            )
            self.assertIn(
                document.decode("utf-8"),
                str(FakeGroq.last_messages[-1]["content"]),
            )
            self.assertIn(
                '<uploaded_document name="resume.txt">',
                str(FakeGroq.last_messages[-1]["content"]),
            )
            self.assertNotIn(
                document.decode("utf-8"),
                str(FakeGroq.last_messages[0]["content"]),
            )
            current_system_prompt = FakeGroq.last_messages[0]["content"]
            if system_prompt is None:
                system_prompt = current_system_prompt
            else:
                self.assertEqual(current_system_prompt, system_prompt)
        self.assertEqual(FakeGroq.calls, 2)
        self.assertEqual(self.cache.stats()["entries"], 0)
        self.assertEqual(self.cache.stats()["cache_misses"], 0)
        self.assertEqual(self.cache.stats()["ineligible_requests"], 2)

    async def test_document_parse_error_is_generic_and_uses_safe_filename(self) -> None:
        with self.assertLogs("My_Portfolio", level="ERROR"):
            with self.assertRaises(portfolio.HTTPException) as raised:
                await self.request(
                    [{"role": "user", "content": "What does this document say?"}],
                    [
                        UploadFile(
                            filename="../../invalid.exe",
                            file=io.BytesIO(b"not a supported document"),
                        )
                    ],
                )
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(
            raised.exception.detail,
            "Could not read invalid.exe. Upload a valid PDF, DOCX, or TXT file.",
        )

    async def test_related_colon_marker_and_leading_whitespace_are_accepted(self) -> None:
        FakeGroq.content = "\ufeff \t**RELATED**:\nAditya is pursuing B.Tech in CSE."
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        answer = "".join(str(event.get("token", "")) for event in events)
        self.assertIn("Aditya is pursuing", answer)
        self.assertNotIn("RELATED", answer)
        self.assertEqual(self.cache.stats()["entries"], 1)

    async def test_valid_related_response_hides_protocol_marker(self) -> None:
        FakeGroq.content = "RELATED\nAditya is studying B.Tech in CSE."
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        answer = "".join(str(event.get("token", "")) for event in events)
        self.assertEqual(answer, "Aditya is studying B.Tech in CSE.")
        self.assertNotIn("RELATED", answer)

    async def test_unexpected_text_before_marker_fails_without_exposing_model_text(self) -> None:
        FakeGroq.content = (
            "Here is the internal response.\nRELATED\nPrivate reasoning."
        )
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events,
            [{"error": "The AI returned an invalid response. Please try again."}],
        )

    async def test_missing_marker_fails_without_exposing_model_text(self) -> None:
        FakeGroq.content = "Aditya is pursuing B.Tech in CSE."
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events,
            [{"error": "The AI returned an invalid response. Please try again."}],
        )

    async def test_empty_model_response_fails_safely(self) -> None:
        FakeGroq.content = ""
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events,
            [{"error": "The AI returned an invalid response. Please try again."}],
        )

    async def test_length_finished_response_is_not_exposed_or_cached(self) -> None:
        FakeGroq.finish_reason = "length"
        FakeGroq.content = "RELATED\nTruncated private answer"
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events,
            [{"error": "The AI returned an invalid response. Please try again."}],
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_unrelated_marker_stops_with_fixed_reply(self) -> None:
        FakeGroq.content = "UNRELATED\nAdditional model text."
        events = await self.request([
            {"role": "user", "content": "Where is Egypt?"}
        ])
        answer = "".join(str(event.get("token", "")) for event in events)
        self.assertEqual(answer, portfolio.UNRELATED_QUESTION_REPLY)
        self.assertNotIn("UNRELATED", answer)
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_age_question_uses_stated_age_without_date_of_birth(self) -> None:
        FakeGroq.content = "RELATED\nAditya is 20 years old."
        with patch.dict(os.environ, {"DATE_OF_BIRTH": "not-a-date"}):
            events = await self.request(
                [{"role": "user", "content": "How old is Aditya?"}]
            )

        answer = "".join(str(event.get("token", "")) for event in events)
        self.assertEqual(answer, "Aditya is 20 years old.")
        system_prompt = FakeGroq.last_messages[0]["content"]
        self.assertIn('"Aditya is 20 years old."', str(system_prompt))

    async def test_trimmed_history_drops_leading_assistant_messages(self) -> None:
        messages = [
            {"role": "assistant", "content": "Prior response."}
            for _ in range(portfolio.MAX_HISTORY_MESSAGES - 1)
        ]
        messages.append({"role": "user", "content": "What is Aditya studying?"})
        await self.request(messages)
        self.assertEqual(len(FakeGroq.last_messages), 2)
        self.assertEqual(
            FakeGroq.last_messages[-1]["content"],
            "What is Aditya studying?",
        )

    async def test_docx_merged_cells_are_not_repeated(self) -> None:
        document = Document()
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "Merged value"
        content = io.BytesIO()
        document.save(content)
        extracted = portfolio.extract_document_text("resume.docx", content.getvalue())
        self.assertEqual(extracted.count("Merged value"), 1)

    async def test_groq_failure_is_reported_and_not_cached(self) -> None:
        FakeGroq.failure = "api"
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events[0].get("error"),
            "The AI service is temporarily unavailable. Please try again.",
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_token_limit_error_has_a_distinct_message(self) -> None:
        FakeGroq.failure = "token_limit"
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertIn("token/context limit", str(events[0].get("error")))
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_invalid_model_response_is_not_cached(self) -> None:
        FakeGroq.content = "INVALID\nNo trustworthy answer."
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events[-1].get("error"),
            "The AI returned an invalid response. Please try again.",
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_empty_related_response_is_not_cached(self) -> None:
        FakeGroq.content = "RELATED\n"
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events[-1].get("error"),
            "The AI returned an invalid response. Please try again.",
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_interrupted_stream_is_not_cached(self) -> None:
        FakeGroq.failure = "partial_api"
        events = await self.request([
            {"role": "user", "content": "What is Aditya studying?"}
        ])
        self.assertEqual(
            events[-1].get("error"),
            "The AI service is temporarily unavailable. Please try again.",
        )
        self.assertEqual(self.cache.stats()["entries"], 0)

    async def test_cache_failure_does_not_break_chat(self) -> None:
        class BrokenCache:
            def record_question(self) -> None:
                raise RuntimeError("cache unavailable")

            def lookup(self, *_: object, **__: object) -> CacheLookup:
                raise RuntimeError("cache unavailable")

            def record_groq_call(self) -> None:
                raise RuntimeError("cache unavailable")

            def embed_question(self, _: str) -> None:
                raise RuntimeError("cache unavailable")

            def store(self, *_: object, **__: object) -> None:
                raise RuntimeError("cache unavailable")

        portfolio.answer_cache = BrokenCache()  # type: ignore[assignment]
        with self.assertLogs("My_Portfolio", level="ERROR"):
            events = await self.request([
                {"role": "user", "content": "What is Aditya studying?"}
            ])
        self.assertEqual(FakeGroq.calls, 1)
        answer = "".join(str(event.get("token", "")) for event in events)
        self.assertIn("Aditya is pursuing", answer)


if __name__ == "__main__":
    unittest.main()
