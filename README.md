# Ascend

AI-powered engineering management CLI. Track your team, analyze performance, prepare for 1:1s, and detect risks — all from the terminal.

## What It Does

- **Roster Management** — Members, teams, flags, bulk import from CSV
- **Meeting Transcripts** — Parse transcripts, auto-summarize, extract action items, analyze sentiment (Claude AI)
- **Performance Tracking** — Aggregate GitHub commits, Linear issues, Slack activity into daily snapshots
- **Risk Detection** — Algorithmic alerts for flight risk, burnout, bus factor, underperformance
- **Coaching** — STAR assessments, 1:1 prep plans, AI-powered coaching suggestions
- **Reports** — Individual, team, git analytics, progress trends, free-form AI reports
- **Planning** — Goals (OKRs), PIPs, career development tracking
- **Scheduling** — Automated task scheduling with macOS launchd integration
- **Interactive TUI** — Full terminal UI with mouse support, keyboard navigation, command palette

## Quick Start

### Install

```bash
# Clone and install
git clone git@github.com:jmcentire/Ascend.git
cd Ascend
pip install -e .

# Initialize workspace
ascend init
```

### Configure

```bash
# Set your Anthropic API key for AI features
export ASCEND_ANTHROPIC_API_KEY="sk-ant-..."

# Optional: Linear and Slack integration
export LINEAR_API_KEY="lin_api_..."
export SLACK_BOT_TOKEN="xoxb-..."

# View and edit config
ascend config show
ascend config set github_org your-org
```

### Import Your Team

```bash
# From CSV (columns: name, email, slack, github)
ascend roster import team.csv

# Or add individually
ascend roster add "Alice Smith" --email alice@co.com --github alicesmith --title "Senior Engineer"

# Create teams
ascend team create "Platform" --lead alicesmith
ascend team add Platform alicesmith
```

### Sync Data

```bash
# Pull GitHub + Linear + Slack data and take performance snapshots
ascend sync

# Or sync individual sources
ascend sync github
ascend sync linear
ascend sync snapshot
```

### Ingest Meeting Transcripts

```bash
# Single file
ascend meeting ingest transcript.txt --member alicesmith

# Entire directory
ascend meeting ingest ~/transcripts/

# Preview without ingesting
ascend meeting ingest ~/transcripts/ --dry-run
```

### View Reports

```bash
# Org-wide dashboard
ascend report dashboard

# Individual performance
ascend report performance --member alicesmith

# Team health
ascend report team --team Platform

# Stale high-priority tickets (48h weekday / 72h Monday)
ascend report stale
ascend report stale --save   # writes to reports directory
ascend report stale --all    # include old backlog items

# Risk dashboard
ascend coach risks

# Free-form AI report
ascend report custom "Who needs the most attention this week?"
```

### Launch the TUI

```bash
ascend tui
```

Navigate with number keys (1-6), arrow keys, mouse clicks. Press `Ctrl+P` for the command palette, `?` for help.

## How Sync Covers Time

A sync starts where the last successful one ended. Each source (`github`, `linear`,
`slack`, `snapshots`) keeps a **watermark** in the workspace database: the end of the last
window it read completely. A run reads from the watermark to the moment it starts, so a
late, skipped or failed run leaves no hole: the next run covers the same ground. A source
that has never completed looks back `default_lookback_hours` (24).

```bash
ascend sync                                  # each source: from its watermark to now
ascend sync --since 2026-12-01               # from the start of that day (workspace time zone)
ascend sync --since 2026-12-01T08:00:00Z     # from an exact time (an offset or Z is honoured)
ascend sync --hours 72                       # the last 72 hours, for this run
ascend sync snapshot --member alicesmith     # one member; never moves a watermark
ascend doctor                                # each source's watermark; warns when older than 48h
```

- **The watermark moves only on success, and only forwards.** `--since` with `--hours`, an
  unreadable time, or a time in the future is a usage error and nothing is stored. A
  successful `--hours`/`--since` run that starts *after* the watermark stores its rows but
  leaves the watermark alone, because the time in between is still uncovered.
- **Statuses.** `complete`: everything in the window was read. `incomplete`: the read
  finished but cannot be trusted to hold everything — a pull-request query still returned
  the 100-row cap for a single second, `git fetch` failed so local history may be stale, or
  a repository's history read hit its time limit.
  `failed`: a read errored. `not_configured`: no API key, team or channel; this is not a
  failure. A source that is `incomplete` or `failed` keeps its watermark and says why (in
  the summary and under `sources` in `--json`), and never holds the other sources back.
- **Snapshots are stored only when GitHub (and Linear, when configured) were complete.**
  Otherwise no rows are written for the window, and the later good run writes them once.
