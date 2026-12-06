# Changelog

All notable changes to the combiner are documented here. The version moves in
lockstep with the rest of the repo (`scripts/bump-version.sh`); releases are
tagged `vX.Y.Z`.

## [0.28.1] — 2026-12-06

The stable release of the 0.28.1-dev series; each dev entry below has the
detail. Upgrading from 0.28.0, the changes to know:

- **Sampling policy**: top-level `"sampling"` in `servers.json` (`"yes"` /
  `"ask"` (default) / `"no"`, plus `"context"`, default off) decides whether
  upstreams may ask a chat's client to run its model. A `"no"` is refused at the
  combiner; context is cut to `"none"` unless allowed.
- **Project files** (`.mcp-combiner.json`, walked up from the chat's folder)
  narrow servers and sampling per chat, applied by every client: Pi and Neovim
  in-process, Claude Code and OpenCode through `mcp-combiner project apply`.
  `.mcp-companion.json` is retired but still read.
- **Global collection and server switches, and chats' collection choices,
  survive a reload and a restart** unless the file changes that collection or
  server.
- **2026-07-28 fixes**: questions during held calls are matched to their own
  call; a cancel cancels the held upstream call; `"clientProtocol":
  "stateless"` no longer locks out the widget host and the control CLI; a
  shared handshake upstream that can't be routed says to set `"isolate": true`.
- `/status` refreshes in place instead of reloading every 20 s.

### Fixed

- `/status` no longer reloads the whole page every 20 s: it refreshes the server
  list in place (`/status?fragment=1`, same access rules), only while the tab is
  visible, and stops with a note if the combiner can't be reached. A tab left
  open used to grow the browser's memory.

## [0.28.1-dev.6] — 2026-12-06

No combiner changes; lockstep release with the Pi extension.

## [0.28.1-dev.5] — 2026-12-06

### Changed

- When the sampling policy cuts a request's `includeContext` to `"none"`, the
  combiner logs it and, on the handshake revision, tags the request (`_meta`
  `com.georgeharker.mcp-combiner/contextCut`) so the client can say so.

## [0.28.1-dev.4] — 2026-12-06

### Changed

- Global collection and server switches (`combiner__enable_collection`,
  `combiner__enable_server` and their disable forms, `mcp-combiner collection
  enable`) and chats' own collection choices now survive a config reload and a
  `mcp-combiner restart`. They are dropped, and the file followed again, only
  when the file changes that collection's `enabled` or that server's
  `disabled`. They used to be lost on every reload and restart.

### Fixed

- A shared handshake upstream (no `isolate`) asking a question while calls from
  several chats are in flight now fails with an error saying to set
  `"isolate": true` on that server, instead of a bare refusal. A call whose own
  question is still out to its client no longer counts as a candidate, so a
  question abandoned by a 2026 client doesn't block every other chat on that
  server until it expires (a workaround; `isolate` is the fix).

## [0.28.1-dev.3] — 2026-12-06

### Added

- Mock server: `mock__sample` (and the 2026 `mock__ask_sample_guard`) take
  `prompt`, `include_context`, `system_prompt` and `max_tokens`, so the
  sampling policy's `context` setting can be tested live.

## [0.28.1-dev.2] — 2026-12-05

### Added

- **Sampling policy** (top-level `"sampling"` in `servers.json`): whether upstreams
  may ask a chat's client to run its model, `"yes"` / `"ask"` (default) / `"no"`,
  and whether `includeContext` may reach the client (`"context"`, default false).
  A `"no"` is refused at the combiner before the client is asked, in both protocol
  directions; context is cut to `"none"` unless allowed.
- **Project files**: clients walk up from a chat's folder for `.mcp-combiner.json`
  (or the names `"projectFiles"` lists), merge them outermost first, and apply the
  result to that chat: servers off (`servers.<name>.disabled`, adding up across
  files), an allow list (`onlyServers`, replacing an inherited one), and the
  project's sampling setting, which can only narrow the combiner's. Per-client
  overrides under `"clients"`. Applied by the Pi extension and the Neovim plugin
  in-process, and by the Claude Code hook and the OpenCode plugin through the new
  `mcp-combiner project show|apply`. Schema:
  `docs/schemas/mcp-combiner.project.schema.json`.
- `GET /sessions/project-config` publishes the project file names and the root
  sampling policy; the per-chat filter call takes and returns `"sampling"`.
- Questions and sampling requests forwarded live to a handshake client carry
  `_meta` `com.georgeharker.mcp-combiner/server`, naming the upstream that asked.

### Changed

- **`.mcp-companion.json` is retired** in favour of `.mcp-combiner.json`. It is
  still read (old keys `allowed_servers` / `disabled_servers` / `adapters`), with
  a notice per file; rename it and convert the keys (`onlyServers`,
  `servers.<name>.disabled`, `clients`).
- Neovim: project files now layer (every file up the tree, not just the nearest),
  and saving or the `:MCPStatus` `p` toggle edits the nearest file only, keeping its
  other keys.
- An allow list hides the virtual `neovim` server unless it lists it (0.28.1-dev.1).
  Allow lists the Neovim plugin sends keep it automatically, unless the project
  disables `"neovim"`.
- Neovim: a legacy `.mcp-companion.json` with both `allowed_servers` and
  `disabled_servers` applies the allow list minus the disables (it was rejected
  whole), as the other readers do.
- `"clientProtocol": "stateless"` also says how to keep every client on the
  handshake: set `"stateful"` here rather than per client. Changing it needs a
  restart; a reload reports it.

### Fixed

- 2026-07-28: an upstream question during a held tool call is matched to its own
  call, not just (chat token, request id), so two tokenless chats (or a reconnected
  client) reusing a request id can't receive each other's question; a client's
  cancel now cancels the held upstream call.
- `"clientProtocol": "stateless"` no longer locks out the combiner's own widget
  host and `mcp-combiner` control commands.
- The session -> chat map stays bounded under 2026 traffic (one id per request)
  without dropping idle handshake chats.
- The per-chat filter route validates every field before writing anything; a bad
  field is a 400 that changes nothing.
- A reload that only changes collections is applied (it was dropped), as are
  `"sampling"` and `"projectFiles"`; a handover keeps each chat's sampling.
- Neovim: saving to a legacy `.mcp-companion.json` keeps its other keys
  (`auto_approve`, `tool_system_prompts`, `adapters`), and a save never overwrites
  a file it can't parse.
- Claude Code: the SessionStart hook applies project files to the chat's real
  token (`cc-<session id>`, or `MCP_COMBINER_CC_TOKEN`).
- OpenCode: `manage: false` applies project files too.

## [0.28.1-dev.1] — 2026-12-05

### Fixed

- **Restarting a stdio server ends its old process.** `combiner__restart_server`,
  a remount or a reload left the previous process running beside the new one
  (three todoist processes after three restarts): the stdio transport kept its
  process alive after the client closed. It no longer does.
- **An OAuth server that was down when the combiner started recovers when it
  comes up.** Before, it stayed disconnected until the combiner restarted (and
  each start logged "The current task is not holding this lock"): the SDK's
  OAuth provider was left locked by the failed connect (python-sdk#2847). The
  combiner now checks an OAuth server answers before starting sign-in.
- **The "state was reset" note follows a tool's result** instead of preceding
  it, so a result whose first block is JSON still starts with the JSON.
- **An allow-list chat filter (`allowed_servers`) hides the `neovim_*` tools**
  unless it lists `"neovim"`, and `disabled_servers: ["neovim"]` is accepted.
  Before, the editor tools showed in every allow-listed chat.
- **The `server/discover` probe of an `auto` upstream is bounded as a whole**,
  so a server that keeps a response open (trickling keep-alives) can't hold
  its mount; it falls back to the handshake.

### Tests

- Every test combiner writes a log, and a failing end-to-end test's report
  includes its last 60 lines (CI keeps no files).
- New coverage: a reload remounting a sharedserver-backed entry; an OAuth
  server down at startup; the old stdio process exiting on restart; discover
  probes that never finish. The fetch-owner cancel test waits on a signal
  instead of counting yields.

## [0.28.0] — 2026-12-05

The stable release of the 0.27.2-dev series; each dev entry below has the
detail. Upgrading from 0.27.x, the changes to know:

- **The combiner offers MCP 2026-07-28 to its clients by default**
  (`"clientProtocol": "auto"`), alongside the `initialize` handshake. Clients
  that prefer 2026 (Claude Code, the Pi extension) get it; handshake-only
  clients (the Neovim plugin, OpenCode) are unaffected. Clients and upstreams
  on different revisions are bridged both ways: tool calls, mid-call
  questions, widgets and per-session state.
- **Protocol settings are named by behaviour**: `auto` (both), `stateful` (the
  handshake only), `stateless` (2026-07-28 only; `"2026-07-28"` is accepted
  too), for a server's `protocol` and for `clientProtocol` /
  `MCP_COMBINER_CLIENT_PROTOCOL`. A server's 0.27 values `legacy` and `2026`
  are still read, with a warning.

### Added

- `"clientProtocol"` in the config and `MCP_COMBINER_CLIENT_PROTOCOL`.
  `"stateless"` offers only 2026-07-28 and refuses `initialize`.

### Fixed

- **Widgets**: no longer stuck on their loading spinner (the host page's own
  `tool-input` arrived after the result and reset the widget); a second
  widget in the same chat no longer shows "Connection lost"; a held call's
  widget receives the call's own arguments; widget messages sent as
  `{type, method, params}` are recorded with their details.
- A 2026-07-28 chat is logged once, by its token, rather than on every
  request. Slow listings are reported only once the combiner has settled.
- The mock's test widget completes the MCP-apps handshake
  (`ui/notifications/initialized`).
- CI: the cancellation audit test opens its per-chat upstream before timing
  out a call (it failed on the slower CI runner since late November).

## [0.27.2-dev.10] — 2026-12-05

### Fixed

- **The mock's test widget loads in a browser.** It finished its startup with
  `notifications/initialized` instead of the MCP-apps
  `ui/notifications/initialized`, so the widget page stayed on
  "Loading UI..." and never received its data.

## [0.27.2-dev.9] — 2026-12-05

### Fixed

- **A second widget in the same chat works.** The widget page's event stream
  and its calls (Done, widget tool calls) looked up "the chat's only widget
  session", so once a chat had opened two different widgets the second page
  got refused: it showed "Connection lost" and Done did nothing. Each page now
  finds its session by its own token.

## [0.27.2-dev.8] — 2026-12-05

### Fixed

- **Widgets no longer get stuck on their loading spinner.** The host page sent
  its own `tool-input` after the queued tool result whenever the widget booted
  after the result had arrived (common for large widgets and over the
  tailnet). Widgets reset to loading on `tool-input`, so the rendered data was
  wiped (the Todoist task list spun forever). The page's input now goes first,
  and only when the stream hasn't queued one.
- A held call's widget now receives the call's own arguments as its
  `tool-input`, instead of `{}`.

## [0.27.2-dev.7] — 2026-12-05

### Changed

- **Protocol settings are named by behaviour**: `auto` (both revisions),
  `stateful` (the `initialize` handshake only), `stateless` (2026-07-28 only;
  `2026-07-28` is accepted too). This applies to a server's `protocol` and to
  the top-level `clientProtocol` / `MCP_COMBINER_CLIENT_PROTOCOL`. A server's
  0.27 values `legacy` and `2026` are still read, with a warning;
  `clientProtocol: "handshake"` (dev builds only) is gone.
- The startup log says `stateful (handshake)` or `stateless (2026-07-28)` for
  each upstream.

### Added

- **`clientProtocol: "stateless"`** offers only 2026-07-28: the combiner refuses
  `initialize`, so handshake-only clients (the Neovim plugin, OpenCode) can't
  connect.

## [0.27.2-dev.6] — 2026-12-05

No combiner changes. The Pi extension falls back to the handshake when a
2026-07-28 connect fails; see its changelog.

## [0.27.2-dev.5] — 2026-12-05

### Changed

- **The combiner offers MCP 2026-07-28 by default.** `clientProtocol` now
  defaults to `"auto"`: clients that prefer 2026 (Claude Code, the Pi
  extension) get it; `"clientProtocol": "handshake"` (or
  `MCP_COMBINER_CLIENT_PROTOCOL=handshake`) offers only the handshake.
- **Slow listings are reported only once the combiner has settled** (2 minutes
  after start): at startup every server lists at once and briefly looks slow.
  A large catalog is still reported straight away.

## [0.27.2-dev.4] — 2026-12-05

No combiner changes. The Pi extension opens widgets again; see its changelog.

## [0.27.2-dev.3] — 2026-12-05

### Fixed

- **A 2026-07-28 chat is logged once**, by its token, instead of a "New MCP
  session" and "Token not yet mapped" line on every request (each stateless
  request is its own short-lived session).
- **Widgets open on a 2026 Pi chat** (Pi extension; see its changelog).

## [0.27.2-dev.2] — 2026-12-05

### Changed

- **`"offer2026": true` is now `"clientProtocol": "auto"`** (renamed before
  any stable release; `offer2026` was only in 0.27.2-dev.1). The values match
  the per-server `protocol` field's style: `"handshake"` (default) or
  `"auto"`.
- **`MCP_COMBINER_CLIENT_PROTOCOL=handshake|auto`** replaces
  `MCP_COMBINER_OFFER_2026`, which is removed: set
  `MCP_COMBINER_CLIENT_PROTOCOL=auto` (or `"clientProtocol": "auto"` in the
  config) instead. It overrides the config either way.

## [0.27.2-dev.1] — 2026-12-04

### Added

- **`"clientProtocol"` in the config** chooses what the combiner offers its
  clients: `"handshake"` (default) or `"auto"` (the 2026-07-28 revision too;
  each client picks). `MCP_COMBINER_OFFER_2026=1` also means `"auto"`.
- **The Pi extension can speak 2026-07-28 to the combiner** (opt-in; see
  `plugins/pi/CHANGELOG.md`).

## [0.27.1] — 2026-12-04

No combiner changes. The Pi extension moves to `@earendil-works/pi-mcp` 1.8.0
(Pi 1.8); see `plugins/pi/CHANGELOG.md`.

## [0.27.0] — 2026-11-30

The stable release of the 0.27.0-dev series; each dev entry below has the
detail. Upgrading from 0.26.x, the behaviour changes to know:

- **Handshake-era HTTP/SSE upstreams get one upstream session per chat by
  default**, so a stateful server sees each chat separately and its mid-call
  questions, progress and logs reach the right chat. `"isolate": false` opts a
  server out. Stdio upstreams stay shared by default (`"isolate": true` opts
  in); 2026-revision upstreams are never isolated.
- **A server that's off for a chat hides its resources and prompts too**, not
  only its tools.

### Added

- **Skills**: servers publish them (svg-mcp's `svg-authoring`, cribsheet's
  `crib-memory`); the combiner serves them per chat as `skill://` resources
  and as `skills/list` for 2026 clients. Pi loads them live as servers come up
  (`/skill:<name>`, `/mcp-combiner skills`); Claude Code and OpenCode install
  them at session start. `mcp-combiner skills list|status|sync`;
  `mcp-combiner status` names each server's skill.
- `combiner__server_instructions(server)`: an upstream's own instructions,
  on demand.
- `resourceFilter` takes an exclude list; clients can ask `resources/list` for
  one URI prefix (`_meta` `com.georgeharker.mcp-combiner/uriPrefix`).
- Upstreams' completions, roots changes and resource subscriptions are
  forwarded to the chat's own upstream.

### Changed

- **Built on fastmcp 4.2.6**, with the combiner building its own upstream
  clients behind fastmcp's public proxy (`docs/designs/upstream-clients-option-b.md`).
- **Plugins never block session start on finding the combiner**: PATH
  (`mcp-combiner` at least the plugin's version) is used directly, otherwise a
  launcher fetches the pinned release, or the latest with a warning.

### Fixed

- **A server with a very large catalog no longer starves the combiner** (#23):
  listings are shared and kept until the server announces a change, large
  stdio replies are read in linear time, and shutdown has a hard deadline.
- The Claude Code session-start hook always exits 0.

## [0.27.0-dev.9] — 2026-11-30

### Fixed

- **Large replies from stdio upstreams are read in linear time** (#23). The
  MCP SDK's stdio reader re-copies the whole partial line for every chunk, so
  one large message (a ~8 MB `resources/list`) cost seconds of event-loop time
  and grew with the square of its size: 3.2 s for 32 MB, against 0.1 s now.
  The combiner carries the SDK's `stdio_client` with only that loop replaced,
  until the SDK fixes it (modelcontextprotocol/python-sdk#3699). A test fails
  if the SDK's `stdio_client` changes or fastmcp stops using it, so the copy
  can't silently drift.

### Added

- **`resourceFilter` takes an exclude list**: `{"exclude": [...]}` lists all
  of a server's resources except the matches. A plain list (or
  `{"include": [...]}`) still lists only the matches; giving both is an error.
- **Clients can ask `resources/list` for one URI prefix**:
  `_meta: {"com.georgeharker.mcp-combiner/uriPrefix": ["skill://"]}` returns only matching
  entries, filtered before anything is sent. `mcp-combiner skills …` and the
  Pi extension use it, so finding skills or widgets no longer pulls every
  server's whole catalog. Other clients get the full list as before.

## [0.27.0-dev.8] — 2026-11-30

### Fixed

- **A server with a very large catalog no longer starves the combiner**
  (#23). An upstream serving ~20k resources (~8 MB in one `resources/list`
  answer) pinned a core and made every server's listings time out: each
  chat's listing, each Pi re-sync and each retry after a timed-out listing
  re-read the whole catalog, and the SDK's stdio reader is quadratic on one
  long line. Now each server's listings are shared:
  - one fetch per server at a time; concurrent callers wait on it, and a
    caller's 15 s deadline no longer cancels the fetch others are waiting on;
  - the last good resource, template and prompt listing is kept and served
    until the server announces a change (`list_changed`) or reconnects. Then
    it's refreshed once, and callers that arrive during the refresh wait for
    it (or get the previous listing if it fails or is slow);
  - servers that don't declare `listChanged` are refreshed in the background
    when their listing is over 30 minutes old;
  - tools keep their existing cache; their listing is only shared.
  A listing slower than 2 s or larger than 5000 items is logged once per
  server, naming it.
- **Shutdown can't hang any more.** A SIGTERM or SIGINT starts a 10 s
  deadline (`MCP_COMBINER_SHUTDOWN_DEADLINE`); if the process is still alive
  then (a busy event loop, or a teardown step that never returns), it runs the
  sharedserver cleanup and exits, releasing its port. Before, such a process
  kept the port, and every new start failed with "address already in use".
- **A port already in use names the process holding it** ("… is already in
  use by PID N").

### Changed (Pi extension)

- Concurrent and forced `resources/list` calls share one request until the
  list changes, so a re-sync's resource and skills passes cost one listing.

## [0.27.0-dev.7] — 2026-11-29

### Fixed (Claude Code plugin)

- **The SessionStart hook always exits 0.** It emits its instructions from
  an EXIT trap, which passed on the status of whatever ended the script; an
  unexpected abort (an unbound variable under `set -u`) exited non-zero, and
  Claude Code documents SessionStart hook JSON as processed on exit 0 only.
  The hook now exits 0 with exactly one JSON object, and an abort shows in its
  `systemMessage` ("session-start aborted (exit N)"). Same fix as svg-mcp's
  and cribsheet's hooks.

### Changed (plugins)

- **All three plugins find the combiner the same way as svg-mcp's and
  cribsheet's**: an explicit override first (a configured command, then a
  dev checkout), then `mcp-combiner` on PATH only if its version is at least
  the plugin's pinned version (the dotted-numeric prefix, so
  `0.27.0-dev.7` counts as `0.27.0`; never below the 0.8.0 floor), then the
  pinned release via uvx. Before, any PATH install from 0.8.0 up won, and a
  dev checkout only came after PATH. The background `skills sync` follows the
  same rule: a too-old `mcp-combiner` on PATH is skipped.
- **OpenCode re-checks the combiner's MCP status** every 5 s for up to 30 s
  while it's absent, pending or failed, and reports only then. A single check
  at 5 s reported a cold start (uvx fetching the combiner) as failed.

## [0.27.0-dev.6] — 2026-11-29

### Added

- **`skills sync|status|list` warn when a target is the shared
  `~/.agents/skills`**: when, say, Claude Code's skills directory is a symlink
  to it, or the directory already holds the combiner's skills. Pi reads that
  directory too. Two targets that resolve to the same directory are synced
  once. Plain separate directories stay silent.

### Fixed (Pi extension)

- It no longer deletes combiner-installed skills from `~/.agents/skills`,
  which removed Claude Code's copies when that directory was shared; see
  `plugins/pi/CHANGELOG.md`.

## [0.27.0-dev.5] — 2026-11-29

No combiner changes. The Pi extension moves to `@earendil-works/pi-mcp` 1.7.0;
see `plugins/pi/CHANGELOG.md`.

## [0.27.0-dev.4] — 2026-11-29

### Added

- **`mcp-combiner skills list`** lists the skills the combiner serves (server,
  name, description, number of files) and, for each target, whether the skill
  is installed and by whom: current or out of date (installed by the
  combiner), a server's own standalone copy, yours (no marker), or not
  installed. `--json` for scripts.
- **`mcp-combiner status`** names each server's skill on its line, and its
  `--json` output gains `skills` (server → skill names).
- **`skills sync --target opencode`**: OpenCode's own skills directory
  (`$XDG_CONFIG_HOME/opencode/skills`, else `~/.config/opencode/skills`).

### Changed

- **`skills sync --target all` is now `claude` + `opencode`.** `agents`
  (`~/.agents/skills`) is no longer in it, and the OpenCode plugin syncs to
  `opencode` instead: Pi reads `~/.agents/skills` too, and now loads the
  combiner's skills live, so a copy there would shadow them. `--target agents`
  still works when asked for.

## [0.27.0-dev.3] — 2026-11-28

### Fixed

- **`skills sync` takes over a server's standalone copy of its skill even when
  your config names the server differently.** A server's own installer marks
  the copy with the server's own name (e.g. `svg-mcp`); the combiner compared
  it with the config entry's name (e.g. `svg`) and skipped the copy. The
  combiner now records the name each server reports for itself when it
  connects, shows it per server in `/health` as `server_info_name`, and
  accepts either name. Found by svg-mcp's review.
- **`skills/list` / `skills/get`** (2026 clients):
  - skills are read in parallel, and `skills/get` reads only the skill asked
    for instead of listing every server's resources;
  - a skill whose `SKILL.md` `name` doesn't match its URI is left out;
  - a skill that is listed but can't be read or parsed is reported as such
    by `skills/get` (internal error, with the reason) instead of "Unknown
    skill URI", and logged once rather than on every list.

### Known limitations

- A resource whose URI has no `scheme://` (e.g. `urn:x`) can't be traced to
  its server, so it stays visible in a chat where that server is off.

## [0.27.0-dev.2] — 2026-11-28

### Added

- **`skills/list` and `skills/get` for 2026-revision clients** (SEP-2640),
  built from the calling chat's own view of the `skill://` resources, so a
  chat lists only the skills of servers it can see. Each entry's files and
  digests come from the skill's `_manifest`, its name and description from
  `SKILL.md`. Works whatever revision the upstream speaks. Built on fastmcp's
  public extension API; fastmcp's own skills extension isn't used because its
  handlers bypass the combiner's middleware.

### Fixed

- **A server that's off for a chat hides its resources, resource templates
  and prompts too**, and reading one or getting a prompt is refused with the
  same message as its tools. Before, per-chat disables and collections that
  are off only hid tools. `skill://` resources follow the same rule.

## [0.27.0-dev.1] — 2026-11-28

### Added

- **Skills.** `mcp-combiner skills sync|status --target claude|agents|all`
  installs the skill of every enabled server into Claude Code's skills dir
  (`$CLAUDE_CONFIG_DIR/skills`, else `~/.claude/skills`) or `~/.agents/skills`
  (Pi, OpenCode). Servers publish one skill with fastmcp's
  `SkillsDirectoryProvider`; behind the combiner it is
  `skill://<server>/<name>/SKILL.md`, `…/_manifest` and its files. Every file
  is checked against the manifest's sha256 and size. Each installed skill gets
  an `.installed-by` marker: the combiner updates its own copies, replaces a
  server's standalone copy of the same skill, removes skills of servers that
  are gone or disabled (not ones that are merely down), and never touches
  skills without a marker. The convention is in
  `docs/designs/skills-distribution.md`. The plugins run it at session start.
- **A shared HTTP client routes a mid-call question to the chat that made the
  call.** A handshake upstream asks on the call's own response stream; the
  combiner tags that stream with the call, so two chats calling one shared
  (`isolate: false`) HTTP server at once each get their own question. The
  tag never reaches the upstream or the chat.
- **Progress reaches the right chat on every transport**, including shared
  stdio: it is bound to the call it belongs to.

- **`combiner__server_instructions(server)`** returns an upstream server's own
  instructions: the guidance it sends MCP clients at `initialize`, or in
  `server/discover` on the 2026 revision. They're captured as each upstream
  session connects (stdio, HTTP, isolated, either revision) and served only
  for servers the calling chat can see. The combiner still doesn't merge them
  into its own instructions: those are sent once at connect, before upstreams
  are up, and every server's guidance in every chat would be large. Its own
  instructions, and the plugins' `instructions.txt`, now point at the tool.

### Changed

- **fastmcp 4.2.6.** The combiner now builds its own upstream clients (plain
  `fastmcp.Client`s with their handlers passed at construction) behind
  fastmcp's public `ProxyProvider`, instead of steering fastmcp's
  `ProxyClient` through private hooks. Design and the private APIs still
  used: `docs/designs/upstream-clients-option-b.md`.
- **Handshake HTTP upstreams get one upstream session per chat by default**
  (one server process, a session per chat), so their mid-call questions,
  logs and progress go to the right chat. `isolate: false` opts a server
  out. 2026-revision upstreams are never isolated: they manage sessions
  themselves.
- **Stdio upstreams stay shared by default.** A process per chat breaks
  servers that hold something exclusive (an embedded database lock, a fixed
  port, a single app instance). `isolate: true` opts a stdio server into a
  process per chat. On a shared stdio server a mid-call question is declined
  (with a warning in the log) only while another chat's call to the same
  server is in flight.
- **Forwarded to the chat's own upstream:** completions
  (`completion/complete`), `notifications/roots/list_changed`, and resource
  subscribe/unsubscribe. A per-chat upstream that asks for roots outside any
  call is answered by its chat.

### Fixed

- **fastmcp's warnings reach the combiner's log file.** fastmcp's logger
  doesn't propagate to the root logger, so a server left out of a listing
  because it failed was logged nowhere the log file showed.
- **Upstream notifications are forwarded again under fastmcp 4.2.6.**

## [0.26.3] — 2026-11-24

No combiner changes. This release is the Pi extension: reconnecting after
the combiner goes away retries for 15 s instead of 3 s; see
`plugins/pi/CHANGELOG.md`.

## [0.26.2] — 2026-11-24

### Security

- **Dependency updates for critical CVEs** (lock-only; nothing else in the
  lock moves): pyjwt 2.12.1 → 2.14.0, cryptography 46.0.5 → 46.0.7, anyio
  4.12.1 → 4.14.2. All three are transitive (via mcp, authlib/joserfc,
  starlette/httpx2).

## [0.26.1] — 2026-11-24

No combiner changes. This release fixes the Pi extension: starting a
subagent disconnected the chat that started it, and a subagent quitting
released the combiner for the whole pi process. See
`plugins/pi/CHANGELOG.md`.

## [0.26.0] — 2026-11-24

### Changed — breaking

- **Server profiles are now *collections*.** They overlap: a server can be in
  several, and any one that's on runs it. "Profile" suggested mutually
  exclusive modes. Rename in your config:
  - the top-level `"profiles"` block → `"collections"`;
  - each server's `"profiles": [...]` → `"collections": [...]`;
  - `MCP_COMBINER_PROFILES` → `MCP_COMBINER_COLLECTIONS`.

  The tools are `combiner__collections` / `combiner__enable_collection` /
  `combiner__disable_collection`, and the CLI is `mcp-combiner collection
  list|enable|disable`. There are no aliases. A config that still says
  `profiles` fails to load with an error naming the new key.

### Added

- **A chat can turn a collection on or off for itself.**
  `combiner__session_enable_collection` / `_disable_collection` /
  `_reset_collection`. Turning one on in a chat starts its servers if they
  weren't running; only the chats that want them see them, and they stop
  once nothing does. Turning one off hides its servers from that chat only.
  - A per-chat toggle of a single server wins over the chat's collections.
  - A global `combiner__disable_server` wins over every chat.
  - Also available on the token route (`collection_on` / `collection_off` /
    `collection_unset`, `collections: {name: true|false|null}`) and in the CLI
    (`mcp-combiner session enable-collection|disable-collection|reset-collection
    <name> --token <t>`).
  - A tokened chat keeps its collections across reconnects and sanctioned
    restarts (they ride the handover). A tokenless chat's go with its session.
  - `combiner__collections` and `combiner__session_status` show what the
    calling chat sees.
  - A chat that's gone (no connection and no requests for the isolation
    grace plus park TTL, about an hour by default) has its collections
    forgotten. Only that chat's vote goes: a server another chat or a global
    setting still wants keeps running.
- **Neovim plugin:** `/mcp-collection` turns a collection on or off for the
  current chat. CodeCompanion HTTP-adapter chats now take their tools from
  their own per-chat combiner client: servers only some chats see are
  registered once, and each chat's tool groups follow its own list.

### Fixed

- **Neovim plugin:** turning a server off for one chat no longer unregisters
  it for every chat (new chats lost it until the next re-registration).
  Removing a chat's tool group also works now. It called a method that
  doesn't exist, and a `pcall` hid the error, so the group never left the
  chat.
- `mcp-combiner session` no longer calls its per-chat verbs "WIP"; they have
  applied live since the token store became canonical.

## [0.25.0] — 2026-11-22

### Added

- **Every kind of input question is bridged across MCP protocol revisions.**
  Before, only form questions crossed between a handshake-era side and a
  2026-07-28 side, and only on tool calls. Now URL questions, sampling and roots
  cross as well, in both directions, on tool calls, resource reads and prompts.
  A URL the user agreed to open isn't asked again while the browser step runs:
  the combiner re-polls the server for up to `MCP_COMBINER_URL_ASK_WAIT` seconds
  (default 300), then returns `-32042` so the client can call again. A 2026
  client gets an upstream's `-32042`, or the combiner's own OAuth link, as a URL
  question.
- Mock server `--era-asks`: one fixture per kind of question in each revision.

### Changed

- **An upstream's own `-32042` (URL elicitation required) reaches the client as
  itself.** It used to become a tool error saying "URL elicitation required",
  without the URL. A client that declared URL-mode elicitation now gets the
  real `-32042` with the URL, as it would over a direct connection. Any other
  client gets a tool error that includes the link to open.

### Fixed

- **A 2026 client, a 2026 server and a consent prompt no longer loop.**
  The retry that answered "Allow once" carried the combiner's own consent state
  on to the server, which rejected it (`Invalid or expired requestState`). Had
  it got through, the server's own question would have triggered consent again.
  A server's `requestState` now reaches 2026 clients wrapped as
  `up:<server>:<state>`. The combiner's own continuations never go upstream, and
  a state can't be replayed against another server.

## [0.24.5] — 2026-11-21

No combiner changes. This release is the Pi extension (startup typing freeze
fixed, cold-start connect, a turn waits for tools, automatic reconnect and
respawn of the combiner) and a sharedserver >= 0.9.6 requirement in the Pi,
OpenCode and Claude plugins; see `plugins/pi/CHANGELOG.md`.

## [0.24.4] — 2026-11-20

### Fixed

- **`mcp-combiner --version` answers in ~0.1 s instead of ~1.2 s.** It used to
  import uvicorn and the whole server before printing a version; clients that
  probe it on every start (the Pi extension) paid that each time.

## [0.24.3] — 2026-11-20 (not published; included in 0.24.4)

### Fixed

- **A combiner whose install was replaced underneath it says so.** An
  in-place reinstall can delete the package directory a running combiner was
  loaded from; its next lazy import (the reset notes, on a restart or a
  healed session) used to fail with a bare "cannot import name". It now adds
  that the process is stale and to run `mcp-combiner restart --force`.

The Pi extension is compatible with pi 1.6.0's TUI contract (see
`plugins/pi/CHANGELOG.md`).

The Nix build passes again: since 0.24.1 its test run failed, because the
"can't reach the combiner" tests read the build sandbox's deliberately
missing `SSL_CERT_FILE`. The tests now ignore it.

## [0.24.2] — 2026-11-15

### Changed

- Requires **fastmcp 4.2.0** or later (was 4.1.5); the full test suite runs
  against it. No combiner code changes.

## [0.24.1] — 2026-11-15

### Fixed

- **The CLI explains a combiner it can't reach.** Every `mcp-combiner`
  command that talks to the running combiner (`authorize`, `enable`,
  `restart-server`, `profile`, `status`, …) now says "cannot reach the
  combiner at <url> — is it running?", how to start one (`mcp-combiner
  start`, or the client that runs it) and how to point at another
  (`--url`, `--host`/`--port`), instead of "error: Client failed to
  connect: All connection attempts failed". `authorize` adds that it must
  be the combiner your clients use, since the authorization lives there.
- Lint targets Python 3.12, matching `requires-python`.

## [0.24.0] — 2026-11-15

### Added

- **`mcp-combiner authorize <server> [--open]`**: starts OAuth authorization
  for a server from the shell and prints the link to open (`--open` also
  opens it in a browser here), via `combiner__authorize_server`. Exits 0 with
  a link or when the server is already authorized, 1 on an error.

- **Server profiles**: named groups of servers in the config's `profiles`
  block, which servers join with `"profiles": [...]`.
  - A profile loads only where its `when` matches: `platforms`
    (`darwin`/`linux`/`win32`), `hosts` (short host name), `env` (variables
    set, or set to a value). A server none of whose profiles load is skipped
    entirely, so one config file works across machines (e.g. Mac-only
    servers).
  - A loaded profile is on unless `"enabled": false`. A server runs if any
    of its loaded profiles is on (and it isn't itself `disabled`).
  - `MCP_COMBINER_PROFILES=+music,-google` overrides `enabled` at startup.
  - `combiner__profiles`, `combiner__enable_profile`,
    `combiner__disable_profile`, and `mcp-combiner profile list|enable|disable`
    list and toggle them at runtime (until a restart or config reload).
  - Unknown profile names, platforms or keys fail the config load.
  - `/health` and `combiner__status` list each server's profiles.

## [0.23.1] — 2026-11-09

No combiner changes. Packaging: the Pi extension (`@geohar/pi-mcp-combiner`)
now ships its changelog, so Pi shows the change list after an update; the
release script refuses a version without changelog entries.

## [0.23.0] — 2026-11-09

### Changed

- **A chat whose session died gets a fresh one, and is told.** If an
  isolated server restarted outside the combiner, a connected chat's next
  call used to fail with "Session not found" until someone ran
  `combiner__restart_server`. The combiner now drops that chat's dead
  session and runs the call once more on a fresh one (safe: a rejected
  session never reaches the tool). Only the upstream's transport-level
  rejection counts, never a tool's own error text.
- **Chats are told when their state on a server was reset.** After any
  restart (manual, automatic, or one the user approved) or a dead-session
  replacement, each affected chat's next successful call to that server
  starts with a one-time note: its per-chat state there (an open project,
  documents) is gone.
- **The combiner no longer kills a server that's busy.** The health monitor
  restarts a `sharedServers`-backed server on its own only when it's gone
  (its port refuses connections). One that's still running but has stopped
  answering (for example blocked on a slow call) reads `unresponsive` in
  `/health` and `/status`, keeps being re-dialled, and is never killed
  automatically: the next tool call routed to it asks the user "Restart it?"
  (an elicitation, or an input-required result for 2026-era clients).
  "Restart now" restarts it and fails that call with a note to retry; "Not
  now" fails the call and isn't asked again for 10 minutes. A client that
  can't be asked is told to use `combiner__restart_server`. If the process
  later dies, it's restarted automatically after all.
- **Isolated HTTP servers list their catalog through the shared connection.**
  An `isolate: true` server's tools, resources, templates and prompts are the
  same for every chat, so the combiner now lists them through the server's
  one shared connection; each chat's own upstream session is used only for
  calls and reads. Before, the list came through whichever chat asked, so a
  chat whose session had died (the server restarted) made the server look
  toolless. A chat's session is now opened on its first call rather than on
  its first listing. Isolated stdio servers are unchanged (they list through
  the chat's own child process, which is replaced when it dies).
- **A server that can't be listed is reported as failed, not empty.** The
  combiner's per-server proxies now raise on a failed upstream listing
  (fastmcp's default logs it and answers an empty list). The tools prime
  reports FAILED with the error, and the resource-set recording keeps the
  last known set instead of announcing that the server's resources vanished.
  Chats are unaffected: they list through the combiner's top-level server,
  which still skips a failing server and re-serves its last-known-good tools.

### Added

- **Per-chat hidden tools.** A chat can hide individual tools, by name or
  glob over the namespaced names (`"svg-mcp_add_*"`), on top of the
  per-chat server filter: `combiner__session_hide_tools` /
  `combiner__session_show_tools`, or `hidden_tools` / `hide` / `show` on
  `POST /sessions/token/<token>/filter` (which now reports `hidden_tools`,
  as does `combiner__session_status`). Hidden tools aren't listed to that
  chat and can't be called from it; other chats are unaffected; the
  combiner-restart handover carries them.
- **`/status` page**: every server's state and tool count, pending OAuth
  authorizations with a link, the combiner's version and uptime, refreshing
  itself every 20 s — in the authorization-page style. With `web_auth`, this
  machine or a signed-in browser sees it; others get a sign-in form on the
  page itself (so a proxy can expose just `/status`), with sign-out there too.
  Without `web_auth`, only this machine; anyone else gets 404.

### Security

- "This machine" (the `web_auth` exemption, and `/status`) now also requires
  the `Host` header to name this machine: localhost, one of its addresses,
  its tailnet name, or the `oauth.public_url` / widget-origin host. A page
  that rebinds its own domain to 127.0.0.1 connects from loopback but names
  its own host, so it no longer passes as local.

### Fixed

- Per-chat-isolated HTTP servers (`isolate: true`, e.g. cribsheet) no longer
  log "answered only empty" at every combiner start. Their startup tools
  listing runs outside any chat, where their client couldn't be made; fastmcp
  turns that error into an empty list. They now get a throwaway client for it,
  as isolated stdio servers already did.
- A server could read "ready" while offering no tools. After the health
  monitor restarted a wedged backing process, the connection listed the tools
  but the combiner's own listing failed (fastmcp reports a failed listing as
  an empty one), and nothing looked again. Now an unconfirmed listing hands
  the server back to the monitor's re-probe, on a growing backoff. Seen with
  cribsheet.
- Connection health monitors start in a clean context. A connection opened
  from a chat's tool call (`combiner__restart_server`) no longer hands that
  chat's request context to its monitor, whose later re-listings ran as that
  chat.
- The health monitor's automatic restart now runs the same routine as
  `combiner__restart_server` (reset the chats' per-chat sessions, restart the
  backing process, reconnect, remount, re-list), so the two can't drift
  apart. Before, it only restarted the process, leaving chats on sessions
  that died with it.
- The OAuth authorization route imports its web-login module at startup, not
  per request: reinstalling the package under a running combiner (e.g. an
  editable reinstall) no longer turns authorization links into server errors.

## [0.22.0] — 2026-11-08

### Security

- With an inbound bearer token set, `/neovim/*` (Neovim instance
  registration and chat-token binding) now requires it, like `/sessions*` and
  `/handover*`. It was reachable without the token, so anyone who could reach
  the combiner's address (e.g. its tailnet bind) could re-route a chat's
  `neovim_*` tools. The Neovim plugin sends the bearer when it knows it
  (`combiner.auth_token` or `MCP_COMBINER_AUTH_TOKEN` in Neovim's
  environment); a combiner given only `--auth-token-file` will now refuse
  Neovim's binds until Neovim has the token too. `/health` stays open.

### Added

- **Web login (`web_auth`)** for the widget pages (`/ui/*`), the widget relay
  and the OAuth authorization page. Off by default; `"web_auth": {"mode":
  "password"}` turns it on.
  - The password comes from `MCP_COMBINER_WEB_PASSWORD` (e.g. a 1Password
    `op run` reference), hashed in memory at startup and removed from the
    environment so child processes don't inherit it; or a scrypt hash in
    `web_auth.password_hash` / `MCP_COMBINER_WEB_PASSWORD_HASH`
    (`mcp-combiner hash-password` prints one), which wins if both are set.
  - Signing in sets a 30-day (`session_days`) HTTP-only, SameSite=Lax cookie,
    Secure under https, signed with `web-auth.key` beside the OAuth tokens.
    The key is created owner-only and atomically; an existing key that others
    can read, that another user owns, or that is a symlink is refused.
  - Links handed to MCP clients (widget URLs, the authorization link) carry a
    ticket: valid 5 minutes for `ticket_uses` openings (default 1), it signs
    the browser in and redirects to the clean URL. `tickets: false` turns them
    off.
  - Requests from this machine's own addresses are exempt (`exempt_local`).
    The address list is refreshed every minute in the background; until the
    first refresh only loopback counts.
  - Guessing is limited: 5 failures a minute per address and 30 across all
    addresses, counted before the password check finishes; checks run off the
    event loop, two at a time.
  - Login and sign-out pages (`/auth/login`, `/auth/logout`; sign-out is a
    POST). The OAuth callback and `/health` stay open.
  - Settings are validated strictly: unknown keys, wrong types, or a
    non-object `web_auth` fail the load.
- **`combiner__authorize_server(server_name)`** — an always-mounted meta tool
  that starts OAuth authorization for any configured OAuth upstream (never
  authorized, revoked, link expired) and fails with the authorization link:
  MCP's URL-elicitation error (`-32042`, with its `elicitations` payload) for
  clients that support it, else a tool error naming the short link — the same
  policy as call-time authorization. A never-authorized server mounts no tools,
  so on headless deployments nothing could trigger its prompt; this is the way
  in. Unknown servers, non-OAuth servers, disabled servers and browser-only
  (`prompt: browser`) servers get an explanatory tool error; a connected server
  answers that it is.
- **OAuth authorization pages** (`mcp_combiner/authpages.py`): the short link
  `/oauth/authorize/<id>` shows a page naming the server, why it needs
  authorizing (first sign-in, or an expired/revoked one), the provider host,
  the requested scopes, which client and chat asked and when, the expected
  account, and a live countdown to the link's expiry. The expired/used link,
  authorized and failed pages share the style. Self-contained (inline CSS and
  SVG), phone-sized, light and dark, served `no-store`, unframeable, with a
  CSP whose scripts run only by per-response nonce.
- **`auth.oauth.login_hint`** (per server, `${VAR}` allowed): the account to
  sign in with. Sent to the provider as `login_hint` (Google and most OpenID
  providers pre-select it) and shown on the authorization page, in the
  `-32042` message and in the text fallback.
- The "authorized" page names the account that signed in, when the provider
  says (an `id_token` `email`), and warns if it isn't the `login_hint`.
  Display only: the id_token isn't relied on for anything else.
- `${VAR}` interpolation in a server's auth settings: OAuth `client_id`,
  `client_secret` and `client_metadata_url`, and bearer tokens, resolved when
  the auth is built — so secrets can come from the environment. An unset
  variable without a default is logged.
- **Resource changes from server lifecycle** publish
  `notifications/resources/list_changed` (handshake clients and 2026 listen
  streams): a server's resources appear and vanish as it comes up, is enabled,
  restarted, reconnected or authorized, or is disabled or removed. Each tools
  prime records the server's resource and template URIs and notifies only
  when that set changed; an unmount notifies if the server had any.
- `--ssl-certfile` / `--ssl-keyfile` serve the combiner over TLS; the widget
  relay uses the same certificate.

### Changed

- The short authorization link now opens a page with an Authorize button
  instead of redirecting straight to the provider; `?go=1` keeps the direct
  redirect for scripts.
- With `oauth.public_url` set, the `-32042` URL elicitation hands clients the
  combiner's short link rather than the provider URL.
- `open_widget`'s `uri` is optional (a schema change): a call without it
  answers with the widgets actually available and an example call. Its
  description leads with the one argument it needs. Models were calling it
  with no arguments.
- A tools prime bounds the server's resources/list like a tools/list attempt
  (5 s): a server whose resource listing hangs still becomes ready.
- Uvicorn's proxy headers are set explicitly on the main port and the relay
  (`X-Forwarded-For` trusted from loopback only).

### Fixed

- A URL-elicitation error raised inside a tool now reaches the client as
  `-32042` (fastmcp masks MCP errors raised by tools into tool errors).
- A malformed (non-ASCII) authorization link id gets the "gone" page instead
  of a server error.
- Mock server: notifications sent between requests go through each client's
  `Connection` (the per-request `ServerSession` can't reach them in mcp 2).

## [0.21.4] — 2026-11-05

### Changed

- **Faster startup.** The tailnet lookups behind bind `auto`, the advertised
  widget origin and `oauth.public_url: auto` were separate `tailscale` CLI calls,
  repeated per setting and per config load (~0.3–0.5 s each on macOS, where the
  CLI is the Tailscale app binary): ~1.5 s before the combiner served. Now one
  `tailscale status --json --peers=false` per process (`mcp_combiner.tailnet`),
  started in the background before the heavy imports, so it costs ~nothing;
  skipped entirely without a `tailscale` CLI. Measured: 2.15 s → 0.6 s to serve.
- Upstream protocol probes (`protocol: auto`) time out after 1.5 s (was 3 s), so
  an unreachable upstream holds up startup less.
- Tests: `@pytest.mark.anyio` tests run on asyncio only (an `anyio_backend`
  fixture); dropped the trio extra and the `pytest-anyio` 0.0.0 placeholder
  from the dev dependencies. The combiner is asyncio-only, so the trio runs
  tested nothing; 69 fewer test runs.
- The per-client "elicit capture" diagnostics log at DEBUG (they logged at INFO
  once a second for the first ~20 s after startup).

## [0.21.3] — 2026-11-04

### Fixed

- Pi plugin: with a combiner owned by another host (Neovim) or not managed by
  pi, every reconnect threw a `ReferenceError` (`attachCombiner` called before
  it is declared on that path); it is now skipped there.

## [0.21.2] — 2026-11-04

### Changed

- The repository is now `georgeharker/mcp-combiner` (was `mcp-companion`;
  GitHub redirects the old URLs). Docs moved to
  `docs.georgeharker.com/mcp-combiner`; the FlakeHub flake is now
  `georgeharker/mcp-combiner` (`…/mcp-companion` stays at 0.21.1). Package
  metadata, docs and install instructions point at the new name. Unchanged:
  the Lua module `mcp_companion`, `.mcp-companion.json`, and the Claude Code
  marketplace name.

## [0.21.1] — 2026-11-03

### Added

- Startup warning when `oauth.public_url` or the advertised widget origin is a
  plain `http` URL on the combiner's own port naming an address the combiner
  isn't listening on (or a name that doesn't resolve) — OAuth redirects and
  widget links there would land nowhere. `https` URLs and other ports are
  taken to be proxied (e.g. `tailscale serve`) and aren't checked; a wildcard
  bind covers everything.

## [0.21.0] — 2026-11-03

Upgrade note: list responses are now paged (1000 items by default). Every
client we ship follows `nextCursor`, as do Claude Code and the standard SDKs;
for a client that doesn't, `MCP_COMBINER_LIST_PAGE_SIZE=0` restores single
responses.

### Added

- **List paging.** `tools/list`, `resources/list`, `resources/templates/list`
  and `prompts/list` are paged at `MCP_COMBINER_LIST_PAGE_SIZE` items (default
  1000; `0` = off). A server listing thousands of resources (13k from two
  metrics servers in one setup) made a single ~17 MB response, past pi's 16 MiB
  SSE event limit, so interactive-resource discovery failed. The later pages of
  a `resources/list` walk are served from the first page's listing (one
  upstream fan-out per walk, consistent pages). The Neovim plugin now follows
  `nextCursor` for all list calls.
- **`resourceFilter`** (per server): glob patterns on resource URIs (and
  template URI templates) as the server names them; only matching ones are
  listed. `["ui://*"]` keeps only interactive widgets. Listing only — reading
  a resource by URI still works.

### Fixed

- Neovim plugin: resource templates are fetched with `resources/templates/list`
  (paged), on connect, on refresh and on `resources/list_changed`, and grouped
  under their server. They were read from the `resources/list` response, which
  never carries them, so the plugin always had none.

## [0.20.0] — 2026-11-03

Both MCP revisions, upstream and down. Upgrade notes: upstreams default to
`protocol: auto`, so a server that offers the 2026-07-28 revision is connected
on it and owns its own sessions (no per-chat isolation) — set
`"protocol": "legacy"` for one that still keeps per-connection state (svg-mcp
< 0.10). The combiner still answers clients on the handshake unless
`MCP_COMBINER_OFFER_2026=1`. `bind.host` may now be a list; `auto` / `{auto}`
name this machine on its tailnet in bind, advertise and `oauth.public_url`.

### Added

- Era translation, part 2 (still behind `MCP_COMBINER_OFFER_2026=1`):
  permission consent prompts work on the 2026-07-28 revision. A call that
  needs consent returns an `InputRequiredResult` with the same question and
  choices as the handshake era's prompt; the client's retry carries the
  answer. The upstream is not called until consent is given; "Allow for
  session" is remembered per chat token as before. (Before, a 2026 client
  silently got the `elicitUnavailable` fallback.)
- **Bind to several addresses.** `bind.host` (servers.json) takes a list, and
  `--host` / `MCP_COMBINER_HOST` a comma-separated one: e.g.
  `["127.0.0.1", "auto"]` serves loopback and the tailnet but not the
  LAN. `auto` resolves to this machine's tailnet address at startup; an
  address that isn't up is skipped with a warning (startup fails only if none
  bind); a wildcard covers the rest. The UI relay (port + 1) follows the same
  bind. Any non-loopback bind without an inbound bearer token warns. The pi
  plugin connects to the first entry (loopback for a wildcard or `auto`).
  A host name that doesn't resolve at startup is skipped like an address
  that isn't up.
- **Portable tailnet settings.** `auto` as a whole value, or `{auto}` as the
  host inside a URL, means this machine on its tailnet, in `bind.host`,
  `MCP_COMBINER_UI_ADVERTISE` and `oauth.public_url`. Advertise `auto` (the
  default) now names the MagicDNS name (`tailscale status`) rather than the
  raw tailnet IP, falling back to the IP. `oauth.public_url: "auto"` is
  `http://<magicdns name>:<port>`; `"https://{auto}"` suits `tailscale serve`.
  New `MCP_COMBINER_OAUTH_PUBLIC_URL` (a literal URL) overrides the setting.
- `MCP_COMBINER_OAUTH_PUBLIC_URL` (and a literal `public_url`) may be a bare
  host: `http://` and, on plain http, the combiner's port are added. A bare
  host used to become a redirect URI with no scheme, which broke the OAuth
  connection outright.
- **`{oauth_redirect}` in server entries** expands to that server's callback,
  `<public_url>/oauth/callback/<server>`, in `args`, `env`, `headers` and `url`
  (and in a `sharedServers` / `externalServers` entry used by exactly one
  server), so a server can be told its redirect URI without a machine name in
  the config. Left as-is, with a warning, when there's no public URL.
- `MCP_COMBINER_OAUTH_PUBLIC_URL` now applies when servers.json has no `oauth`
  block (it was ignored then).
- Mock server `--issuer` (`auto` = the tailnet name): the authorization server
  URL it advertises, so a phone can complete the mock's OAuth flow.
- An explicit advertised origin keeps its own port
  (`MCP_COMBINER_UI_ADVERTISE=http://host:443` gave `http://host:443:9741`),
  and a bare IPv6 host is bracketed.
- **Per-server `protocol` setting** — `auto` (default), `legacy` or `2026`:
  which MCP revision the combiner speaks to an upstream. `auto` asks the server
  (`server/discover`) before mounting it; a server listing 2026-07-28 is
  treated as handling its own sessions (one shared connection, `isolate`
  ignored). Stdio, OAuth-protected and unreachable servers use the handshake.
  **Upgrade note:** every mcp 2 server answers discover with 2026 unless it
  pins itself, so a server that still keeps per-connection state (e.g.
  svg-mcp 0.9.0) needs `"protocol": "legacy"` until it supports explicit
  sessions. The bundled mock server pins itself unless `--offer-2026`.
- **2026 upstreams are health-checked with `server/discover`.** `ping` exists
  only on the handshake revisions, so a 2026 server answered every health
  check with `Method not found` and was reconnected every few intervals. A 2026
  connection also now makes first contact when it opens (the handshake's
  `initialize` did that implicitly), so an unreachable or not-yet-authorized
  2026 server is no longer reported connected; `protocol: "2026"` on an OAuth
  server goes through the normal authorization prompt.
- **The combiner listens to 2026 upstreams.** A 2026-era server can't push
  anything between calls unless its client opens `subscriptions/listen`, so the
  combiner keeps one listen stream to each: tool, prompt and resource list
  changes always (tool changes re-prime the server's cached slice), plus
  resource updates for the URIs some chat watches. A dropped stream reopens
  with backoff and re-primes the tool list. Watched URIs come from 2026 chats'
  own listen streams and from handshake chats' `resources/subscribe`, which the
  combiner now serves (so it advertises `resources.subscribe`); handshake
  upstreams still push unasked and are forwarded as before. Prompt list changes
  are now forwarded too.
- A change a 2026 upstream sends both as a plain notification and on the
  listen stream (svg-mcp does) is forwarded once: the listen copy.
- Mock server: serves `subscriptions/listen`, emits resource updates via
  `POST /control/resource-updated`, and reports open listen filters in `/stats`.
- Mock server `--sessions`: `mock__create_session` / `mock__end_session` and a
  visible `session_id` on `mock__remember` / `mock__recall` — a stand-in for a
  2026 server that owns its sessions.
- **Reverse bridge:** a handshake-era client calling a 2026 upstream that asks
  for input by returning `InputRequiredResult` is asked live
  (`elicitation/create`), and the call is retried with the answer, repeatedly
  if the upstream asks again (bounded). A 2026-era client reaches a 2026
  upstream natively.
- Era translation, part 3 (behind the same flag): **held calls**. When a
  handshake-era upstream (isolated, so it forwards elicitation) asks for
  input mid-call and the client is on the 2026 revision, the combiner keeps
  the upstream call running, returns the question as an
  `InputRequiredResult`, and resumes the call with the client's retry —
  repeatedly if the upstream asks again. A held call belongs to the chat
  token that started it and is cancelled after 60 minutes without an answer
  (`MCP_COMBINER_HOLD_TIMEOUT`); a retry after that, or after a combiner
  restart, is told to call the tool again. Sampling and roots requests from
  upstreams are not bridged yet.

## [0.19.0] — 2026-11-02

### Added

- **Authorize OAuth servers from another device** — new `oauth.public_url`
  and `oauth.prompt` settings (and a per-server `auth.oauth.prompt`). With
  `prompt` `elicit` or `both`, a server needing (re-)authorization no longer
  blocks the request that hit the 401: a tool call routed to it fails at once
  with MCP's URL-elicitation error (`-32042`) carrying the authorization link,
  which the client shows to the user and not to the model. With `public_url`
  set, the OAuth redirect comes back to the combiner's own
  `/oauth/callback/<server>` route (behind e.g. `tailscale serve`), so the
  link can be completed on a phone. On completion the combiner exchanges the
  code, reconnects the server without a manual `combiner__enable_server`, and
  sends `notifications/elicitation/complete`. Clients without URL elicitation
  get the link in the tool error text. `prompt` defaults to `both` with
  `public_url` and `browser` without, so existing setups are unchanged;
  `elicit` without `public_url` warns at load (the loopback redirect only
  completes on the combiner host). Links expire after 15 minutes and the next
  call issues a fresh one. The browser is not opened on hosts without one
  (containers, Linux without a display). Clients without URL elicitation get
  a short link on the combiner (`/oauth/authorize/<id>`, redirecting to the
  full ~400-character authorization URL) that fits on one line and stays
  clickable in terminals.
- `subscriptions/listen` for 2026-07-28 clients (the first piece of the
  era translation layer, active only with `MCP_COMBINER_OFFER_2026=1` for
  now): a chat's listen stream receives `tools/list_changed` and resource
  notifications — broadcasts plus its own per-chat events, keyed by its chat
  token — wherever handshake-era sessions get them today.
- The mock OAuth server (`mcp_combiner.mockserver --oauth`) gains
  `POST /control/oauth/revoke` (`?clients=1` also forgets registrations), to
  force re-authorization when testing.

### Changed

- **Built on fastmcp 4 / mcp 2** (was fastmcp 3 / mcp 1.26); the HTTP client
  is now `httpx2`, a direct dependency. The combiner stays on the stateful
  protocol: every client it opens (upstream connections, isolated sessions,
  the ctl and widget host) uses the `initialize` handshake, so upstream
  `Mcp-Session-Id` continuity, isolation, resume and handover behave as
  before. Today's clients (Claude Code, OpenCode, Pi) use the handshake too.
  A client on the new 2026-07-28 protocol revision would be served
  statelessly by mcp 2, without `tools/list_changed` or other pushes.
- **Clients are offered the handshake era only.** mcp 2 also serves the
  2026-07-28 revision, and a client that probes `server/discover` (Claude Code
  does) would pick it — losing `tools/list_changed`, consent prompts and
  forwarded elicitations, which the combiner can't yet translate for that
  revision. `server/discover` now lists no versions, so such clients fall back
  to the stateful handshake, as before fastmcp 4. `MCP_COMBINER_OFFER_2026=1`
  lifts the pin (for developing the translation layer).
- Downstream HTTP sessions never expire from inactivity (mcp 2's default is
  30 minutes; chats routinely idle longer, and the combiner's isolation
  lifecycle owns chat expiry).
- **Schema validation of proxied calls is the combiner's own**, since fastmcp
  4 / mcp 2 validate neither direction for proxied tools. Input validation is
  now **on by default**: a call whose arguments don't match the published
  schema is refused without an upstream round trip (`required` names the
  schema's own properties never declare are ignored). Output validation is
  now **off by default**: results are relayed and the end client validates
  what it consumes. `validation.input` / `validation.output` and
  `--[no-]input-validation` / `--[no-]output-validation` override both.
- Upstream tool schemas the MCP wire format rejects (a property given as
  `[]`, a non-object root, non-string `required` entries) are repaired before
  mcp 2's client validates the listing, which would otherwise drop the
  server's entire tool list; the combiner applies the same repair to what it
  publishes, since mcp 2 also refuses to send them.
- The `/sessions` listing and the token routes now report the same session
  ids (the wire `Mcp-Session-Id`), closing the last part of QUESTIONS.md Q1.
- The combiner's HTTP clients accept server-sent events up to 64 MiB
  (fastmcp 4 defaults to 1 MiB, which a combined `tools/list` across many
  servers exceeds — `mcp-combiner tools` / `restart-server` failed).

### Fixed

- A completed out-of-band authorization now reconnects the server even when
  the reconnect uses a different OAuth provider object than the one that
  issued the link: providers re-read the shared token store first. Before,
  the reconnect saw no tokens and issued a second link.
- A server whose tokens were revoked mid-chat now hands the next call a fresh
  authorization link instead of failing with "Connection closed".

- An OAuth failure while opening an upstream connection is now recognised as
  an auth failure (the server parks in `auth_failed`) even though fastmcp
  wraps it in `RuntimeError("Client failed to connect: ...")`. Before, the
  wrapped error was treated as a connection problem and the reconnect monitor
  kept retrying it.

## [0.18.0] — 2026-11-01

### Added

- **`isolate: true` now works on stdio servers — per-chat SUBPROCESS isolation**
  (was HTTP/SSE-only; stdio entries ignored the flag with a startup warning).
  Each chat (the same token-keyed identity the HTTP layer uses) gets its own
  `command` subprocess — a stdio subprocess IS a session, so state partitioning
  is total. Lifecycle reuses the token-keyed registry: grace expiry leaves the
  child running (in-memory state preserved — the analog of keeping an HTTP
  server-side session), the park-ttl forget terminates it, and a token
  re-appearing inside the window reattaches to the same child. On combiner
  shutdown children are always terminated (they cannot transfer to a successor)
  and disable/reload evicts them too (remount hands chats fresh children).
  A crashed child is detected and replaced transparently on that chat's
  next call — a fresh subprocess with fresh state; in-memory state is lost
  and only the call that was in flight when the child died errors. Per-chat
  clients are `StatefulProxyClient` clones, so fastmcp's proxy forwarding
  (log/progress/sampling/roots) still works under isolation; the plain
  (non-handover) shutdown now releases parked HTTP sessions concurrently
  with a best-effort DELETE (an N×5s sequential stall becomes one 5s bound)
  since no successor could resume them anyway; and the
  startup tools/list prime rides an ephemeral probe child that dies with
  its context (no startup leaks). Cost: N concurrent chats spawn N copies
  of the server's runtime.
- **`externalServers` — non-owned backing processes** (e.g. docker)
  - New top-level `externalServers` config section alongside `sharedServers`.
    Where a `sharedServer` entry is a process the combiner *owns* (spawned and
    refcounted by sharedserver, kept warm for `grace_period`), an
    `externalServer` entry is a process whose lifetime some other tool decides
    (`docker run`, `docker compose up -d`): the combiner optionally launches
    it, waits for the server's `url` within `health_timeout`, and on shutdown
    does exactly what the config states — run a `stop` command, terminate a
    `foreground` child, or leave it running.
  - Lifecycle semantics derive from three fields (`launch`, `stop`,
    `foreground`) rather than a mode enum; omitting `launch` makes the entry
    attach-only (reachability probe with no process management), giving plain
    `url`-only HTTP servers the same status reporting as backed ones — as a
    background probe that never delays combiner readiness.
  - `BackingManagerBase` (new `mcp_combiner/backing.py`) owns every lifecycle
    frame — `backing_state`/`start_all`/`ensure_started`/`ensure_stopped`/
    `restart`/`stop_all`, entry dedup, concurrent gather, and the shared
    backing-state vocabulary — so there is no kind-switch anywhere. The three
    kinds only implement their claim resolution and behaviour hooks.
    `BackingProcessManager` (same module) is an ordered registry facade: the
    first manager claiming a server wins, which is the single place backing
    precedence is decided; a trailing `PlainUrlProbeManager` claims everything
    no other kind manages (plain url-only servers) and background-probes it
    for status parity. `_overlay_backing_state` needed no fork.
  - `sharedServer` wins over `externalServer` when a server entry sets both
    (load-time warning; the facade's claim order is the single precedence
    source — a dangling `sharedServer` reference falls through to the
    external one). Dangling section references also warn at load. Ownership
    keys (`grace_period`, `command`/`args`) on an `externalServers` entry are
    warned about as unknown and ignored, as is a `stop` on an entry with no
    `launch` (nothing was launched, so nothing gets stopped).
  - Shutdown bounds: the `stop` command and the foreground-child termination
    **share** a 3s budget on the shutdown path (the ~5s SIGTERM→SIGKILL window
    sharedserver gives the combiner; `unuse`'s bound is 2s) — not 3s + 5s. A
    `docker stop` CLI killed at the budget still completes daemon-side, so
    containers stop. Off-shutdown (disable/restart) stops get a wider 10s
    budget. Reload (`combiner__reload_config`) now treats backing-entry
    rewrites as server changes too (teardown stops the old backend via the
    launch-time entry snapshot; remount relaunches with the new one), so
    added servers launch and changed launch/stop argv take effect (a rewritten
    `sharedServers` entry reattaches within its grace period instead — its new
    `command`/`args` need a real process restart, not a remount). Shutdown
    stops always use the launch-time snapshot; disable/restart use the live
    config. `restartable` requires a real stop path (`stop` configured or
    `foreground`) — attach-only and detached-without-stop entries fall back
    to the caller's reconnect path instead of relaunching into a name
    conflict — and a disable/enable that races an in-flight launch or restart
    is last-wins (an enable cancels a deferred stop; a disable skips the
    relaunch and the remount). Plain url-only probes are re-run on every
    (re-)enable, so a stale `stopped` verdict never outlives a disable. One
    narrow exception to last-wins: a reload whose teardown/remount races a
    still-running launch (≤ health_timeout + launch) keeps the in-flight
    old-argv backend; the next restart applies the new argv.
- **The package ships type information** (`py.typed`, PEP 561), so code
  importing `mcp_combiner` is type-checked against its annotations. The
  package and its tests are clean under pyright and mypy `--strict` with no
  `type: ignore` suppressions.

### Fixed

- A caller waiting on another caller's in-flight OAuth flow now gets an error
  when that flow finishes without an authorization code, instead of handing
  `None` to the token exchange as the code.

## [0.17.4] — 2026-10-20

### Fixed

- **Wedged tools/list after an external combiner reset** — the wedge that made
  every client (pi sessions, ctl) see endless "stale connection" warnings until
  a bounce (COMBINER-RESTART-BUG.md follow-up 2026-10-20). Two layers:
  - Every mounted upstream provider's LISTING (tools/resources/prompts) is now
    time-bounded (`BoundedListProvider` wraps the mount;
    `MCP_COMBINER_LIST_TIMEOUT`, default 15s) — `UPSTREAM_TOOL_LIST_TIMEOUT`,
    previously defined and imported but never wired up, is finally live. A
    wedged or half-dead upstream is logged and skipped from the aggregate
    fetch instead of hanging it; its tools reappear when the health monitor
    reconnects it.
  - The single-flight tools/list fetch is bounded (`FETCH_TIMEOUT`,
    `MCP_COMBINER_FETCH_TIMEOUT`, default 60s): the owner falls back to
    last-known-good tools on timeout (same shape as its upstream-error path),
    joiners never hang on a future whose owner died or was cancelled, and a
    pre-wedged future (the historical stuck state) is dropped + served from
    the stale cache instead of stranding every session forever.
  - `test_tool_fetch_wedge.py` covers all paths; `test_mounts.py`'s e2e
    restart/visibility suites cover the real mount shape (the bounded
    provider sits UNDER fastmcp's namespace wrapper so call routing is
    unaffected — verified by live round-trip tests).

- **FastMCPProvider surface honesty in the fake tests** (`FakeCombiner`):
  models `add_provider` to match the real mount path.

## [0.16.0] — 2026-10-04

### Added

- **Token-keyed consent grants** — "allow for session" is keyed by the chat
  token (the custody principle), not the transport session, and carried
  across sanctioned-restart handovers (snapshot/restore, grant counts in
  the handover log lines).
- **Restart receipt** — `combiner__status` and `/health` carry `_handover`:
  what this boot restored (grants / parked / filters / binds) or why a
  handover was refused — the post-restart re-orientation record.
- `restart_server` meta-tool — teardown + respawn for dead upstream children
  (per-chat isolated sessions reset, honestly reported).
- mockserver: `mock__elicit_form` (the 4-property elicitation proof),
  `mock__remember`/`mock__recall` (token identity tests), widget tooling.

### Fixed

- **Advertised UI origin** — widget URLs name a reachable origin, not
  loopback: `MCP_COMBINER_UI_ADVERTISE` (`auto` default — tailscale daemon
  probe, then a 100.64.0.0/10 interface scan, then the bind host;
  `loopback`; or an explicit origin for the tailscale-serve variant). URL
  construction only — binding stays `--host`. Remote renderers (un-bien's
  paired app over the tailnet) now load widgets end to end.
- The sandbox relay (the second origin, port+1) follows the main bind
  instead of hardcoded loopback — without this, remote host pages loaded
  furniture but the widget content iframe ("loading ui…") never resolved.
- Last-wins token→session mapping: a reloaded/reconnected client mints a new
  downstream session for the same chat token; the map now follows the live
  session instead of first-wins routing elicit forwards to dead streams.

## [0.14.0] — 2026-09-17

### Added

- **Interactive resource host (mcp-app widgets)** — `/ui/<token>/…` route
  family: sandboxed host page (provider HTML on a second loopback origin),
  app-bridge bundle, resource serving, `/proxy/*` action path, `/events` SSE.
- **Stage 2 in-flight widget hold** — a tool result referencing a widget
  resource holds the agent's call while the user interacts; completion folds
  the recorded state into the result. `MCP_COMBINER_UI_HOLD_TIMEOUT`
  configures the budget.
- **Widget interaction meta-tools** — `combiner__ui_sessions` /
  `combiner__ui_messages` (the widget→agent retrieval loop).
- **Widget-bound tool lookup** — tool definitions binding a widget resource
  (`meta.ui.resourceUri`) trigger the hold; uris normalized to the
  server-namespaced form.
- **Delivery instrumentation** — mockserver serves a spec-speaking widget
  (`ui://mock/mock/widget`) plus `mock__widget_open` / `mock__widget_ping`;
  the host page and widget record deliveries on the session.
- `pyrightconfig.json` for editor import resolution.

### Fixed

- Widget delivery chain (found via live debugging): relay `/sandbox` +
  `/resource` token-param mounts, `/events` StreamingResponse wiring,
  root-relative page paths (bundle import, EventSource, proxy posts),
  missing `parent` origin param, upstream-vs-namespaced uri form split.
- Loopback MCP clients present the inbound bearer on `/mcp/<token>` calls.
- `read_resource` result-shape normalization (fastmcp returns a list).
- Resource `_meta` read via the SDK's `.meta` attribute (declared CSP /
  permissions were silently dropped).

## [0.13.4] and earlier

See the [GitHub releases](https://github.com/georgeharker/mcp-companion/releases).
