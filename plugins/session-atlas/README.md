# Session Atlas (`session-atlas`)

Cross-directory session discovery, full-text search, directory activity overview, grounded natural-language search (`/sessions ask`), and smart resume/Herdr pane launching for `fast-agent`.

## Features

- **Interactive `/sessions` Browser**: Inline `prompt_toolkit` picker with responsive wide/narrow split layout, instant FTS5 full-text search, live Herdr terminal detection, day-grouped recency browsing, and rich session previews.
- **Directory Activity Overview (`/sessions dirs`)**: 16-color ANSI Rich summary cards with 14-day Unicode sparklines (`▁▂▃▄▅▆▇█`), git branches, session/turn totals, and interactive drill-down (`--browse`).
- **Grounded Natural-Language Search (`/sessions ask <question>`)**: Retrieves candidates from SQLite FTS5, reranks and explains them using an ephemeral tool-less LLM call (`use_history=False`, `tool_choice="none"`), and strictly validates every returned session ID against the local index. Pass `--fast` for 100% local FTS5 ranking with no LLM call.
- **Smart Launch & Cross-Directory Resume**:
  - Live Herdr session → focuses the existing live pane.
  - Same workspace home → prefills `/resume <id>` directly into the prompt.
  - Different workspace home in Herdr → opens a sibling Herdr pane in the target directory (automatically omitting `--home <cwd>/.fast-agent` so global plugins remain available).
  - Different workspace home in tmux → opens a new tmux window in the target directory.
  - Plain terminal → emits OSC 52 clipboard copy and prints the exact `cd ... && fast-agent go ... --resume ...` command.
- **Experimental Agent Plugin Tools (`schema_version: 3`)**: Declares `sessions_search`, `sessions_read`, and `sessions_open` for `fast-agent` hosts that support plugin tool loading (`PluginToolContext`); safely ignored on earlier `fast-agent` releases.
- **Incremental `post_user_turn` Indexing**: Automatically keeps the local index fresh after every user turn.

## Installation

Install from the `card-packs` registry:

```bash
fast-agent plugins add session-atlas
```

Or enable it in `fast-agent.yaml`:

```yaml
plugins:
  enabled:
    - session-atlas
```

## Slash Command Usage

```text
/sessions [query]                      Interactive session browser (or Markdown search in non-TUI)
/sessions all | here | live [query]    Open browser scoped to all, current home, or live panes
/sessions dirs [7d|30d|90d|all] [--browse] [--all] [--plain]
/sessions ask <question> [--fast]      Grounded natural-language session search
/sessions show <id> [--plain]          Show detailed summary card for one session
/sessions open <id> [--pane|--copy|--here]
/sessions sweep [paths...] [--all] [--dry-run] [--plain]
/sessions hide <dir> | unhide <dir>    Hide or restore noisy workspaces
/sessions status [--plain]             Show SQLite index diagnostics
/sessions help                         Show command usage
```

### Search Facets

Type directly in the browser or pass inline tokens to `/sessions`:

- `@<dir>` or `dir:<dir>` — filter by workspace/repository name
- `model:<name>` — filter by model
- `since:7d`, `today`, `yesterday`, `this week`, `last month` — time windows
- `is:pinned`, `is:live`, `is:fork`, `is:workers`, `is:all` — status & kind filters

### Interactive Keybindings

| Key | Action |
| --- | --- |
| `/` or `Ctrl+F` | Focus live FTS5 & facet search (`Enter`, `↓`, or `Esc` returns to list keeping filter) |
| `d` | Mark or unmark highlighted session for delete/prune (highlighted in red with `✗`) |
| `x` / `D` / `Delete` | Open delete/prune confirmation for marked sessions (`y` confirms; `n`/`Enter`/`Esc` cancels) |
| `p` | Toggle pin (`★`) immediately on highlighted session (persists to `session.json` + index) |
| `Backspace` / `Ctrl+U` | Delete char (or pop directory drill-down) / clear query |
| `↑` / `↓` / `PgUp` / `PgDn` / `Home` / `End` | Navigate list or action menu |
| `Tab` / `Shift+Tab` / `←` / `→` | Cycle scopes: `all` → `here` → `live` → `dirs` |
| `Enter` | Run primary smart action (or drill into directory in `dirs` scope) |
| `Ctrl+O` | Open inline action menu (focus, resume here, Herdr pane, tmux, copy, summary, insert ref) |
| `Ctrl+Y` | Copy & print shell resume command immediately |
| `Ctrl+W` | Delete previous word in search query (in search mode) |
| `Ctrl+T` | Toggle showing child/worker sessions |
| `Ctrl+S` | Toggle relevance vs. recency sort |
| `Ctrl+X` | Hide/unhide highlighted directory (in `dirs` scope) |
| `Ctrl+H` | Toggle showing hidden directories (in `dirs` scope on empty query) |
| `Esc` / `Ctrl+C` | Close menu / cancel confirm / exit search / close browser without deleting marked sessions |

## Configuration

Optional settings under `plugins.config.session-atlas` in `fast-agent.config.yaml`:

```yaml
plugins:
  config:
    session-atlas:
      data_dir: ~/.fast-agent/session-atlas
      sweep_roots:
        - ~/source
        - ~/reference
        - ~/.fast-agent
      max_depth: 6
      exclude_globs:
        - "*/archive/*"
      enter_mode: auto          # auto | prefill | pane | copy
      direction: auto           # auto | right | down (Herdr split direction)
      launch_prefix: "fast-agent go"
      startup_timeout_ms: 3000
      allow_agent_pane_launch: false  # opt-in to allow sessions_open tool to spawn panes
```

## Standalone CLI

You can also browse or query your index directly from a shell:

```sh
python3 ~/.fast-agent/plugins/session-atlas/session_atlas.py
python3 ~/.fast-agent/plugins/session-atlas/session_atlas.py dirs 30d
python3 ~/.fast-agent/plugins/session-atlas/session_atlas.py sweep ~/source
```

## Privacy & Storage

- All indexing, browsing, FTS5 search, `/sessions dirs`, `/sessions show`, and `/sessions ask --fast` run strictly locally against `~/.fast-agent/session-atlas/atlas.sqlite3` (SQLite WAL mode).
- Running `/sessions ask <question>` (without `--fast`) sends bounded metadata/snippet summaries of the top candidate sessions to your active LLM provider for reranking (in an ephemeral, tool-less call with candidates fenced as untrusted data).
- The data directory is created with `0700` permissions and the SQLite database file with `0600` permissions.
- Pruned sessions retain searchable metadata tombstones marked `⊘ pruned`.
