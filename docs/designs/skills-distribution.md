# Skills distribution (servers, combiner, standalone installers)

Status: agreed 2026-11-28 (George). Applies to mcp-combiner, svg-mcp and cribsheet; any server that
ships a skill can follow it.

## 1. Servers own one skill

- One skill per server, describing the whole server. Its layout follows Agent Skills: a directory
  named after the skill with `SKILL.md` (frontmatter `name` = directory name, lowercase-hyphen,
  ≤64 chars; `description` ≤1024 chars) plus any supporting files.
- The directory ships **inside the server's package** (one source of truth). The server serves it
  with fastmcp's `SkillsDirectoryProvider`, which publishes:
  - resources `skill://<name>/SKILL.md` and `skill://<name>/_manifest` (file list, sha256 digests,
    sizes), and the template `skill://<name>/{path*}` for the other files. These work on **both**
    protocol eras, so discovery is resource-based;
  - `skills/list` / `skills/get` (SEP-2640) for 2026-era sessions, as a bonus.
- Keep a **short always-on directive** at session start (the cue rules: "about to grep? → crib").
  Move the detail into the skill. Skills load only when the model decides they're relevant, so
  cue rules that must fire before that can't live only in a skill.

## 2. Behind the combiner

The combiner's mount prefix rewrites a server's skill URIs to
`skill://<server>/<name>/SKILL.md` (and `.../_manifest`, `.../{path*}`). SEP-2640 requires the
URI to end in `SKILL.md` with the last skill-path segment equal to `name`, which holds.

`mcp-combiner skills sync --target claude|agents` installs the skill of every **enabled** server
(not per chat: skills on disk are per user). The combiner's plugins run it at session start.

## 3. Install targets

| target | directory | read by |
|---|---|---|
| `claude` | `$CLAUDE_CONFIG_DIR/skills`, else `~/.claude/skills` | Claude Code (OpenCode also reads `~/.claude/skills`) |
| `agents` | `~/.agents/skills` | Pi, OpenCode, other Agent Skills clients |

## 4. Ownership marker: `.installed-by`

Every installer writes a JSON file `.installed-by` in each skill directory it installs:

```json
{
  "owner": "mcp-combiner",          // or "standalone"
  "source": "svg-mcp",              // the server the skill came from (see below)
  "skill": "svg-authoring",
  "version": "0.11.0",              // the source's version, informational
  "digest": "sha256:…",             // sha256 of the _manifest JSON (or of SKILL.md alone)
  "installed_at": "2026-11-28T10:00:00Z"
}
```

`source` names the server. A standalone installer writes the package's own identity, which
is the name the server reports in `serverInfo` (e.g. `svg-mcp`). The combiner writes its
config key for the server, which can differ (a user may call the entry `svg`). So the
combiner treats a standalone copy as the **same source** when its `source` equals either
the config key or that server's `serverInfo.name`, which `/health` reports per server as
`server_info_name`.

Rules:

| existing directory | combiner sync | standalone installer |
|---|---|---|
| none | install (owner `mcp-combiner`) | install (owner `standalone`) |
| owner `mcp-combiner` | update / remove when the server is gone or disabled | **leave it** ("managed by mcp-combiner") |
| owner `standalone`, same source | replace (the combiner wins when in use) | update |
| no marker (user-authored) or another source | **skip with a warning** | **skip with a warning** |

Installers write to a temporary sibling directory and rename it into place, so a reader never sees a
half-written skill.

## 5. Standalone installers (without the combiner)

Each server's own plugins provide an installer, preferably as a slash command (Claude Code plugin
command; Pi extension command), plus a CLI for other clients, e.g. `svg-mcp skills install
--target claude|agents` and `... uninstall`. It copies the packaged skill directory directly; no
MCP round trip is needed. It follows the table above, so it never fights a combiner-installed copy.
