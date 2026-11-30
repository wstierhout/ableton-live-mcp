## Summary

- What changed and why?

## Testing

- [ ] `uv run --extra dev ruff check . && uv run --extra dev ruff format --check .`
- [ ] `uv run --extra dev pytest --import-mode=importlib -q`
- [ ] `uv run python scripts/export_tool_catalog.py --check` (if tool schemas or metadata changed)
- [ ] Tested against Ableton Live (list Live version & OS if Remote Script changed):

## Checklist

- [ ] Remote Script changes stay Python 3.7 compatible (Live 11)
- [ ] Tool docstrings specify units, ranges, and side effects
- [ ] No personal paths or plugin-specific hardcoding
