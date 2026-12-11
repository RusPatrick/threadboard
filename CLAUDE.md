# threadboard

Standalone tool, not part of any product repo. Python 3.12+, one process: MCP (streamable HTTP at /mcp) + JSON API + static page, SQLite.

- All board rules live in `threadboard/store.py` as checks that raise `BoardError` with a Russian message telling the caller what to do. Add new rules there, never only in tool docs.
- MCP tools (`threadboard/mcp_tools.py`) must return short text, one line per card; never dump the whole board. Keep `structured_output=False` so answers are not duplicated.
- Only the web API (owner) may set done/rejected/queued. Tools must not gain a way around that.
- UI text and error messages are in Russian. The UI is plain HTML/CSS/JS in `threadboard/static/`, no build step.
- Tests: `.venv/bin/pytest -q`. Run with Docker: `docker compose up -d --build`.
