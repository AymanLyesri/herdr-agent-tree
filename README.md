# Agent Tree (Herdr plugin)

A per-product agent tree for [Herdr](https://herdr.dev), rendered inside the
native Herdr sidebar's Agent rows: per-workspace `Angel <ws>` roots (plus a
legacy fallback `Angel` root) over ordo foreman families. The plugin itself
has no pane entrypoint and never auto-docks a tree pane — `--sync` reports
`tree` / `tree_rank` / `tree_gap` / `worktree` / `branch` metadata tokens per live agent pane and applies an
`agent.view.set` socket projection so the native sidebar sorts and labels
rows by tree position. One stdlib-only Python script, `agent_tree.py`;
upstream https://github.com/dboeter/herdr-agent-tree is a behaviour reference
only (no upstream code copied). Legacy docked-UI code (`--ui` / `--ensure` /
`--toggle` / `--startup`) remains in `agent_tree.py` unreferenced by the
manifest, kept only as history.

## Install / link

```sh
herdr plugin link /absolute/path/to/agenttree   # must be absolute
herdr plugin list                               # shows agenttree, enabled
```

Re-run `herdr plugin link /absolute/path/to/agenttree` after editing
`herdr-plugin.toml` so Herdr reloads the manifest.

## Modes

| Mode | Invoked by | Behaviour |
|---|---|---|
| `--sync` | `[[startup]]`, the event hooks below, and the `agenttree.sync` action | idempotent sidebar sync (see Sidebar sync): report `tree`/`tree_rank`/`worktree`/`branch` tokens (and set or clear `tree_gap`, clear stale `tree_count`) for every live agent pane (no `--ttl-ms`: values stay until replaced, cleared, or the pane closes), then apply the `agent.view.set` socket projection. Fail-open: a missing/unavailable socket never fails the sync (metadata is still attempted) and `--sync` returns 0 |

Legacy modes `--ui` / `--ensure` / `--toggle` / `--startup` (docked tree UI,
auto-dock on events/startup, toggle action) are no longer referenced by
`herdr-plugin.toml`: there is no `[[panes]]` entrypoint, no action opens or
docks a pane, and no startup/event hook docks anything. Their code stays in
`agent_tree.py` unreferenced (the Measured section below records how the
docked layout was probed; it is history, not current behaviour).

State for the legacy UI lives in `$HERDR_PLUGIN_STATE_DIR/state.json`;
state registries are read-only: `--sync` reads the live snapshot plus the
per-workspace state roots (each root's `tasks.json`: `$ORDO_PI_TMP` when
set, else `~/.local/state/ordo/trees/<workspace>/tasks.json`, and
the live `~/.local/state/angel/tasks.json` only when no state root
exists), plus that state file's registered `tree_panes` only (the sync
process's own/
focused pane, `HERDR_PANE_ID`, is never excluded from sidebar sync, so a
focused agent pane still syncs). Legacy UI paths still exclude
`HERDR_PANE_ID` plus `tree_panes`.

## Sidebar sync

Angel applies this to the live Herdr config (`~/.config/herdr/config.toml`);
this plugin/family does not edit live config:

```toml
[ui.sidebar.agents]
rows = [[{ token = "$tree", fg = "#ebdbb2", bold = true }], ["$worktree", "$branch"], ["$tree_gap"]]
```

The worktree/branch row renders secondary (overlay0) by herdr default; the
status glyph rides in `$tree` and so renders in its title style.

`--sync` (startup, events, `agenttree.sync` action) then:

1. Builds the tree from the registry of each workspace's state root
   (`tasks.json`, read-only: `$ORDO_PI_TMP` when set, else
   `~/.local/state/ordo/trees/<workspace>/tasks.json`; workspace
   from `HERDR_WORKSPACE_ID`, then the pane-id prefix, then `unscoped`; a
   live row's workspace selects that workspace's registry, so the same
   slug in two roots stays separate; there is no registry write, and the
   single live registry is only the fallback when no valid state root
   exists) plus the live snapshot, and produces one
   `(pane_id, tree_text, tree_rank, has_tree_gap, worktree, branch)`
   assignment per live agent pane, the Angel roots first by workspace, then each root's
   foreman branches and their live leaves in pre-order tree encounter
   order: a branch, then its leaves depth-first (children emit after
   their parent), a leaf with a recorded `"parent"` nested under its
   parent leaf at arbitrary depth, and siblings at every level in the
   existing status/role/name order
   (`Angel w6`, `├─ foreman-x`, `│   ├─ worker-x`,
   `│   └─ reviewer-x`, `└─ foreman-y`, `Angel w7`,
   `└─ foreman-z`).
   Herdr renders two rows per agent entry: row index 0 (1-space indent)
   shows `$tree`, row index 1 (3-space indent, tokens joined by ` · `)
   shows `$worktree` and `$branch`. Columns below are rendered columns C,
   0-based from the row start. A node at depth d (0 root, 1 branch or
   attached/deferred child of a root, 2 top-level leaf under a live head
   or child of a depth-1 leaf, d>=3 nested leaf under its recorded
   parent) has its status glyph at C=1+4d, its title connector at C=3+4d
   for d>=1 (`├` not-last-sibling, `└` last-sibling), its title label at
   C=6+4d (root label C=3, after glyph and space), and its detail text at
   C=9+4d.
   Rails (`│`) sit on connector columns R(k)=3+4k: in the title line for
   each ancestor level k in 1..d-1 that is not a last sibling; in the
   detail line the same ancestors, the own-level rail at R(d) (d>=1, not
   last sibling) and the children rail at R(d+1) (the node has emitted
   children, roots included). The same column and rail formulas apply at
   every depth. The `$tree` token starts at C=1 and the
   `$worktree` token at C=3, compensating for herdr's fixed indents.
   The glyph is the emitted pane's own live `agent_status` (blocked `✗`, working `●`,
   done `✓`, idle `○`, unknown `◌`), on every node including leaves; a blocked
   row whose pane carries `pending_question=1` renders `?` instead.
   Last-row choices consider emitted rows only. Herdr trims leading
   whitespace, so any token text that would start with a space is
   prefixed with an invisible U+2060 word-joiner anchor (the anchor
   counts toward the 80-char cap). The last row of each non-last emitted
   Angel tree also gets a blank `$tree_gap` margin row (the last
   configured row, blank so its indent is invisible; cleared for the last
   tree and every other assigned pane).
   Unassigned live agents whose workspace has an Angel attach under
   that Angel as its last direct child (no branch header);
   unassigned agents with no workspace Angel come last, under the
   fallback root.
2. Token values: `$tree` is the title line (ancestor rails, status glyph,
   connector and label); nested leaves use the same `$tree`/`$worktree`
   geometry at every depth, and the live foreman head stays at depth 1.
   A family whose foreman pane is dead or unsafe has no branch row, and
   its live leaves are emitted at depth 1 under
   the Angel root in family order. A leaf whose recorded parent is
   missing, dead, unsafe or out of scope falls back to the flat family
   layout. `$worktree` is the detail line: its
   rail prefix, then the basename of the row's `cwd` (fallback
   `foreground_cwd`, trailing slash
   stripped; exact `$HOME` renders `~`). `$branch` is the git branch of
   that directory (walking up to the first `.git`, directory or `gitdir:`
   file; detached HEAD or no repo is absent). `worktree` and `branch` are
   absent (`None`) when they have no value for the pane. Dead registered
   agents never appear in sidebar assignments (the footer counts are
   legacy `--ui` only). Tree
   text is control-stripped and capped at 80 codepoints; pane ids are
   guarded (unsafe or absent-from-snapshot panes are skipped).
   `tree_rank` is a zero-padded total order, so lexical sort equals
   assignment order.
3. Runs `herdr pane report-metadata <pane_id> --source agenttree
   --token tree=<text> --token tree_rank=<rank>` per assignment (no TTL),
   then `--token worktree=<detail>` and `--token branch=<name>` when
   present (else `--clear-token worktree` / `--clear-token branch`), then
   `--clear-token tree_count` always (so old live counts disappear),
   plus `--token tree_gap=` followed by the U+2060 anchor for the last
   row of a non-last Angel tree only, or `--clear-token tree_gap` for
   every other assigned pane,
   then sends the newline-delimited JSON `agent.view.set` request below
   over `$HERDR_SOCKET_PATH` (AF_UNIX): sort by the `tree_rank` token,
   keep rows where the `tree` token exists, labelled `agent-tree`.
   The reply is read (until newline/EOF) and validated: silent success
   only when there is no truthy `error` and `active` is true (top-level,
   or nested `result.active`/`data.active`); on error, inactive,
   missing-active, empty, or invalid JSON a warning
   (`agenttree: warning: agent.view.set ...`) is logged to stderr and
   sync still returns 0 (fail-open).

