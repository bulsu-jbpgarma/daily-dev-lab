"""Prompt construction, content validation, rendering, and topic history."""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any

from code_tester import RUNNABLE_LANGS, extract_code_blocks

REQUIRED_SECTIONS = ("## Explanation", "## Practical Example", "## Exercises", "## Solutions")
ALLOWED_DIFFICULTIES = {"Beginner", "Intermediate", "Advanced"}
SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"GEMINI_API_KEY\s*="),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{20,}"),
)


def load_config(config_path: Path) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "gemini_model": "gemini-3.5-flash-lite",
        "timezone": "Asia/Manila",
        "categories": ["JavaScript", "React", "TypeScript", "SQL", "Full-Stack Development"],
        "temperature": 0.7,
        "max_output_tokens": 8192,
        "max_api_attempts": 3,
        "max_content_attempts": 2,
        "code_timeout_seconds": 10,
        "commit_author_name": "bulsu-jbpgarma",
        "commit_author_email": "2024100798@ms.bulsu.edu.ph",
    }
    if config_path.is_file():
        defaults.update(json.loads(config_path.read_text(encoding="utf-8")))
    return defaults


def manila_today() -> datetime.date:
    """Current date in Asia/Manila (UTC+8), without requiring external tzdata."""
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            return datetime.datetime.now(ZoneInfo("Asia/Manila")).date()
        except ZoneInfoNotFoundError:
            pass
    except ImportError:
        pass
    # Asia/Manila has been permanently UTC+08:00 with no DST since 1978.
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()


def manila_tzinfo() -> datetime.tzinfo:
    """Timezone used to interpret commit timestamps (Asia/Manila, UTC+8)."""
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            return ZoneInfo("Asia/Manila")
        except ZoneInfoNotFoundError:
            pass
    except ImportError:
        pass
    return datetime.timezone(datetime.timedelta(hours=8))


def normalize_topic(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(text).lower())).strip()


