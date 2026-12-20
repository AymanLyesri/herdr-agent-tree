#!/usr/bin/env python3
"""Herdr agent-tree plugin: pure tree model + thin docked UI (stdlib only)."""

import contextlib
import copy
import fcntl
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

# --- pure model -------------------------------------------------------------
# shortcut: synthesised "angel" root is the legacy zero-Angel/orphan/stray fallback only; real roots are per-workspace Angel panes

LIVE_STAGES = {"planning", "working", "review"}
ROLES = {"foreman", "planner", "worker", "reviewer", "scout"}
ROLE_RANK = {"foreman": 0, "planner": 1, "worker": 2, "reviewer": 3, "scout": 4}
PENDING_QUESTION_TOKEN = "pending_question"
UNKNOWN_ICON = "◌"
STATUS_RANK = {"blocked": 0, "working": 1, "done": 2, "idle": 3, "unknown": 4}
STATUS_ICON = {"blocked": "✗", "working": "●", "done": "✓", "idle": "○", "unknown": UNKNOWN_ICON}
RANK_STATUS = {rank: status for status, rank in STATUS_RANK.items()}

REGISTRY_PATH = str(Path.home() / ".local" / "state" / "angel" / "tasks.json")
STATE_TREES_DIR = str(Path.home() / ".local" / "state" / "ordo" / "trees")
HEARTBEAT_SECONDS = 8.0
HEARTBEAT_TTL_MS = 20000
MIN_TAB_WIDTH = 84
TREE_TARGET_WIDTH = 29  # columns; probe-measured resize target (see _dock_tree_left)


@dataclass
class RegistrySet:
    by_ws: dict = field(default_factory=dict)


@dataclass
class Node:
    id: str
    kind: str  # root | branch | leaf
    label: str
    pane_id: object = None
    status: str = "unknown"
    role: str = "other"
    depth: int = 0
    branch_id: str = ""
    jumpable: bool = False
    live_children: int = 0
    total_children: int = 0
    children: list = field(default_factory=list)
    question: bool = False


def _agents_of(record):
    """name -> role for one registry record (dict and legacy shapes)."""
    if not isinstance(record, dict):
        return {}
    agents = record.get("agents") or {}
    out = {}
    if isinstance(agents, dict):
        for key, val in agents.items():
            if isinstance(val, dict):
                out[str(key)] = str(val.get("role") or "other")
            elif isinstance(val, str):  # legacy role -> name
                out[val] = str(key)
            else:
                out[str(key)] = "other"
    elif isinstance(agents, (list, tuple, set)):
        for item in agents:
            if isinstance(item, str):
                out[item] = "other"
            elif isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = str(item.get("role") or "other")
    return out


def build_live_index(registry):
    """slug -> {name: role} for live-stage records only."""
    index = {}
    if not isinstance(registry, dict):
        return index
    for slug, record in registry.items():
        if isinstance(record, dict) and record.get("stage") in LIVE_STAGES:
            index[str(slug)] = _agents_of(record)
    return index


def build_parent_index(registry):
    """agent name -> recorded parent name for one live-stage record.

    Reads only "parent" strings from dict agent entries (no pane fields);
    missing, null, non-string or empty parents are ignored.
    """
    index = {}
    if not isinstance(registry, dict):
        return index
    for slug in sorted(registry):
        record = registry[slug]
        if not isinstance(record, dict) or record.get("stage") not in LIVE_STAGES:
            continue
        agents = record.get("agents")
        if not isinstance(agents, dict):
            continue
        for key, entry in agents.items():
            if not isinstance(entry, dict):
                continue
            parent = entry.get("parent")
            if isinstance(parent, str) and parent:
                index[str(key)] = parent
    return index


def resolve_slug(name, live_names):
    """Exact registry membership first, then role-prefix parse fallback.

    live_names: {slug: set(names)} (normalised once by build_tree).
    """
    if not name or not isinstance(name, str) or not isinstance(live_names, dict):
        return None
    index = live_names
    exact = [slug for slug, names in index.items()
             if isinstance(names, set) and name in names]
    if exact:
        return sorted(exact, key=lambda s: (-len(s), s))[0]
    if "-" not in name:
        return None
    role, rest = name.split("-", 1)
    if role not in ROLES:
        return None
    candidates = [
        slug for slug in index
        if slug == rest or (rest.startswith(slug + "-") and rest[len(slug) + 1:].isdigit())
    ]
    if not candidates:
        return None
    return sorted(candidates, key=lambda s: (-len(s), s))[0]


def _strip_controls(text):
    return "".join(ch for ch in str(text) if 32 <= ord(ch) != 127)


def _prefix_role(name):
    if name and "-" in name:
        prefix = name.split("-", 1)[0]
        if prefix in ROLES:
            return prefix
    return "other"


def _synthetic_slug(name):
    """Canonical slug for an unregistered role-prefixed name, else None."""
    if not name or "-" not in name or _prefix_role(name) == "other":
        return None
    rest = name.split("-", 1)[1]
    while "-" in rest:
        head, tail = rest.rsplit("-", 1)
        if not tail.isdigit():
            break
        rest = head
    return rest or None


def _leaf_sort_key(node):
    return (STATUS_RANK.get(node.status, 4), ROLE_RANK.get(node.role, 5),
            node.label.lower(), node.pane_id or "")


def _branch_status(leaves):
    live_ranks = [STATUS_RANK.get(leaf.status, 4) for leaf in leaves if leaf.pane_id is not None]
    return RANK_STATUS[min(live_ranks)] if live_ranks else "unknown"


def _has_pending_question(row, status):
    tokens = row.get("tokens") if isinstance(row, dict) else None
    return (status == "blocked" and isinstance(tokens, dict)
            and tokens.get(PENDING_QUESTION_TOKEN) == "1")


def _branch_question(status, leaves):
    return status == "blocked" and any(
        leaf.pane_id is not None and leaf.question for leaf in leaves)


def _child_counts(leaves, label):
    """(live, total) children of a branch, excluding its own foreman leaf."""
    own = next((leaf for leaf in leaves if leaf.role == "foreman" and leaf.label == label), None)
    kids = [leaf for leaf in leaves if leaf is not own]
    return sum(1 for leaf in kids if leaf.pane_id is not None), len(kids)


def _is_tree_row(row):
    return any(row.get(f) is not None and _strip_controls(row.get(f)) == "Agent Tree"
               for f in ("title", "terminal_title", "terminal_title_stripped", "label"))


def _angel_ws(row):
    pane = row.get("pane_id")
    if not isinstance(pane, str) or ":" not in pane:
        return None
    prefix, suffix = pane.rsplit(":", 1)
    if not prefix or suffix != "p1":
        return None
    tab = row.get("tab_id")
    if not isinstance(tab, str) or ":" not in tab:
        return None
    tprefix, tsuffix = tab.rsplit(":", 1)
    if tsuffix != "t1" or tprefix != prefix:
        return None
    ws = row.get("workspace_id")
    if not isinstance(ws, str) or not ws or ws != prefix:
        return None
    name = row.get("name") if isinstance(row.get("name"), str) and row.get("name") else None
    if name and _strip_controls(name):
        return None
    if row.get("interactive_ready") is True:
        return None
    sess = row.get("agent_session")
    if row.get("agent") in ("opencode", "pi") or (isinstance(sess, dict) and sess.get("agent") in ("opencode", "pi")):
        return prefix
    return None


def _row_ws(row):
    ws = row.get("workspace_id")
    if isinstance(ws, str) and ws:
        return ws
    pane = row.get("pane_id")
    if isinstance(pane, str) and ":" in pane:
        prefix = pane.split(":", 1)[0]
        return prefix or None
    return None


def _ws_key(ws):
    """Normalized workspace key: same sanitizer as orq's state tree key."""
    key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(ws or "")).strip("._-")
    return key or "unscoped"


