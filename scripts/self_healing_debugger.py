"""
Self-Healing Debugger — CLI Healer
=====================================
Reads crash records from logs/shd_errors.jsonl, analyzes each one with
the Gemini API (same key already used by VybeFlow), applies the suggested
patch to the source file, validates syntax, and marks the record healed.

Usage:
    python scripts/self_healing_debugger.py            # heal all new crashes
    python scripts/self_healing_debugger.py --dry-run  # show patches, don't apply
    python scripts/self_healing_debugger.py --id <crash_id>  # heal one specific crash
    python scripts/self_healing_debugger.py --watch    # loop forever, heal as crashes arrive

Requirements:
    pip install requests python-dotenv

Environment:
    GEMINI_API_KEY   — Google Gemini key (already in .env)
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

# ── Bootstrap: make sure we can import the project's .env ────────────────────
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
try:
    from dotenv import load_dotenv
    load_dotenv(_ROOT / ".env", override=True)
except ImportError:
    pass

# ── Config ────────────────────────────────────────────────────────────────────
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip('"\'')
_GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-1.5-flash:generateContent"
)
_ERROR_LOG   = _ROOT / "logs" / "shd_errors.jsonl"
_BACKUP_DIR  = _ROOT / "logs" / "shd_backups"
_MAX_RETRIES = 3          # LLM heal attempts per crash
_WATCH_INTERVAL = 15      # seconds between watch-mode polls

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SHD] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
_log = logging.getLogger("shd")


# ═══════════════════════════════════════════════════════════════════════════════
# Log I/O helpers
# ═══════════════════════════════════════════════════════════════════════════════

def _load_records() -> list[dict]:
    """Return all records from the crash log."""
    if not _ERROR_LOG.exists():
        return []
    records = []
    for line in _ERROR_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            with contextlib.suppress(json.JSONDecodeError):
                records.append(json.loads(line))
    return records


def _save_records(records: list[dict]) -> None:
    """Overwrite the crash log with the given list of records."""
    _ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(_ERROR_LOG, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def _update_record(crash_id: str, **fields) -> None:
    """Update fields on a single record in-place."""
    records = _load_records()
    for r in records:
        if r.get("id") == crash_id:
            r.update(fields)
    _save_records(records)


# ═══════════════════════════════════════════════════════════════════════════════
# LLM: Gemini API
# ═══════════════════════════════════════════════════════════════════════════════

_SYSTEM_PROMPT = """
You are an expert Python debugger for a Flask web application called VybeFlow.
Your job is to analyze a crash report and produce a minimal, correct fix.

Rules:
1. Output ONLY a JSON object with exactly two keys:
   - "explanation": one sentence describing the root cause
   - "patch": the corrected Python code that should REPLACE the code_snippet

2. The patch must be syntactically valid Python.
3. Do not add imports unless strictly necessary.
4. Do not change unrelated logic — minimal diff only.
5. If the crash is not fixable by changing the snippet (e.g. missing env var,
   DB schema issue), set "patch" to null and explain in "explanation".