```json
{"id": "agenttree-view", "method": "agent.view.set", "params": {"source": "plugin:agenttree", "sort": [{"field": {"token": "tree_rank"}, "order": "asc"}], "filter": {"op": "exists", "field": {"token": "tree"}}, "label": "agent-tree"}}
```

Manifest hooks (all `--sync`, idempotent): `pane.agent_status_changed`,
`pane.agent_detected`, `pane.created`, `pane.closed`, `pane.exited`,
`pane.moved`, `tab.created`, `tab.closed`, `workspace.created`,
`workspace.closed`, plus `[[startup]]`. Focus events are deliberately not
subscribed: they fire constantly and sync does not depend on focus, so
subscribing would be a needless storm of redundant syncs.

## Keys / mouse (legacy `--ui` only; `--sync` has none)

- `j` / `↓` and `k` / `↑`: move selection (clamped, no wrap)
- `Enter` / `Space` / click: jump on a live leaf, fold/unfold a branch;
  on a real `Angel <ws>` root `Enter`/click jumps to the Angel pane
  (`<ws>:p1` or `<ws>:t1`, i.e. `row.pane_id`) and `Space`
  folds/unfolds it; on the fallback `Angel` root `Enter`/`Space`/click
  fold/unfold it only; dead leaves are no-ops
- mouse wheel or wheel button: move selection
- `q`: close this tree and keep its tab tree-free (opt-out persisted only when
  a fresh snapshot positively matches this pane to a tab; otherwise exits
  without opting out)
- `Ctrl-C`: quit the tree process only (legacy `--ensure` could bring it back; nothing in the manifest invokes it now)
- non-tty stdin/stdout: prints one render and exits 2

## Tree model

- Roots are the real Angel panes: each workspace with an Angel (an unnamed
  opencode or pi pane at `<ws>:p1` / `<ws>:t1`) gets a jumpable `Angel <ws>`
  root, and families nest under their own workspace's Angel. A synthesised
  legacy fallback `Angel` root appears only for zero-Angel trees and for
  orphans/strays (families joined to no Angel workspace, plus `Unassigned`
  rows); other unnamed panes are ordinary leaves under the fallback.
- Spine: each workspace's state-root registry (read-only: `$ORDO_PI_TMP`
  when set, else `~/.local/state/ordo/trees/<workspace>/tasks.json`;
  the live `~/.local/state/angel/tasks.json`, derived from the home
  directory so the declared macOS platform reads the same path, only when
  no state root exists) records in stages `planning`/`working`/`review`,
  joined per workspace root to live snapshot rows by exact agent `name`
  only (the same slug in two roots stays separate). Slug resolution is
  registry-membership first (longest slug
  wins), then a role-prefix parse fallback, so sliced workers and digit-ending
  slugs stay with their family. Unregistered role-prefixed live agents sharing
  a parsed slug within a workspace form an implicit family branch (live members
  only); singletons and non-role names stay Unassigned, and registry-known
  families are unchanged. For unregistered names a trailing `-<digits>` is
  read as a slice ordinal, so an unregistered slug legitimately ending in
  `-<digits>` in the same workspace shares the base slug's branch
  (registry-known slugs unaffected because resolve_slug matches first).
  A live registry agent entry may carry an optional `"parent"` (the
  parent agent name, `str | None`, recorded at spawn from the live
  spawner pane `HERDR_PANE_ID`, set only on a fresh spawn and preserved
  across reset/fresh/dispatch): it is resolved by exact raw agent name
  within the child's same workspace registry scope and family branch,
  against live safe leaves only, never by role inference, so only
  another live non-head leaf hosts a child. A live leaf with a
  resolvable live non-head parent leaf nests under it at arbitrary
  depth (children emit pre-order after their parent, siblings at every
  level in the existing status/role/name order); the family foreman
  head stays pinned at depth 1, so a child whose parent is the foreman
  stays top-level under it at depth 2. A missing, null, dead, unsafe,
  unknown, self, cyclic, cross-workspace or cross-branch parent leaves
  the leaf in the flat family layout; malformed duplicate names resolve
  to the first sorted live record, and a cycle skips the offending edge
  so every live leaf emits once; branch ids and folds are unchanged,
  and the registry stays read-only.
- Registry agents with no live pane are dead `◌` leaves under their family,
  flat under it (a recorded `"parent"` never nests a dead leaf), counted
  only in the footer `dead`. Live orphans/strangers/unnamed panes go to
  one jumpable `Unassigned` branch — every live pane and every registry
  agent appears exactly once in its workspace root.