def build_tree(registry, agents):
    scoped = isinstance(registry, RegistrySet)
    sources = registry.by_ws if scoped else {None: registry if isinstance(registry, dict) else {}}
    live_index = {scope: build_live_index(reg) for scope, reg in sources.items()}
    live_names = {scope: {slug: set(names) for slug, names in index.items()}
                  for scope, index in live_index.items()}
    parent_index = {(scope, str(slug)): build_parent_index({slug: record})
                    for scope, reg in sources.items() for slug, record in reg.items()}

    def scope_of(row):
        return _ws_key(_row_ws(row)) if scoped else None

    angel_rows = {}
    name_to_row = {}
    for row in agents or []:
        if not isinstance(row, dict) or _is_tree_row(row):
            continue
        ws = _angel_ws(row)
        if ws is not None and ws not in angel_rows:
            angel_rows[ws] = row
        nm = row.get("name") if isinstance(row.get("name"), str) and row.get("name") else None
        if nm:
            nm = _strip_controls(nm) or None
        if nm and nm not in name_to_row:
            name_to_row[nm] = row
    angel_panes = {r.get("pane_id") for r in angel_rows.values()}

    families = {}
    for scope in sorted(sources, key=lambda key: key or ""):
        index = live_index[scope]
        for slug in sorted(index):
            agents_map = index[slug]
            if not agents_map:
                continue
            foremen = sorted(n for n, r in agents_map.items() if r == "foreman")
            families[(scope, slug)] = {
                "label": _strip_controls(foremen[0] if foremen else slug), "leaves": []}
    slug_counts = {}
    for _scope, slug in families:
        slug_counts[slug] = slug_counts.get(slug, 0) + 1

    def family_branch_id(scope, slug):
        if not scoped or slug_counts.get(slug, 0) <= 1:
            return f"slug:{slug}"
        ws_part = scope or ""
        return f"slug:live:{len(ws_part)}:{ws_part}:{slug}"

    unassigned = []
    named_leaves = {}  # (scope, slug) -> raw agent name -> live leaf
    synthetic_candidates = []  # (leaf, ws, canonical slug) for unregistered role names
    synthetic_ws = {}  # synthetic branch_id -> its own workspace
    synthetic_branches = []
    seen_names = {}
    for row in agents or []:
        if not isinstance(row, dict):
            continue
        if _is_tree_row(row):
            continue
        pane_id = row.get("pane_id")
        if isinstance(pane_id, str) and pane_id in angel_panes:
            continue
        status = row.get("agent_status") or row.get("status") or "unknown"
        if status not in STATUS_ICON:
            status = "unknown"
        question = pane_id is not None and _has_pending_question(row, status)
        name = row.get("name") if isinstance(row.get("name"), str) and row.get("name") else None
        if name:
            name = _strip_controls(name) or None
        if name:
            scope = scope_of(row)
            index = live_index.get(scope) or {}
            slug = resolve_slug(name, live_names.get(scope) or {})
            seen_names.setdefault(scope, set()).add(name)
            if slug is not None and (scope, slug) in families:
                leaf = Node(id=f"leaf:{pane_id or name}", kind="leaf", label=name,
                            pane_id=pane_id, status=status,
                            role=index[slug].get(name) or _prefix_role(name),
                            depth=2, branch_id=family_branch_id(scope, slug),
                            jumpable=bool(pane_id), question=question)
                families[(scope, slug)]["leaves"].append(leaf)
                named_leaves.setdefault((scope, slug), {}).setdefault(name, leaf)
            else:
                leaf = Node(id=f"leaf:{pane_id or name}", kind="leaf", label=name,
                            pane_id=pane_id, status=status, role=_prefix_role(name),
                            depth=2, branch_id="unassigned", jumpable=bool(pane_id),
                            question=question)
                unassigned.append(leaf)
                canonical = _synthetic_slug(name)
                if canonical and pane_id is not None:
                    synthetic_candidates.append((leaf, _row_ws(row), canonical))
        else:
            title = row.get("terminal_title_stripped") or row.get("terminal_title") or ""
            label = _strip_controls(f"{pane_id} {title}".strip() if pane_id else str(title).strip())
            unassigned.append(Node(id=f"leaf:{pane_id or label}", kind="leaf", label=label,
                                   pane_id=pane_id, status=status, role="other",
                                   depth=2, branch_id="unassigned", jumpable=bool(pane_id),
                                   question=question))

    synth_groups = {}
    for leaf, ws, canonical in synthetic_candidates:
        synth_groups.setdefault((ws, canonical), []).append(leaf)
    grouped = set()
    for (ws, canonical), members in synth_groups.items():
        if len(members) < 2:
            continue
        group_leaves = sorted(members, key=_leaf_sort_key)
        foremen = sorted(m.label for m in group_leaves if m.role == "foreman")
        ws_part = ws or ""
        branch_id = f"slug:{len(ws_part)}:{ws_part}:{canonical}"
        for leaf in group_leaves:
            leaf.branch_id = branch_id
            grouped.add(id(leaf))
        synthetic_ws[branch_id] = ws
        label = foremen[0] if foremen else canonical
        live_children, total_children = _child_counts(group_leaves, label)
        synth_status = _branch_status(group_leaves)
        synthetic_branches.append(Node(id=branch_id, kind="branch",
                                       label=label,
                                       pane_id=None, status=synth_status,
                                       role="other", depth=1, branch_id=branch_id, jumpable=False,
                                       live_children=live_children,
                                       total_children=total_children, children=group_leaves,
                                       question=_branch_question(synth_status, group_leaves)))
    if grouped:
        unassigned = [leaf for leaf in unassigned if id(leaf) not in grouped]

    for (scope, slug), fam in families.items():
        for name, role in live_index[scope][slug].items():
            seen = seen_names.setdefault(scope, set())
            if name in seen:
                continue
            seen.add(name)
            dead_id = f"leaf:dead:{name}" if not scoped else f"leaf:dead:{scope}:{name}"
            fam["leaves"].append(Node(id=dead_id, kind="leaf", label=_strip_controls(name),
                                      pane_id=None, status="unknown", role=role,
                                      depth=2, branch_id=family_branch_id(scope, slug),
                                      jumpable=False))

    def nest_leaves(branch_node, named, parent_of):
        """Link live non-head leaves under their recorded live parent leaf."""
        hosts = {name: leaf for name, leaf in named.items()
                 if _safe_pane_id(leaf.pane_id)}
        head = next((leaf for leaf in hosts.values()
                     if leaf.role == "foreman" and leaf.label == branch_node.label), None)
        for name in sorted(hosts):
            child = hosts[name]
            if child is head:
                continue
            parent_name = parent_of.get(name)
            if not parent_name or parent_name == name:
                continue
            host = hosts.get(parent_name)
            if host is None or host is head:
                continue
            chain = set()
            cursor = parent_name
            cyclic = False
            while cursor:
                if cursor == name:
                    cyclic = True
                    break
                if cursor in chain:
                    break
                chain.add(cursor)
                cursor = parent_of.get(cursor)
            if cyclic:
                continue
            for i, leaf in enumerate(branch_node.children):
                if leaf is child:
                    del branch_node.children[i]
                    break
            host.children.append(child)

        def order(children, depth):
            children.sort(key=_leaf_sort_key)
            for leaf in children:
                leaf.depth = depth
                order(leaf.children, depth + 1)

        order(branch_node.children, 2)

    branches = []  # (node, ws source): ("ws", workspace) or ("resolve", slug)
    for (scope, slug), fam in families.items():
        leaves = sorted(fam["leaves"], key=_leaf_sort_key)
        branch_id = family_branch_id(scope, slug)
        live_children, total_children = _child_counts(leaves, fam["label"])
        branch_status = _branch_status(leaves)
        node = Node(id=branch_id, kind="branch", label=fam["label"], pane_id=None,
                    status=branch_status, role="other", depth=1,
                    branch_id=branch_id, jumpable=False,
                    live_children=live_children,
                    total_children=total_children, children=leaves,
                    question=_branch_question(branch_status, leaves))
        nest_leaves(node, named_leaves.get((scope, slug), {}),
                    parent_index.get((scope, slug)) or {})
        branches.append((node, ("ws", scope) if scoped else ("resolve", slug)))
    for node in synthetic_branches:
        branches.append((node, ("ws", synthetic_ws[node.id])))
    unassigned_branch = None
    if unassigned:
        leaves = sorted(unassigned, key=_leaf_sort_key)
        unassigned_status = _branch_status(leaves)
        unassigned_branch = Node(id="unassigned", kind="branch", label="Unassigned", pane_id=None,
                                 status=unassigned_status, role="other", depth=1,
                                 branch_id="unassigned", jumpable=False,
                                 live_children=sum(1 for leaf in leaves if leaf.pane_id is not None),
                                 total_children=len(leaves), children=leaves,
                                 question=_branch_question(unassigned_status, leaves))
    branch_key = lambda b: (STATUS_RANK.get(b.status, 4), b.label.lower(), b.id)

    def resolve_ws(slug):
        agents_map = live_index[None][slug]
        foremen = sorted(n for n, r in agents_map.items() if r == "foreman")
        for tier in (foremen, sorted(agents_map)):
            for nm in tier:
                r = name_to_row.get(nm)
                if r is None:
                    continue
                ws = _row_ws(r)
                if ws:
                    return ws
        return None

    angel_key_ws = {}
    for ws in sorted(angel_rows):
        angel_key_ws.setdefault(_ws_key(ws), ws)
    children_by_ws = {ws: [] for ws in angel_rows}
    fallback_children = []
    orphan_exists = False
    for branch, (source, value) in branches:
        ws = resolve_ws(value) if source == "resolve" else value
        target = None
        if ws is not None:
            if scoped:
                target = angel_key_ws.get(_ws_key(ws))
            elif ws in children_by_ws:
                target = ws
        if target is not None:
            children_by_ws[target].append(branch)
        else:
            fallback_children.append(branch)
            orphan_exists = True
    if unassigned_branch is not None:
        fallback_children.append(unassigned_branch)
    for lst in children_by_ws.values():
        lst.sort(key=branch_key)
    fallback_children.sort(key=branch_key)

    def flat_leaves(nodes):
        out = []
        stack = list(nodes)
        while stack:
            node = stack.pop()
            out.append(node)
            stack.extend(node.children)
        return out

    roots = []
    for ws in sorted(angel_rows):
        row = angel_rows[ws]
        ws_branches = children_by_ws[ws]
        desc = [leaf for b in ws_branches for leaf in flat_leaves(b.children)]
        if any(leaf.pane_id is not None for leaf in desc):
            status = _branch_status(desc)
        else:
            status = row.get("agent_status") or row.get("status") or "unknown"
            if status not in STATUS_ICON:
                status = "unknown"
        roots.append(Node(id=f"angel:{ws}", kind="root", label=f"Angel {_strip_controls(ws)}",
                          pane_id=row.get("pane_id"), status=status, role="other", depth=0,
                          branch_id=f"angel:{ws}", jumpable=bool(row.get("pane_id")),
                          live_children=sum(1 for leaf in desc if leaf.pane_id is not None),
                          total_children=len(desc), children=ws_branches,
                          question=_branch_question(status, desc)))
    if not angel_rows or orphan_exists or unassigned_branch is not None:
        desc = [leaf for b in fallback_children for leaf in flat_leaves(b.children)]
        fallback_status = _branch_status(desc)
        roots.append(Node(id="angel", kind="root", label="Angel", pane_id=None,
                          status=fallback_status, role="other", depth=0,
                          branch_id="angel", jumpable=False,
                          live_children=sum(1 for leaf in desc if leaf.pane_id is not None),
                          total_children=len(desc), children=fallback_children,
                          question=_branch_question(fallback_status, desc)))
    return roots