6. Never include markdown fences (```python) in "patch".
""".strip()


def _call_gemini(crash: dict) -> dict | None:
    """
    Call Gemini with the crash context.
    Returns {"explanation": str, "patch": str|None} or None on failure.
    """
    if not GEMINI_API_KEY:
        _log.warning("GEMINI_API_KEY not set — cannot call LLM")
        return None

    import requests as _req

    prompt = (
        f"CRASH REPORT\n"
        f"Route: {crash.get('route')}\n"
        f"Exception: {crash.get('exception_type')}: {crash.get('exception_msg')}\n\n"
        f"TRACEBACK:\n{crash.get('traceback', '')}\n\n"
        f"SOURCE FILE: {crash.get('crash_file')}  (crash at line {crash.get('crash_line')})\n\n"
        f"CODE SNIPPET (lines shown with line numbers):\n"
        f"{crash.get('code_snippet', '(not available)')}\n\n"
        "Produce the JSON fix as instructed."
    )

    payload = {
        "system_instruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048},
    }

    try:
        resp = _req.post(
            f"{_GEMINI_URL}?key={GEMINI_API_KEY}",
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        # Strip potential markdown fences
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.MULTILINE)
        raw_text = re.sub(r"\s*```$", "", raw_text.strip(), flags=re.MULTILINE)
        return json.loads(raw_text)
    except Exception as e:
        _log.error("Gemini call failed: %s", e)
        return None


# ═══════════════════════════════════════════════════════════════════════════════
# Patch application
# ═══════════════════════════════════════════════════════════════════════════════

def _validate_syntax(code: str) -> bool:
    """Return True if `code` is valid Python."""
    try:
        ast.parse(code)
        return True
    except SyntaxError as e:
        _log.warning("Syntax check failed: %s", e)
        return False


def _backup_file(filepath: Path) -> Path:
    """Create a timestamped backup of filepath. Returns backup path."""
    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    backup = _BACKUP_DIR / f"{filepath.name}.{ts}.bak"
    shutil.copy2(filepath, backup)
    return backup


def _apply_patch(crash: dict, patch_code: str, dry_run: bool) -> bool:
    """
    Replace the crash snippet inside the source file with `patch_code`.
    Uses line-range replacement: replaces lines crash_line ± context_half.
    Returns True on success.
    """
    filepath = Path(crash.get("crash_file", ""))
    if not filepath.exists():
        _log.error("Source file not found: %s", filepath)
        return False

    if not _validate_syntax(patch_code):
        _log.error("Patch failed syntax check — not applying")
        return False

    original = filepath.read_text(encoding="utf-8")
    original_lines = original.splitlines(keepends=True)

    crash_line = crash.get("crash_line", 0)
    snippet = crash.get("code_snippet", "")
    # Detect start/end line from snippet (format: "  NNN | code")
    snippet_lines = [line for line in snippet.splitlines() if line.strip()]
    try:
        first_num = int(snippet_lines[0].split("|")[0].strip())
        last_num  = int(snippet_lines[-1].split("|")[0].strip())
    except (IndexError, ValueError):
        half = 20
        first_num = max(1, crash_line - half)
        last_num  = min(len(original_lines), crash_line + half)

    # Convert to 0-based indices
    start_idx = first_num - 1
    end_idx   = last_num       # exclusive

    new_lines = [*original_lines[:start_idx], patch_code + "\n", *original_lines[end_idx:]]
    new_content = "".join(new_lines)

    # Validate the whole-file syntax after patching
    if not _validate_syntax(new_content):
        _log.error("Whole-file syntax check failed after patch — aborting")
        return False

    if dry_run:
        _log.info("[DRY-RUN] Would replace %s lines %d-%d with patch", filepath.name, first_num, last_num)
        print("\n--- PATCH PREVIEW ---")
        print(patch_code)
        print("--- END PATCH ---\n")
        return True

    backup = _backup_file(filepath)
    _log.info("Backed up %s → %s", filepath.name, backup.name)
    filepath.write_text(new_content, encoding="utf-8")
    _log.info("Patch applied to %s (lines %d-%d)", filepath.name, first_num, last_num)
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Validation: run py_compile + optional pytest
# ═══════════════════════════════════════════════════════════════════════════════

def _validate_file(filepath: str) -> bool:
    """Run py_compile on the patched file. Returns True if clean."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "py_compile", filepath],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        _log.error("py_compile failed: %s", result.stderr.strip())
        return False
    _log.info("py_compile OK: %s", filepath)
    return True


def _run_smoke_test() -> bool:
    """Run a lightweight import test of the Flask app. Returns True if OK."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0,'{_ROOT!s}'); from app import create_app; create_app()"],
        capture_output=True, text=True, cwd=str(_ROOT),
    )
    if result.returncode != 0:
        _log.warning("App import smoke test FAILED:\n%s", result.stderr[-1000:])
        return False
    _log.info("App import smoke test passed")
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Core: heal one crash
# ═══════════════════════════════════════════════════════════════════════════════