- **Rows are only added, never rewritten.** Each row records the span it covers
  (`window_start`, `window_end`, UTC) and lies inside one calendar day of the workspace
  time zone (config `timezone`, an IANA name; empty means this machine's zone). A long gap
  becomes one row per member per day, quiet days included. Running twice adds no counted
  work: only time not already stored for a member is written. Reports read a member's rows
  for one day as one day, so a second run in a day changes no total or average.
- **Pull requests are never silently truncated.** `gh pr list` returns at most 100 rows; a
  reply of 100 is split into smaller time ranges and read again.
- **Repository history has its own time limit.** Each repository's history is read with one
  `git log`, which takes minutes on a large repository. Two config keys control it:

  | Key | Default | Meaning |
  |-----|---------|---------|
  | `git_log_timeout_seconds` | `300` | Time limit, in whole seconds, for one repository's history read. Separate from the short limits on small commands such as `git fetch` and `gh pr list`. |
  | `git_workers` | `8` | How many repositories are fetched, and have their history read, at the same time. `1` means one after another. The stored result is the same for any value. |

  Set them in `~/.ascend/config.yaml` or with `ascend config set KEY VALUE`. Each must be a
  whole number of 1 or more; any other value ends the command with a one-line error before
  anything is read or stored.

  The limit matters most for a *partial clone*: a repository cloned without its file
  contents (`git clone --filter=blob:none`), where git downloads contents only when a
  command needs them. Counting lines needs them, so the first read of a window downloads
  what it needs, in batches, before it reads; the limit covers the download and the read
  together. What was downloaded is kept in the repository, so later reads of the same
  window are local and fast. A repository that is not a partial clone is read as it is.
- **A history read that hits the limit** is stopped, along with anything `git` started,
  and is not tried again in that run. `github` is `incomplete` and names the repository
  and the limit:

  ```text
  github: incomplete — window 2026-12-01T06:00:00+00:00 to 2026-12-04T18:00:00+00:00; watermark kept (2026-12-01T06:00:00+00:00); orbit: git log timed out after 300 seconds
  ```

  That repository adds no commits to the run and the others are still read. The `github`
  and `snapshots` watermarks stay where they were and no snapshot rows are stored for the
  window; Linear and Slack are not held back. What to do:

  1. Run `ascend sync` again. It is safe to repeat: it covers the same window and stores it
     once. In a partial clone the batches downloaded before the limit are kept, so each
     run gets further.
  2. If the same repository keeps timing out, raise the limit, for example
     `ascend config set git_log_timeout_seconds 900`.
- **A history read that fails** (`git log` exits with an error) makes `github` `failed`.
  The reason is the repository and the first line of git's error output, for example
  `orbit: git log failed: fatal: bad object HEAD`. Fix what git reports in that repository
  and run `ascend sync` again. When several repositories have problems, up to five are
  listed, followed by `; and K more`.
- `ascend sync backfill --days N` fills the N whole days before today through the same
  writer: it adds only what is missing and never moves a watermark.

### Schedule it every day

A weekday-only schedule is safe now (Monday's run reaches back to Friday's), but a daily
run keeps the watermark fresh and the windows short:

```bash
ascend schedule add daily-sync "sync" --daily
```

### Rows written before this change

Older rows have no recorded span and are left exactly as they are. To avoid counting their
work twice, sync treats such a row as covering the look-back that wrote it: the
`default_lookback_hours` ending at the moment the row was created. A row that was created
after its own date (written by the old backfill) covers that UTC day. New rows are never
stored inside those spans. Only rows whose source is `sync` count; other rows are ignored.

This is an estimate, and it is wrong in two cases, both limited to the first runs after
the upgrade:

- **The look-back was different then** (a run with `--hours`, or `default_lookback_hours`
  has changed since). A longer look-back than today's setting means some of that row's
  time can be counted again; a shorter one means some time before it is skipped.
- **The day was synced more than once.** The old version replaced the row's figures on the
  second run but kept the first run's creation time, so the row is taken to end too early
  and the hours between those two runs can be counted a second time.

## Command Reference

### Init & Config
| Command | Description |
|---------|-------------|
| `ascend init` | Initialize `~/.ascend` workspace |
| `ascend doctor` | Check config, DB, API keys |
| `ascend config show` | Display configuration |
| `ascend config set KEY VALUE` | Update a config value |

### Roster
| Command | Description |
|---------|-------------|
| `ascend roster list` | List members (filterable: `--team`, `--flag`, `--status`) |
| `ascend roster add NAME` | Add member (`--email`, `--github`, `--title`, `--team`) |
| `ascend roster edit MEMBER` | Edit member fields |
| `ascend roster show MEMBER` | Full member profile |
| `ascend roster flag MEMBER FLAG` | Set flag (oncall, pto, pip, flight_risk) |
| `ascend roster unflag MEMBER FLAG` | Remove flag |
| `ascend roster search QUERY` | Search across name, email, GitHub, title |
| `ascend roster import FILE` | Bulk import from CSV or team-tracker dir |

### Teams
| Command | Description |
|---------|-------------|
| `ascend team list` | List teams |
| `ascend team create NAME` | Create team (`--lead`, `--parent`) |
| `ascend team add TEAM MEMBER` | Add member to team |
| `ascend team show TEAM` | Team details |

### Meetings
| Command | Description |
|---------|-------------|
| `ascend meeting ingest FILE` | Parse and store transcript(s) |
| `ascend meeting list` | List meetings (`--member`, `--from`, `--to`) |
| `ascend meeting show ID` | Full meeting details |
| `ascend meeting search QUERY` | Full-text search (FTS5) |
| `ascend meeting items` | List action items (`--member`, `--status`) |
| `ascend meeting item close ID` | Close an action item |
| `ascend meeting prep MEMBER` | AI-generated 1:1 prep plan |

### Sync
| Command | Description |
|---------|-------------|
| `ascend sync` | Run all integrations + snapshots, from each source's watermark (`--since TIME`, `--hours N`, `--member`) |
| `ascend sync github` | Fetch GitHub commits and PRs |
| `ascend sync linear` | Fetch Linear issues |
| `ascend sync slack` | Fetch Slack channel activity |
| `ascend sync snapshot` | Take performance snapshots |
| `ascend sync backfill` | Add snapshots for past days that are not stored yet (`--days N`) |

### Reports
| Command | Description |
|---------|-------------|
| `ascend report performance` | Individual metrics (`--member`, `--team`) |
| `ascend report team` | Team health overview |
| `ascend report progress` | Snapshot trends over time |
| `ascend report git` | Git analytics |
| `ascend report dashboard` | Org-wide summary |
| `ascend report stale` | Stale high-priority/urgent tickets (`--save`, `--all`) |
| `ascend report custom PROMPT` | Free-form AI-powered report |

#### Offline delivery evidence

```sh
ascend report-delivery --evidence ./delivery-evidence.json
```

The command emits JSON and does not sync or call a provider. The evidence
document has `schema: "ascend-delivery-evidence/1"`, `available_days` (a positive
number or null), and `changes`. Each change has `id`, `head` (a lowercase
40-character commit SHA), `outcome_id`, and `evidence`. An evidence entry has
`kind`, `head`, `state`, and an artifact `ref`.

Use the report to distinguish observed AI use, correctness, tests, diligence,
and AI verification questions. Evidence for another head does not count.
Verified outcomes are deduplicated by outcome ID; the rate is unknown when
available days are unknown. Use synthetic or scrubbed input: the report returns
accepted artifact references.

### Planning
| Command | Description |
|---------|-------------|
| `ascend plan cycle` | Current planning cycle |
| `ascend plan goal create TITLE` | Create goal/OKR |
| `ascend plan goal list` | List goals |
| `ascend plan goal update ID` | Update progress |
| `ascend plan pip create MEMBER` | Create PIP |
| `ascend plan pip show MEMBER` | PIP status |
| `ascend plan career MEMBER` | Career development plan |

### Coaching
| Command | Description |
|---------|-------------|
| `ascend coach analyze MEMBER` | Comprehensive AI analysis |
| `ascend coach risks` | Risk dashboard (algorithmic) |
| `ascend coach star MEMBER` | Record STAR assessment |
| `ascend coach suggest MEMBER` | AI coaching suggestions for next 1:1 |

### Schedules
| Command | Description |
|---------|-------------|
| `ascend schedule list` | List schedules |
| `ascend schedule add NAME CMD` | Add (`--daily`, `--weekdays`, `--weekly DAY`) |
| `ascend schedule remove NAME` | Remove schedule |
| `ascend schedule run NAME` | Run immediately |
| `ascend schedule enable NAME` | Enable |
| `ascend schedule disable NAME` | Disable |

### TUI
| Command | Description |
|---------|-------------|
| `ascend tui` | Launch interactive terminal interface |

All commands support `--json` for machine-readable output. Report and show commands support `--copy` to copy output to clipboard.

## Architecture

```
~/.ascend/
  config.yaml          # Configuration
  ascend.db            # SQLite database (WAL mode)
  history/audit.jsonl  # Operation audit log
  transcripts/         # Ingested transcript files
  schedules/           # launchd plists

src/ascend/
  cli.py               # Entry point, argument parsing
  config.py            # Pydantic config model
  db.py                # SQLite schema + connection
  audit.py             # JSONL audit log
  output.py            # Terminal formatting + clipboard
  transcript.py        # Transcript parser
  summarizer.py        # Claude AI integration
  scheduler.py         # Cron + launchd
  models/member.py     # Pydantic data models
  commands/            # Command handlers (roster, meeting, sync, report, plan, coach, schedule)
  integrations/        # GitHub, Linear, Slack fetchers + snapshot scoring
  tui/                 # Interactive terminal interface (Textual)
    app.py             # Main app, sidebar, command palette
    screens/           # Dashboard, Roster, Meetings, Reports, Coaching, Schedules
    widgets/           # MemberCard, MetricBar
    styles/app.tcss    # Styles
```

## Requirements

- Python >= 3.12
- macOS (for clipboard and launchd scheduling)
- Optional: Anthropic API key for AI features (summarization, coaching, custom reports)
- Optional: GitHub CLI (`gh`) for PR data
- Optional: Linear API key, Slack bot token for integrations

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Run specific test file
pytest tests/test_tui.py -v
```

## License

MIT License. See [LICENSE](LICENSE) for details.