def visible_rows(roots, folded):
    if roots is None:
        return []
    folded = set(folded or [])
    rows = []

    def walk(nodes):
        for node in nodes:
            rows.append(node)
            walk(node.children)

    for root in roots:
        if root is None:
            continue
        rows.append(root)
        if root.branch_id in folded:
            continue
        for branch in root.children:
            rows.append(branch)
            if branch.id not in folded:
                walk(branch.children)
    return rows


def toggle_fold(folded, branch_id):
    result = set(folded or [])
    known = branch_id in ("angel", "unassigned") or (
        isinstance(branch_id, str) and (
            (branch_id.startswith("slug:") and len(branch_id) > 5) or
            (branch_id.startswith("angel:") and len(branch_id) > 6)))
    if known:
        result.discard(branch_id) if branch_id in result else result.add(branch_id)
    return frozenset(result)


def _activation_action(row, intent):
    # intent: "enter" | "space" | "click"; jumpable roots jump on enter/click, fold on space.
    if row.kind in ("root", "branch"):
        if row.kind == "root" and row.jumpable and intent in ("enter", "click"):
            return "jump"
        return "fold"
    return "jump" if row.jumpable else "noop"


def move_selection(rows, sel, delta):
    if not rows:
        return 0
    return max(0, min(int(sel) + int(delta), len(rows) - 1))


def preserve_selection(old_id, rows, old_index):
    if not rows:
        return 0
    if old_id is not None:
        for i, row in enumerate(rows):
            if row.id == old_id:
                return i
    return max(0, min(int(old_index or 0), len(rows) - 1))


def footer_counts(roots):
    counts = {"blocked": 0, "working": 0, "done": 0, "idle": 0,
              "unknown": 0, "live": 0, "dead": 0, "unassigned": 0}
    if roots is None:
        stack = []
    else:
        stack = [b for r in roots if r is not None for b in r.children]
    while stack:
        node = stack.pop()
        if node.kind == "leaf":
            if node.pane_id is not None:
                counts["live"] += 1
                counts[node.status if node.status in counts else "unknown"] += 1
                if node.branch_id == "unassigned":
                    counts["unassigned"] += 1
            else:
                counts["dead"] += 1
        stack.extend(node.children)
    return counts


def format_footer(counts, width):
    c = counts or {}
    if width is None or width >= 64:
        text = (f"blocked {c.get('blocked', 0)} · working {c.get('working', 0)} · "
                f"done {c.get('done', 0)} · idle {c.get('idle', 0)} · "
                f"unknown {c.get('unknown', 0)} · dead {c.get('dead', 0)}")
        if c.get("unassigned", 0) > 0:
            text += f" · unassigned {c['unassigned']}"
        return text
    text = (f"✗{c.get('blocked', 0)} ●{c.get('working', 0)} ✓{c.get('done', 0)} "
            f"○{c.get('idle', 0)} ◌{c.get('unknown', 0)} dead:{c.get('dead', 0)}")
    if c.get("unassigned", 0) > 0:
        text += f" unass:{c['unassigned']}"
    return text


def _is_agent_row(row):
    return bool(row.get("agent") or row.get("agent_session") or row.get("name")
                or row.get("agent_status") is not None)


def _row_cwd(row):
    for key in ("cwd", "foreground_cwd"):
        val = row.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _worktree_label(cwd):
    path = cwd.rstrip("/") or "/"
    if path == os.path.expanduser("~"):
        return "~"
    return os.path.basename(path) or path


def _git_branch(cwd, cache):
    """Branch name of cwd's repo, walking up to the first .git; None if none/detached."""
    path = os.path.abspath(cwd)
    if path in cache:
        return cache[path]
    branch = None
    while True:
        dotgit = os.path.join(path, ".git")
        gitdir = None
        if os.path.isdir(dotgit):
            gitdir = dotgit
        elif os.path.isfile(dotgit):
            try:
                with open(dotgit, encoding="utf-8", errors="replace") as fh:
                    line = fh.readline().strip()
            except OSError:
                line = ""
            if line.startswith("gitdir:"):
                target = line[len("gitdir:"):].strip()
                if target:
                    gitdir = target if os.path.isabs(target) else os.path.join(path, target)
        if gitdir:
            try:
                with open(os.path.join(gitdir, "HEAD"), encoding="utf-8", errors="replace") as fh:
                    head = fh.readline().strip()
            except OSError:
                head = ""
            prefix = "ref: refs/heads/"
            if head.startswith(prefix):
                branch = head[len(prefix):].strip() or None
            break
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    cache[path] = branch
    return branch


