# Architecture — Daily Dev Lab

## Overview

A single GitHub Actions job generates, validates, tests, and commits one AI-generated programming lesson per day. Python (standard library only) orchestrates the work; the Gemini REST API generates structured content; Node.js and Python's `sqlite3` execute runnable code blocks before anything is written to the repository.

```text
  schedule (0 1 * * * UTC = 9 AM PHT)        workflow_dispatch (model, dry_run)
                    \                                  /
                     +-------------+-------------------+
                                   v
                       GitHub Actions job (main only)
                                   |
                  unittest suite (offline, no secrets)
                                   |
                                   v
                   scripts/generate_lesson.py
                     |-- once-per-day guard (file + git log)
                     |-- load config.json + data/topics.json + lessons/
                     |-- choose least-used category
                     |-- build prompt (excludes previous topics)
                     |-- scripts/gemini_client.py -----> Gemini API
                     |                                  (x-goog-api-key)
                     |-- scripts/lesson.py: parse + validate
                     |-- scripts/code_tester.py: run js/ts/sql blocks
                     |-- render lesson + commit message
                     +--> write lesson-bundle/lessons/<date>-<slug>.md
                     +--> write lesson-bundle/data/topics.json
                     +--> write lesson-bundle/commit_message.txt
                     +--> GITHUB_OUTPUT (changed, lesson_path)
                                   |
                        upload-artifact (lesson-bundle)
                                   |
                                   v
                 commit-lesson job (contents: write, no code execution)
                     |-- checkout (persist-credentials: false)
                     |-- download-artifact + copy validated files
                     +--> git commit -F ... + git push origin HEAD:main
```

## Components

| File | Responsibility |
| --- | --- |
| `.github/workflows/daily-lesson.yml` | Two-job automation: read-only `generate-lesson` (Python 3.12 + Node 24, secret injection, test suite, validation/code execution) and `commit-lesson` (write token, commit/push with fixed author identity). |
| `config.json` | Default free-tier Gemini model (`gemini-3.5-flash-lite`), categories, timezone, generation limits, timeout, commit identity. |
| `scripts/generate_lesson.py` | Orchestrator and CLI: once-per-day guard, category rotation, up to 2 content attempts, staging-dir writes, GitHub outputs, clean error reporting. |
| `scripts/gemini_client.py` | Stdlib `urllib` client for `v1beta/models/{model}:generateContent`, JSON output mode, bounded exponential backoff on 429/5xx/network errors, key redaction. |
| `scripts/lesson.py` | Prompt construction, JSON parsing, content validation, Markdown rendering with AI disclosure, topic history, descriptive commit messages, Manila timezone. |
| `scripts/code_tester.py` | Fenced block extraction, safe execution of `javascript`/`typescript` (Node) and `sql` (in-memory SQLite), timeouts, forbidden-construct checks, scrubbed environment. |
| `tests/test_daily_dev_lab.py` | Offline unit/integration tests with a local HTTP Gemini stub and temporary git repos. |
| `tests/fixtures/sample_lesson.json` | Valid sample lesson fixture for `--mock-response`. |
| `lessons/` | Generated daily lessons (`YYYY-MM-DD-<topic-slug>.md`). |
| `data/topics.json` | Append-only list of generated topics with date, category, model, and file path. |

## Scheduling and timezone

- `on.schedule: "0 1 * * *"` runs at 01:00 UTC, which is **9:00 AM Asia/Manila (UTC+8, no DST)**.
- All lesson dates and the once-per-day guard use `Asia/Manila` via `zoneinfo`, with a fixed UTC+8 fallback when OS tzdata is unavailable (e.g. Windows).
- `concurrency.group: daily-dev-lab` prevents overlapping runs. The job only runs on `main`.

## Duplicate prevention and once-per-day cap

1. **Before generation:** skip with `changed=false` if `lessons/<date>-*.md` exists or if `git log` contains a `lesson(...)` commit dated today in Manila time. This limits automation to one successful commit per calendar day even if a lesson file is removed.
2. **Topic exclusion:** `data/topics.json` (plus `**Topic:**` headers in `lessons/*.md` as a fallback) supplies up to 100 previous topics to the prompt. Normalized topics (`normalize_topic`) are rejected by the validator; rejected topics are also added to the exclusion list on a retry.
3. **Category rotation:** `choose_category` selects among the least-used categories on the given date, keeping coverage balanced across JavaScript, React, TypeScript, SQL, and full-stack development.

