# Session Finder (`session-finder`)

Cross-directory session discovery, full-text search, directory activity overview, grounded natural-language search (`/session ask`), and smart resume/Herdr pane launching for `fast-agent`.

## Features

- **Interactive `/session` Browser**: Native Live sheet in fullscreen and scrollback, or an inline `prompt_toolkit` picker in the classic interface. Both use the same FTS5 index, Herdr pane detection, previews, and smart resume actions.
- **Directory Activity Overview (`/session dirs`)**: 16-color ANSI Rich summary cards with 14-day Unicode sparklines (`▁▂▃▄▅▆▇█`), git branches, session/turn totals, and interactive drill-down (`--browse`).
- **Grounded Natural-Language Search (`/session ask <question>`)**: Retrieves candidates from SQLite FTS5, reranks and explains them using an ephemeral tool-less LLM call (`use_history=False`, `tool_choice="none"`), and strictly validates every returned session ID against the local index. Pass `--fast` for 100% local FTS5 ranking with no LLM call.
- **Smart Launch & Cross-Directory Resume**:
  - Live Herdr session → focuses the existing live pane.
  - Same workspace home → prefills `/resume <id>` directly into the prompt.
  - Different workspace home in Herdr → opens a sibling Herdr pane in the target directory (automatically omitting `--home <cwd>/.fast-agent` so global plugins remain available).
  - Different workspace home in tmux → opens a new tmux window in the target directory.
  - Plain terminal → emits OSC 52 clipboard copy and prints the exact `cd ... && fast-agent go ... --resume ...` command.
- **Experimental Agent Plugin Tools (`schema_version: 3`)**: Declares `sessions_search`, `sessions_read`, and `sessions_open` for `fast-agent` hosts that support plugin tool loading (`PluginToolContext`); safely ignored on earlier `fast-agent` releases.
- **Incremental `post_user_turn` Indexing**: Automatically keeps the local index fresh after every user turn.

## Installation

Session Finder 0.5 requires fast-agent 0.10.86 or newer. It extends the built-in
`/session` command instead of adding a second shortcut. `/session` opens the
browser, `/session list` still prints recent sessions, and `/session help`
shows both search and management commands. Use `/session -- list` to search
for a word that would otherwise be a command.

Install from the `card-packs` registry:

```bash
fast-agent plugins add session-finder
```

Or enable it in `fast-agent.yaml`:

```yaml
plugins:
  enabled:
    - session-finder
```

### Herdr App picker

The optional native picker works from anywhere in Herdr App, including a plain
shell. It uses the same local index as `/session`; it does not run an LLM or
index your files. Run `/session` or `/session sweep` in fast-agent first if
the index hasn't been created yet.

With Herdr App 0.1.18 or newer on your PATH, run this in fast-agent on the
computer that runs the Herdr window:

```text
/session herdr-plugin
```

This validates and installs the bundled mod under Herdr's config directory
(`$HERDR_APP_HOME`, or `${XDG_CONFIG_HOME:-$HOME/.config}/herdr-app`). It
leaves any existing copy, keybindings, and layout alone. Running the command
on a remote core does not install the mod into the desktop viewing it.

Open **Session Finder** from the command palette, or run
`herdr-app do mod.open --name session-finder`. To give it a global shortcut,
add an unused key in the `global` section of your Herdr `keys.json`, for example
`"ctrl-shift-j": "mod.open:session-finder"`. No layout change is needed.

Use **↑/↓** to select, **Enter** for the primary action, **Ctrl+Enter** for a
background tab when available, or **Alt+T** to cycle All, Here, and Live. The
picker jumps to a live session or resumes a stopped one in a named tab in a
matching space on the selected machine. If there's no matching space, it
offers a new named space on that machine.

Rows show indexed **user turns** and **recorded tool calls**, or usage
tokens when the tool count is unknown. The preview shows all three when
available. `≥` means the index only kept the counts for the busiest tools, so
the true number may be higher. Usage tokens are not transcript size.

#### Browse another Herdr machine

