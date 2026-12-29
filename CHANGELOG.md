# Changelog

## 2026-12-28

Reader
- A meeting title such as `..` can no longer write files outside `--out`. Every meeting gets its own folder, named by title and a hash of its id, and a symlink in that place is refused.
- Damaged, wrong, locked, oversized or non-file databases stop with a message instead of a traceback or a hang. A busy database is given up after a time limit, also when it was busy from the start.
- Missing or odd values in a row no longer crash the run.
- Text from the database is kept on one line, and HTML, image and link syntax is defused in the Markdown, in the meeting id too.
- The size limits count text past a NUL character.
- A symlinked database is checked beside the real file.
- Outputs are written whole or not at all, and the private snapshot is removed on SIGTERM.
- A very long number in an item, or a long run of blanks in a heading, no longer crashes or stalls parsing.

Eval scripts
- `rescore_all.sh` deletes nothing unless every meeting it needs is present.
- `export_counts.py` stops if the database holds a meeting that is not in `eval/meetings.json`.

Repository
- CI on Linux and macOS with Python 3.10 to 3.13, `SECURITY.md`, a Known limits section.
