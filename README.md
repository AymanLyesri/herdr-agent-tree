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
| `--ensure` | `tab.created`, `tab.focused`, `workspace.focused`, `workspace.created` events | dock one tree as the target tab's left dock (~29 columns, clamp-bounded; see below) unless opted out / tab too narrow / zoomed |
| `--toggle` | `agenttree.toggle` action | close + opt-out if a fresh tree is present, else clear opt-out and open as the left dock; shares `--ensure`'s layout/zoom/min-width gate, and returns 0 without opening, closing, or changing opt-out when the gate fails |
| `--startup` | `[[startup]]` | prune registry entries to live panes first, close corroborated stale trees in every tab, then ensure the focused tab (waiting briefly for its layout, left dock as above) |

Pane-closing safety: a pane is closed only when a registry entry exists, is
expired/invalid, and the pane's title/terminal_title/label still says
`Agent Tree` — and only via `herdr plugin pane close` (never generic
`pane close`). A pane with no registry entry is never closed, whatever its
title says; crash-orphan trees are left for manual close (Herdr has no
plugin-pane list API). The registry entry is dropped only when the close is
confirmed, or a fresh snapshot shows the pane gone.

State lives in `$HERDR_PLUGIN_STATE_DIR/state.json`:
`{"folded": [...], "opt_out_tabs": [...], "tree_panes": {pane_id: {"tab_id": ..., "ts": ...}}}`.
No config file, no side setting: the tree always docks at the far left of its
tab. It opens as a right split of the target tab's leftmost pane (Herdr split
placement only offers `right|down`), then the freshly opened pane is swapped
with that leftmost pane into the far-left slot and resized to ~29 columns
(subject to Herdr's [0.1, 0.9] split-ratio clamp; see Measured below), and
focus is restored to the pre-open focused pane (swap alone would focus the
tree): `agent focus` first, and if that fails a directional `pane focus
--direction right` from the tree (below). If the swap fails the tree stays
open as that right split; if only the resize fails it stays in the far-left
slot at the split width.

## Keys / mouse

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
- `Ctrl-C`: quit the tree process only (auto-dock may bring it back)
- non-tty stdin/stdout: prints one render and exits 2

## Tree model

- Roots are the real Angel panes: each workspace with an Angel (an unnamed
  opencode or pi pane at `<ws>:p1` / `<ws>:t1`) gets a jumpable `Angel <ws>`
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
event subscription, git rows, pane rename/create/colour, spawn/dispatch or any
registry write, upstream code copy, tab-close from `--ui`.
