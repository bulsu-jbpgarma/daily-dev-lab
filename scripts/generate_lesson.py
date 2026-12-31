"""Daily Dev Lab: generate, validate, test, and stage one lesson per day.

Usage:
    python scripts/generate_lesson.py
    python scripts/generate_lesson.py --dry-run
    python scripts/generate_lesson.py --mock-response tests/fixtures/sample_lesson.json --date 2026-12-30

The API key is read only from the GEMINI_API_KEY environment variable.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from code_tester import CodeTestError, validate_runnable_code  # noqa: E402
from gemini_client import (  # noqa: E402
    LESSON_RESPONSE_SCHEMA,
    GeminiError,
    extract_text,
    generate_content,
)
from lesson import (  # noqa: E402
    build_commit_message,
    build_prompt,
    choose_category,
    load_config,
    load_history,
    manila_today,
    manila_tzinfo,
    parse_response,
    previous_topics,
    render_lesson,
    slugify,
    validate_lesson,
    write_topic_history,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = SCRIPT_DIR.parent


def lesson_file_for_date(repo_root: Path, date_str: str) -> Path | None:
    lessons_dir = repo_root / "lessons"
    if not lessons_dir.is_dir():
        return None
    matches = sorted(lessons_dir.glob(f"{date_str}-*.md"))
    return matches[0] if matches else None


def has_lesson_commit(repo_root: Path, date_str: str) -> bool:
    """True if a lesson commit was already made on date_str in Manila time."""
    result = subprocess.run(
        ["git", "log", "--format=%ct|%s"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return False
    tz = manila_tzinfo()
    for line in result.stdout.splitlines():
        timestamp, sep, subject = line.partition("|")
        if not sep or not subject.startswith("lesson("):
            continue
        try:
            commit_date = datetime.datetime.fromtimestamp(int(timestamp), tz).date().isoformat()
        except (ValueError, OverflowError):
            continue
        if commit_date == date_str:
            return True
    return False


def _set_github_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def _mock_text(mock_path: Path) -> str:
    payload = json.loads(mock_path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "candidates" in payload:
        return extract_text(payload)
    return json.dumps(payload)


def run(args: argparse.Namespace) -> int:
    repo_root = args.repo_root.resolve()
    config = load_config(args.config or repo_root / "config.json")
    date_str = args.date or manila_today().isoformat()
    model = args.model or os.environ.get("GEMINI_MODEL") or config["gemini_model"]
    categories = list(config["categories"])
    topics_path = repo_root / "data" / "topics.json"
    lessons_dir = repo_root / "lessons"
    code_timeout = float(config["code_timeout_seconds"])

    # One successful commit per day, enforced by both file presence and git history.
    existing_file = lesson_file_for_date(repo_root, date_str)
    if existing_file or has_lesson_commit(repo_root, date_str):
        print(f"Lesson already generated for {date_str}; skipping (one commit per day).")
        _set_github_output("changed", "false")
        return 0

    history = load_history(topics_path, lessons_dir)
    excluded = previous_topics(history)
    category = choose_category(categories, history, date_str)
    prompt = build_prompt(
        date_str=date_str,
        category=category,
        categories=categories,
        excluded_topics=excluded,
    )
    print(f"Generating {category} lesson for {date_str} using model '{model}'.")

    max_content_attempts = int(config["max_content_attempts"])
    api_key = os.environ.get("GEMINI_API_KEY", "")
    data: dict[str, Any] | None = None
    test_results: list = []

    for attempt in range(1, max_content_attempts + 1):
        if args.mock_response:
            raw_text = _mock_text(args.mock_response)
        else:
            raw_text = generate_content(
                prompt,
                api_key=api_key,
                model=model,
                max_output_tokens=int(config["max_output_tokens"]),
                temperature=float(config["temperature"]),
                max_attempts=int(config["max_api_attempts"]),
                response_schema=LESSON_RESPONSE_SCHEMA,
            )
        data = parse_response(raw_text)
        errors = validate_lesson(data, excluded_topics=excluded, categories=categories)
        if not errors:
            try:
                test_results = validate_runnable_code(data["content"], timeout=code_timeout)
            except CodeTestError as exc:
                errors.append(str(exc))
        if not errors:
            break
        print(f"Content attempt {attempt}/{max_content_attempts} rejected: " + "; ".join(errors))
        if attempt < max_content_attempts:
            # Avoid asking for the same rejected topic on the retry.
            bad_topic = str(data.get("topic", "")).strip()
            if bad_topic:
                excluded.append(bad_topic)
            prompt = build_prompt(
                date_str=date_str,
                category=category,
                categories=categories,
                excluded_topics=excluded,
            )
        else:
            raise ValueError("Lesson failed validation/code tests after all attempts; no commit created.")

    assert data is not None
    lesson_text = render_lesson(data, date_str=date_str, model=model)
    commit_message = build_commit_message(data, date_str=date_str, model=model)
    subject = commit_message.splitlines()[0]
    filename = f"{date_str}-{slugify(data['topic'])}.md"
    rel_path = f"lessons/{filename}"

    print(f"Validated '{data['title'].strip()}' ({len(test_results)} runnable code blocks passed).")
    if args.dry_run:
        print("Dry run: no files written.")
        print(commit_message)
        return 0

    # --staging-dir lets CI write outputs to an artifact directory so the
    # generation job never needs repository write permissions or a git token.
    output_root = Path(args.staging_dir).resolve() if args.staging_dir else repo_root
    staged_lesson = output_root / rel_path
    staged_topics = output_root / "data" / "topics.json"
    staged_lesson.parent.mkdir(parents=True, exist_ok=True)
    staged_lesson.write_text(lesson_text, encoding="utf-8")
    write_topic_history(
        staged_topics,
        history,
        {
            "date": date_str,
            "topic": data["topic"].strip(),
            "title": data["title"].strip(),
            "category": data["category"].strip(),
            "difficulty": data["difficulty"].strip(),
            "model": model,
            "file": rel_path,
        },
    )

    message_path = Path(args.commit_message_file).resolve()
    message_path.parent.mkdir(parents=True, exist_ok=True)
    message_path.write_text(commit_message, encoding="utf-8")

    _set_github_output("changed", "true")
    _set_github_output("lesson_path", rel_path)
    _set_github_output("commit_message_path", str(message_path))
    _set_github_output("commit_subject", subject)
    print(f"Staged-ready lesson written to {rel_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and validate one Daily Dev Lab lesson.")
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--date", default=None, help="Override lesson date (YYYY-MM-DD, Manila time).")
    parser.add_argument("--model", default=None, help="Override Gemini model name.")
    parser.add_argument("--commit-message-file", default=os.path.join(tempfile.gettempdir(), "daily-dev-lab-commit.txt"))
    parser.add_argument("--staging-dir", type=Path, default=None, help="Write outputs to an artifact/staging directory instead of the repo.")
    parser.add_argument("--dry-run", action="store_true", help="Validate without writing any files.")
    parser.add_argument("--mock-response", type=Path, default=None, help="Local-test JSON fixture (no API call).")
    args = parser.parse_args()

    try:
        return run(args)
    except (GeminiError, CodeTestError, ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