def slugify(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return slug[:limit].rstrip("-") or "lesson"


def load_history(topics_path: Path, lessons_dir: Path) -> list[dict[str, Any]]:
    """Load topic records from topics.json, with a fallback scan of lesson headers."""
    entries: list[dict[str, Any]] = []
    if topics_path.is_file():
        try:
            data = json.loads(topics_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                entries = [item for item in data if isinstance(item, dict)]
        except (ValueError, OSError):
            pass

    known = {normalize_topic(item.get("topic", "")) for item in entries}
    if lessons_dir.is_dir():
        for path in sorted(lessons_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"^- \*\*Topic:\*\*\s*(.+)$", text, re.M)
            topic = match.group(1).strip() if match else path.stem
            key = normalize_topic(topic)
            if key and key not in known:
                entries.append({"date": path.stem[:10], "topic": topic, "file": f"lessons/{path.name}"})
                known.add(key)
    return entries


def previous_topics(history: list[dict[str, Any]], limit: int = 100) -> list[str]:
    topics: list[str] = []
    seen: set[str] = set()
    for item in reversed(history):
        topic = str(item.get("topic", "")).strip()
        key = normalize_topic(topic)
        if topic and key and key not in seen:
            seen.add(key)
            topics.append(topic)
        if len(topics) >= limit:
            break
    return list(reversed(topics))


def choose_category(categories: list[str], history: list[dict[str, Any]], date_str: str) -> str:
    """Rotate through categories, favouring the least-used ones on any given date."""
    counts = {category: 0 for category in categories}
    for item in history:
        category = str(item.get("category", ""))
        if category in counts:
            counts[category] += 1
    minimum = min(counts.values())
    candidates = sorted(category for category, count in counts.items() if count == minimum)
    seed = sum(ord(ch) for ch in date_str)
    return candidates[seed % len(candidates)]


def build_prompt(
    *,
    date_str: str,
    category: str,
    categories: list[str],
    excluded_topics: list[str],
) -> str:
    exclusions = "\n".join(f"- {topic}" for topic in excluded_topics) or "- (none yet)"
    return f"""You are the content author for Daily Dev Lab, an automated daily programming learning repository.

Today's date is {date_str} (Asia/Manila).
Write ONE genuinely useful, self-contained programming lesson focused on: {category}.
The overall curriculum covers: {", ".join(categories)}.

STRICT RULES:
1. Choose a specific, practical topic that has NOT been covered before. Never repeat or repackage these previous topics:
{exclusions}
2. Target a beginner-to-intermediate developer. Teach one clear concept with a real-world use case.
3. Return ONLY a single valid JSON object. No markdown fences, no commentary outside JSON.
4. The JSON object must have exactly these string keys:
   - "title": concise, specific lesson title (max 70 chars)
   - "topic": short canonical topic label used for duplicate tracking (e.g. "JavaScript Closures and Module Scope")
   - "category": exactly one of {json.dumps(categories)}
   - "difficulty": one of "Beginner", "Intermediate", "Advanced"
   - "summary": 1-2 sentence description of what the reader will learn
   - "content": the full lesson in Markdown (1000-6000 characters)
5. "content" MUST contain these exact H2 headings in this order:
   ## Explanation
   ## Practical Example
   ## Exercises
   ## Solutions
   Under "## Exercises" and "## Solutions", provide 2-3 matching numbered items (1., 2., 3.).
6. Runnable code block rules (CRITICAL — every runnable block is executed before commit):
   - Include at least one fenced block tagged `javascript`, `typescript`, or `sql`.
   - Every `javascript`, `typescript`, and `sql` block MUST be self-contained and runnable in isolation:
     * JavaScript: plain standard JS only, no imports/require, no DOM/browser APIs, no network, no filesystem, no infinite loops; use console.log to show output.
     * TypeScript: plain standard TS only, no imports/exports, no enum/namespace/decorators (Node's built-in type stripping is used); use interfaces, types, and annotations; use console.log to show output.
     * SQL: SQLite-compatible syntax only (INTEGER PRIMARY KEY, TEXT, standard SELECT/JOIN/GROUP BY); no PostgreSQL-specific syntax, no ATTACH/PRAGMA; include CREATE TABLE, INSERT, and a final SELECT.
   - React / JSX / TSX / full-stack / framework / config examples are illustrative: tag them `jsx`, `tsx`, `html`, `css`, `json`, `bash`, or `text` so they are NOT executed. Keep them complete and coherent.
   - Do not include placeholders like "// TODO", "your code here", or "...".
7. Do not include any API keys, credentials, secrets, or environment variable values.
8. Do not include an AI-generated disclosure; the repository adds that automatically.

Produce clear explanations, practical code examples with expected output where helpful, and exercises whose solutions are correct and consistent with the examples.
"""


def parse_response(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"Gemini response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Gemini response JSON must be an object.")
    return data


def _section_body(content: str, heading: str) -> str:
    start = content.find(heading)
    if start < 0:
        return ""
    rest = content[start + len(heading) :]
    next_heading = re.search(r"^##\s+", rest, re.M)
    return rest[: next_heading.start()] if next_heading else rest


def _numbered_items(text: str) -> list[str]:
    return re.findall(r"^\s*\d+[.)]\s+\S", text, re.M)


def validate_lesson(
    data: dict[str, Any],
    *,
    excluded_topics: list[str],
    categories: list[str],
) -> list[str]:
    """Return a list of validation errors; empty list means valid."""
    errors: list[str] = []
    required = ("title", "topic", "category", "difficulty", "summary", "content")
    for key in required:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"missing required field: {key}")
    if errors:
        return errors

    title = data["title"].strip()
    topic = data["topic"].strip()
    summary = data["summary"].strip()
    content = data["content"].strip()

    if len(title) > 90:
        errors.append("title is too long (>90 chars)")
    if len(topic) > 120:
        errors.append("topic is too long (>120 chars)")
    if data["category"].strip() not in categories:
        errors.append(f"category must be one of {categories}")
    if data["difficulty"].strip() not in ALLOWED_DIFFICULTIES:
        errors.append("difficulty is invalid")
    if not (20 <= len(summary) <= 400):
        errors.append("summary must be 20-400 characters")
    if not (800 <= len(content) <= 20000):
        errors.append("content must be 800-20000 characters")

    for heading in REQUIRED_SECTIONS:
        if heading not in content:
            errors.append(f"missing required section: {heading}")

    if content.count("```") % 2 != 0:
        errors.append("unbalanced code fences")

    blocks = extract_code_blocks(content)
    runnable = [lang for lang, code in blocks if lang in RUNNABLE_LANGS and code]
    if not runnable:
        errors.append("no runnable javascript/typescript/sql code block")

    exercises = _numbered_items(_section_body(content, "## Exercises"))
    solutions = _numbered_items(_section_body(content, "## Solutions"))
    if len(exercises) < 2 or len(solutions) < 2:
        errors.append("need at least 2 numbered exercises and 2 numbered solutions")
    elif len(exercises) != len(solutions):
        errors.append("number of exercises and solutions does not match")

    normalized = normalize_topic(topic)
    excluded_normalized = {normalize_topic(item) for item in excluded_topics}
    if normalized in excluded_normalized:
        errors.append(f"duplicate topic: {topic}")

    combined = "\n".join(str(data[key]) for key in required)
    for pattern in SECRET_PATTERNS:
        if pattern.search(combined):
            errors.append("generated content contains a credential-like pattern")

    # Any mention of an AI disclosure in content is omitted; we add our own.
    return errors


def render_lesson(data: dict[str, Any], *, date_str: str, model: str) -> str:
    """Render the committed Markdown lesson with a standardized AI disclosure."""
    return (
        f"# Daily Dev Lab — {date_str} — {data['title'].strip()}\n\n"
        "> **AI-generated content:** This lesson was automatically generated by an AI model "
        "(Daily Dev Lab automation). Review and test code before using it in production.\n\n"
        f"- **Date:** {date_str} (Asia/Manila)\n"
        f"- **Category:** {data['category'].strip()}\n"
        f"- **Topic:** {data['topic'].strip()}\n"
        f"- **Difficulty:** {data['difficulty'].strip()}\n"
        f"- **Model:** `{model}`\n\n"
        f"{data['summary'].strip()}\n\n"
        f"{data['content'].strip()}\n"
    )


def build_commit_message(data: dict[str, Any], *, date_str: str, model: str) -> str:
    """Create a descriptive, single-line subject plus informative commit body."""
    category = slugify(data["category"], limit=24)
    title = re.sub(r"\s+", " ", re.sub(r"[`\r\n]", "", data["title"].strip())).rstrip(".")
    prefix = f"lesson({category}): "
    max_title = 72 - len(prefix)
    if len(title) > max_title:
        title = title[:max_title].rsplit(" ", 1)[0].rstrip(",:;-")
    subject = prefix + title
    body = (
        f"{data['summary'].strip()}\n\n"
        f"Topic: {data['topic'].strip()}\n"
        f"Date: {date_str} (Asia/Manila)\n"
        f"Model: {model}\n\n"
        "Automatically generated by AI; validated and code-tested before commit."
    )
    return subject + "\n\n" + body + "\n"


def write_topic_history(
    topics_path: Path,
    history: list[dict[str, Any]],
    entry: dict[str, Any],
) -> None:
    """Write the complete topic history plus the new entry (supports staging dirs)."""
    topics_path.parent.mkdir(parents=True, exist_ok=True)
    topics_path.write_text(
        json.dumps([*history, entry], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
