# Review guide

Ascend is a local Python 3.12 CLI that syncs engineering activity into a local
SQLite workspace and reports on it. Tests use pytest. `ANALYSIS_STANDARD.md` is
the authority on what is measured and how it is read.

## Always check

- Tests run offline. No network calls or real `gh`, Linear or Slack reads; use
  fakes and synthetic fixtures.
- Fixtures, docs and code carry no real organization names, usernames,
  workspaces or report data. Use placeholders such as `exampleorg`.
- Missing data stays visible. An unavailable or incomplete source is reported as
  such and is never turned into a zero; a covered day with no activity is a real
  zero.
- Flows (events in a window) are summed; stocks (open PRs, in-progress issues)
  are levels and must not be summed across days.
- Windows are half-open (`start <= t < end`) in an explicit time zone. Check day
  boundaries, DST changes and values exactly at the cutoff.
- Watermarks advance only after a complete read. A partial page, broken
  pagination or parse failure leaves them in place.
- Rates and counts are descriptive. Output must not present them as a score or
  imply absence or low performance without evidence.
- Nothing reads the user's home directory, live workspace database or credentials
  unless the user asked for it by flag or config.
- Existing report fields and JSON keys keep their meaning; new fields are added,
  not repurposed.
- New public functions have type annotations and at least one test.

## Style

- Prefer the standard library over new dependencies.
- Keep the file's existing line endings (several files use CRLF).
- Prefer early returns and small functions; keep files reasonably short.
- Error messages name the bad input and the fix.

## Skip

- `contracts/` and `decomposition/` generated stubs, except where a change
  edits them on purpose.
- `.kin/` local memory files.
- Lock files and generated fixtures.