## Validation and code testing

A lesson is accepted only if all checks pass:

- JSON object with non-empty `title`, `topic`, `category`, `difficulty`, `summary`, `content`.
- Category in `config.json`, difficulty in `Beginner | Intermediate | Advanced`, bounded summary/content length.
- Exact H2 sections: `## Explanation`, `## Practical Example`, `## Exercises`, `## Solutions`, with 2–3 matching numbered exercises and solutions.
- Balanced code fences, at least one runnable `javascript`, `typescript`, or `sql` block, no credential-like patterns (API keys, `GEMINI_API_KEY =`, bearer tokens).
- Executable blocks run with a 10-second timeout in a temporary directory:
  - `javascript` → `node --max-old-space-size=128 <block>.mjs`
  - `typescript` → `node --experimental-strip-types --max-old-space-size=128 <block>.ts` (prompt forbids enum/namespace/decorators that type stripping cannot handle)
  - `sql` → in-memory `sqlite3.executescript` with a progress handler timeout
  - Forbidden patterns block imports/require, network/DOM/process-exit/infinite loops (JS/TS) and `ATTACH`/`DETACH`/`LOAD_EXTENSION`/`PRAGMA` (SQL).
  - Child processes get an allowlisted environment (`PATH`, `NO_COLOR`, plus Windows system/temp vars only) with **no** `HOME`/`USERPROFILE`, `GEMINI_API_KEY`, `GITHUB_TOKEN`, or Actions runtime tokens; JS/TS blocks also cannot reference `process.*`, imports, or network APIs.
  - Non-runnable illustrative tags (`jsx`, `tsx`, `html`, `css`, `json`, `bash`, `text`) are not executed.

If content validation or a code test fails, up to one regeneration attempt is made (at most 2 generation calls per run); if it still fails, the script exits `1` and writes no files.

Outputs are written to `--staging-dir lesson-bundle` and transferred via a short-lived artifact to the `commit-lesson` job. The two-job split guarantees that generated code executes in a `contents: read` job with `persist-credentials: false`, while the `GITHUB_TOKEN` (`contents: write`) is only configured in the commit job after code execution is complete.

## Error handling and free-tier usage

- `GEMINI_API_KEY` read from environment only. Missing key → immediate clean error, no HTTP call.
- HTTP 429 and 5xx / network errors → exponential backoff (5s, 10s, respecting `Retry-After`, capped at 60s) up to 3 HTTP attempts per generation call.
- HTTP 401/403/404 and blocked/safety responses → no retry on auth/model errors; clear message identifying the likely fix (secret or `GEMINI_MODEL`).
- Error text is redacted for `AIza...` key patterns; child processes never receive the environment.
- On any failure the process prints a single `::error::` annotation in Actions and exits non-zero **without creating a commit**.
- Typical successful day: **1 Gemini request**; worst case with transient retries and one content retry: **6 requests**, still within free-tier daily quotas.

## Configuration and commit attribution

Precedence: workflow `model` input → `GEMINI_MODEL` env → `config.json` → built-in defaults.

The `commit-lesson` job sets `GIT_AUTHOR_NAME`/`GIT_AUTHOR_EMAIL` and `GIT_COMMITTER_NAME`/`GIT_COMMITTER_EMAIL` to the triggering actor and its `{actor}@users.noreply.github.com` address, preserving GitHub attribution without exposing a personal email. It commits with `git commit -F lesson-bundle/commit_message.txt`, where the message file comes from the staging artifact and is never committed itself. Push authentication is configured via a temporary `http.https://github.com/.extraheader` entry derived from `github.token` and removed immediately after the push; the generation job never sees a write token.

## Extension points

- Update `config.json` `gemini_model` when free-tier model availability changes; no code changes required.
- Add validation rules in `scripts/lesson.py` or additional language runners in `scripts/code_tester.py` (keep them stdlib-based and timeout-bounded).
- Add categories in `config.json`; `choose_category` and the prompt pick them up automatically.