The machine control defaults to the machine of the focused space. Use it or
**Alt+M** to switch between ready machines. The picker browses one machine at
a time, and **Here** only searches the focused folder when it
belongs to the selected machine. A remote machine must be registered with
Herdr and have a ready layout in Herdr App. Disconnected, loading or unknown
machines cannot be searched or used to resume sessions. The mod does not
register machines, open a separate SSH connection, or fall back to launching
locally.

Install Session Finder 0.4.0 or newer globally on each remote you want to browse,
with `python3` on its Herdr PATH. Run `/session` or `/session sweep` on that
machine if it doesn't have an index yet. Only your viewing machine needs the
Herdr mod. The remote bridge queries SQLite on the remote machine and returns
matching metadata and bounded snippets over the existing Herdr connection;
the index itself is not copied or synchronized.

For a source checkout or custom local fast-agent plugin directory, set
`bridgePath` in the copied mod's `settings.js` to an absolute path to
`finder_bridge.py`. For remotes the bridge is found under the remote machine's
`FAST_AGENT_HOME`, or its `~/.fast-agent` by default.
Keep using `/session` for grounded `ask`, resuming in the current fast-agent
prompt, and index maintenance.

## Slash Command Usage

```text
/session [query]                      Interactive session browser (or Markdown search in non-TUI)
/session all | here | live [query]    Open browser scoped to all, current home, or live panes
/session dirs [7d|30d|90d|all] [--browse] [--all] [--plain]
/session ask <question> [--fast]      Grounded natural-language session search
/session show <id> [--plain]          Show detailed summary card for one session
/session open <id> [--pane|--copy|--here]
/session sweep [paths...] [--all] [--dry-run] [--plain]
/session hide <dir> | unhide <dir>    Hide or restore noisy workspaces
/session status [--plain]             Show SQLite index diagnostics
/session herdr-plugin                 Install the bundled Herdr App mod locally
/session help                         Show command usage
```

### Search Facets

Type directly in the browser or pass inline tokens to `/session`:

- `@<dir>` or `dir:<dir>` — filter by workspace/repository name
- `model:<name>` — filter by model
- `since:7d`, `today`, `yesterday`, `this week`, `last month` — time windows
- `is:pinned`, `is:live`, `is:fork`, `is:workers`, `is:all` — status & kind filters

### Interactive Keybindings

In Live, `/session` opens inside the current display. Use `Tab` to switch
between All, Here, Live, and Dirs. Press `/` to search (including terms that
start with shortcut letters like `p` or `d`). `Enter` leaves search, then the
footer shows what `Enter` will do for the selected session. Use `?` or `F1`
to inspect a session on a narrow terminal, and `Shift+↑/↓` to scroll a split
preview. `Esc` backs out of menus, clears a filter, returns from a directory,
or closes the sheet without applying marks. In Dirs, use `h` in the list to
show hidden workspaces. When reviewing deletion, wait for the warning before
pressing `y`; typeahead and pasted confirmations are ignored. Hosts without native sheet support
use the classic browser, or text results when terminal handoff is unavailable.

| Key | Action |
| --- | --- |
| `/` or `Ctrl+F` | Focus live FTS5 & facet search (`Enter` or `↓` returns to list keeping filter) |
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

Optional settings under `plugins.config.session-finder` in `fast-agent.config.yaml`:

```yaml
plugins:
  config:
    session-finder:
      data_dir: ~/.fast-agent/session-finder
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
python3 ~/.fast-agent/plugins/session-finder/session_finder.py
python3 ~/.fast-agent/plugins/session-finder/session_finder.py dirs 30d
python3 ~/.fast-agent/plugins/session-finder/session_finder.py sweep ~/source
```

## Privacy & Storage

- All indexing, browsing, FTS5 search, `/session dirs`, `/session show`, and `/session ask --fast` run strictly locally against `~/.fast-agent/session-finder/finder.sqlite3` (SQLite WAL mode).
- Running `/session ask <question>` (without `--fast`) sends bounded metadata/snippet summaries of the top candidate sessions to your active LLM provider for reranking (in an ephemeral, tool-less call with candidates fenced as untrusted data).
- The data directory is created with `0700` permissions and the SQLite database file with `0600` permissions.
- Pruned sessions retain searchable metadata tombstones marked `⊘ pruned`.
