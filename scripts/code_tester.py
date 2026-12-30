"""Extract and safely execute runnable code blocks from generated lessons.

Runnable languages: javascript, typescript, sql.
Other fence tags (jsx, tsx, html, css, json, bash, text) are illustrative and
are not executed. Child processes receive a scrubbed environment so CI secrets
(such as GEMINI_API_KEY) are never exposed to generated code.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

RUNNABLE_LANGS = {"javascript", "js", "typescript", "ts", "sql"}

_FENCE = re.compile(r"^```([A-Za-z0-9_+-]*)\s*$")
_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")

_JS_FORBIDDEN = re.compile(
    r"\brequire\s*\(|\bimport\s|\bimport\s*\(|\bexport\s|\bfetch\s*\(|\bXMLHttpRequest\b|"
    r"\bchild_process\b|\bnode:fs\b|\bprocess\.\w+|\beval\s*\(|"
    r"\bnew\s+Function\b|\bsetInterval\b|\bwhile\s*\(\s*true\s*\)|"
    r"\bfor\s*\(\s*;\s*;\s*\)",
    re.IGNORECASE,
)
_SQL_FORBIDDEN = re.compile(r"\b(ATTACH|DETACH|LOAD_EXTENSION|PRAGMA)\b", re.IGNORECASE)


class CodeTestError(Exception):
    """Raised when an executable code block fails validation or execution."""


@dataclass
class CodeTestResult:
    index: int
    language: str
    passed: bool
    detail: str = ""


def _redact(text: str) -> str:
    return _KEY_PATTERN.sub("[REDACTED]", text)


def extract_code_blocks(markdown: str) -> list[tuple[str, str]]:
    """Return (language, code) pairs for all fenced code blocks in markdown."""
    blocks: list[tuple[str, str]] = []
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        match = _FENCE.match(lines[i].strip())
        if not match:
            i += 1
            continue
        lang = match.group(1).lower()
        body: list[str] = []
        i += 1
        while i < len(lines) and not lines[i].strip().startswith("```"):
            body.append(lines[i])
            i += 1
        blocks.append((lang, "\n".join(body).strip()))
        i += 1  # skip closing fence
    return blocks


def _clean_env() -> dict[str, str]:
    """Allowlisted environment for generated code: no secrets, tokens, or home dirs."""
    env = {"PATH": os.environ.get("PATH", ""), "NO_COLOR": "1"}
    if os.name == "nt":
        for key in ("SystemRoot", "WINDIR", "TMP", "TEMP"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def _truncate(text: str, limit: int = 400) -> str:
    cleaned = _redact(text.replace("\r", "").strip())
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def _run_node(code: str, language: str, index: int, timeout: float, work_dir: Path) -> CodeTestResult:
    node = shutil.which("node")
    if not node:
        return CodeTestResult(index, language, False, "Node.js is not installed.")

    if _JS_FORBIDDEN.search(code):
        return CodeTestResult(index, language, False, "block uses forbidden runtime/import/infinite-loop constructs")

    ext = ".ts" if language in ("typescript", "ts") else ".mjs"
    script = work_dir / f"block_{index}{ext}"
    script.write_text(code, encoding="utf-8")

    command = [node, "--max-old-space-size=128"]
    if ext == ".ts":
        command.append("--experimental-strip-types")
    command.append(str(script))

    try:
        completed = subprocess.run(
            command,
            cwd=str(work_dir),
            env=_clean_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return CodeTestResult(index, language, False, f"timed out after {timeout:g}s")

    if completed.returncode != 0:
        return CodeTestResult(
            index,
            language,
            False,
            f"exit {completed.returncode}: {_truncate(completed.stderr or completed.stdout)}",
        )
    return CodeTestResult(index, language, True, _truncate(completed.stdout, 160))


def _run_sql(code: str, index: int, timeout: float) -> CodeTestResult:
    if _SQL_FORBIDDEN.search(code):
        return CodeTestResult(index, "sql", False, "block uses forbidden SQL statements")

    conn = sqlite3.connect(":memory:")
    started = time.monotonic()

    def progress() -> int:
        return 1 if time.monotonic() - started > timeout else 0

    conn.set_progress_handler(progress, 10000)
    try:
        conn.executescript(code)
    except sqlite3.Error as exc:
        return CodeTestResult(index, "sql", False, f"sqlite3 error: {_truncate(str(exc))}")
    finally:
        conn.close()
    return CodeTestResult(index, "sql", True, "executed successfully against in-memory SQLite")


def test_code_blocks(markdown: str, *, timeout: float = 10.0) -> tuple[list[CodeTestResult], int]:
    """Execute every runnable block. Returns (results, runnable_count)."""
    blocks = extract_code_blocks(markdown)
    results: list[CodeTestResult] = []
    runnable = 0

    with tempfile.TemporaryDirectory(prefix="daily-dev-lab-code-") as tmp:
        work_dir = Path(tmp)
        for index, (language, code) in enumerate(blocks, start=1):
            if language not in RUNNABLE_LANGS:
                continue
            if not code:
                results.append(CodeTestResult(index, language, False, "empty code block"))
                runnable += 1
                continue
            runnable += 1
            if language == "sql":
                results.append(_run_sql(code, index, timeout))
            else:
                results.append(_run_node(code, language, index, timeout, work_dir))

    return results, runnable


def validate_runnable_code(markdown: str, *, timeout: float = 10.0) -> list[CodeTestResult]:
    """Raise CodeTestError on the first failing runnable block; return passing results."""
    results, runnable = test_code_blocks(markdown, timeout=timeout)
    if runnable == 0:
        raise CodeTestError("No runnable javascript/typescript/sql code block found.")
    for result in results:
        if not result.passed:
            raise CodeTestError(
                f"Code block #{result.index} ({result.language}) failed: {result.detail}"
            )
    return results