def sidebar_assignments(registry, agents, _membership_filtered=False):
    """Ordered 6-tuples for live panes: (pane_id, tree_text, rank_text,
    has_tree_gap, worktree, branch).

    `worktree` is the basename of the row's cwd (fallback foreground_cwd;
    exact $HOME is `~`), `branch` the git branch of that cwd; each is
    None when absent.

    `agents` is a live row list (see build_tree) or a snapshot dict.
    Two-line tree geometry, in rendered columns C (0-based from row
    start): a node at depth d has its status glyph at C=1+4d, its title
    connector at C=3+4d (d>=1), title label at C=6+4d (root label C=3),
    and detail text at C=9+4d. Rails sit on connector columns R(k)=3+4k:
    the title line carries each ancestor level k in 1..d-1 that is not a
    last sibling; the detail line carries the same ancestors, the
    own-level rail at R(d) (d>=1, not last sibling) and the children rail
    at R(d+1) (node has emitted children). The title token starts at C=1
    and the detail token at C=3, so each compensates for herdr's fixed
    indent. The glyph is the emitted pane's own live agent_status.
    Last-row determination uses only emitted rows. The live foreman leaf
    carries its branch line (`├─ foreman-x`); a family whose foreman is
    dead or unsafe has no branch row: its live leaves emit at depth 1
    under the Angel root, with is_last computed across all depth-1
    siblings of that root. A live leaf recorded with a live parent nests
    under it at arbitrary depth (pre-order, parent before descendants);
    the foreman stays depth 1 and a child of it stays depth 2. Missing,
    dead, unsafe, out-of-scope or cyclic parents keep the flat layout.
    Dead registry agents
    appear nowhere (never as assignments). Unassigned leaves whose
    workspace has a real Angel attach under that Angel as depth-1 leaves
    (no branch header); otherwise they stay under the fallback root.
    Space-leading text is prefixed with U+2060, then capped at 80
    codepoints incl. the anchor. `has_tree_gap` is True only on the last
    emitted row of each non-last emitted real Angel tree.
    """
    if isinstance(agents, dict):
        agents = _live_rows(agents, exclude=_sidebar_exclude())
    if agents:
        agents = [row for row in agents if isinstance(row, dict)
                  and (_membership_filtered or _is_agent_row(row))]
    roots = build_tree(registry, agents) or []
    pane_ws = {}
    pane_cwds = {}
    pane_status = {}
    pane_question = {}
    for row in agents or []:
        pane = row.get("pane_id") if isinstance(row, dict) else None
        if not isinstance(pane, str):
            continue
        if pane not in pane_ws:
            ws = _row_ws(row)
            if ws:
                pane_ws[pane] = ws
        if pane not in pane_cwds and (cwd := _row_cwd(row)):
            pane_cwds[pane] = cwd
        if pane not in pane_status:
            status = row.get("agent_status") or row.get("status") or "unknown"
            pane_status[pane] = status if status in STATUS_ICON else "unknown"
            pane_question[pane] = _has_pending_question(row, pane_status[pane])
    real_by_ws = {r.id[len("angel:"):]: r for r in roots if r.id.startswith("angel:")}
    attached = {}
    deferred = []
    per_root = []
    for root in roots:
        entries = []
        for branch in root.children or []:
            if branch.branch_id == "unassigned":
                for leaf in branch.children or []:
                    if leaf.pane_id is None:
                        continue
                    target = (real_by_ws.get(pane_ws.get(leaf.pane_id))
                              if isinstance(leaf.pane_id, str) else None)
                    if target is not None:
                        attached.setdefault(target.id, []).append(leaf)
                    else:
                        deferred.append(leaf)
                continue
            live = [leaf for leaf in branch.children if leaf.pane_id is not None]
            if not live:
                continue
            foreman = None
            for leaf in live:
                if leaf.role == "foreman" and leaf.label == branch.label:
                    foreman = leaf
                    break
            entries.append((branch, live, foreman))
        per_root.append((root, entries))

    out = []
    seen = set()

    def emit(pane_id, depth, label, ancestors=(), is_last=True):
        if not _safe_pane_id(pane_id) or pane_id in seen:
            return None
        seen.add(pane_id)
        node = {"pane": pane_id, "depth": depth, "label": label,
                "ancestors": list(ancestors), "is_last": is_last,
                "has_children": False,
                "status": pane_status.get(pane_id, "unknown"),
                "question": pane_question.get(pane_id, False)}
        out.append(node)
        return node

    def emit_leaf(leaf, depth, ancestors, is_last):
        node = emit(leaf.pane_id, depth, leaf.label,
                    ancestors=ancestors, is_last=is_last)
        if node is None:
            return 0
        kids = [kid for kid in leaf.children
                if _safe_pane_id(kid.pane_id) and kid.pane_id not in seen]
        last_kid = kids[-1] if kids else None
        emitted = 0
        for kid in kids:
            emitted += emit_leaf(kid, depth + 1, list(ancestors) + [not is_last],
                                 kid is last_kid)
        node["has_children"] = emitted > 0
        return 1 + emitted

    def emit_entry(entry, depth1_last):
        branch, live, foreman = entry
        head = None
        if (foreman is not None and _safe_pane_id(foreman.pane_id)
                and foreman.pane_id not in seen):
            head = emit(foreman.pane_id, 1, branch.label,
                        is_last=foreman.pane_id == depth1_last)
        rest = [leaf for leaf in live
                if leaf is not foreman and _safe_pane_id(leaf.pane_id)
                and leaf.pane_id not in seen]
        last_rest = rest[-1] if rest else None
        if head is not None:
            emitted = 0
            for leaf in rest:
                emitted += emit_leaf(leaf, 2, [not head["is_last"]],
                                     leaf is last_rest)
            head["has_children"] = emitted > 0
        else:
            for leaf in rest:
                emit_leaf(leaf, 1, (), leaf.pane_id == depth1_last)

    deferred_emittable = [leaf for leaf in deferred if _safe_pane_id(leaf.pane_id)]
    real_group_lasts = []
    for root, entries in per_root:
        group_start = len(out)
        is_real = root.id.startswith("angel:")
        root_attached = [leaf for leaf in attached.get(root.id, [])
                         if _safe_pane_id(leaf.pane_id)]
        depth1 = []
        for entry in entries:
            _, live, foreman = entry
            if (foreman is not None and _safe_pane_id(foreman.pane_id)
                    and foreman.pane_id not in seen):
                depth1.append(foreman.pane_id)
            else:
                depth1.extend(leaf.pane_id for leaf in live
                              if leaf is not foreman
                              and _safe_pane_id(leaf.pane_id)
                              and leaf.pane_id not in seen)
        depth1.extend(leaf.pane_id for leaf in root_attached
                      if leaf.pane_id not in seen)
        if not is_real:
            depth1.extend(leaf.pane_id for leaf in deferred_emittable
                          if leaf.pane_id not in seen)
        depth1_last = depth1[-1] if depth1 else None
        root_node = None
        if root.pane_id is not None:
            root_node = emit(root.pane_id, 0, root.label)
        for entry in entries:
            emit_entry(entry, depth1_last)
        for leaf in root_attached:
            emit(leaf.pane_id, 1, leaf.label,
                 is_last=leaf.pane_id == depth1_last)
        if root_node is not None:
            root_node["has_children"] = len(out) > group_start + 1
        if is_real and len(out) > group_start:
            real_group_lasts.append(out[-1]["pane"])
    for j, leaf in enumerate(deferred_emittable):
        emit(leaf.pane_id, 1, leaf.label, is_last=j == len(deferred_emittable) - 1)
    gap_panes = set(real_group_lasts[:-1])

    def title(node):
        depth = node["depth"]
        prefix = [" "] * (4 * depth)
        for k in range(1, depth):
            if node["ancestors"][k - 1]:
                prefix[4 * k + 2] = "\u2502"
        glyph = "?" if node.get("question") else STATUS_ICON.get(node["status"], UNKNOWN_ICON)
        if depth == 0:
            text = f"{glyph} {node['label']}"
        else:
            conn = "\u2514" if node["is_last"] else "\u251c"
            text = ("".join(prefix) + glyph + " " + conn + "\u2500 "
                    + node["label"])
        text = _strip_controls(text)
        if text[:1] == " ":
            text = "\u2060" + text
        return text[:80]

    def detail(node, worktree):
        depth = node["depth"]
        prefix = [" "] * (6 + 4 * depth)
        for k in range(1, depth):
            if node["ancestors"][k - 1]:
                prefix[4 * k] = "\u2502"
        if depth >= 1 and not node["is_last"]:
            prefix[4 * depth] = "\u2502"
        if node["has_children"]:
            prefix[4 * depth + 4] = "\u2502"
        return ("\u2060" + "".join(prefix) + worktree)[:80]

    width = len(str(len(out)))
    branch_cache = {}
    rows = []
    for i, node in enumerate(out):
        cwd = pane_cwds.get(node["pane"])
        worktree = _worktree_label(cwd) if cwd else None
        rows.append((node["pane"], title(node), f"{i:0{width}d}",
                     node["pane"] in gap_panes,
                     detail(node, worktree) if worktree is not None else None,
                     _git_branch(cwd, branch_cache) if cwd else None))
    return rows


def _char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(line):
    return sum(_char_width(ch) for ch in line)


def _truncate(line, width):
    if width is None:
        return line
    width = int(width)
    if width <= 0:
        return ""
    if _display_width(line) <= width:
        return line
    if width == 1:
        return "…"
    out, used = [], 0
    for ch in line:
        cw = _char_width(ch)
        if used + cw > width - 1:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def render_lines(rows, width, height, selected, offset, footer):
    rows = list(rows or [])
    height = int(height or 0)
    if height <= 0:
        return [], int(offset or 0)
    view = height - 1
    selected = max(0, min(int(selected or 0), len(rows) - 1)) if rows else 0
    offset = max(0, min(int(offset or 0), max(0, len(rows) - view)))
    if view > 0:
        if selected < offset:
            offset = selected
        elif selected >= offset + view:
            offset = selected - view + 1
        offset = max(0, min(offset, max(0, len(rows) - view)))
    lines = []
    for idx in range(offset, min(offset + view, len(rows)) if view else offset):
        row = rows[idx]
        marker = ">" if idx == selected else " "
        counts = f" [{row.live_children}/{row.total_children}]" if row.kind == "branch" else ""
        glyph = "?" if row.question else STATUS_ICON.get(row.status, UNKNOWN_ICON)
        text = f"{marker}{' ' * (row.depth * 2)}{glyph} {row.label}{counts}"
        lines.append(_truncate(text, width))
    lines.append(_truncate(footer or "", width))
    return lines, offset


def _unwrap_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return {}
    if isinstance(snapshot.get("snapshot"), dict):
        return snapshot["snapshot"]
    result = snapshot.get("result")
    if isinstance(result, dict) and isinstance(result.get("snapshot"), dict):
        return result["snapshot"]
    return snapshot


def _context_ids(context):
    """Shallow search for tab_id/workspace_id in (possibly nested) context JSON."""
    if isinstance(context, str):
        try:
            context = json.loads(context)
        except ValueError:
            return None, None
    ws = tab = None
    queue = [context]
    depth = 0
    while queue and depth < 4:
        nxt = []
        for item in queue:
            if isinstance(item, dict):
                if tab is None and item.get("tab_id"):
                    tab = item.get("tab_id")
                if ws is None and item.get("workspace_id"):
                    ws = item.get("workspace_id")
                nxt.extend(v for v in item.values() if isinstance(v, dict))
        if tab and ws:
            break
        queue = nxt
        depth += 1
    return ws, tab


def derive_location(pane_id, snapshot, context):
    snap = _unwrap_snapshot(snapshot)
    ws = tab = None

    def ws_for_tab(tab_id):
        for row in snap.get("tabs") or []:
            if isinstance(row, dict) and row.get("tab_id") == tab_id:
                return row.get("workspace_id")
        return None

    if pane_id:
        for key in ("panes", "agents"):
            for row in snap.get(key) or []:
                if isinstance(row, dict) and row.get("pane_id") == pane_id:
                    ws = ws or row.get("workspace_id")
                    tab = tab or row.get("tab_id")
                    break
            if tab:
                break
    if not tab:
        cws, ctab = _context_ids(context)
        tab = tab or ctab
        ws = ws or cws
    if tab and not ws:
        ws = ws_for_tab(tab)
    if not tab:
        tab = snap.get("focused_tab_id")
        ws = ws or snap.get("focused_workspace_id")
        if tab and not ws:
            ws = ws_for_tab(tab)
    return ws, tab