def heal_crash(crash: dict, dry_run: bool = False) -> bool:
    """
    Try to heal a single crash record.
    Returns True if successfully healed (or dry-run showed patch).
    """
    crash_id   = crash["id"]
    crash_file = crash.get("crash_file", "")
    attempts   = crash.get("heal_attempts", 0)

    _log.info("━━━ Healing crash %s (%s:%s) ━━━", crash_id, crash_file, crash.get("crash_line"))
    _log.info("Exception: %s: %s", crash.get("exception_type"), crash.get("exception_msg"))

    if attempts >= _MAX_RETRIES:
        _log.warning("Crash %s already at max retries (%d) — skipping", crash_id, _MAX_RETRIES)
        _update_record(crash_id, status="failed",
                       healed_at=datetime.now(UTC).isoformat())
        return False

    _update_record(crash_id, status="healing", heal_attempts=attempts + 1)

    # Step 1: Ask LLM
    result = _call_gemini(crash)
    if result is None:
        _log.error("LLM returned no result for crash %s", crash_id)
        _update_record(crash_id, status="failed" if attempts + 1 >= _MAX_RETRIES else "new")
        return False

    explanation = result.get("explanation", "")
    patch_code  = result.get("patch")

    _log.info("LLM explanation: %s", explanation)

    if not patch_code:
        _log.warning("LLM says patch is not possible: %s", explanation)
        _update_record(crash_id, status="failed", llm_explanation=explanation,
                       healed_at=datetime.now(UTC).isoformat())
        return False

    # Step 2: Apply patch
    if not _apply_patch(crash, patch_code, dry_run=dry_run):
        _update_record(crash_id, status="new",
                       heal_attempts=attempts + 1, llm_explanation=explanation)
        return False

    if dry_run:
        return True

    # Step 3: Validate
    file_ok   = _validate_file(crash_file) if crash_file else True
    smoke_ok  = _run_smoke_test()

    if file_ok and smoke_ok:
        _update_record(crash_id, status="healed",
                       llm_explanation=explanation,
                       healed_at=datetime.now(UTC).isoformat())
        _log.info("✅  Crash %s HEALED", crash_id)
        return True
    # Restore backup
    backups = sorted(_BACKUP_DIR.glob(f"{Path(crash_file).name}.*.bak"), reverse=True)
    if backups:
        shutil.copy2(backups[0], crash_file)
        _log.warning("Patch caused failures — restored backup %s", backups[0].name)
    _update_record(crash_id, status="new",
                   heal_attempts=attempts + 1, llm_explanation=explanation)
    return False


# ═══════════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="VybeFlow Self-Healing Debugger")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show patches but do not write to disk")
    parser.add_argument("--id", dest="crash_id", default=None,
                        help="Heal one specific crash by ID")
    parser.add_argument("--watch", action="store_true",
                        help=f"Poll every {_WATCH_INTERVAL}s and heal new crashes as they arrive")
    parser.add_argument("--list", action="store_true",
                        help="List crash records and their status")
    args = parser.parse_args()

    if args.list:
        records = _load_records()
        if not records:
            print("No crash records found.")
            return
        print(f"{'ID':36}  {'Status':10}  {'Exception':35}  {'File'}")
        print("-" * 110)
        for r in records:
            exc = f"{r.get('exception_type','?')}: {r.get('exception_msg','?')}"[:34]
            fname = Path(r.get("crash_file", "?")).name
            print(f"{r['id']}  {r.get('status','?'):10}  {exc:35}  {fname}:{r.get('crash_line','?')}")
        return

    if args.watch:
        _log.info("Watch mode active — polling every %ds. Ctrl-C to stop.", _WATCH_INTERVAL)
        while True:
            records = _load_records()
            new = [r for r in records if r.get("status") == "new"]
            for crash in new:
                heal_crash(crash, dry_run=args.dry_run)
            time.sleep(_WATCH_INTERVAL)

    elif args.crash_id:
        records = _load_records()
        target = next((r for r in records if r["id"] == args.crash_id), None)
        if not target:
            _log.error("Crash ID not found: %s", args.crash_id)
            sys.exit(1)
        heal_crash(target, dry_run=args.dry_run)

    else:
        records = _load_records()
        new = [r for r in records if r.get("status") == "new"]
        if not new:
            _log.info("No new crashes to heal.")
            return
        _log.info("Found %d new crash(es) to heal", len(new))
        healed = sum(1 for crash in new if heal_crash(crash, dry_run=args.dry_run))
        _log.info("Done — %d/%d healed", healed, len(new))


if __name__ == "__main__":
    main()