- Status icons: blocked `✗`, working `●`, done `✓`, idle `○`, unknown/dead `◌`.
  A blocked live agent whose pane reports token `pending_question=1` renders `?`
  (branches/roots aggregate this when blocked with a pending-question leaf).
  Order: blocked > working > done > idle > unknown; branches by aggregate rank
  then label. Branches show `[live/total]` child counts (the branch's own
  foreman excluded).
- Footer (width ≥ 64): `blocked B · working W · done D · idle I · unknown U · dead X · unassigned N`;
  narrow: `✗B ●W ✓D ○I ◌U dead:X`. A ` (stale)` suffix appears when snapshot polls fail.
- Refresh: poll `herdr api snapshot` every 1s while the tree pane is focused,
  else 3s; failures keep the last good tree (with the `(stale)` footer marker).
  Heartbeat every 8s (TTL 20s).
- Tree panes themselves (this pane plus every registered tree pane) are
  excluded from the displayed rows, so a tree never lists itself. In
  `build_tree`, any row whose title/terminal_title/terminal_title_stripped/label
  exactly equals `Agent Tree` after control-stripping is likewise dropped.
- State saves are atomic (temp file + rename) and `--ensure`/`--toggle`/
  `--startup` reload-merge before saving, so a concurrent heartbeat cannot
  clobber opt-outs/folds or resurrect a pane this invocation closed. Those
  three entry points also serialize their mutating work with an flock on
  `state.lock` beside `state.json` (snapshot/state are read only after the
  lock is held; `_startup` reuses its lock for its inner `_ensure`). The
  long-running `--ui` loop is deliberately not locked — its short persists
  rely on the reload-merge above. If the lock cannot be acquired the
  entry point runs unlocked instead of failing; `flock` is released by the
  OS when a process dies, so there is no stale lock to clean up.
- A lone `ESC` keypress is harmless: input unwedges on the next byte, and a
  partial escape/mouse sequence retained beyond 32 bytes is discarded.
- Rendered lines are truncated by terminal display width (wide/fullwidth
  characters count 2, combining characters 0, ellipsis 1), and control
  characters are stripped from leaf labels at build time.

## Measured Herdr CLI (herdr 0.9.5, this machine)

Jump (J1 — measured before jump code was written):

```text
$ herdr pane --help          -> `focus` is directional only:
  herdr pane focus --direction left|right|up|down [--pane ID|--current]
$ herdr pane focus w7:pBOGUS999
usage: herdr pane focus --direction left|right|up|down [--pane ID|--current]   (exit 2)
$ herdr plugin pane focus w7:p4R     (a family pane, not a plugin pane)
{"error":{"code":"plugin_pane_not_found","message":"plugin pane not found"},...}  (exit 1)
$ herdr agent focus w7:pBOGUS999
{"error":{"code":"agent_not_found","message":"agent target w7:pBOGUS999 not found"},...} (exit 1)
$ herdr agent focus w7:p4R           (foreman-agenttree, a family pane)
{... "name":"foreman-agenttree","pane_id":"w7:p4R","focused":true ...}          (exit 0)
$ herdr agent focus w7:p1            (unnamed pane)
{... "pane_id":"w7:p1","focused":true ...}                                      (exit 0)
```

So the jump argv is `herdr agent focus <pane_id>` (targets accept unique agent
names and pane ids that currently host agents). Selection was restored to the
worker's own pane after each probe.

Other measured usage (verbatim bare-CLI listings):

```text
herdr plugin pane open --plugin ID --entrypoint ID [--placement overlay|split|tab|zoomed] [--workspace ID] [--target-pane PANE] [--direction right|down] [--cwd PATH] [--env KEY=VALUE] [--focus|--no-focus]
herdr plugin pane focus <pane_id>
herdr plugin pane close <pane_id>
herdr pane swap [--direction left|right|up|down] [--pane ID|--current] [--source-pane ID] [--target-pane ID]
herdr pane resize --direction left|right|up|down [--amount FLOAT] [--pane ID|--current]

herdr tab create [--workspace <workspace_id>] [--cwd PATH] [--label TEXT] [--env KEY=VALUE] [--focus] [--no-focus]
herdr tab focus <tab_id>
herdr tab close <tab_id>

herdr pane read <pane_id> [--source visible|recent|recent-unwrapped|detection] [--lines N] [--format text|ansi] [--ansi] [--raw]
herdr pane send-keys <pane_id> <key> [key ...]
herdr pane send-text <pane_id> <text>
```