def classify_trees(panes, tree_registry, now):
    registry = tree_registry
    if isinstance(registry, dict) and isinstance(registry.get("tree_panes"), dict):
        registry = registry["tree_panes"]
    if not isinstance(registry, dict):
        registry = {}
    rows = [p for p in panes if isinstance(p, dict)] if panes else []

    fresh, stale, seen = [], [], set()
    ttl = HEARTBEAT_TTL_MS / 1000.0
    for row in rows:
        pane_id = row.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id or pane_id in seen:
            continue
        seen.add(pane_id)
        if pane_id not in registry:
            continue  # no registry entry => never stale, never closed (title alone proves nothing)
        entry = registry.get(pane_id)
        ts = entry.get("ts") if isinstance(entry, dict) else entry
        age = None
        if isinstance(now, (int, float)) and not isinstance(now, bool) \
                and isinstance(ts, (int, float)) and not isinstance(ts, bool):
            age = now - ts
        if age is not None and 0 <= age <= ttl:
            fresh.append(pane_id)
        elif any(row.get(field) == "Agent Tree" for field in ("title", "terminal_title", "label")):
            stale.append(pane_id)  # registered + expired/invalid + title corroborates
    return fresh, stale


def parse_mouse(data):
    """Parse one SGR mouse sequence -> (kind, button, x, y) or None."""
    if isinstance(data, (bytes, bytearray)):
        text = bytes(data).decode("utf-8", "ignore")
    elif isinstance(data, str):
        text = data
    else:
        return None
    start = text.find("\x1b[<")
    if start < 0:
        return None
    end = -1
    for i in range(start + 3, len(text)):
        if text[i] in "Mm":
            end = i
            break
    if end < 0:
        return None
    parts = text[start + 3:end].split(";")
    if len(parts) != 3:
        return None
    try:
        button, x, y = (int(p) for p in parts)
    except ValueError:
        return None
    if text[end] == "m":
        return "release", button, x, y
    if button == 64:
        return "wheel_up", button, x, y
    if button == 65:
        return "wheel_down", button, x, y
    if button & 3 == 0:
        return "press", button, x, y
    return "other", button, x, y


# --- thin IO ----------------------------------------------------------------

def _herdr_bin():
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def _state_path():
    state_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR") or str(
        Path.home() / ".local" / "state" / "herdr" / "plugins" / "agenttree")
    return Path(state_dir) / "state.json"


_lock_local = threading.local()


@contextlib.contextmanager
def _serialized():
    """Exclusive flock on state.lock for --ensure/--toggle/--startup only.
    Re-entrant per thread (_startup->_ensure); acquisition failure runs unlocked.
    flock releases on process death, so no stale-lock cleanup is needed."""
    if getattr(_lock_local, "depth", 0) > 0:
        _lock_local.depth += 1
        try:
            yield
        finally:
            _lock_local.depth -= 1
        return
    fd = None
    try:
        parent = _state_path().parent
        parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(parent / "state.lock"), os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            os.close(fd)
        yield
        return
    _lock_local.depth = 1
    try:
        yield
    finally:
        _lock_local.depth = 0
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


def _load_state():
    state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
    try:
        data = json.loads(_state_path().read_text())
    except Exception:
        return state
    if isinstance(data, dict):
        if isinstance(data.get("folded"), list):
            state["folded"] = [str(x) for x in data["folded"]]
        if isinstance(data.get("opt_out_tabs"), list):
            state["opt_out_tabs"] = [str(x) for x in data["opt_out_tabs"]]
        if isinstance(data.get("tree_panes"), dict):
            state["tree_panes"] = data["tree_panes"]
    return state


def _save_state(state):
    tmp = None
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".state-", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(state))
        os.replace(tmp, path)
        tmp = None
    except Exception:
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _merge_lists(initial, ours, fresh):
    """Three-way list merge: apply our additions/removals to the fresh copy."""
    result = list(fresh or [])
    for item in ours or []:
        if item not in (initial or []) and item not in result:
            result.append(item)
    for item in initial or []:
        if item not in (ours or []) and item in result:
            result.remove(item)
    return result


def _merge_tree_panes(initial, ours, fresh):
    """Three-way registry merge; our intentional deletions are not resurrected."""
    result = dict(fresh or {})
    for pane_id, entry in (initial or {}).items():
        if pane_id not in (ours or {}):
            result.pop(pane_id, None)
        elif ours[pane_id] != entry:
            result[pane_id] = ours[pane_id]
    for pane_id, entry in (ours or {}).items():
        if pane_id not in (initial or {}):
            result[pane_id] = entry
    return result


def _persist(state, initial):
    """Reload, three-way merge against `initial`, then atomic-save."""
    fresh = _load_state()
    merged = {
        "folded": _merge_lists(initial.get("folded"), state.get("folded"), fresh.get("folded")),
        "opt_out_tabs": _merge_lists(initial.get("opt_out_tabs"), state.get("opt_out_tabs"),
                                     fresh.get("opt_out_tabs")),
        "tree_panes": _merge_tree_panes(initial.get("tree_panes"), state.get("tree_panes"),
                                        fresh.get("tree_panes")),
    }
    # Panes this invocation closed after loading `initial` (e.g. a concurrent
    # ensure's tree) must not be resurrected from the fresh copy.
    for pane_id in state.get("_deleted_panes") or ():
        merged["tree_panes"].pop(pane_id, None)
    _save_state(merged)
    return merged


