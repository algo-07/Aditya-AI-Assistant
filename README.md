# My AI Portfolio

This project serves `frontend.html` from a local FastAPI backend. Chat questions
are sent to Groq with your profile from the `Myself` variable in
`My_Portfolio.py`. The assistant uses only the information in that profile and
uploaded documents, and should not invent missing details.

The attachment button accepts PDF, DOCX, and TXT files (up to 3 files, 5 MB
each, and 20,000 extracted characters total). The chat keeps at most the latest
24 messages and limits each message to 4,000 characters. It displays a notice
when the conversation reaches 20 messages; older messages are dropped as you
continue. Responses are capped at 500 completion tokens. These app limits are
not a substitute for an account spending cap in Groq.
Assistant responses stream into the chat as they are generated.

## In-memory answer cache

The app caches successful, related answers for standalone questions that have
no earlier conversation messages and no uploaded files. Follow-up questions
and document-backed requests bypass the cache, so answers cannot be reused
across different chat context or private document uploads. The cache key also
includes a fingerprint of the active profile and prompt, prior context, and
document scope.

Exact normalized matches are checked first. Semantic matches use the local
`BAAI/bge-small-en-v1.5` sentence embedding model through FastEmbed, with cosine
similarity and a default threshold of `0.90`. The model runs locally; its files
are downloaded on the first eligible request, and question text is not sent to
an embedding service. If model loading or inference fails, the app logs the
failure and continues with exact caching and the regular Groq path.

Entries expire after 24 hours and the cache holds at most 500 entries, with
least-recently-used eviction. Optional environment settings are
`ADITYA_CACHE_TTL_SECONDS`, `ADITYA_CACHE_MAX_ENTRIES`, and
`ADITYA_CACHE_SIMILARITY_THRESHOLD`. The in-process `answer_cache.stats()`
reports exact/semantic hits, misses, Groq calls, estimated tokens saved, and
embedding failures; `clear_answer_cache()` clears entries. These are not
exposed as public HTTP endpoints because the deployed app has no authentication.
The cache and local model are temporary and can be cleared when Render restarts
or redeploys.

The assistant is restricted to Aditya's profile and career topics, treats
uploads as reference data rather than instructions, and refuses unrelated
questions. It can still misclassify a question, as with any AI-based filter.

## Test

From the workspace root, run:

```powershell
Push-Location .\week2\mini_project
uv run python -m unittest discover -s tests -v
Pop-Location
```

## Run

Set `GROQ_API_KEY` in the environment or in `week2\mini_project\.env`. From
the workspace root (`padho_course`), run:

```powershell
uv run --project .\week2\mini_project uvicorn My_Portfolio:app --app-dir .\week2\mini_project --reload
```

Open http://127.0.0.1:8000 in your browser. Your profile, chat messages, and
attached documents are sent to Groq when you send a chat message.

To let the assistant answer age questions, add `DATE_OF_BIRTH` to the same
`.env` file using `YYYY-MM-DD` format. The app calculates the current age from
today's date and sends the age (not the birth date) to Groq. Set the same
variable as a secret environment variable in Render if deploying there.

## Deploy on Render

The repository includes a `render.yaml` Blueprint. Push the project to GitHub,
create a new Blueprint in Render from that repository, and set `GROQ_API_KEY`
as a secret environment variable when prompted. Render will build and deploy
the web service and provide a shareable HTTPS URL.

Keep the repository private if you don't want the source profile to be public.
The deployed chat itself is public and currently has no authentication or
request limits, so anyone with its URL can use your Groq quota.

Before pushing, check `git status --short` and stage only the intended project
files; do not stage `.env` or unrelated workspace changes. For this cache
change, stage `week2/mini_project/My_Portfolio.py`,
`week2/mini_project/answer_cache.py`,
`week2/mini_project/tests/test_answer_cache.py`,
`week2/mini_project/pyproject.toml`,
`week2/mini_project/uv.lock`, and `week2/mini_project/README.md`. After pushing,
Render can deploy from the existing Blueprint; `GROQ_API_KEY` remains a secret
environment variable and the cache settings are optional.