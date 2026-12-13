# Agent Tree (Herdr plugin)

A docked per-product agent tree for [Herdr](https://herdr.dev): per-workspace
`Angel <ws>` roots (plus a legacy fallback `Angel` root) over ordo foreman
families, with live status icons, folding,
keyboard/mouse jump, and footer counts. One stdlib-only Python script,
`agent_tree.py`; upstream https://github.com/dboeter/herdr-agent-tree is a
behaviour reference only (no upstream code copied).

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
| `--ui` | docked pane (`[[panes]]` entrypoint `tree`) | raw-terminal tree UI; registers itself + heartbeat in state; never self-closes when it is the tab's only pane |
| `--ensure` | `tab.created`, `tab.focused`, `workspace.focused`, `workspace.created` events | dock one tree in the target tab unless opted out / tab too narrow / zoomed |
| `--toggle` | `agenttree.toggle` action | close + opt-out if a fresh tree is present, else clear opt-out and open; shares `--ensure`'s layout/zoom/min-width gate, and returns 0 without opening, closing, or changing opt-out when the gate fails |
| `--startup` | `[[startup]]` | prune registry entries to live panes first, close corroborated stale trees in every tab, then ensure the focused tab (waiting briefly for its layout) |

Pane-closing safety: a pane is closed only when a registry entry exists, is
expired/invalid, and the pane's title/terminal_title/label still says
`Agent Tree` — and only via `herdr plugin pane close` (never generic
`pane close`). A pane with no registry entry is never closed, whatever its
title says; crash-orphan trees are left for manual close (Herdr has no
plugin-pane list API). The registry entry is dropped only when the close is
confirmed, or a fresh snapshot shows the pane gone.

State lives in `$HERDR_PLUGIN_STATE_DIR/state.json`:
`{"folded": [...], "opt_out_tabs": [...], "tree_panes": {pane_id: {"tab_id": ..., "ts": ...}}}`.
No config file, no side setting: the tree always docks as a right split of the
target tab's leftmost pane.

## Keys / mouse

- `j` / `↓` and `k` / `↑`: move selection (clamped, no wrap)
- `Enter` / `Space` / click: jump on a live leaf, fold/unfold a branch;
  on a root (`Angel <ws>` or the fallback `Angel`) fold/unfold that root
  only; dead leaves are no-ops
- mouse wheel or wheel button: move selection
- `q`: close this tree and keep its tab tree-free (opt-out persisted only when
  a fresh snapshot positively matches this pane to a tab; otherwise exits
  without opting out)
- `Ctrl-C`: quit the tree process only (auto-dock may bring it back)
- non-tty stdin/stdout: prints one render and exits 2

## Tree model

- Roots are the real Angel panes: each workspace with an Angel (an unnamed
  opencode pane at `<ws>:p1` / `<ws>:t1`) gets a non-jumpable `Angel <ws>`
  root, and families nest under their own workspace's Angel. A synthesised
  legacy fallback `Angel` root appears only for zero-Angel trees and for
  orphans/strays (families joined to no Angel workspace, plus `Unassigned`
  rows); other unnamed panes are ordinary leaves under the fallback.
- Spine: registry (`~/.local/state/angel/tasks.json`, derived from the home
  directory so the declared macOS platform reads the same path, read-only) records in
  stages `planning`/`working`/`review`, joined to live snapshot rows by exact
  agent `name` only. Slug resolution is registry-membership first (longest slug
  wins), then a role-prefix parse fallback, so sliced workers and digit-ending
  slugs stay with their family.
- Registry agents with no live pane are dead `?` leaves under their family,
  counted only in the footer `dead`. Live orphans/strangers/unnamed panes go to
  one jumpable `Unassigned` branch — every live pane and every live-registry
  agent appears exactly once.
- Status icons: blocked `✗`, working `●`, done `✓`, idle `○`, unknown/dead `?`.
  Order: blocked > working > done > idle > unknown; branches by aggregate rank
  then label. Branches show `[live/total]` child counts.
- Footer (width ≥ 64): `blocked B · working W · done D · idle I · unknown U · dead X · unassigned N`;
  narrow: `✗B ●W ✓D ○I ?U dead:X`. A ` (stale)` suffix appears when snapshot polls fail.
- Refresh: poll `herdr api snapshot` every 1s while the tree pane is focused,
  else 3s; failures keep the last good tree (with the `(stale)` footer marker).
  Heartbeat every 8s (TTL 20s).
- Tree panes themselves (this pane plus every registered tree pane) are
  excluded from the displayed rows, so a tree never lists itself. In
  `build_tree`, any row whose title/terminal_title/terminal_title_stripped/label
  exactly equals `Agent Tree` after control-stripping is likewise dropped.
- State saves are atomic (temp file + rename) and `--ensure`/`--toggle`/
  `--startup` reload-merge before saving, so a concurrent heartbeat cannot
  clobber opt-outs/folds or resurrect a pane this invocation closed.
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
herdr plugin pane open --plugin ID --entrypoint ID [--placement overlay|popup|split|tab|zoomed] [--width SIZE] [--height SIZE] [--workspace ID] [--target-pane PANE] [--direction right|down] [--cwd PATH] [--env KEY=VALUE] [--focus|--no-focus]
herdr plugin pane focus <pane_id>
herdr plugin pane close <pane_id>

herdr tab create [--workspace <workspace_id>] [--cwd PATH] [--label TEXT] [--env KEY=VALUE] [--focus] [--no-focus]
herdr tab focus <tab_id>
herdr tab close <tab_id>

herdr pane read <pane_id> [--source visible|recent|recent-unwrapped|detection] [--lines N] [--format text|ansi] [--ansi] [--raw]
herdr pane send-keys <pane_id> <key> [key ...]
herdr pane send-text <pane_id> <text>
```

`--width` semantics (M2, measured live): `herdr plugin pane open ... --width 32`
with `--placement split` fails —
`{"error":{"code":"invalid_params","message":"width and height are only supported when placement is popup"}}` (exit 1).
Omitting `--width` opens a 50% split (86 of 172 columns at measure time), so
the tree passes no width for split placement.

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

Concurrency note: simultaneous `workspace.focused` + `tab.focused` ensures can
each open a tree before the other's registration is visible. `--ensure` (and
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

Real Angel jump, side configuration, colours/config file, toggle-all action,
event subscription, git rows, pane rename/create/colour, spawn/dispatch or any
registry write, upstream code copy, state locking, tab-close from `--ui`.