`--width` semantics (M2, measured live): `herdr plugin pane open ... --width 32`
with `--placement split` fails —
`{"error":{"code":"invalid_params","message":"width and height are only supported when placement is popup"}}` (exit 1),
and fresh `plugin pane open --help` (herdr 0.9.5) lists no `--width`/`--height`
at all. A split open instead halves the target slot (86 of 172 columns at
measure time).

Left-dock swap/resize (measured live on a scratch tab, herdr 0.9.5):
`herdr pane swap --source-pane <opened> --target-pane <leftmost>` exchanges
the two panes' slots (sizes stay with the slot, pane_ids travel) and focuses
the source pane, despite the open's `--no-focus`. So after a successful swap
(and the resize attempt, success or failure/skipped) the pre-open focused
pane for the tab is refocused with `herdr agent focus <pane_id>` —
`plugin pane focus` only accepts plugin panes and `pane focus` is
-directional only, while `agent focus` targets regular panes. If that
`agent focus` fails (non-zero exit or no result — e.g. a plain pane with no
agent), the fallback is `herdr pane focus --direction right --pane
<opened tree>`: after the swap the tree occupies the far-left slot, so
this best-effort rightward focus from the tree lands on the original pane
only when it was the target/adjacent to the tree. No refocus runs when open/swap
fails or the focused pane is the opened tree. `pane resize --amount` is a
fraction of the parent split container, not columns: on a 172-column
container, `0.05` moved the boundary ~9 columns and `0.02` ~3–4, with the
split ratio clamped to [0.1, 0.9]. The tree therefore resizes by
`|target_width/2 - 29| / target_width`, clamped to at most `0.4` (the
achievable 0.5→0.1 / 0.5→0.9 delta), (direction `left` when the halved
slot is wider than 29 columns, else `right`), where `target_width` is the
leftmost pane's pre-split `rect.width` from the layout snapshot, landing at
~29 columns only within the clamp: for `target_width` > ~290 the 0.1 ratio
floor leaves it wider than 29 (e.g. W=344 → ~34 columns), and for
`target_width` < ~32 the 0.9 ratio ceiling leaves it below 29. Both steps are best-effort and only run on the freshly opened
pane; a swap failure leaves the right-split tree open and functional, a
resize failure leaves the swapped far-left tree at the split width.

Event/action context (M3, measured from `herdr plugin action invoke agenttree.toggle`):
the invocation context carries `correlation_id`, `focused_pane_cwd`,
`focused_pane_id`, `focused_pane_status`, `invocation_source` (`cli`),
`tab_id`, `tab_label`, `workspace_cwd`, `workspace_id`, `workspace_label`.
Target tab/workspace are always derived from the snapshot by `HERDR_PANE_ID`
when present, falling back to this context, then snapshot focus — never from
possibly-stale env tab/workspace ids (the worker pane's own env tab id disagrees
with the snapshot).

Pane read / key-send (M5, measured live): `herdr pane read <tree_pane>`
returns the rendered tree as text; `herdr pane send-text <tree_pane> j` moves
the selection, `send-keys ... Enter` jumps to the selected leaf, an SGR mouse
press sent as literal text selects and jumps, and `send-text ... q` closes the
tree and persists the tab opt-out.

Concurrency note: `--ensure`/`--toggle`/`--startup` hold the `state.lock`
flock for their whole mutating section, so simultaneous
`workspace.focused` + `tab.focused` ensures no longer race inside it: the
second waits, then re-reads snapshot/state fresh and normally finds the
first's registered tree. The dedupe below remains as a backstop for any
race outside that lock (including the unlocked fallback when the lock
cannot be acquired). `--ensure` (and
`--toggle`) parse the opened pane id from `plugin pane open` stdout, register
and persist it immediately, then re-scan after reloading the on-disk
registry and converge deterministically on the smallest pane_id among fresh
panes (the just-opened one when it is the only candidate); a stale pane is
never elected keeper and titles are never compared. If the opened id cannot
be parsed from stdout, a before/after snapshot id-diff registers the pane
only when exactly one new pane id appears; if that is ambiguous, nothing is
closed on the rescan and the next ensure dedupes the registered fresh panes.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

## Not built (deliberately)

Colours/config file, toggle-all action,
git rows, pane rename/create/colour, spawn/dispatch or any
registry write, upstream code copy, tab-close from `--ui`.

## License

This project is licensed under the GNU General Public License v3.0 (GPL-3.0). See [LICENSE](LICENSE) for the full text.
