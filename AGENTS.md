# Repository Guidelines (`AGENTS.md`)

- **Never weaken safety rails:** Do not relax any limit in `HardSafetyRails` (`mnq_agent/config.py`), `mnq_agent/risk_engine.py`, `mnq_agent/calendar_guard.py`, or `validate_and_clamp_playbook` (`mnq_agent/playbook.py`).
- **Strictly Demo-only broker endpoints:** Preserve `ALLOWED_DEMO_HOSTS` and `assert_demo_only_url` in `mnq_agent/broker_mcp.py`. Never add live trading hosts or remove `env=demo` assertions.
- **Keep secrets and runtime state untracked:** Never commit `.env`, `data/`, SQLite databases (`*.db`, `*.sqlite`), OAuth tokens (`nt_demo_oauth.json`), `strategy_playbook.json`, or `playbook_history/`. Only `.env.example` and `strategy_playbook.example.json` belong in Git.
- **Cross-platform locking:** Use `exclusive_file_lock` from `mnq_agent/file_lock.py` (`fcntl` on POSIX, `msvcrt` on Windows). Never add bare `import fcntl` anywhere outside `mnq_agent/file_lock.py`.
- **Gemini SDK standard:** Use `google-genai >= 3.5.0` via the Interactions API (`GeminiInteractionsBrain` / `MockBrain` in `mnq_agent/brain.py`) and current public models (`gemini-4-hydrogen`, `gemini-3.5-flash-lite`, `gemini-4-argon`).
- **Verify before committing:** Run `uv run --python 3.12 --group dev pytest -v` and ensure 100% pass across all tests.