def _run(args, timeout=2):
    try:
        return subprocess.run([_herdr_bin(), *args], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def _run_json(args, timeout=2):
    proc = _run(args, timeout)
    if proc is None or proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except Exception:
        return None


def _snapshot():
    data = _run_json(["api", "snapshot"])
    if data is None:
        return None
    snap = _unwrap_snapshot(data)
    return snap or None


def _load_registry_file(path):
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _tree_key(env=None):
    """State tree key: mirrors orq_impl/paths.py (workspace, pane prefix, unscoped)."""
    env = os.environ if env is None else env
    ws = (env.get("HERDR_WORKSPACE_ID") or "").strip()
    if not ws:
        pane = (env.get("HERDR_PANE_ID") or "").strip()
        if ":" in pane:
            ws = pane.split(":", 1)[0]
    return _ws_key(ws)


def _state_roots(env=None):
    """Normalized workspace key -> registry dict, from per-workspace state roots."""
    env = os.environ if env is None else env
    roots = {}
    base = Path(STATE_TREES_DIR)
    if base.is_dir():
        try:
            children = sorted(base.iterdir(), key=lambda path: path.name)
        except OSError:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            data = _load_registry_file(child / "tasks.json")
            if data is not None:
                roots[_ws_key(child.name)] = data
    raw = env.get("ORDO_PI_TMP") or ""
    if raw:
        root = Path(raw).expanduser()
        live = Path.home() / ".local" / "state" / "angel"
        try:
            resolved, live_resolved = root.resolve(), live.resolve()
        except OSError:
            resolved, live_resolved = root, live
        if root.is_absolute() and not (
                resolved == live_resolved or resolved.is_relative_to(live_resolved)):
            data = _load_registry_file(root / "tasks.json")
            if data is not None:
                roots[_tree_key(env)] = data
    return roots


def _registry():
    roots = _state_roots()
    if roots:
        return RegistrySet(by_ws=roots)
    return _load_registry_file(REGISTRY_PATH)


def _context():
    merged = {}
    for var in ("HERDR_PLUGIN_EVENT_JSON", "HERDR_PLUGIN_CONTEXT_JSON"):
        raw = os.environ.get(var)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    merged.update(parsed)
            except ValueError:
                pass
    return merged


def _derive(snapshot, pane_id=None):
    return derive_location(pane_id or os.environ.get("HERDR_PANE_ID"), snapshot, _context())


def _valid_pane_id(pane_id):
    return isinstance(pane_id, str) and bool(pane_id)


def _safe_pane_id(pane_id):
    """Subprocess-sink guard: str id that herdr cannot parse as an option."""
    return _valid_pane_id(pane_id) and not pane_id.startswith("-")


def _tree_exclude(state=None):
    ids = set()
    own = os.environ.get("HERDR_PANE_ID")
    if _valid_pane_id(own):
        ids.add(own)
    panes = (state if state is not None else _load_state()).get("tree_panes") or {}
    if isinstance(panes, dict):
        ids.update(p for p in panes if _valid_pane_id(p))
    return ids


def _sidebar_exclude(state=None):
    panes = (state if state is not None else _load_state()).get("tree_panes") or {}
    if isinstance(panes, dict):
        return {p for p in panes if _valid_pane_id(p)}
    return set()


def _live_rows(snapshot, exclude=None):
    """Union of snapshot panes and agents, agent fields winning by pane_id.

    Panes in `exclude` (own pane + registered tree panes) never display.
    """
    exclude = {p for p in (exclude or ()) if _valid_pane_id(p)}
    rows, seen = [], set()
    by_pane = {}
    for agent in snapshot.get("agents") or []:
        if isinstance(agent, dict) and _valid_pane_id(agent.get("pane_id")) \
                and agent["pane_id"] not in exclude:
            by_pane[agent["pane_id"]] = agent
    for pane in snapshot.get("panes") or []:
        if not isinstance(pane, dict):
            continue
        pane_id = pane.get("pane_id")
        if not _valid_pane_id(pane_id) or pane_id in exclude or pane_id in seen:
            continue
        row = dict(pane)
        agent = by_pane.get(pane_id)
        if agent:
            for key, val in agent.items():
                if val is not None:
                    row[key] = val
        seen.add(pane_id)
        rows.append(row)
    for agent in snapshot.get("agents") or []:
        if isinstance(agent, dict) and _valid_pane_id(agent.get("pane_id")) \
                and agent["pane_id"] not in exclude and agent["pane_id"] not in seen:
            seen.add(agent["pane_id"])
            rows.append(dict(agent))
    return rows


def _heartbeat(pane_id):
    if _safe_pane_id(pane_id):
        _run(["pane", "report-metadata", pane_id, "--source", "agenttree",
              "--ttl-ms", str(HEARTBEAT_TTL_MS), "--title", "Agent Tree"])


def _agent_view_payload():
    return {"id": "agenttree-view", "method": "agent.view.set", "params": {
        "source": "plugin:agenttree",
        "sort": [{"field": {"token": "tree_rank"}, "order": "asc"}],
        "filter": {"op": "exists", "field": {"token": "tree"}},
        "label": "agent-tree"}}


def _apply_agent_view():
    """Best-effort agent.view.set over HERDR_SOCKET_PATH; never raises."""
    path = os.environ.get("HERDR_SOCKET_PATH")
    if not path:
        return 0
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(path)
            sock.sendall((json.dumps(_agent_view_payload()) + "\n").encode())
            data = b""
            start = time.monotonic()
            while b"\n" not in data:
                remaining = 2.0 - (time.monotonic() - start)
                if remaining <= 0:
                    print("agenttree: warning: agent.view.set failed: timeout waiting for reply",
                          file=sys.stderr)
                    return 0
                sock.settimeout(remaining)
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
                if len(data) > 65536:
                    print("agenttree: warning: agent.view.set oversized reply (>65536 bytes)",
                          file=sys.stderr)
                    return 0
    except Exception as exc:
        print(f"agenttree: warning: agent.view.set failed: {exc}", file=sys.stderr)
        return 0
    text = data.decode("utf-8", errors="replace").strip()
    if text:
        text = text.splitlines()[0].strip()
    if not text:
        print("agenttree: warning: agent.view.set empty reply (missing-active)", file=sys.stderr)
        return 0
    try:
        reply = json.loads(text)
    except Exception as exc:
        print(f"agenttree: warning: agent.view.set invalid JSON reply: {exc}", file=sys.stderr)
        return 0
    if not isinstance(reply, dict):
        print("agenttree: warning: agent.view.set missing-active: reply is not an object", file=sys.stderr)
        return 0
    error = reply.get("error")
    if not error:
        for key in ("result", "data"):
            nested = reply.get(key)
            if isinstance(nested, dict) and nested.get("error"):
                error = nested["error"]
                break
    if error:
        print(f"agenttree: warning: agent.view.set error: {error}", file=sys.stderr)
        return 0
    found = False
    active = None
    if "active" in reply:
        found = True
        active = reply["active"]
    else:
        for key in ("result", "data"):
            nested = reply.get(key)
            if isinstance(nested, dict) and "active" in nested:
                found = True
                active = nested["active"]
                break
    if active is True:
        return 0
    if found:
        print(f"agenttree: warning: agent.view.set inactive (active={active!r})", file=sys.stderr)
    else:
        print("agenttree: warning: agent.view.set missing-active: no active=true in reply", file=sys.stderr)
    return 0


def _sync():
    snapshot = _snapshot()
    if snapshot:
        rows = _live_rows(snapshot, exclude=_sidebar_exclude())
        snap_agents = snapshot.get("agents") if isinstance(snapshot, dict) else None
        membership_filtered = False
        if isinstance(snap_agents, list):
            agent_panes = {a.get("pane_id") for a in snap_agents if isinstance(a, dict)}
            rows = [r for r in rows if r.get("pane_id") in agent_panes]
            membership_filtered = True
        live_panes = {r.get("pane_id") for r in rows if _valid_pane_id(r.get("pane_id"))}
        for pane_id, tree_text, rank_text, has_gap, worktree, branch in sidebar_assignments(
                _registry(), rows, _membership_filtered=membership_filtered):
            if not _safe_pane_id(pane_id) or pane_id not in live_panes:
                continue
            argv = ["pane", "report-metadata", pane_id, "--source", "agenttree",
                    "--token", f"tree={tree_text}", "--token", f"tree_rank={rank_text}"]
            for name, val in (("worktree", worktree), ("branch", branch)):
                argv += ["--token", f"{name}={val}"] if val is not None else ["--clear-token", name]
            argv += ["--clear-token", "tree_count"]
            if has_gap:
                argv += ["--token", "tree_gap=\u2060"]
            else:
                argv += ["--clear-token", "tree_gap"]
            proc = _run(argv)
            if proc is None or proc.returncode != 0:
                rc = None if proc is None else proc.returncode
                detail = (getattr(proc, "stderr", "") or "").strip()
                suffix = f": {detail}" if detail else ""
                print(f"agenttree: warning: report-metadata failed for {pane_id} (rc={rc}){suffix}",
                      file=sys.stderr)
    _apply_agent_view()
    return 0


def _jump(pane_id):
    # J1 measured: `herdr agent focus <pane_id>` exits 0 on named and unnamed
    # agent panes, 1 on a bogus id (`herdr pane focus` is directional only,
    # `herdr plugin pane focus` only accepts plugin panes).
    if _safe_pane_id(pane_id):
        _run(["agent", "focus", pane_id])


def _close_tree(pane_id):
    """Plugin-pane close only; True iff herdr confirms the close."""
    if not _safe_pane_id(pane_id):
        return False
    proc = _run(["plugin", "pane", "close", pane_id])
    return proc is not None and proc.returncode == 0


def _layout_for_tab(snapshot, tab_id):
    for layout in snapshot.get("layouts") or []:
        if isinstance(layout, dict) and layout.get("tab_id") == tab_id:
            return layout
    return None


def _leftmost_pane(snapshot, tab_id):
    layout = _layout_for_tab(snapshot, tab_id)
    candidates = []
    if layout:
        for pane in layout.get("panes") or []:
            if isinstance(pane, dict) and pane.get("pane_id"):
                rect = pane.get("rect") or {}
                candidates.append((rect.get("x", 0), pane["pane_id"]))
    if not candidates:
        candidates = [(0, p["pane_id"]) for p in snapshot.get("panes") or []
                      if isinstance(p, dict) and p.get("tab_id") == tab_id and p.get("pane_id")]
    return sorted(candidates)[0][1] if candidates else None


def parse_pane_id(stdout):
    """pane_id from `plugin pane open` stdout JSON, else None.

    Measured scout shape first (result.plugin_pane.pane.pane_id), then a
    recursive search for any usable pane_id string (synthetic-shape safe).
    """
    try:
        data = json.loads(stdout)
    except Exception:
        return None
    try:
        pane_id = data["result"]["plugin_pane"]["pane"]["pane_id"]
    except (KeyError, TypeError):
        pane_id = None
    if _safe_pane_id(pane_id):
        return pane_id
    found = []
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, val in item.items():
                if key == "pane_id" and _safe_pane_id(val) and val not in found:
                    found.append(val)
                stack.append(val)
        elif isinstance(item, list):
            stack.extend(item)
    return found[0] if found else None


def _dock_tree_left(opened, target, target_width, focused=None):
    """Best-effort: swap the freshly opened tree into the far-left slot, then
    resize it to TREE_TARGET_WIDTH columns, then restore focus to `focused`
    (swap focuses the source despite the open's --no-focus). Never raises /
    never closes the tree: on swap failure it stays a functional right
    split (resize skipped, its left-direction semantics there are
    unmeasured) and focus is left alone.

    Probe-measured on herdr 0.9.5 (scratch tab): `pane swap --source-pane
    <opened> --target-pane <leftmost>` exchanges the two panes' slots (sizes
    stay with the slot, pane_ids travel, source takes focus); the default
    split halves the target, so post-swap the tree is target_width/2 wide;
    `pane resize --amount` is a fraction of the parent split container
    (here exactly the pre-split target slot, target_width), direction left
    shrinks a leftmost pane / right grows it, ratio clamped to [0.1, 0.9].
    Amount is clamped to 0.4 (0.5->0.1 / 0.5->0.9) so argv never exceeds
    the achievable delta. Focus restore uses `agent focus <pane_id>` first:
    `plugin pane focus` only accepts plugin panes and `pane focus` is
    directional-only (both help-verified; see _jump J1 measurement). If
    `agent focus` fails (e.g. a plain pane is agent_not_found), fall back to
    `pane focus --direction right --pane <opened>`: after the swap the tree
    sits in the leftmost slot, so the original pane is to its right.
    """
    if not (_safe_pane_id(opened) and _safe_pane_id(target)) or opened == target:
        return
    proc = _run(["pane", "swap", "--source-pane", opened, "--target-pane", target])
    if proc is None or proc.returncode != 0:
        return
    if isinstance(target_width, (int, float)) and not isinstance(target_width, bool) \
            and target_width > 0:
        current = target_width / 2
        if current != TREE_TARGET_WIDTH:
            direction = "left" if current > TREE_TARGET_WIDTH else "right"
            amount = min(abs(current - TREE_TARGET_WIDTH) / target_width, 0.4)
            _run(["pane", "resize", "--pane", opened, "--direction", direction,
                  "--amount", f"{amount:.4f}"])
    if _safe_pane_id(focused) and focused != opened:
        proc = _run(["agent", "focus", focused])
        if proc is None or proc.returncode != 0:
            _run(["pane", "focus", "--direction", "right", "--pane", opened])


def _open_tree(snapshot, workspace_id, tab_id):
    """Open a tree pane; return its pane_id, or None (failed / unparseable)."""
    target = _leftmost_pane(snapshot, tab_id)
    # Pre-split width of the target slot: the resize container after docking.
    # Pre-open focused pane for this tab (swap steals focus): layout focused
    # flag, else snapshot focused_pane_id when it belongs to this tab, else
    # the target/leftmost pane.
    layout_panes = (_layout_for_tab(snapshot, tab_id) or {}).get("panes") or []
    focused = next((p.get("pane_id") for p in layout_panes
                    if isinstance(p, dict) and p.get("focused")), None)
    if not _safe_pane_id(focused):
        cand = snapshot.get("focused_pane_id")
        in_tab = {p.get("pane_id") for p in layout_panes if isinstance(p, dict)} or \
            {p.get("pane_id") for p in snapshot.get("panes") or []
             if isinstance(p, dict) and p.get("tab_id") == tab_id}
        focused = cand if _safe_pane_id(cand) and cand in in_tab else target
    target_width = None
    for pane in layout_panes:
        if isinstance(pane, dict) and pane.get("pane_id") == target:
            target_width = (pane.get("rect") or {}).get("width")
            break
    # M2 measured: --width/--height are popup-only; a split open rejects them
    # ("width and height are only supported when placement is popup"), so a
    # split opens at Herdr's default (50% of the target slot); _dock_tree_left
    # then swaps it to the far-left slot and resizes it (probe-measured).
    args = ["plugin", "pane", "open", "--plugin", "agenttree", "--entrypoint", "tree",
            "--placement", "split", "--direction", "right", "--no-focus"]
    if _safe_pane_id(target):
        args += ["--target-pane", target]
    elif _safe_pane_id(workspace_id):
        args += ["--workspace", workspace_id]
    before = {p.get("pane_id") for p in snapshot.get("panes") or []
              if isinstance(p, dict) and _safe_pane_id(p.get("pane_id"))}
    proc = _run(args, timeout=5)
    if proc is None or proc.returncode != 0:
        return None
    opened = parse_pane_id(proc.stdout)
    if opened is not None:
        _dock_tree_left(opened, target, target_width, focused)
        return opened
    # Fallback: before/after snapshot id-diff. Exactly one new pane id is
    # unambiguous; anything else closes/registers nothing this invocation.
    rescan = _snapshot()
    if rescan is None:
        return None
    new_ids = [p.get("pane_id") for p in rescan.get("panes") or []
               if isinstance(p, dict) and _safe_pane_id(p.get("pane_id"))
               and p.get("pane_id") not in before]
    if len(new_ids) != 1:
        return None
    _dock_tree_left(new_ids[0], target, target_width, focused)
    return new_ids[0]


def _tab_openable(snapshot, tab_id):
    """Shared layout/zoom/min-width gate for --ensure and --toggle."""
    layout = _layout_for_tab(snapshot, tab_id)
    area = (layout or {}).get("area") or {}
    width = area.get("width")
    return not (layout is None or layout.get("zoomed")
                or not isinstance(width, (int, float)) or isinstance(width, bool)
                or width < MIN_TAB_WIDTH)


def _dedupe_after_open(state, tab_id, opened_id):
    """After a concurrent-open race window, converge on one registered tree.

    Reloads the on-disk registry first: a concurrent ensure may have
    registered its tree after this process loaded state. The keeper is the
    smallest pane_id among fresh panes (the just-opened pane when it is the
    only candidate) so every racing process picks the same keeper regardless
    of snapshot order, instead of each keeping its own and closing the other's.
    Sorting fresh only: a stale pane is never elected keeper.
    """
    time.sleep(0.5)
    rescan = _snapshot()
    if rescan is None:
        return
    merged_registry = dict(_load_state().get("tree_panes") or {})
    merged_registry.update(state["tree_panes"])
    state["tree_panes"] = merged_registry
    fresh, stale = _trees_in_tab(rescan, tab_id, merged_registry)
    keeper = sorted(fresh)[0] if fresh else (opened_id if opened_id in stale else None)
    if keeper is None:
        return
    extras = [p for p in fresh + stale if p != keeper]
    if extras:
        _close_panes(state, extras)


def _trees_in_tab(snapshot, tab_id, tree_panes):
    fresh, stale = classify_trees(snapshot.get("panes") or [], tree_panes, time.time())
    tab_of = {p.get("pane_id"): p.get("tab_id") for p in snapshot.get("panes") or []
              if isinstance(p, dict) and _valid_pane_id(p.get("pane_id"))}

    def in_tab(pane_id):
        if tab_of.get(pane_id) == tab_id:
            return True
        entry = tree_panes.get(pane_id)
        return isinstance(entry, dict) and entry.get("tab_id") == tab_id

    return [p for p in fresh if in_tab(p)], [p for p in stale if in_tab(p)]


def _close_panes(state, pane_ids):
    for pane_id in pane_ids:
        if _close_tree(pane_id):
            state["tree_panes"].pop(pane_id, None)
            state.setdefault("_deleted_panes", set()).add(pane_id)
            continue
        # Not confirmed closed: pop only if a fresh snapshot shows it gone.
        snap = _snapshot()
        if snap is not None and pane_id not in {
                p.get("pane_id") for p in snap.get("panes") or []
                if isinstance(p, dict) and _valid_pane_id(p.get("pane_id"))}:
            state["tree_panes"].pop(pane_id, None)
            state.setdefault("_deleted_panes", set()).add(pane_id)


def _ensure(wait=False):
    with _serialized():
        return _ensure_locked(wait)


def _ensure_locked(wait=False):
    state = _load_state()
    initial = copy.deepcopy(state)
    snapshot = _snapshot()
    tab_id = None
    deadline = time.time() + 2.0 if wait else 0
    while True:
        ws, tab_id = _derive(snapshot) if snapshot else (None, None)
        if not tab_id and wait and time.time() < deadline:
            time.sleep(0.1)
            snapshot = _snapshot()
            continue
        if wait and tab_id and snapshot is not None and _layout_for_tab(snapshot, tab_id) is None \
                and time.time() < deadline:
            time.sleep(0.1)
            snapshot = _snapshot()
            continue
        break
    if not tab_id or snapshot is None:
        return 0
    ws, tab_id = _derive(snapshot)
    if tab_id in state["opt_out_tabs"]:
        return 0
    if not _tab_openable(snapshot, tab_id):
        return 0
    fresh, stale = _trees_in_tab(snapshot, tab_id, state["tree_panes"])
    changed = False
    if fresh:
        keeper = sorted(fresh)[0]  # same deterministic election as _dedupe_after_open
        extras = [p for p in fresh if p != keeper] + stale
        if extras:
            _close_panes(state, extras)
            changed = True
    else:
        if stale:
            _close_panes(state, stale)
            changed = True
        opened = _open_tree(snapshot, ws, tab_id)
        if opened is not None:
            # Register before any rescan so the new pane classifies fresh and
            # dedupe elects deterministically by smallest fresh pane_id.
            state["tree_panes"][opened] = {"tab_id": tab_id, "ts": time.time()}
            changed = True
            _persist(state, initial)  # visible to racing ensures before rescan
            _dedupe_after_open(state, tab_id, opened)
        # opened is None: open failed or its id was unparseable - close
        # nothing on rescan; the next ensure dedupes registered fresh panes.
    if changed:
        _persist(state, initial)
    return 0


def _startup():
    with _serialized():
        return _startup_locked()


def _startup_locked():
    snapshot = _snapshot()
    if snapshot is None:
        return 0
    state = _load_state()
    initial = copy.deepcopy(state)
    # Prune/reconcile to live pane ids BEFORE classifying, so a reused or
    # dead id can never be classified (and closed) from a stale entry.
    live_panes = {p.get("pane_id") for p in snapshot.get("panes") or []
                  if isinstance(p, dict) and _valid_pane_id(p.get("pane_id"))}
    state["tree_panes"] = {p: v for p, v in state["tree_panes"].items() if p in live_panes}
    _, stale = classify_trees(snapshot.get("panes") or [], state["tree_panes"], time.time())
    if stale:
        _close_panes(state, stale)
    _persist(state, initial)
    return _ensure(wait=True)


def _toggle():
    with _serialized():
        return _toggle_locked()


def _toggle_locked():
    snapshot = _snapshot()
    if snapshot is None:
        return 0
    ws, tab_id = _derive(snapshot)
    if not tab_id:
        return 0
    if not _tab_openable(snapshot, tab_id):
        return 0  # gate: no open, no close, no opt-out change (see README)
    state = _load_state()
    initial = copy.deepcopy(state)
    fresh, stale = _trees_in_tab(snapshot, tab_id, state["tree_panes"])
    if fresh:
        _close_panes(state, fresh + stale)
        if tab_id not in state["opt_out_tabs"]:
            state["opt_out_tabs"].append(tab_id)
    else:
        state["opt_out_tabs"] = [t for t in state["opt_out_tabs"] if t != tab_id]
        if stale:
            _close_panes(state, stale)
        opened = _open_tree(snapshot, ws, tab_id)
        if opened is not None:
            state["tree_panes"][opened] = {"tab_id": tab_id, "ts": time.time()}
            _persist(state, initial)  # visible to racing ensures before rescan
            _dedupe_after_open(state, tab_id, opened)
    _persist(state, initial)
    return 0


def _parse_input(buffer):
    """Split raw stdin bytes into key/mouse events; returns (events, rest)."""
    events = []
    while buffer:
        if buffer.startswith(b"\x1b[<"):
            ends = [i for i, b in enumerate(buffer) if b in (0x4D, 0x6D)]
            ends = [i for i in ends if i >= 3]
            if not ends:
                if len(buffer) > 32:
                    buffer = b""  # partial escape past cap: discard/resync
                break
            end = ends[0]
            events.append(("mouse", parse_mouse(buffer[:end + 1])))
            buffer = buffer[end + 1:]
        elif buffer.startswith(b"\x1b["):
            if len(buffer) < 3:
                break
            events.append(("key", {0x41: "up", 0x42: "down"}.get(buffer[2], "other")))
            buffer = buffer[3:]
        elif buffer[:1] == b"\x1b":
            if len(buffer) == 1:
                break  # lone trailing ESC: retain one chunk, next byte unwedges it
            events.append(("key", "other"))
            buffer = buffer[1:]
        else:
            byte, buffer = buffer[0], buffer[1:]
            key = {0x03: "ctrl-c", 0x0D: "enter", 0x0A: "enter", 0x20: "space",
                   0x6A: "down", 0x6B: "up", 0x71: "q"}.get(byte, "other")
            events.append(("key", key))
    return events, buffer


def _one_render():
    snapshot = _snapshot()
    if snapshot is None:
        print("Agent Tree — waiting for herdr")
        return 2
    state = _load_state()
    registry = _registry()
    if registry is None:
        print("Agent Tree — waiting for herdr")
        return 2
    roots = build_tree(registry, _live_rows(snapshot, exclude=_tree_exclude(state)))
    rows = visible_rows(roots, state["folded"])
    size = shutil.get_terminal_size((80, 24))
    lines, _ = render_lines(rows, size.columns, size.lines, 0, 0, format_footer(footer_counts(roots), size.columns))
    print("\n".join(lines))
    return 2


def _ui():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return _one_render()

    own_pane = os.environ.get("HERDR_PANE_ID")
    state = _load_state()
    folded = frozenset(state["folded"])
    rows, selected, offset = [], 0, 0
    known_tab = None
    stale = False
    last_poll = 0.0
    last_beat = 0.0
    displayed = 0
    counts_cache = [None]
    last_roots = [None]
    last_focused = [False]
    fd = sys.stdin.fileno()
    old_term = termios.tcgetattr(fd)

    def register():
        if own_pane:
            current = _load_state()
            initial = copy.deepcopy(current)
            current["tree_panes"][own_pane] = {"tab_id": known_tab, "ts": time.time()}
            _persist(current, initial)

    def activate(row, intent="click"):
        nonlocal folded
        action = _activation_action(row, intent)
        if action == "jump":
            _jump(row.pane_id)
            return
        if action != "fold":
            return
        folded = toggle_fold(folded, row.branch_id)
        current = _load_state()
        initial = copy.deepcopy(current)
        current["folded"] = sorted(folded)
        _persist(current, initial)

    def draw(force_footer=None):
        nonlocal offset, displayed
        size = shutil.get_terminal_size((80, 24))
        if force_footer is not None:
            lines = [_truncate(force_footer, size.columns)]
        else:
            footer = format_footer(counts_cache[0], size.columns) if counts_cache[0] else "Agent Tree — waiting for herdr"
            if stale and counts_cache[0]:
                footer += " (stale)"
            lines, offset = render_lines(rows, size.columns, size.lines, selected, offset, footer)
        displayed = max(0, len(lines) - 1) if force_footer is None else 0
        out = sys.stdout
        out.write("\x1b[H" + "\r\n".join(line + "\x1b[K" for line in lines) + "\x1b[J")
        out.flush()

    exit_code = 0
    try:
        tty.setraw(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?1002h\x1b[?1006h")
        sys.stdout.flush()

        def on_signal(signum, frame):
            raise KeyboardInterrupt

        old_int = signal.signal(signal.SIGINT, on_signal)
        old_term_sig = signal.signal(signal.SIGTERM, on_signal)
        try:
            buffer = b""
            draw()
            while True:
                now = time.time()
                poll_interval = 1.0 if last_focused[0] else 3.0
                if now - last_poll >= poll_interval:
                    last_poll = now
                    snapshot = _snapshot()
                    registry = _registry()
                    if snapshot is None or registry is None:
                        stale = True
                        if not rows:
                            draw("Agent Tree — waiting for herdr (stale)")
                        else:
                            draw()  # keep last rows; footer retains "(stale)"
                    else:
                        stale = False
                        roots = build_tree(registry, _live_rows(snapshot, exclude=_tree_exclude()))
                        last_roots[0] = roots
                        counts_cache[0] = footer_counts(roots)
                        old_id = rows[selected].id if rows and selected < len(rows) else None
                        old_index = selected
                        rows = visible_rows(roots, folded)
                        selected = preserve_selection(old_id, rows, old_index)
                        _, known_tab_new = _derive(snapshot, own_pane)
                        if known_tab_new:
                            known_tab = known_tab_new
                        last_focused[0] = snapshot.get("focused_pane_id") == own_pane
                        draw()
                if time.time() - last_beat >= HEARTBEAT_SECONDS:
                    last_beat = time.time()
                    _heartbeat(own_pane)
                    register()
                timeout = max(0.0, min(poll_interval - (time.time() - last_poll),
                                       HEARTBEAT_SECONDS - (time.time() - last_beat), 0.5))
                ready, _, _ = select.select([fd], [], [], timeout)
                if not ready:
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                events, buffer = _parse_input(buffer + chunk)
                changed = False
                for kind, value in events:
                    if kind == "key":
                        if value == "ctrl-c":
                            return 0
                        if value == "q":
                            current = _load_state()
                            initial = copy.deepcopy(current)
                            # Positive own-pane match in a fresh snapshot only;
                            # no context/focus fallback (that could opt out the
                            # wrong tab). No match => exit without opting out.
                            tab_to_opt = None
                            fresh_snap = _snapshot()
                            if fresh_snap is not None and own_pane:
                                for src in ("panes", "agents"):
                                    for row in fresh_snap.get(src) or []:
                                        if isinstance(row, dict) and row.get("pane_id") == own_pane \
                                                and row.get("tab_id"):
                                            tab_to_opt = row.get("tab_id")
                                            break
                                    if tab_to_opt:
                                        break
                            if current and tab_to_opt and tab_to_opt not in current["opt_out_tabs"]:
                                current["opt_out_tabs"].append(tab_to_opt)
                            if own_pane:
                                current["tree_panes"].pop(own_pane, None)
                            _persist(current, initial)
                            return 0
                        if value == "down":
                            selected = move_selection(rows, selected, 1); changed = True
                        elif value == "up":
                            selected = move_selection(rows, selected, -1); changed = True
                        elif value in ("enter", "space") and rows:
                            old_id = rows[selected].id
                            activate(rows[selected], value); changed = True
                            if last_roots[0]:
                                rows = visible_rows(last_roots[0], folded)
                                selected = preserve_selection(old_id, rows, selected)
                    else:
                        parsed = value
                        if parsed is None:
                            continue
                        m_kind, button, _x, y = parsed
                        if m_kind == "wheel_up":
                            selected = move_selection(rows, selected, -1); changed = True
                        elif m_kind == "wheel_down":
                            selected = move_selection(rows, selected, 1); changed = True
                        elif m_kind == "press" and rows:
                            win_row = y - 1
                            if 0 <= win_row < displayed:
                                abs_idx = offset + win_row
                                if abs_idx < len(rows):
                                    selected = abs_idx
                                    old_id = rows[selected].id
                                    activate(rows[selected], "click"); changed = True
                                    if last_roots[0]:
                                        rows = visible_rows(last_roots[0], folded)
                                        selected = preserve_selection(old_id, rows, selected)
                if changed:
                    draw()
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term_sig)
    except KeyboardInterrupt:
        exit_code = 0
    finally:
        try:
            sys.stdout.write("\x1b[?1006l\x1b[?1002l\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        except Exception:
            pass
        termios.tcsetattr(fd, termios.TCSADRAIN, old_term)
    return exit_code


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--ui"]:
        return _ui()
    if args == ["--ensure"]:
        return _ensure(wait=True)
    if args == ["--toggle"]:
        return _toggle()
    if args == ["--startup"]:
        return _startup()
    if args == ["--sync"]:
        return _sync()
    print("usage: agent_tree.py --ui|--ensure|--toggle|--startup|--sync", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
