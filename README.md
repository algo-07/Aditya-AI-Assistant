# My AI Portfolio

This project serves `frontend.html` from a local FastAPI backend. Chat questions
are sent to Groq with your profile from the `Myself` variable in
`My_Portfolio.py`. The assistant uses only the information in that profile and
uploaded documents, and should not invent missing details.

The attachment button accepts PDF, DOCX, and TXT files (up to 3 files, 5 MB
each, and 20,000 extracted characters total). The chat keeps at most the latest
12 messages and limits each message to 4,000 characters. Responses are capped
at 500 completion tokens. These app limits are not a substitute for an account
spending cap in Groq.

The assistant is restricted to Aditya's profile and career topics, treats
uploads as reference data rather than instructions, and refuses unrelated
questions. It can still misclassify a question, as with any AI-based filter.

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