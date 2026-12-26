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
| `ascend sync` | Run all integrations + snapshots |
| `ascend sync github` | Fetch GitHub commits and PRs |
| `ascend sync linear` | Fetch Linear issues |
| `ascend sync slack` | Fetch Slack channel activity |
| `ascend sync snapshot` | Take performance snapshots |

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

## Engineering-day PR throughput

Run `ascend report-analysis --refresh --throughput-config scope.json --days 30 --timezone UTC --threshold 2 --json`
to fetch authored PRs through the authenticated GitHub CLI. Configure `repositories` as an array of
allowed owner/repository names, `identities` as a roster-login to alias-array mapping, and
`calendars` as a roster-login to dated calendar mapping. The configured GitHub organization
bounds the live allowlist. A calendar supplies employed_from, optional inclusive employed_until,
inclusive covered_from and covered_until, and arrays pto_dates and holiday_dates.

Each refresh reads the full window of completed local dates. Use `--as-of` with an offset-aware
timestamp to select the reporting boundary. To replay cumulative evidence, supply
`--event-source FILE` containing both arrays:

```json
{
  "events": [{"id":"pr-1","author":"fixture-primary","repository":"fixture-scope/example",
              "created_at":"2025-03-07T15:00:00Z","title":"Handle empty input","changed_files":["src/reader.py"]}],
  "coverage": [{"login":"fixture-primary","repository":"fixture-scope/example","status":"complete",
                "from":"2025-03-07T00:00:00Z","until":"2025-03-08T00:00:00Z","fetched_at":"2025-03-08T01:00:00Z"}]
}
```

Include every relevant event and receipt for every alias and repository on each invocation.
Receipt starts are inclusive and ends exclusive. A newer timestamped complete receipt spanning
the window can supersede an older failure. Coverage gaps and rate-limit errors suppress rates.
Refresh evidence is ephemeral. The report retains its usual audit log.
Changed-file lists that hit the collection limit are classified as ambiguous. This refresh
only updates the new PR evidence; existing snapshot, Linear, and Slack metrics retain their own
sync behavior. Run independent CLI checks with `PYTHONPATH=src python -m pytest tests/test_throughput_acceptance.py`.

## License


MIT License. See [LICENSE](LICENSE) for details.

### Work evidence outside throughput
`report-analysis --work-evidence FILE` reads explicit private receipts. Nothing
is read unless the flag is given. This is not a throughput numerator, score,
or evidence of work not in the file.

Receipts may link only inside the workspaces named in `~/.ascend/config.yaml`:
`github_org` (GitHub), `linear_workspace` (`https://linear.app/<workspace>/...`)
and `slack_workspace` (`https://<workspace>.slack.com/archives/...`). Paths are
compared segment by segment; a link to another organization, a look-alike name,
`..`, a query string, a port or plain `http` makes the file invalid. With none
of the three configured the status is `unconfigured`.

The envelope is `{"schema":"ascend-work-evidence/1","items":[...]}`. A receipt
has a stable `id`, the roster GitHub handle as `member`, a timezone-aware
`at`, a short `summary`, explicit `status`, and `sources` (objects with
`kind` and `url`). Consolidate related artifacts under one work receipt.
`merged` and `deployed` need a GitHub source; `verified` needs a non-Slack
source; a Slack-only claim is `self_reported`. Keep merge, deployment,
unfinished work, and reported operational findings distinct. Keep receipts
owner-readable and outside Git.

The window is the same as throughput's: the `--days` completed calendar days
in `--timezone` before `--as-of` (which needs a UTC offset); the partial
current day is excluded. Receipts for handles not in the selected roster are
listed in `work_evidence_unmatched_members` and in the text report, not
dropped. `work_evidence_status` is `not_requested`, `unconfigured`,
`unavailable`, `invalid` or `loaded`; anything but `loaded` does not mean
zero work.
