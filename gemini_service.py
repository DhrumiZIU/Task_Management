"""Meeting processor: Gemini native audio/video/text understanding (multilingual)."""
from __future__ import annotations
import json
import os
import time

# Try models in order — first available wins
_MODELS = [
    "gemini-3.5-flash",       # primary — confirmed working
    "gemini-3.5-flash-lite",  # lighter fallback
]

_PROMPT_TEMPLATE = """
You are a strict work-task extractor for a team standup meeting.
The meeting may be in English, Hindi, Gujarati, or any mixture — understand all, respond ONLY in English.

Team members: {members}

Your ONLY job is to extract REAL WORK TASKS assigned or discussed for tomorrow.

STRICT RULES — read carefully:
1. ONLY extract tasks that are clearly work, project, or business related.
   Examples of valid tasks: "complete the login module", "fix the payment bug", "send report to client", "update the database schema".
2. COMPLETELY IGNORE and do NOT include:
   - Greetings, farewells, thank-yous ("good morning", "see you tomorrow", "thanks")
   - Jokes, laughter, casual conversation, small talk
   - Personal topics unrelated to work
   - Filler phrases ("okay", "hmm", "yes", "understood", "sure")
   - Prayers, blessings, religious phrases
   - Attendance-taking or roll call
3. next_task MUST be a specific, actionable work task (a verb + object: "Build X", "Fix Y", "Review Z").
   If no real work task can be identified for a member, set next_task to "" (empty string).
4. Do NOT invent or assume tasks — only extract what was explicitly stated.
5. Priority: "High" (urgent/blocking), "Medium" (normal), "Low" (nice to have).
6. Match member names exactly from this list: {members}
7. If a member is not mentioned in a work context, omit them from the output.

Return ONLY valid JSON, no extra text:
{{
  "overall_summary": "2-3 sentence factual summary of work discussed (no greetings or small talk)",
  "members": {{
    "Exact Member Name": {{
      "work_done": "What they completed today (work only, empty string if none)",
      "issues": "Blockers or problems raised (work only, empty string if none)",
      "pending": "Work carried over (empty string if none)",
      "next_task": "Single specific actionable work task for tomorrow (empty string if none identified)",
      "priority": "High|Medium|Low"
    }}
  }},
  "unassigned_tasks": ["only real work tasks with no clear owner"]
}}
"""


def _get_client():
    from dotenv import load_dotenv
    load_dotenv(override=True)
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set. Add it to your .env file.")
    from google import genai
    return genai.Client(api_key=api_key)


def _generate_with_fallback(client, contents):
    """Try each model in order; return (model_used, response)."""
    last_error = None
    for model in _MODELS:
        try:
            response = client.models.generate_content(model=model, contents=contents)
            return model, response
        except Exception as e:
            err_str = str(e)
            # Only fall through on unavailable/quota/not-found errors
            if any(code in err_str for code in ["503", "429", "404", "UNAVAILABLE", "not found", "quota"]):
                last_error = e
                continue
            raise  # Re-raise unexpected errors immediately
    raise RuntimeError(
        f"Gemini is temporarily unavailable (Google's servers are busy). "
        f"Please wait 2–3 minutes and try uploading again. Last error: {last_error}"
    )


def process_meeting(file_path: str, mime_type: str, member_names: list[str]) -> dict:
    """
    Send meeting file to Gemini for native multilingual understanding.
    Supports audio (mp3/wav/m4a), video (mp4/mov/webm), and text files.
    Languages: English, Hindi, Gujarati, or any mixture.
    """
    client = _get_client()

    members_str = ", ".join(member_names)
    prompt = _PROMPT_TEMPLATE.format(members=members_str)

    if mime_type == "text/plain":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text_content = f.read()
        if not text_content.strip():
            raise ValueError("The uploaded text file is empty.")
        _, response = _generate_with_fallback(
            client, f"Meeting transcript:\n\n{text_content}\n\n{prompt}"
        )
        transcript = text_content
    else:
        # Upload audio/video to Gemini File API — handles all languages natively
        try:
            uploaded = client.files.upload(file=file_path)
        except Exception as e:
            raise RuntimeError(
                f"Failed to upload file to Gemini: {e}\n"
                "Check your internet connection and API key."
            )

        # Wait for file to be ready (max 60s)
        ready = False
        for _ in range(30):
            f = client.files.get(name=uploaded.name)
            if f.state.name == "ACTIVE":
                ready = True
                break
            time.sleep(2)

        if not ready:
            raise RuntimeError(
                "Gemini file processing timed out after 60 seconds. "
                "The file may be too large or the service is slow. Try a shorter recording."
            )

        from google.genai import types
        contents = [
            types.Part.from_uri(file_uri=uploaded.uri, mime_type=mime_type),
            prompt
        ]
        _, response = _generate_with_fallback(client, contents)
        transcript = ""  # audio — no raw transcript

    raw = response.text.strip() if response.text else ""
    if not raw:
        raise RuntimeError(
            "Gemini returned an empty response. "
            "The audio may be too quiet, in an unsupported format, or the meeting had no clear speech."
        )

    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"Gemini's response could not be parsed as JSON: {e}\n"
            "This sometimes happens with very short or unclear recordings. Try again."
        )

    result.setdefault("overall_summary", "")
    result.setdefault("members", {})
    result.setdefault("unassigned_tasks", [])
    result["transcript"] = transcript or raw
    return result
