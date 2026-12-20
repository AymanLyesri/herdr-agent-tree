import contextlib
import fcntl
import io
import json
import os
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent_tree as at


def agent(name=None, pane="w1:p1", status="working", title="", cwd=None):
    row = {"pane_id": pane, "agent_status": status, "workspace_id": pane.split(":")[0],
           "tab_id": pane.split(":")[0] + ":t1", "terminal_title": title,
           "terminal_title_stripped": title}
    if name is not None:
        row["name"] = name
    if cwd is not None:
        row["cwd"] = cwd
    return row


def sidebar(registry, agents, **kwargs):
    """(pane, tree, rank, gap) view; SidebarTokenTests pins the metadata tail."""
    return [row[:4] for row in at.sidebar_assignments(registry, agents, **kwargs)]


def sync_argv(rows):
    """Expected report-metadata argv for full sidebar_assignments rows."""
    out = []
    for pane, text, rank, gap, worktree, branch in rows:
        argv = ["pane", "report-metadata", pane, "--source", "agenttree",
                "--token", f"tree={text}", "--token", f"tree_rank={rank}"]
        for name, val in (("worktree", worktree), ("branch", branch)):
            argv += ["--token", f"{name}={val}"] if val is not None else ["--clear-token", name]
        argv += ["--clear-token", "tree_count"]
        argv += ["--token", "tree_gap=\u2060"] if gap else ["--clear-token", "tree_gap"]
        out.append(argv)
    return out


def angel(ws="w6", pane=None, status="working", title="OC | Angel", kind="opencode"):
    return {"pane_id": pane or f"{ws}:p1", "agent_status": status, "workspace_id": ws,
            "tab_id": f"{ws}:t1", "terminal_title": title,
            "terminal_title_stripped": title, "agent": kind}


def record(stage, agents):
    return {"stage": stage, "agents": agents}


def _roots_list(roots):
    return roots or []


def leaves(roots):
    return [leaf for root in _roots_list(roots) for branch in root.children for leaf in branch.children]


def by_label(roots, label):
    return [leaf for leaf in leaves(roots) if leaf.label == label]


def branch_ids(roots):
    return [b.id for root in _roots_list(roots) for b in root.children]


REG = {
    "agenttree": record("working", {
        "foreman-agenttree": {"role": "foreman"},
        "scout-agenttree": {"role": "scout"},
        "scout-agenttree-2": {"role": "scout"},
    }),
    "parity2": record("working", {
        "foreman-parity2": {"role": "foreman"},
        "worker-parity2": {"role": "worker"},
        "scout-parity2": {"role": "scout"},
        "planner-parity2": {"role": "planner"},
        "reviewer-parity2": {"role": "reviewer"},
    }),
}


class ModelTests(unittest.TestCase):
    def test_1_basic_grouping_across_workspaces(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree", "w7:p4S", "working"),
            agent("scout-agenttree-2", "w7:p4T", "working"),
            agent("foreman-parity2", "w6:p94", "idle"),
            agent("worker-parity2", "w6:p9D", "working"),
        ])
        self.assertEqual([r.label for r in roots], ["Angel"])
        # branch labels are foreman names; exactly these two branches exist
        labels_by_id = {b.id: b.label for r in roots for b in r.children}
        self.assertEqual(labels_by_id, {"slug:agenttree": "foreman-agenttree",
                                        "slug:parity2": "foreman-parity2"})
        self.assertEqual(by_label(roots, "scout-agenttree-2")[0].branch_id, "slug:agenttree")
        self.assertEqual(by_label(roots, "worker-parity2")[0].branch_id, "slug:parity2")

    def test_2_root_synthesised_with_unnamed_variants(self):
        for unnamed in (4, 0, 2):
            rows = [angel(f"w{i}") for i in range(6, 6 + unnamed)]
            rows.append(agent("foreman-agenttree", "w7:p4R", "done"))
            rows.append(agent("foreman-parity2", "w6:p94", "idle"))
            roots = at.build_tree(REG, rows)
            if unnamed == 0:
                # zero Angels: exactly one legacy fallback root
                self.assertEqual([r.id for r in roots], ["angel"])
                self.assertEqual(roots[0].kind, "root")
                self.assertEqual(roots[0].label, "Angel")
                self.assertIsNone(roots[0].pane_id)
                self.assertFalse(roots[0].jumpable)
            else:
                # opencode-evidence unnamed :p1/:t1 rows become real roots;
                # foreman in w7 keeps the family off the fallback, which is absent
                self.assertEqual([r.id for r in roots],
                                 [f"angel:w{i}" for i in range(6, 6 + unnamed)])
                for r in roots:
                    self.assertEqual(r.kind, "root")
                    self.assertEqual(r.label, f"Angel {r.id.split(':', 1)[1]}")
                    self.assertEqual(r.pane_id, f"{r.id.split(':', 1)[1]}:p1")
                    self.assertTrue(r.jumpable)
                for row in rows[:unnamed]:
                    self.assertNotIn(row["pane_id"], [l.pane_id for l in leaves(roots)])
        # unnamed rows without opencode evidence (agent() sets no "agent" key) stay Unassigned
        rows = [agent(None, f"w{i}:p1", "idle", f"Title {i}") for i in range(6, 8)]
        rows.append(agent("foreman-agenttree", "w7:p4R", "done"))
        roots = at.build_tree(REG, rows)
        self.assertEqual([r.id for r in roots], ["angel"])
        self.assertEqual(roots[0].label, "Angel")
        self.assertIsNone(roots[0].pane_id)
        self.assertFalse(roots[0].jumpable)
        for row in rows[:2]:
            leaf = [l for l in leaves(roots) if l.pane_id == row["pane_id"]][0]
            self.assertEqual(leaf.branch_id, "unassigned")
            self.assertTrue(leaf.label.startswith(row["pane_id"]))

    def test_3_sliced_workers_exact_and_fallback(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree-2", "w7:p4T", "working"),   # exact registered
            agent("worker-agenttree-3", "w7:p9", "working"),   # fallback -> agenttree
        ])
        self.assertEqual(by_label(roots, "scout-agenttree-2")[0].branch_id, "slug:agenttree")
        self.assertEqual(by_label(roots, "worker-agenttree-3")[0].branch_id, "slug:agenttree")
        idx = {slug: set(names) for slug, names in at.build_live_index(REG).items()}
        self.assertEqual(at.resolve_slug("worker-agenttree-3", idx), "agenttree")
        self.assertEqual(at.resolve_slug("worker-agenttree-2", idx), "agenttree")

    def test_4_digit_slug_ambiguity(self):
        reg = {
            "decayui": record("working", {"foreman-decayui": {"role": "foreman"},
                                          "worker-decayui": {"role": "worker"}}),
            "decayui-2": record("working", {"foreman-decayui-2": {"role": "foreman"},
                                            "worker-decayui-2": {"role": "worker"}}),
            "agenttree": REG["agenttree"],
        }
        idx = {slug: set(names) for slug, names in at.build_live_index(reg).items()}
        self.assertEqual(at.resolve_slug("worker-decayui-2", idx), "decayui-2")       # exact
        self.assertEqual(at.resolve_slug("worker-decayui-2-2", idx), "decayui-2")     # fallback longest
        self.assertEqual(at.resolve_slug("worker-decayui", idx), "decayui")
        self.assertEqual(at.resolve_slug("scout-agenttree-2", idx), "agenttree")      # exact
        bare = {"agenttree": {"foreman-agenttree"}}
        self.assertEqual(at.resolve_slug("scout-agenttree-2", bare), "agenttree")     # fallback
        roots = at.build_tree(reg, [agent("worker-decayui-2", "w1:p1", "working"),
                                   agent("worker-decayui-2-2", "w1:p2", "working")])
        self.assertEqual(by_label(roots, "worker-decayui-2")[0].branch_id, "slug:decayui-2")
        self.assertEqual(by_label(roots, "worker-decayui-2-2")[0].branch_id, "slug:decayui-2")

    def test_5_retired_shipped_excluded(self):
        reg = dict(REG)
        reg["oldfoo"] = record("shipped", {"foreman-oldfoo": {"role": "foreman"},
                                           "worker-oldfoo": {"role": "worker"}})
        reg["deadfoo"] = record("retired", {"worker-deadfoo": {"role": "worker"}})
        roots = at.build_tree(reg, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("worker-oldfoo", "w2:p1", "idle"),  # live shipped agent -> Unassigned
        ])
        self.assertNotIn("slug:oldfoo", branch_ids(roots))
        self.assertNotIn("slug:deadfoo", branch_ids(roots))
        leaf = by_label(roots, "worker-oldfoo")[0]
        self.assertEqual(leaf.branch_id, "unassigned")
        counts = at.footer_counts(roots)
        # dead agents of non-live families are not counted dead
        self.assertNotIn("worker-deadfoo", [l.label for l in leaves(roots)])
        # dead, counted independently: agenttree scouts (2) + all 5 parity2 = 7
        self.assertEqual(counts["dead"], 7)

    def test_6_dead_registry_agents(self):
        roots = at.build_tree(REG, [
            agent("foreman-parity2", "w6:p94", "idle"),
            agent("worker-parity2", "w6:p9D", "working"),
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree", "w7:p4S", "working"),
            agent("scout-agenttree-2", "w7:p4T", "working"),
        ])
        dead = [l for l in leaves(roots) if l.pane_id is None]
        self.assertEqual(sorted(l.label for l in dead),
                         ["planner-parity2", "reviewer-parity2", "scout-parity2"])
        for leaf in dead:
            self.assertEqual(leaf.status, "unknown")
            self.assertEqual(at.STATUS_ICON[leaf.status], "◌")
            self.assertEqual(leaf.branch_id, "slug:parity2")
            self.assertFalse(leaf.jumpable)
        counts = at.footer_counts(roots)
        self.assertEqual(counts["dead"], 3)
        self.assertEqual(counts["unknown"], 0)

    def test_7_orphans_and_slug_without_foreman(self):
        reg = {"noforeman": record("working", {"worker-noforeman": {"role": "worker"}})}
        roots = at.build_tree(reg, [
            agent("worker-noforeman", "w1:p1", "working"),
            agent("worker-ghost", "w1:p2", "working"),  # parseable slug absent
        ])
        labels = {b.id: b.label for r in roots for b in r.children}
        self.assertEqual(labels["slug:noforeman"], "noforeman")
        self.assertEqual(by_label(roots, "worker-ghost")[0].branch_id, "unassigned")

    def test_8_strangers_and_unnamed(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("randomagent", "w3:p1", "idle"),
            agent(None, "w3:p2", "working", "Some window"),
        ])
        self.assertEqual(by_label(roots, "randomagent")[0].branch_id, "unassigned")
        unnamed = [l for l in leaves(roots) if l.pane_id == "w3:p2"][0]
        self.assertEqual(unnamed.branch_id, "unassigned")
        self.assertEqual(unnamed.label, "w3:p2 Some window")
        self.assertTrue(unnamed.jumpable)

    def test_9_legacy_string_agents(self):
        reg = {"foo": record("working", {"foreman": "foreman-foo", "worker": "worker-foo"})}
        roots = at.build_tree(reg, [agent("foreman-foo", "w1:p1", "done"),
                                   agent("worker-foo", "w1:p2", "working")])
        self.assertEqual(by_label(roots, "worker-foo")[0].branch_id, "slug:foo")
        self.assertEqual(by_label(roots, "worker-foo")[0].role, "worker")
        labels = {b.id: b.label for r in roots for b in r.children}
        self.assertEqual(labels["slug:foo"], "foreman-foo")

    def test_10_invariant_every_pane_and_agent_once(self):
        reg = dict(REG)
        reg["old"] = record("retired", {"worker-old": {"role": "worker"}})
        rows = [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree-2", "w7:p4T", "working"),
            agent("worker-parity2", "w6:p9D", "working"),
            agent("stranger-x", "w1:p1", "blocked"),
            agent(None, "w1:p2", "idle", "Win"),
            agent("worker-old", "w1:p3", "idle"),
        ]
        roots = at.build_tree(reg, rows)
        leaf_panes = [l.pane_id for l in leaves(roots) if l.pane_id is not None]
        self.assertEqual(sorted(leaf_panes), sorted(r["pane_id"] for r in rows))
        self.assertEqual(len(leaf_panes), len(set(leaf_panes)))
        leaf_labels = [l.label for l in leaves(roots)]
        for slug, names in at.build_live_index(reg).items():
            for name in names:
                self.assertEqual(leaf_labels.count(name), 1, name)


class OrderingFoldTests(unittest.TestCase):
    def test_11_child_order_status_then_role_then_name(self):
        reg = {"ord": record("working", {
            "foreman-ord": {"role": "foreman"}, "planner-ord": {"role": "planner"},
            "worker-ord": {"role": "worker"}, "reviewer-ord": {"role": "reviewer"},
            "scout-ord": {"role": "scout"}})}
        roots = at.build_tree(reg, [
            agent("scout-ord", "w1:p5", "working"),
            agent("reviewer-ord", "w1:p4", "working"),
            agent("worker-ord", "w1:p3", "working"),
            agent("planner-ord", "w1:p2", "working"),
            agent("foreman-ord", "w1:p1", "blocked"),
            # foreman dead? no live blocked first anyway
        ])
        branch = [b for r in roots for b in r.children if b.id == "slug:ord"][0]
        self.assertEqual([l.label for l in branch.children],
                         ["foreman-ord", "planner-ord", "worker-ord", "reviewer-ord", "scout-ord"])
        # dead sinks last even with foreman role
        roots2 = at.build_tree(reg, [agent("worker-ord", "w1:p3", "idle")])
        branch2 = [b for r in roots2 for b in r.children if b.id == "slug:ord"][0]
        self.assertEqual(branch2.children[-1].label, "scout-ord")
        self.assertEqual(branch2.children[0].label, "worker-ord")

    def test_12_branch_order_and_unassigned_interleave(self):
        reg = {
            "aaa": record("working", {"worker-aaa": {"role": "worker"}}),
            "mmm": record("working", {"worker-mmm": {"role": "worker"}}),
            "zzz": record("working", {"worker-zzz": {"role": "worker"}}),
        }
        roots = at.build_tree(reg, [
            agent("worker-aaa", "w1:p1", "working"),
            agent("worker-mmm", "w1:p2", "idle"),
            agent("worker-zzz", "w1:p3", "blocked"),
            agent("stranger-q", "w1:p4", "working"),
        ])
        order = branch_ids(roots)
        self.assertEqual(order[0], "slug:zzz")          # blocked branch first (alpha-last)
        self.assertLess(order.index("unassigned"), order.index("slug:mmm"))  # interleaved, not buried
        self.assertEqual(order[-1], "slug:mmm")

    def test_13_fold_toggle_root_and_unknown(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("worker-parity2", "w6:p9D", "working"),
            agent(None, "w6:p1", "idle", "T"),
        ])
        all_rows = at.visible_rows(roots, frozenset())
        folded = at.toggle_fold(frozenset(), "slug:agenttree")
        self.assertEqual(folded, frozenset({"slug:agenttree"}))
        rows = at.visible_rows(roots, folded)
        self.assertIn("slug:agenttree", [r.id for r in rows])
        self.assertNotIn("leaf:w7:p4R", [r.id for r in rows])
        self.assertIn("leaf:w6:p9D", [r.id for r in rows])  # independence
        self.assertEqual(at.toggle_fold(folded, "slug:agenttree"), frozenset())  # round-trip
        # root fold-all
        self.assertEqual([r.id for r in at.visible_rows(roots, {"angel"})], ["angel"])
        self.assertEqual(at.toggle_fold(frozenset(), "angel"), frozenset({"angel"}))
        # unassigned fold
        rows_u = at.visible_rows(roots, {"unassigned"})
        self.assertNotIn("leaf:w6:p1", [r.id for r in rows_u])
        # unknown branch-id no-op (toggle and visible)
        self.assertEqual(at.toggle_fold(frozenset(), "bogus"), frozenset())
        self.assertEqual([r.id for r in at.visible_rows(roots, {"bogus"})],
                         [r.id for r in all_rows])
        # selection preserved by id across rebuild + collapse
        roots2 = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("worker-parity2", "w6:p9D", "working"),
            agent(None, "w6:p1", "idle", "T"),
        ])
        rows2 = at.visible_rows(roots2, frozenset())
        idx = at.preserve_selection("leaf:w6:p9D", rows2, 0)
        self.assertEqual(rows2[idx].id, "leaf:w6:p9D")
        rows3 = at.visible_rows(roots2, {"slug:parity2"})
        idx3 = at.preserve_selection("leaf:w6:p9D", rows3, idx)
        # hidden by the fold: falls back to the clamped old index (2 = slug:agenttree)
        self.assertEqual(idx, 2)
        self.assertEqual([r.id for r in rows3],
                         ["angel", "slug:parity2", "slug:agenttree", "leaf:w7:p4R",
                          "leaf:dead:scout-agenttree", "leaf:dead:scout-agenttree-2",
                          "unassigned", "leaf:w6:p1"])
        self.assertEqual(rows3[idx3].id, "slug:agenttree")
        self.assertEqual(at.move_selection(rows2, 0, 999), len(rows2) - 1)
        self.assertEqual(at.move_selection(rows2, 2, -999), 0)

    def test_14_footer_counts_and_formats_exact(self):
        reg = {"fam": record("working", {"foreman-fam": {"role": "foreman"},
                                         "worker-fam": {"role": "worker"},
                                         "scout-fam": {"role": "scout"}})}
        roots = at.build_tree(reg, [
            agent("foreman-fam", "w1:p1", "blocked"),
            agent("worker-fam", "w1:p2", "working"),
            agent("stranger-z", "w1:p3", "done"),
            agent(None, "w1:p4", "idle", "T"),
        ])  # scout-fam dead
        counts = at.footer_counts(roots)
        self.assertEqual(counts, {"blocked": 1, "working": 1, "done": 1, "idle": 1,
                                  "unknown": 0, "live": 4, "dead": 1, "unassigned": 2})
        wide = at.format_footer(counts, 64)
        self.assertEqual(wide, "blocked 1 · working 1 · done 1 · idle 1 · unknown 0 · dead 1 · unassigned 2")
        narrow = at.format_footer(counts, 32)
        self.assertEqual(narrow, "✗1 ●1 ✓1 ○1 ◌0 dead:1 unass:2")
        no_unass = dict(counts, unassigned=0)
        self.assertEqual(at.format_footer(no_unass, 80),
                         "blocked 1 · working 1 · done 1 · idle 1 · unknown 0 · dead 1")
        self.assertEqual(at.format_footer(no_unass, 10), "✗1 ●1 ✓1 ○1 ◌0 dead:1")


class RenderManifestTests(unittest.TestCase):
    def _rows(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree-2", "w7:p4T", "working"),
        ])
        return roots, at.visible_rows(roots, frozenset())

    def test_15_render_widths(self):
        roots, rows = self._rows()
        footer = "FOOTER"
        lines, _ = at.render_lines(rows, 80, 20, 0, 0, footer)
        self.assertEqual(lines, [
            ">● Angel",
            "   ● foreman-agenttree [1/2]",
            "     ● scout-agenttree-2",
            "     ✓ foreman-agenttree",
            "     ◌ scout-agenttree",
            "   ◌ foreman-parity2 [0/4]",
            "     ◌ foreman-parity2",
            "     ◌ planner-parity2",
            "     ◌ worker-parity2",
            "     ◌ reviewer-parity2",
            "     ◌ scout-parity2",
            "FOOTER",
        ])
        lines, _ = at.render_lines(rows, 32, 10, 0, 0, footer)
        self.assertTrue(all(at._display_width(line) <= 32 for line in lines), lines)
        self.assertEqual(lines[-1], "FOOTER")
        self.assertEqual(lines[0], ">● Angel")
        lines, _ = at.render_lines(rows, 10, 20, 0, 0, footer)
        self.assertEqual(lines, [
            ">● Angel",
            "   ● fore…",
            "     ● sc…",
            "     ✓ fo…",
            "     ◌ sc…",
            "   ◌ fore…",
            "     ◌ fo…",
            "     ◌ pl…",
            "     ◌ wo…",
            "     ◌ re…",
            "     ◌ sc…",
            "FOOTER",
        ])
        lines, _ = at.render_lines(rows, 2, 20, 0, 0, footer)
        self.assertEqual(lines, [">…"] + [" …"] * 10 + ["F…"])
        lines2, _ = at.render_lines(rows, 2, 10, 0, 0, "x")
        self.assertEqual(lines2[-1], "x")
        self.assertTrue(all(at._display_width(l) <= 2 for l in lines2))

    def test_16_height_window_minimal_scroll(self):
        roots, rows = self._rows()
        many = []
        for i in range(10):
            many.append(agent(f"worker-ghost{i}", f"w1:p{i}", "working"))
        roots2 = at.build_tree({}, many)
        rows2 = at.visible_rows(roots2, frozenset())
        # rows2: root, unassigned, 10 leaves = 12
        lines, off = at.render_lines(rows2, 40, 5, 0, 0, "F")
        self.assertEqual(len(lines), 5)  # height-1 data + footer
        self.assertEqual(off, 0)
        lines, off = at.render_lines(rows2, 40, 5, 4, off, "F")
        self.assertEqual(off, 1)  # minimal: selected at bottom edge
        self.assertTrue(any(">" in l for l in lines))
        lines, off2 = at.render_lines(rows2, 40, 5, 0, off, "F")
        self.assertEqual(off2, 0)  # scrolling back up snaps to selected
        lines, off3 = at.render_lines(rows2, 40, 5, 3, off2, "F")
        self.assertEqual(off3, 0)  # no movement while visible

    def test_17_manifest_tomllib(self):
        path = Path(__file__).resolve().parent.parent / "herdr-plugin.toml"
        data = tomllib.loads(path.read_text())
        self.assertEqual(data["id"], "agenttree")
        self.assertEqual(data["name"], "Agent Tree")
        self.assertEqual(data["version"], "0.1.0")
        self.assertEqual(data["min_herdr_version"], "0.9.5")
        self.assertEqual(data["platforms"], ["linux", "macos"])
        # Sidebar delta rendering: no docked pane entrypoint, no legacy
        # dock triggers; startup/events/action all run --sync.
        self.assertNotIn("panes", data)
        raw = path.read_text()
        for flag in ("--ui", "--ensure", "--toggle", "--startup"):
            self.assertNotIn(flag, raw)
        actions = {a["id"]: a for a in data["actions"]}
        self.assertEqual(set(actions), {"sync"})
        self.assertEqual(actions["sync"]["title"], "Sync Agent Tree")
        self.assertEqual(actions["sync"]["contexts"], ["global", "tab", "workspace"])
        self.assertEqual(actions["sync"]["command"], ["python3", "agent_tree.py", "--sync"])
        valid_events = {"pane.agent_status_changed", "pane.agent_detected", "pane.created",
                        "pane.closed", "pane.exited", "pane.focused", "pane.moved",
                        "pane.updated", "tab.created", "tab.closed", "tab.focused",
                        "tab.renamed", "workspace.created", "workspace.closed",
                        "workspace.focused", "workspace.renamed"}
        self.assertTrue({e["on"] for e in data["events"]} <= valid_events)
        self.assertEqual({e["on"] for e in data["events"]},
                         {"pane.agent_status_changed", "pane.agent_detected", "pane.created",
                          "pane.closed", "pane.exited", "pane.moved", "tab.created",
                          "tab.closed", "workspace.created", "workspace.closed"})
        for event in data["events"]:
            self.assertEqual(event["command"], ["python3", "agent_tree.py", "--sync"])
        self.assertEqual(data["startup"],
                         [{"command": ["python3", "agent_tree.py", "--sync"]}])

    def test_18_classify_and_derive_and_mouse(self):
        panes = [
            {"pane_id": "w1:pFresh", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pExpired", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pTitle", "title": "Agent Tree", "tab_id": "w1:t2"},
            {"pane_id": "w1:pOther", "title": "shell", "tab_id": "w1:t2"},
        ]
        registry = {
            "w1:pFresh": {"tab_id": "w1:t1", "ts": 1000.0},
            "w1:pExpired": {"tab_id": "w1:t1", "ts": 900.0},
            "w9:pGone": {"tab_id": "w9:t1", "ts": 1000.0},
        }
        fresh, stale = at.classify_trees(panes, registry, 1010.0)
        self.assertEqual(fresh, ["w1:pFresh"])
        # pTitle has a title but NO registry entry: never stale, never closed.
        self.assertEqual(sorted(stale), ["w1:pExpired"])
        # snapshot (via pane_id) beats stale context/env ids
        snapshot = {
            "panes": [{"pane_id": "w7:p4W", "workspace_id": "w7", "tab_id": "w7:t4W"}],
            "tabs": [{"tab_id": "w7:t4W", "workspace_id": "w7"}],
            "focused_tab_id": "w8:t1", "focused_workspace_id": "w8",
        }
        ws, tab = at.derive_location("w7:p4W", snapshot, {"tab_id": "w7:t4R", "workspace_id": "w7"})
        self.assertEqual((ws, tab), ("w7", "w7:t4W"))
        ws, tab = at.derive_location(None, snapshot, {"tab_id": "w7:t4W"})
        self.assertEqual((ws, tab), ("w7", "w7:t4W"))
        ws, tab = at.derive_location(None, snapshot, {})
        self.assertEqual((ws, tab), ("w8", "w8:t1"))
        # mouse parse
        self.assertEqual(at.parse_mouse(b"\x1b[<0;3;2M"), ("press", 0, 3, 2))
        self.assertEqual(at.parse_mouse(b"\x1b[<64;1;1M"), ("wheel_up", 64, 1, 1))
        self.assertEqual(at.parse_mouse(b"\x1b[<65;1;1M"), ("wheel_down", 65, 1, 1))
        self.assertEqual(at.parse_mouse("\x1b[<0;5;4m"), ("release", 0, 5, 4))
        self.assertIsNone(at.parse_mouse(b"junk"))


class FixRoundTests(unittest.TestCase):
    def test_19_parse_input_lone_esc_unwedges(self):
        self.assertEqual(at._parse_input(b"\x1b"), ([], b"\x1b"))
        self.assertEqual(at._parse_input(b"\x1bq"),
                         ([("key", "other"), ("key", "q")], b""))
        self.assertEqual(at._parse_input(b"\x1bj"),
                         ([("key", "other"), ("key", "down")], b""))
        events, rest = at._parse_input(b"\x1b[")
        self.assertEqual((events, rest), ([], b"\x1b["))
        self.assertEqual(at._parse_input(rest + b"A"), ([("key", "up")], b""))

    def test_20_parse_input_partial_mouse_cap(self):
        self.assertEqual(at._parse_input(b"\x1b[<0;1"), ([], b"\x1b[<0;1"))
        buf = b"\x1b[<0;" + b"1" * 40
        self.assertGreater(len(buf), 32)
        self.assertEqual(at._parse_input(buf), ([], b""))
        self.assertEqual(at._parse_input(b"q"), ([("key", "q")], b""))

    def test_21_live_rows_exclusion_and_dedup(self):
        snapshot = {
            "panes": [
                {"pane_id": "w1:pTree", "title": "Agent Tree", "tab_id": "w1:t1"},
                {"pane_id": "w1:pTree2", "title": "Agent Tree", "tab_id": "w1:t2"},
                {"pane_id": "w1:p1", "tab_id": "w1:t1", "agent_status": "unknown"},
                {"pane_id": "w1:p1", "tab_id": "w1:t1", "agent_status": "idle"},
                {"pane_id": ["unhashable"], "tab_id": "w1:t1"},
                {"pane_id": "", "tab_id": "w1:t1"},
            ],
            "agents": [
                {"pane_id": "w1:p1", "name": "worker-x", "agent_status": "working"},
                {"pane_id": "w1:p9", "name": "scout-y", "agent_status": "idle"},
            ],
        }
        rows = at._live_rows(snapshot, exclude={"w1:pTree", "w1:pTree2"})
        self.assertEqual([r["pane_id"] for r in rows], ["w1:p1", "w1:p9"])
        self.assertEqual(rows[0]["name"], "worker-x")       # agent fields win
        self.assertEqual(rows[0]["agent_status"], "working")

    def test_22_classify_boundaries(self):
        def pane(pid, **extra):
            row = {"pane_id": pid, "tab_id": "w1:t1"}
            row.update(extra)
            return row

        panes = [
            pane("w1:pFresh20", title="Agent Tree"),                    # age exactly 20
            pane("w1:pStale21", title="Agent Tree"),                    # age 21
            pane("w1:pExpiredNoTitle", title="shell"),                 # expired alone
            pane("w1:pTitleOnly", title="Agent Tree"),                 # no entry
            pane("w1:pLabelStale", label="Agent Tree"),                # label corroborates
            pane("w1:pFutureTitled", title="Agent Tree"),              # future ts
            pane("w1:pFuturePlain", title="shell"),                    # future ts
            pane("w1:pStringTsTitled", title="Agent Tree"),            # str ts, no crash
            pane("w1:pStringTsPlain", title="shell"),                  # str ts
            pane("w1:pBoolTsTitled", title="Agent Tree"),              # bool ts != numeric
            pane(["unhashable"], title="Agent Tree"),
            pane("", title="Agent Tree"),
        ]
        registry = {
            "w1:pFresh20": {"ts": 980.0},
            "w1:pStale21": {"ts": 979.0},
            "w1:pExpiredNoTitle": {"ts": 900.0},
            "w1:pLabelStale": {"ts": 900.0},
            "w1:pFutureTitled": {"ts": 1100.0},
            "w1:pFuturePlain": {"ts": 1100.0},
            "w1:pStringTsTitled": {"ts": "980"},
            "w1:pStringTsPlain": {"ts": "980"},
            "w1:pBoolTsTitled": {"ts": True},
        }
        fresh, stale = at.classify_trees(panes, registry, 1000.0)
        self.assertEqual(fresh, ["w1:pFresh20"])
        self.assertEqual(sorted(stale), ["w1:pBoolTsTitled", "w1:pFutureTitled",
                                         "w1:pLabelStale", "w1:pStale21",
                                         "w1:pStringTsTitled"])

    def test_23_registry_path_not_hardcoded(self):
        src = (Path(__file__).resolve().parent.parent / "agent_tree.py").read_text()
        self.assertNotIn('"/home/ayman/.local/state/angel/tasks.json"', src)
        self.assertEqual(at.REGISTRY_PATH,
                         str(Path.home() / ".local" / "state" / "angel" / "tasks.json"))

    def test_24_parse_pane_id_scout_json(self):
        stdout = ('{"id":"cli:plugin","result":{"plugin_pane":{"entrypoint":"tree",'
                  '"pane":{"agent_status":"unknown","cwd":"/home/ayman/.worktrees/agenttree",'
                  '"focused":false,"foreground_cwd":"/home/ayman/.worktrees/agenttree",'
                  '"label":"Agent Tree","pane_id":"w7:p5S","revision":0,'
                  '"scroll":{"max_offset_from_bottom":0,"offset_from_bottom":0,'
                  '"viewport_rows":47},"tab_id":"w7:t51",'
                  '"terminal_id":"term_6628714bb170627","workspace_id":"w7"},'
                  '"plugin_id":"agenttree"},"type":"plugin_pane_opened"}}')
        self.assertEqual(at.parse_pane_id(stdout), "w7:p5S")
        self.assertIsNone(at.parse_pane_id("not json"))
        self.assertIsNone(at.parse_pane_id('{"result":{}}'))
        self.assertIsNone(at.parse_pane_id(
            '{"result":{"plugin_pane":{"pane":{"pane_id":""}}}}'))

    def test_25_truncate_display_width(self):
        self.assertEqual(at._display_width("あい"), 4)
        self.assertEqual(at._truncate("あいうえお", 5), "あい…")
        self.assertEqual(at._truncate("éx", 2), "éx")
        self.assertEqual(at._truncate("abc", 2), "a…")

    def test_26_control_chars_stripped_from_labels(self):
        roots = at.build_tree({}, [agent(None, "w1:p1", "idle", "Bad\x1b[31mTitle\x07")])
        leaf = [l for l in leaves(roots) if l.pane_id == "w1:p1"][0]
        self.assertEqual(leaf.label, "w1:p1 Bad[31mTitle")

    def test_27_close_tree_plugin_only_and_pop_semantics(self):
        failing = SimpleNamespace(returncode=1, stdout="", stderr="")
        with mock.patch.object(at, "_run", return_value=failing) as run:
            self.assertFalse(at._close_tree("w1:p1"))
            calls = [c.args[0] for c in run.call_args_list]
            self.assertEqual(calls, [["plugin", "pane", "close", "w1:p1"]])
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(at, "_run", return_value=ok):
            self.assertTrue(at._close_tree("w1:p1"))
        state = {"tree_panes": {"w1:p1": {"ts": 1}, "w1:p2": {"ts": 1}}}
        with mock.patch.object(at, "_close_tree", side_effect=[True, False]), \
                mock.patch.object(at, "_snapshot",
                                  return_value={"panes": [{"pane_id": "w1:p2"}]}):
            at._close_panes(state, ["w1:p1", "w1:p2"])
        self.assertEqual(state["tree_panes"], {"w1:p2": {"ts": 1}})  # kept: still live
        with mock.patch.object(at, "_close_tree", return_value=False), \
                mock.patch.object(at, "_snapshot", return_value={"panes": []}):
            at._close_panes(state, ["w1:p2"])
        self.assertEqual(state["tree_panes"], {})  # popped: confirmed gone

    def test_28_state_atomic_save_and_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            with mock.patch.object(at, "_state_path", return_value=target):
                at._save_state({"folded": ["angel"], "opt_out_tabs": [], "tree_panes": {}})
            self.assertEqual(json.loads(target.read_text()),
                             {"folded": ["angel"], "opt_out_tabs": [], "tree_panes": {}})
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["state.json"])
        self.assertEqual(at._merge_lists(["a"], ["a", "b"], ["a", "c"]), ["a", "c", "b"])
        self.assertEqual(at._merge_lists(["t1", "t2"], ["t1"], ["t1", "t2"]), ["t1"])
        self.assertEqual(
            at._merge_tree_panes({"p1": {"ts": 1}, "p2": {"ts": 1}},
                                 {"p1": {"ts": 1}},
                                 {"p1": {"ts": 99}, "p2": {"ts": 99}, "p3": {"ts": 5}}),
            {"p1": {"ts": 99}, "p3": {"ts": 5}})

    def test_29_one_render_registry_none_exits_2(self):
        with mock.patch.object(at, "_snapshot", return_value={"panes": [], "agents": []}), \
                mock.patch.object(at, "_registry", return_value=None):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = at._one_render()
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue().strip(), "Agent Tree — waiting for herdr")

    def test_30_dedupe_after_open_keeps_smallest_sorted_fresh(self):
        now = at.time.time()
        state = {"tree_panes": {"w1:pNew": {"tab_id": "w1:t1", "ts": now}}}
        rescan = {"panes": [
            {"pane_id": "w1:pOld", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pNew", "title": "Agent Tree", "tab_id": "w1:t1"},
        ]}
        closed = []

        def fake_close(pane_id):
            closed.append(pane_id)
            return True

        disk = {"tree_panes": {"w1:pOld": {"tab_id": "w1:t1", "ts": now}}}
        with mock.patch.object(at.time, "sleep", return_value=None), \
                mock.patch.object(at, "_snapshot", return_value=rescan), \
                mock.patch.object(at, "_load_state", return_value=disk), \
                mock.patch.object(at, "_close_tree", side_effect=fake_close):
            at._dedupe_after_open(state, "w1:t1", "w1:pNew")
        # Both racing ensures reload the same registry and keep the same
        # deterministic keeper (smallest fresh pane_id, here the just-opened
        # one); the extra is closed. Cross-order proof: test_47.
        self.assertEqual(closed, ["w1:pOld"])
        self.assertIn("w1:pNew", state["tree_panes"])
        self.assertNotIn("w1:pOld", state["tree_panes"])
        self.assertEqual(state.get("_deleted_panes"), {"w1:pOld"})

    def test_31_sink_guards_skip_bad_pane_ids(self):
        with mock.patch.object(at, "_run") as run:
            self.assertFalse(at._close_tree("-x"))
            self.assertFalse(at._close_tree(123))
            self.assertFalse(at._close_tree(None))
            at._jump("-x")
            at._jump(123)
            at._heartbeat("-x")
            at._heartbeat(None)
            run.assert_not_called()
        with mock.patch.object(at, "_run") as run:
            at._jump("w1:p1")
            at._heartbeat("w1:p1")
            self.assertEqual([c.args[0] for c in run.call_args_list], [
                ["agent", "focus", "w1:p1"],
                ["pane", "report-metadata", "w1:p1", "--source", "agenttree",
                 "--ttl-ms", "20000", "--title", "Agent Tree"],
            ])

    def test_32_parse_pane_id_recursive_and_open_fallback(self):
        self.assertEqual(at.parse_pane_id('{"pane_id":"w1:pTop"}'), "w1:pTop")
        self.assertEqual(at.parse_pane_id('{"a":[{"b":{"pane_id":"w1:pNest"}}]}'),
                         "w1:pNest")
        self.assertEqual(at.parse_pane_id(
            '{"pane_id":"-bad","x":{"pane_id":"w1:pGood"}}'), "w1:pGood")
        self.assertEqual(at.parse_pane_id(
            '{"pane_id":"w1:pOther","result":{"plugin_pane":{"pane":{"pane_id":"w1:pScout"}}}}'),
            "w1:pScout")
        ok = SimpleNamespace(returncode=0, stdout="not json", stderr="")
        snap = {"panes": [{"pane_id": "w1:p1"}]}
        with mock.patch.object(at, "_run", return_value=ok), \
                mock.patch.object(at, "_snapshot", return_value={
                    "panes": [{"pane_id": "w1:p1"}, {"pane_id": "w1:pNew"}]}):
            self.assertEqual(at._open_tree(snap, "w1", "w1:t1"), "w1:pNew")
        with mock.patch.object(at, "_run", return_value=ok), \
                mock.patch.object(at, "_snapshot", return_value={
                    "panes": [{"pane_id": "w1:p1"}, {"pane_id": "w1:pA"},
                              {"pane_id": "w1:pB"}]}):
            self.assertIsNone(at._open_tree(snap, "w1", "w1:t1"))

    def test_61_open_tree_docks_left_swap_then_resize(self):
        # Probe-measured (herdr 0.9.5): swap exchanges slots; resize amount is
        # a fraction of the pre-split target slot (172 here, halved to 86 by
        # the default split), so 29 cols needs left (86-29)/172 = 0.3314.
        snap = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}],
                "focused_pane_id": "w1:p1",
                "layouts": [{"tab_id": "w1:t1", "area": {"width": 172, "height": 49},
                             "panes": [{"pane_id": "w1:p1",
                                        "rect": {"x": 0, "y": 0, "width": 172, "height": 49}}]}]}
        ok = SimpleNamespace(returncode=0, stdout='{"pane_id":"w1:pNew"}', stderr="")
        bad = SimpleNamespace(returncode=1, stdout="", stderr="boom")
        open_argv = ["plugin", "pane", "open", "--plugin", "agenttree", "--entrypoint", "tree",
                     "--placement", "split", "--direction", "right", "--no-focus",
                     "--target-pane", "w1:p1"]
        swap_argv = ["pane", "swap", "--source-pane", "w1:pNew", "--target-pane", "w1:p1"]
        resize_argv = ["pane", "resize", "--pane", "w1:pNew", "--direction", "left",
                       "--amount", "0.3314"]
        focus_argv = ["agent", "focus", "w1:p1"]
        with mock.patch.object(at, "_run", return_value=ok) as run:
            self.assertEqual(at._open_tree(snap, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, resize_argv, focus_argv])
        # Swap failure: right-split tree still returned, no resize/focus restore.
        with mock.patch.object(at, "_run", side_effect=[ok, bad]) as run:
            self.assertEqual(at._open_tree(snap, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list], [open_argv, swap_argv])
        # Resize failure: focus still restored after the failed resize.
        with mock.patch.object(at, "_run", side_effect=[ok, ok, bad, ok]) as run:
            self.assertEqual(at._open_tree(snap, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, resize_argv, focus_argv])
        # Open failure / ambiguous fallback id: no swap/resize at all.
        with mock.patch.object(at, "_run", return_value=bad) as run:
            self.assertIsNone(at._open_tree(snap, "w1", "w1:t1"))
            self.assertEqual([c.args[0] for c in run.call_args_list], [open_argv])
        unparseable = SimpleNamespace(returncode=0, stdout="not json", stderr="")
        two_new = {"panes": [{"pane_id": "w1:p1"}, {"pane_id": "w1:pA"}, {"pane_id": "w1:pB"}]}
        with mock.patch.object(at, "_run", return_value=unparseable) as run, \
                mock.patch.object(at, "_snapshot", return_value=two_new):
            self.assertIsNone(at._open_tree(snap, "w1", "w1:t1"))
            self.assertEqual([c.args[0] for c in run.call_args_list], [open_argv])
        # Unparseable but exactly one new id: that pane is docked too.
        one_new = {"panes": [{"pane_id": "w1:p1"}, {"pane_id": "w1:pNew"}]}
        with mock.patch.object(at, "_run", return_value=unparseable) as run, \
                mock.patch.object(at, "_snapshot", return_value=one_new):
            self.assertEqual(at._open_tree(snap, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, resize_argv, focus_argv])
        # Narrower slot (W=40, halved to 20 < 29): resize right by 9/40.
        narrow = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}],
                  "focused_pane_id": "w1:p1",
                  "layouts": [{"tab_id": "w1:t1", "area": {"width": 40, "height": 49},
                               "panes": [{"pane_id": "w1:p1",
                                          "rect": {"x": 0, "y": 0, "width": 40, "height": 49}}]}]}
        narrow_resize = ["pane", "resize", "--pane", "w1:pNew", "--direction", "right",
                         "--amount", "0.2250"]
        with mock.patch.object(at, "_run", return_value=ok) as run:
            self.assertEqual(at._open_tree(narrow, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, narrow_resize, focus_argv])
        # Wide slot (W=400): desired 0.4275 exceeds the 0.5->0.1 clamp, emit 0.4000.
        wide = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}],
                "focused_pane_id": "w1:p1",
                "layouts": [{"tab_id": "w1:t1", "area": {"width": 400, "height": 49},
                             "panes": [{"pane_id": "w1:p1",
                                        "rect": {"x": 0, "y": 0, "width": 400, "height": 49}}]}]}
        wide_resize = ["pane", "resize", "--pane", "w1:pNew", "--direction", "left",
                       "--amount", "0.4000"]
        with mock.patch.object(at, "_run", return_value=ok) as run:
            self.assertEqual(at._open_tree(wide, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, wide_resize, focus_argv])
        # Layouts absent: target from panes, no resize, focus still restored.
        no_layout = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}],
                     "focused_pane_id": "w1:p1"}
        with mock.patch.object(at, "_run", return_value=ok) as run:
            self.assertEqual(at._open_tree(no_layout, "w1", "w1:t1"), "w1:pNew")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [open_argv, swap_argv, focus_argv])

    def test_62_dock_focus_fallback_to_pane_focus_right(self):
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        bad = SimpleNamespace(returncode=1, stdout="", stderr="agent_not_found")
        swap = ["pane", "swap", "--source-pane", "w1:pNew", "--target-pane", "w1:p1"]
        fallback = ["pane", "focus", "--direction", "right", "--pane", "w1:pNew"]
        # agent focus rc=1 (plain pane): directional fallback from the tree.
        with mock.patch.object(at, "_run", side_effect=[ok, bad, ok]) as run:
            at._dock_tree_left("w1:pNew", "w1:p1", None, "w1:p1")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [swap, ["agent", "focus", "w1:p1"], fallback])
        # agent focus proc is None: same fallback.
        with mock.patch.object(at, "_run", side_effect=[ok, None, ok]) as run:
            at._dock_tree_left("w1:pNew", "w1:p1", None, "w1:p1")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [swap, ["agent", "focus", "w1:p1"], fallback])
        # agent focus rc=0: no pane-focus call (success argv unchanged).
        with mock.patch.object(at, "_run", side_effect=[ok, ok]) as run:
            at._dock_tree_left("w1:pNew", "w1:p1", None, "w1:p1")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [swap, ["agent", "focus", "w1:p1"]])

    def test_63_ensure_blocks_on_external_lock_then_proceeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered = threading.Event()
            result = []
            fd = os.open(str(Path(tmp) / "state.lock"), os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX)
            thread = threading.Thread(
                target=lambda: result.append(at._ensure()), daemon=True)

            def fake_load():
                entered.set()
                return {"folded": [], "opt_out_tabs": [], "tree_panes": {}}

            try:
                with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": tmp}), \
                        mock.patch.object(at, "_load_state", side_effect=fake_load), \
                        mock.patch.object(at, "_snapshot", return_value=None):
                    thread.start()
                    # Mutating section (first state load) must not be reached
                    # while the external flock is held.
                    self.assertFalse(entered.wait(0.3))
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                    fd = None
                    self.assertTrue(entered.wait(2))
                    thread.join(2)
            finally:
                if fd is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [0])

    def test_64_startup_ensure_reentrant_no_self_deadlock(self):
        # _startup holds the lock and calls _ensure; the nested acquire must
        # be a no-op in the same thread, not a second blocking flock.
        with tempfile.TemporaryDirectory() as tmp:
            snap = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}],
                    "layouts": [{"tab_id": "w1:t1", "area": {"width": 172, "height": 49},
                                 "panes": [{"pane_id": "w1:p1", "rect": {"width": 172}}]}]}
            state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
            result = []
            thread = threading.Thread(
                target=lambda: result.append(at._startup()), daemon=True)
            with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": tmp}), \
                    mock.patch.object(at, "_snapshot", return_value=snap), \
                    mock.patch.object(at, "_load_state", return_value=state), \
                    mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                    mock.patch.object(at, "_tab_openable", return_value=False), \
                    mock.patch.object(at, "_persist", return_value={}):
                thread.start()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [0])

    def test_65_lock_open_failure_falls_back_unlocked(self):
        # Real temp state dir + real _load_state; only state.lock open fails.
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "state.json").write_text(json.dumps(
                {"folded": ["w1:t1"], "opt_out_tabs": [], "tree_panes": {}}))
            real_open = os.open

            def selective_open(path, flags, mode=0o777, **kw):
                if str(path).endswith("state.lock"):
                    raise OSError("lock unopenable")
                return real_open(path, flags, mode, **kw)

            with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": tmp}), \
                    mock.patch.object(at.os, "open", side_effect=selective_open), \
                    mock.patch.object(at, "_load_state", wraps=at._load_state) as load, \
                    mock.patch.object(at, "_snapshot", return_value=None):
                self.assertEqual(at._ensure(), 0)
            load.assert_called_once()

    def test_66_toggle_and_startup_block_on_external_lock(self):
        # Mirrors test_63 for _toggle/_startup: first snapshot read must not
        # happen until the external flock is released (deleting either
        # wrapper fails its subTest).
        for name in ("_toggle", "_startup"):
            with self.subTest(entry=name), tempfile.TemporaryDirectory() as tmp:
                entered = threading.Event()
                result = []
                fd = os.open(str(Path(tmp) / "state.lock"), os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(fd, fcntl.LOCK_EX)
                thread = threading.Thread(
                    target=lambda: result.append(getattr(at, name)()), daemon=True)

                def fake_snapshot():
                    entered.set()
                    return None

                try:
                    with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": tmp}), \
                            mock.patch.object(at, "_snapshot", side_effect=fake_snapshot):
                        thread.start()
                        self.assertFalse(entered.wait(0.3))
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                        fd = None
                        self.assertTrue(entered.wait(2))
                        thread.join(2)
                finally:
                    if fd is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                    thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [0])

    def test_33_trees_in_tab_skips_unhashable_pane_ids(self):
        now = at.time.time()
        snapshot = {"panes": [
            {"pane_id": ["unhashable"], "tab_id": "w1:t1"},
            {"pane_id": "w1:p1", "title": "Agent Tree", "tab_id": "w1:t1"},
        ]}
        fresh, stale = at._trees_in_tab(
            snapshot, "w1:t1", {"w1:p1": {"tab_id": "w1:t1", "ts": now}})
        self.assertEqual(fresh, ["w1:p1"])
        self.assertEqual(stale, [])

    def test_47_dedupe_keeper_same_across_snapshot_order(self):
        now = at.time.time()
        outcomes = []
        for order in (["w1:pOld", "w1:pNew"], ["w1:pNew", "w1:pOld"]):
            state = {"tree_panes": {"w1:pNew": {"tab_id": "w1:t1", "ts": now}}}
            rescan = {"panes": [{"pane_id": pid, "title": "Agent Tree",
                                 "tab_id": "w1:t1"} for pid in order]}
            closed = []
            disk = {"tree_panes": {"w1:pOld": {"tab_id": "w1:t1", "ts": now}}}

            def fake_close(pane_id):
                closed.append(pane_id)
                return True

            with mock.patch.object(at.time, "sleep", return_value=None), \
                    mock.patch.object(at, "_snapshot", return_value=rescan), \
                    mock.patch.object(at, "_load_state", return_value=disk), \
                    mock.patch.object(at, "_close_tree", side_effect=fake_close):
                at._dedupe_after_open(state, "w1:t1", "w1:pNew")
            outcomes.append((tuple(closed), frozenset(state["tree_panes"])))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][0], ("w1:pOld",))  # smallest fresh pane_id kept
        self.assertEqual(outcomes[0][1], frozenset({"w1:pNew"}))

    def test_48_resolve_slug_set_only_exact_contract(self):
        # No-dash names have no fallback parse, isolating the exact-membership path.
        self.assertIsNone(at.resolve_slug("plainname", {"s": ["plainname"]}))
        self.assertIsNone(at.resolve_slug("plainname", {"s": ("plainname",)}))
        self.assertIsNone(at.resolve_slug("plainname", {"s": {"plainname": "worker"}}))
        self.assertEqual(at.resolve_slug("plainname", {"s": {"plainname"}}), "s")
        # List-valued exact hit must not beat the fallback slug.
        idx = {"decayui": ["worker-decayui-2"], "decayui-2": {"foreman-decayui-2"}}
        self.assertEqual(at.resolve_slug("worker-decayui-2", idx), "decayui-2")

    def test_49_ensure_guards_no_snapshot_no_tab(self):
        state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
        with mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_snapshot", return_value=None), \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_not_called()
        with mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_snapshot", return_value={"panes": []}), \
                mock.patch.object(at, "_derive", return_value=(None, None)), \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_not_called()

    def test_50_ensure_opt_out_and_unopenable_no_open(self):
        snap = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}]}
        opted = {"folded": [], "opt_out_tabs": ["w1:t1"], "tree_panes": {}}
        with mock.patch.object(at, "_load_state", return_value=opted), \
                mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_open_tree") as open_tree, \
                mock.patch.object(at, "_close_tree") as close_tree:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_not_called()
            close_tree.assert_not_called()
        plain = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
        with mock.patch.object(at, "_load_state", return_value=plain), \
                mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=False), \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_not_called()

    def test_51_ensure_fresh_closes_extras_keeper_remains(self):
        now = at.time.time()
        state = {"folded": [], "opt_out_tabs": [], "tree_panes": {
            "w1:pB": {"tab_id": "w1:t1", "ts": now},
            "w1:pA": {"tab_id": "w1:t1", "ts": now},
            "w1:pS": {"tab_id": "w1:t1", "ts": now - 100}}}
        snap = {"panes": [
            {"pane_id": "w1:pB", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pA", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pS", "title": "Agent Tree", "tab_id": "w1:t1"}]}
        closed = []

        def fake_close(pane_id):
            closed.append(pane_id)
            return True

        with mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=True), \
                mock.patch.object(at, "_close_tree", side_effect=fake_close), \
                mock.patch.object(at, "_persist", return_value={}), \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_not_called()
        self.assertEqual(set(closed), {"w1:pB", "w1:pS"})  # smallest fresh id kept
        self.assertEqual(set(state["tree_panes"]), {"w1:pA"})

    def test_52_ensure_opens_registers_before_dedupe(self):
        state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
        snap = {"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}]}
        at_dedupe = {}

        def fake_dedupe(st, tab_id, opened_id):
            at_dedupe.update(st["tree_panes"])

        with mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=True), \
                mock.patch.object(at, "_open_tree", return_value="w1:pOpen") as open_tree, \
                mock.patch.object(at, "_dedupe_after_open", side_effect=fake_dedupe), \
                mock.patch.object(at, "_persist", return_value={}) as persist:
            self.assertEqual(at._ensure(), 0)
            open_tree.assert_called_once()
        self.assertIn("w1:pOpen", at_dedupe)  # registered before rescan/dedupe
        self.assertIn("w1:pOpen", state["tree_panes"])
        self.assertTrue(persist.called)

    def test_53_toggle_guards_no_snapshot_no_tab_unopenable(self):
        with mock.patch.object(at, "_snapshot", return_value=None), \
                mock.patch.object(at, "_load_state") as load_state:
            self.assertEqual(at._toggle(), 0)
            load_state.assert_not_called()
        with mock.patch.object(at, "_snapshot", return_value={"panes": []}), \
                mock.patch.object(at, "_derive", return_value=(None, None)), \
                mock.patch.object(at, "_load_state") as load_state:
            self.assertEqual(at._toggle(), 0)
            load_state.assert_not_called()
        with mock.patch.object(at, "_snapshot",
                               return_value={"panes": [{"pane_id": "w1:p1", "tab_id": "w1:t1"}]}), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=False), \
                mock.patch.object(at, "_load_state") as load_state, \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._toggle(), 0)
            load_state.assert_not_called()  # gate precedes any state/opt-out change
            open_tree.assert_not_called()

    def test_54_toggle_fresh_closes_and_opts_out(self):
        now = at.time.time()
        state = {"folded": [], "opt_out_tabs": [], "tree_panes": {
            "w1:pFresh": {"tab_id": "w1:t1", "ts": now},
            "w1:pStale": {"tab_id": "w1:t1", "ts": now - 100}}}
        snap = {"panes": [
            {"pane_id": "w1:pFresh", "title": "Agent Tree", "tab_id": "w1:t1"},
            {"pane_id": "w1:pStale", "title": "Agent Tree", "tab_id": "w1:t1"}]}
        closed = []

        def fake_close(pane_id):
            closed.append(pane_id)
            return True

        with mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=True), \
                mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_close_tree", side_effect=fake_close), \
                mock.patch.object(at, "_persist", return_value={}), \
                mock.patch.object(at, "_open_tree") as open_tree:
            self.assertEqual(at._toggle(), 0)
            open_tree.assert_not_called()
        self.assertEqual(set(closed), {"w1:pFresh", "w1:pStale"})
        self.assertEqual(state["opt_out_tabs"], ["w1:t1"])
        self.assertEqual(state["tree_panes"], {})

    def test_55_toggle_no_fresh_clears_optout_closes_stale_opens(self):
        now = at.time.time()
        state = {"folded": [], "opt_out_tabs": ["w1:t1"], "tree_panes": {
            "w1:pStale": {"tab_id": "w1:t1", "ts": now - 100}}}
        snap = {"panes": [
            {"pane_id": "w1:pStale", "title": "Agent Tree", "tab_id": "w1:t1"}]}
        closed = []
        at_dedupe = {}

        def fake_close(pane_id):
            closed.append(pane_id)
            return True

        def fake_dedupe(st, tab_id, opened_id):
            at_dedupe.update(st["tree_panes"])

        with mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_derive", return_value=("w1", "w1:t1")), \
                mock.patch.object(at, "_tab_openable", return_value=True), \
                mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_close_tree", side_effect=fake_close), \
                mock.patch.object(at, "_open_tree", return_value="w1:pOpen"), \
                mock.patch.object(at, "_dedupe_after_open", side_effect=fake_dedupe), \
                mock.patch.object(at, "_persist", return_value={}):
            self.assertEqual(at._toggle(), 0)
        self.assertEqual(closed, ["w1:pStale"])
        self.assertEqual(state["opt_out_tabs"], [])
        self.assertIn("w1:pOpen", at_dedupe)  # registered before dedupe
        self.assertIn("w1:pOpen", state["tree_panes"])

    def test_56_startup_prunes_closes_stale_then_ensures(self):
        with mock.patch.object(at, "_snapshot", return_value=None), \
                mock.patch.object(at, "_load_state") as load_state, \
                mock.patch.object(at, "_ensure") as ensure:
            self.assertEqual(at._startup(), 0)
            load_state.assert_not_called()
            ensure.assert_not_called()
        now = at.time.time()
        state = {"folded": [], "opt_out_tabs": [], "tree_panes": {
            "w1:pLiveStale": {"tab_id": "w1:t1", "ts": now - 100},
            "w1:pDead": {"tab_id": "w1:t1", "ts": now}}}
        snap = {"panes": [
            {"pane_id": "w1:pLiveStale", "title": "Agent Tree", "tab_id": "w1:t1"}]}
        closed = []

        def fake_close(pane_id):
            closed.append(pane_id)
            return True

        with mock.patch.object(at, "_snapshot", return_value=snap), \
                mock.patch.object(at, "_load_state", return_value=state), \
                mock.patch.object(at, "_close_tree", side_effect=fake_close), \
                mock.patch.object(at, "_persist", return_value={}), \
                mock.patch.object(at, "_ensure", return_value=0) as ensure:
            self.assertEqual(at._startup(), 0)
            ensure.assert_called_once_with(wait=True)
        self.assertEqual(closed, ["w1:pLiveStale"])
        self.assertEqual(state["tree_panes"], {})  # dead pruned, stale closed+popped

    def test_57_ui_non_tty_delegates_to_one_render(self):
        fake_in = SimpleNamespace(isatty=lambda: False)
        fake_out = SimpleNamespace(isatty=lambda: True)
        with mock.patch.object(sys, "stdin", fake_in), \
                mock.patch.object(sys, "stdout", fake_out), \
                mock.patch.object(at, "_one_render", return_value=2) as one_render:
            self.assertEqual(at._ui(), 2)
            one_render.assert_called_once_with()


class MultiAngelTests(unittest.TestCase):
    def _four_angel_roots(self):
        return at.build_tree(REG, [
            angel("w6", status="done"), angel("w7", status="blocked"),
            angel("w8", status="idle"), angel("w9", status="done"),
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("scout-agenttree", "w7:p4S", "working"),
            agent("foreman-parity2", "w6:p94", "idle"),
            agent("worker-parity2", "w6:p9D", "working"),
        ])

    def test_34_four_angels_multiple_roots(self):
        roots = self._four_angel_roots()
        self.assertEqual([r.id for r in roots],
                         ["angel:w6", "angel:w7", "angel:w8", "angel:w9"])
        self.assertEqual([r.label for r in roots],
                         ["Angel w6", "Angel w7", "Angel w8", "Angel w9"])
        self.assertEqual([r.pane_id for r in roots],
                         ["w6:p1", "w7:p1", "w8:p1", "w9:p1"])
        # w6/w7 aggregate live descendants (working beats idle/done); w8/w9 have
        # no descendants, so they take their Angel row status (idle/done).
        self.assertEqual([r.status for r in roots],
                         ["working", "working", "idle", "done"])
        self.assertTrue(all(r.jumpable for r in roots))
        slug_sets = [{b.id for b in r.children} for r in roots]
        self.assertEqual(slug_sets, [{"slug:parity2"}, {"slug:agenttree"}, set(), set()])
        self.assertNotIn("angel", [r.id for r in roots])
        self.assertTrue({f"w{i}:p1" for i in range(6, 10)}.isdisjoint(
            l.pane_id for l in leaves(roots)))
        self.assertEqual(at.footer_counts(roots)["live"], 4)

    def test_35_no_angel_in_unassigned(self):
        roots = self._four_angel_roots()
        angel_panes = {f"w{i}:p1" for i in range(6, 10)}
        self.assertTrue(angel_panes.isdisjoint(l.pane_id for l in leaves(roots)))
        self.assertTrue(angel_panes.isdisjoint(
            l.pane_id for l in leaves(roots) if l.branch_id == "unassigned"))
        roots2 = at.build_tree(REG, [angel("w6"), agent(None, "w6:p2", "working", "Win")])
        leaf = [l for l in leaves(roots2) if l.pane_id == "w6:p2"][0]
        self.assertEqual(leaf.branch_id, "unassigned")
        self.assertNotIn("w6:p1", [l.pane_id for l in leaves(roots2)])

    def test_36_family_under_own_workspace_angel(self):
        reg = {
            "fam6": record("working", {"foreman-fam6": {"role": "foreman"},
                                       "worker-fam6": {"role": "worker"}}),
            "fam8": record("working", {"foreman-fam8": {"role": "foreman"},
                                       "worker-fam8": {"role": "worker"}}),
        }
        roots = at.build_tree(reg, [
            angel("w6"), angel("w8"),
            agent("foreman-fam6", "w6:p2", "working"),
            agent("foreman-fam8", "w8:p2", "working"),
        ])
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w8"])
        by_root = {r.id: {b.id for b in r.children} for r in roots}
        self.assertEqual(by_root, {"angel:w6": {"slug:fam6"}, "angel:w8": {"slug:fam8"}})

    def test_37_single_angel_one_root(self):
        reg = {"fam7": record("working", {"foreman-fam7": {"role": "foreman"},
                                          "worker-fam7": {"role": "worker"}})}
        roots = at.build_tree(reg, [
            angel("w7"),
            agent("foreman-fam7", "w7:p2", "working"),
        ])
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0].id, "angel:w7")
        rows = at.visible_rows(roots, frozenset())
        self.assertEqual([r.id for r in rows if r.kind == "root"], ["angel:w7"])

    def test_38_zero_angels_fallback_root(self):
        roots = at.build_tree(REG, [
            agent("foreman-agenttree", "w7:p4R", "done"),
            agent("worker-parity2", "w6:p9D", "working"),
        ])
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0].id, "angel")
        self.assertEqual(roots[0].label, "Angel")
        self.assertIsNone(roots[0].pane_id)
        self.assertFalse(roots[0].jumpable)
        self.assertEqual({b.id for b in roots[0].children},
                         {"slug:agenttree", "slug:parity2"})

    def test_39_fallback_orphan_and_dead_family(self):
        reg = {
            "fam6": record("working", {"foreman-fam6": {"role": "foreman"},
                                       "worker-fam6": {"role": "worker"}}),
            "fam7": record("working", {"foreman-fam7": {"role": "foreman"},
                                       "worker-fam7": {"role": "worker"}}),
            "famdead": record("working", {"foreman-famdead": {"role": "foreman"},
                                          "worker-famdead": {"role": "worker"}}),
        }
        roots = at.build_tree(reg, [
            angel("w7"),
            agent("foreman-fam7", "w7:p2", "working"),
            agent("foreman-fam6", "w6:p2", "working"),
        ])
        self.assertEqual([r.id for r in roots], ["angel:w7", "angel"])
        self.assertEqual({b.id for b in roots[0].children}, {"slug:fam7"})
        self.assertEqual({b.id for b in roots[1].children},
                         {"slug:fam6", "slug:famdead"})

    def test_40_angel_detection_negatives_and_tree_drop(self):
        w3 = angel("w3"); w3["tab_id"] = "w3:t2"
        w5 = angel("w5"); w5["workspace_id"] = "wX"
        w6 = angel("w6"); w6["interactive_ready"] = True
        w8 = angel("w8"); w8["label"] = "Agent Tree"
        roots = at.build_tree({}, [
            agent("stranger-one", "w1:p1", "working"),
            {"pane_id": "w2:p1", "tab_id": "w2:t1", "workspace_id": "w2",
             "agent_status": "unknown"},
            w3,
            angel("w4", pane="w4:p2"),
            w5,
            w6,
            angel("w7", title="Agent Tree"),
            w8,
        ])
        self.assertEqual([r.id for r in roots], ["angel"])
        pane_ids = [l.pane_id for l in leaves(roots)]
        self.assertNotIn("w7:p1", pane_ids)
        self.assertNotIn("w8:p1", pane_ids)
        by_pane = {l.pane_id: l for l in leaves(roots) if l.pane_id}
        for pid in ("w1:p1", "w2:p1", "w3:p1", "w4:p2", "w5:p1", "w6:p1"):
            self.assertEqual(by_pane[pid].branch_id, "unassigned", pid)

    def test_41_per_root_fold(self):
        reg = {
            "fam6": record("working", {"foreman-fam6": {"role": "foreman"}}),
            "fam7": record("working", {"foreman-fam7": {"role": "foreman"}}),
        }
        roots = at.build_tree(reg, [
            angel("w6"), angel("w7"),
            agent("foreman-fam6", "w6:p2", "working"),
            agent("foreman-fam7", "w7:p2", "working"),
        ])
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w7"])
        ids = [r.id for r in at.visible_rows(roots, {"angel:w6"})]
        self.assertIn("angel:w6", ids)
        self.assertNotIn("slug:fam6", ids)
        self.assertNotIn("leaf:w6:p2", ids)
        self.assertIn("leaf:w7:p2", ids)
        folded = at.toggle_fold(frozenset(), "angel:w6")
        self.assertEqual(folded, frozenset({"angel:w6"}))
        self.assertEqual(at.toggle_fold(folded, "angel:w6"), frozenset())
        self.assertEqual(at.toggle_fold(frozenset(), "angel:"), frozenset())
        self.assertEqual(at.toggle_fold(folded, "angel:"), folded)
        self.assertEqual(at.toggle_fold(frozenset(), "bogus"), frozenset())

    def test_42_footer_counts_multi_root(self):
        reg = {
            "fam6": record("working", {"foreman-fam6": {"role": "foreman"},
                                       "worker-fam6": {"role": "worker"},
                                       "scout-fam6": {"role": "scout"}}),
            "fam7": record("working", {"foreman-fam7": {"role": "foreman"},
                                       "worker-fam7": {"role": "worker"}}),
        }
        roots = at.build_tree(reg, [
            angel("w6"), angel("w7"),
            agent("foreman-fam6", "w6:p2", "blocked"),
            agent("worker-fam6", "w6:p3", "working"),
            agent("foreman-fam7", "w7:p2", "done"),
            agent("stranger-z", "w9:p9", "idle"),
        ])  # scout-fam6 + worker-fam7 dead
        counts = at.footer_counts(roots)
        self.assertEqual(counts, {"blocked": 1, "working": 1, "done": 1, "idle": 1,
                                  "unknown": 0, "live": 4, "dead": 2, "unassigned": 1})
        self.assertEqual(at.format_footer(counts, 64),
                         "blocked 1 · working 1 · done 1 · idle 1 · unknown 0 · dead 2 · unassigned 1")
        self.assertEqual(at.format_footer(counts, 32),
                         "✗1 ●1 ✓1 ○1 ◌0 dead:2 unass:1")

    def test_43_dead_only_root_uses_angel_status(self):
        reg = {"fam8": record("working", {"foreman-fam8": {"role": "foreman"},
                                          "worker-fam8": {"role": "worker"}})}
        # Named row without a pane: joins fam8 to w8 via tier2 but is not a
        # live leaf, so every descendant is dead and the root must fall back
        # to its Angel row status rather than _branch_status ("unknown").
        joiner = {"name": "worker-fam8", "workspace_id": "w8",
                  "agent_status": "working"}
        roots = at.build_tree(reg, [angel("w8", status="done"), joiner])
        self.assertEqual([r.id for r in roots], ["angel:w8"])
        self.assertEqual({b.id for b in roots[0].children}, {"slug:fam8"})
        desc = [l for b in roots[0].children for l in b.children]
        self.assertTrue(desc)
        self.assertTrue(all(l.pane_id is None for l in desc))
        self.assertEqual(roots[0].status, "done")

    def test_44_tier2_join_dead_foreman_live_worker(self):
        reg = {"fam6": record("working", {"foreman-fam6": {"role": "foreman"},
                                          "worker-fam6": {"role": "worker"}})}
        roots = at.build_tree(reg, [
            angel("w6"),
            agent("worker-fam6", "w6:p2", "working"),
        ])  # foreman-fam6 absent/dead: tier1 misses, tier2 (worker) joins w6
        self.assertEqual([r.id for r in roots], ["angel:w6"])
        self.assertEqual({b.id for b in roots[0].children}, {"slug:fam6"})
        self.assertNotIn("angel", [r.id for r in roots])
        worker = by_label(roots, "worker-fam6")[0]
        self.assertEqual(worker.pane_id, "w6:p2")
        foreman = by_label(roots, "foreman-fam6")[0]
        self.assertIsNone(foreman.pane_id)

    def test_45_duplicate_and_session_only_angels(self):
        dup1 = angel("w6", status="working")
        dup2 = angel("w6", status="done")
        session_only = {"pane_id": "w9:p1", "tab_id": "w9:t1",
                        "workspace_id": "w9", "agent_status": "idle",
                        "agent_session": {"agent": "opencode"}}
        roots = at.build_tree({}, [dup1, dup2, session_only])
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w9"])
        self.assertEqual([r.pane_id for r in roots], ["w6:p1", "w9:p1"])
        # first duplicate wins (working, not dup2's done); session-only is idle
        self.assertEqual([r.status for r in roots], ["working", "idle"])
        self.assertEqual(leaves(roots), [])

    def test_46_legacy_fold_mixed_tree_only_fallback(self):
        reg = {
            "fam6": record("working", {"foreman-fam6": {"role": "foreman"}}),
            "fam7": record("working", {"foreman-fam7": {"role": "foreman"}}),
        }
        roots = at.build_tree(reg, [
            angel("w7"),
            agent("foreman-fam7", "w7:p2", "working"),
            agent("foreman-fam6", "w6:p2", "working"),  # orphan -> fallback
        ])
        self.assertEqual([r.id for r in roots], ["angel:w7", "angel"])
        ids = [r.id for r in at.visible_rows(roots, {"angel"})]
        self.assertEqual(ids, ["angel:w7", "slug:fam7", "leaf:w7:p2", "angel"])
        self.assertNotIn("slug:fam6", ids)
        self.assertNotIn("leaf:w6:p2", ids)

    def test_59_pi_angel_detection_both_forms(self):
        session_pi = {"pane_id": "w9:p1", "tab_id": "w9:t1",
                      "workspace_id": "w9", "agent_status": "idle",
                      "agent_session": {"agent": "pi"}}
        roots = at.build_tree({}, [angel("w6", kind="pi"), session_pi,
                                   angel("w8", kind="claude")])
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w9", "angel"])
        self.assertEqual([r.pane_id for r in roots], ["w6:p1", "w9:p1", None])
        self.assertEqual([r.jumpable for r in roots], [True, True, False])
        # non-opencode/pi kind is not an Angel: its pane stays a leaf
        self.assertIn("w8:p1", [l.pane_id for l in leaves(roots)])

    def test_60_root_activation_enter_jumps_space_folds(self):
        roots = at.build_tree(REG, [angel("w6", kind="pi"),
                                    agent("foreman-parity2", "w6:p94", "idle")])
        real = roots[0]
        self.assertEqual((real.pane_id, real.jumpable), ("w6:p1", True))
        self.assertEqual(at._activation_action(real, "enter"), "jump")
        self.assertEqual(at._activation_action(real, "click"), "jump")
        self.assertEqual(at._activation_action(real, "space"), "fold")
        branch = real.children[0]
        for intent in ("enter", "space", "click"):
            self.assertEqual(at._activation_action(branch, intent), "fold", intent)
        fallback = at.build_tree(REG, [agent("foreman-parity2", "w6:p94", "idle")])[0]
        self.assertEqual((fallback.pane_id, fallback.jumpable), (None, False))
        for intent in ("enter", "space", "click"):
            self.assertEqual(at._activation_action(fallback, intent), "fold", intent)
        leaf = [l for l in leaves(at.build_tree(REG, [agent("foreman-parity2", "w6:p94", "idle")])) if l.pane_id][0]
        self.assertEqual(at._activation_action(leaf, "enter"), "jump")
        self.assertEqual(at._activation_action(leaf, "space"), "jump")
        dead = at.Node(id="dead", kind="leaf", label="dead", pane_id=None, jumpable=False)
        for intent in ("enter", "space", "click"):
            self.assertEqual(at._activation_action(dead, intent), "noop", intent)

    def test_58_root_label_strips_controls_from_ws(self):
        roots = at.build_tree({}, [angel("w6\x1b\x07")])
        self.assertEqual([r.label for r in roots], ["Angel w6"])


class SidebarSyncTests(unittest.TestCase):
    def _reg(self):
        return {
            "alpha": record("working", {
                "foreman-alpha": {"role": "foreman"},
                "worker-alpha": {"role": "worker"},
                "scout-alpha": {"role": "scout"}}),  # dead scout -> 1/2
            "beta": record("working", {
                "foreman-beta": {"role": "foreman"},
                "worker-beta": {"role": "worker"},
                "reviewer-beta": {"role": "reviewer"}}),  # dead reviewer -> 1/2
        }

    def _rows(self):
        return [
            angel("w7", kind="pi"), angel("w6", kind="opencode"),
            agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3"),
            agent("foreman-beta", "w7:p2"), agent("worker-beta", "w7:p3"),
            agent("stranger-x", "w9:p9"),
        ]

    def test_67_sidebar_multi_root_lines_ranks_counts(self):
        got = sidebar(self._reg(), self._rows())
        self.assertEqual(got, [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False),
            ("w6:p3", "\u2060        ● └─ worker-alpha", "2", True),
            ("w7:p1", "● Angel w7", "3", False),
            ("w7:p2", "\u2060    ● └─ foreman-beta", "4", False),
            ("w7:p3", "\u2060        ● └─ worker-beta", "5", False),
            ("w9:p9", "\u2060    ● └─ stranger-x", "6", False),
        ])
        # lexical rank sort equals assignment order; dead agents nowhere
        self.assertEqual([p for p, _, _, _ in sorted(got, key=lambda t: t[2])],
                         [p for p, _, _, _ in got])
        texts = [t for _, t, _, _ in got]
        self.assertNotIn("scout-alpha", " ".join(texts))
        self.assertNotIn("reviewer-beta", " ".join(texts))
        # unassigned live agent last
        self.assertEqual(got[-1][0], "w9:p9")

    def test_68_sidebar_branch_markers_and_caps(self):
        reg = {
            "aaa": record("working", {"foreman-aaa": {"role": "foreman"},
                                        "worker-aaa": {"role": "worker"}}),
            "zzz": record("working", {"foreman-zzz": {"role": "foreman"},
                                        "worker-zzz": {"role": "worker"},
                                        "scout-zzz": {"role": "scout"}}),
        }
        rows = [angel("w6"),
                agent("foreman-aaa", "w6:p3", "idle"), agent("worker-aaa", "w6:p4", "idle"),
                agent("foreman-zzz", "w6:p2", "blocked"), agent("worker-zzz", "w6:p5", "blocked")]
        got = sidebar(reg, rows)
        self.assertEqual(got, [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ✗ ├─ foreman-zzz", "1", False),
            ("w6:p5", "\u2060      │ ✗ └─ worker-zzz", "2", False),
            ("w6:p3", "\u2060    ○ └─ foreman-aaa", "3", False),
            ("w6:p4", "\u2060        ○ └─ worker-aaa", "4", False),
        ])
        # controls stripped, 80-char cap, unsafe pane ids skipped
        long_name = "worker-" + "x" * 100
        reg2 = {"long": record("working", {"foreman-long": {"role": "foreman"},
                                             long_name: {"role": "worker"}})}
        rows2 = [agent("foreman-long", "w1:p1"), agent(long_name, "w1:p2"),
                 agent("stranger-bad", "-bad:p1"), agent(None, "w1:p3", "idle", "Bad\x1bTitle")]
        got2 = sidebar(reg2, rows2)
        self.assertEqual([p for p, _, _, _ in got2], ["w1:p1", "w1:p2", "w1:p3"])
        for _, text, _, _ in got2:
            self.assertLessEqual(len(text), 80)
            self.assertTrue(all(32 <= ord(c) != 127 for c in text), text)

    def _snapshot(self):
        rows = self._rows()
        return {"panes": rows, "agents": rows}

    def test_69_sync_metadata_argv_exact_and_skips(self):
        expected = sync_argv(at.sidebar_assignments(self._reg(), self._rows()))
        with mock.patch.object(at, "_snapshot", return_value=self._snapshot()), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                mock.patch.object(at, "_apply_agent_view", return_value=None) as view, \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        view.assert_called_once_with()
        self.assertEqual([c.args[0] for c in run.call_args_list], expected)
        for argv in expected:
            self.assertNotIn("--ttl-ms", argv)
        # absent / unsafe panes skipped even if an assignment names them
        fake_assignments = [("w6:p1", "Angel w6", "0", False, None, None),
                            ("w9:pAbsent", "x", "1", False, None, None),
                            ("-bad", "y", "2", False, None, None),
                            (123, "z", "3", False, None, None)]
        with mock.patch.object(at, "_snapshot", return_value=self._snapshot()), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                mock.patch.object(at, "sidebar_assignments", return_value=fake_assignments), \
                mock.patch.object(at, "_apply_agent_view", return_value=None), \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["pane", "report-metadata", "w6:p1", "--source", "agenttree",
                           "--token", "tree=Angel w6", "--token", "tree_rank=0",
                           "--clear-token", "worktree", "--clear-token", "branch",
                           "--clear-token", "tree_count", "--clear-token", "tree_gap"]])
        # --sync dispatch in main
        with mock.patch.object(at, "_sync", return_value=0) as sync:
            self.assertEqual(at.main(["--sync"]), 0)
        sync.assert_called_once_with()

    def test_70_agent_view_payload_socket_line_and_failopen(self):
        payload = {"id": "agenttree-view", "method": "agent.view.set", "params": {
            "source": "plugin:agenttree",
            "sort": [{"field": {"token": "tree_rank"}, "order": "asc"}],
            "filter": {"op": "exists", "field": {"token": "tree"}},
            "label": "agent-tree"}}
        self.assertEqual(at._agent_view_payload(), payload)
        self.assertIsInstance(at._agent_view_payload()["id"], str)
        self.assertTrue(at._agent_view_payload()["id"])
        sent = []

        class FakeSock:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                self.timeout = value

            def connect(self, path):
                self.path = path

            def sendall(self, data):
                sent.append(data)

            def recv(self, size):
                return b'{"active":true}\n'

        fake = FakeSock()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                mock.patch.object(at.socket, "socket", return_value=fake) as sock_cls, \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._apply_agent_view(), 0)
        self.assertEqual(err.getvalue(), "")
        sock_cls.assert_called_once_with(at.socket.AF_UNIX, at.socket.SOCK_STREAM)
        self.assertEqual(fake.path, "/tmp/fake-herdr.sock")
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].endswith(b"\n"))
        self.assertEqual(json.loads(sent[0].decode()), payload)
        # fail-open: unavailable socket / missing env never fails sync
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/nonexistent/herdr.sock"}), \
                mock.patch.object(at, "_snapshot", return_value=self._snapshot()), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run, \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._sync(), 0)
            self.assertTrue(run.call_args_list)  # metadata still attempted
        self.assertIn("agent.view.set failed", err.getvalue())
        env = {k: v for k, v in os.environ.items() if k != "HERDR_SOCKET_PATH"}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(err):
            self.assertEqual(at._apply_agent_view(), 0)
        self.assertEqual(err.getvalue(), "")

    def test_71_readme_sidebar_config(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
        self.assertIn('[ui.sidebar.agents]\nrows = [[{ token = "$tree", fg = "#ebdbb2", bold = true }], ["$worktree", "$branch"], ["$tree_gap"]]', readme)
        self.assertNotIn('"$tree_count"', readme)
        self.assertNotIn('["$worktree", "$branch", "$tree_count"]', readme)
        self.assertNotIn("state_icon", readme)
        self.assertNotIn("rows = []", readme)
        self.assertNotIn("--ensure` | `tab.created`", readme)
        self.assertIn("├─", readme)
        self.assertIn("└─", readme)
        self.assertNotIn("╰─", readme)
        self.assertIn("tree_gap", readme)
        self.assertIn("--clear-token", readme)
        self.assertNotIn("\\u251c", readme)
        self.assertNotIn("\\u2570", readme)
        self.assertNotIn("\\u2502", readme)
        self.assertNotIn("\\u2514", readme)
        self.assertNotIn("\\u2500", readme)

    def test_72_sidebar_dead_foreman_no_branch_row(self):
        reg = {"delta": record("working", {
            "foreman-delta": {"role": "foreman"},
            "worker-delta": {"role": "worker"},
            "worker-delta-2": {"role": "worker"},
            "scout-delta": {"role": "scout"}})}  # dead foreman+scout -> 2/3
        rows = [angel("w5"), agent("worker-delta", "w5:p2"),
                agent("worker-delta-2", "w5:p3")]
        got = sidebar(reg, rows)
        self.assertEqual(got, [
            ("w5:p1", "● Angel w5", "0", False),
            ("w5:p2", "\u2060    ● ├─ worker-delta", "1", False),
            ("w5:p3", "\u2060    ● └─ worker-delta-2", "2", False),
        ])
        texts = [t for _, t, _, _ in got]
        self.assertFalse(any("foreman-delta" in t for t in texts))  # no branch row
        self.assertNotIn("scout-delta", " ".join(texts))  # dead: no assignment/label
        # unsafe foreman likewise gets no branch row; leaves stay depth 1
        rows2 = [angel("w5"), agent("foreman-delta", "-bad:p9"),
                 agent("worker-delta", "w5:p2"), agent("worker-delta-2", "w5:p3")]
        got2 = sidebar(reg, rows2)
        self.assertEqual([p for p, _, _, _ in got2], ["w5:p1", "w5:p2", "w5:p3"])
        self.assertEqual([t for _, t, _, _ in got2], [
            "● Angel w5", "\u2060    ● ├─ worker-delta",
            "\u2060    ● └─ worker-delta-2"])

    def test_73_sidebar_rank_padding_12_rows(self):
        rows = [angel("w1")] + [agent(f"stranger-{i:02d}", f"w1:p{i + 2}") for i in range(11)]
        got = sidebar({}, rows)
        self.assertEqual(len(got), 12)
        self.assertEqual([r for _, _, r, _ in got], [f"{i:02d}" for i in range(12)])
        self.assertEqual([p for p, _, _, _ in sorted(got, key=lambda t: t[2])],
                         [p for p, _, _, _ in got])

    def test_74_sync_run_failure_warns_stderr(self):
        err = io.StringIO()
        with mock.patch.object(at, "_snapshot", return_value=self._snapshot()), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                mock.patch.object(at, "_apply_agent_view", return_value=None) as view, \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="boom")) as run, \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._sync(), 0)
        view.assert_called_once_with()  # socket projection still attempted
        self.assertTrue(run.call_args_list)  # metadata still attempted per assignment
        self.assertIn("report-metadata failed", err.getvalue())
        self.assertIn("boom", err.getvalue())

    def test_75_sidebar_dict_input_excludes_tree_pane(self):
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3"),
                agent("stranger-tree", "w6:pTree")]
        snapshot = {"panes": rows, "agents": rows}
        with mock.patch.object(at, "_sidebar_exclude", return_value={"w6:pTree"}) as excl:
            got = sidebar(self._reg(), snapshot)
        excl.assert_called_once_with()
        self.assertEqual([p for p, _, _, _ in got], ["w6:p1", "w6:p2", "w6:p3"])
        self.assertNotIn("stranger-tree", " ".join(t for _, t, _, _ in got))

    def test_76_focused_pane_herdr_pane_id_not_excluded_from_sidebar(self):
        rows = self._rows()
        snapshot = {"panes": rows, "agents": rows}
        empty_state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
        expected = sync_argv(at.sidebar_assignments(self._reg(), rows))
        # _sync-level: HERDR_PANE_ID is a live agent pane; it must still sync.
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w6:p2"}), \
                mock.patch.object(at, "_load_state", return_value=empty_state), \
                mock.patch.object(at, "_snapshot", return_value=snapshot), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_apply_agent_view", return_value=0), \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        self.assertEqual([c.args[0] for c in run.call_args_list], expected)
        self.assertIn("w6:p2", [argv[2] for argv in expected])
        # dict-input level: same pane included, ranks contiguous over agent panes
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w6:p2"}), \
                mock.patch.object(at, "_load_state", return_value=empty_state):
            got = sidebar(self._reg(), snapshot)
        self.assertEqual([p for p, _, _, _ in got],
                         ["w6:p1", "w6:p2", "w6:p3", "w7:p1", "w7:p2", "w7:p3", "w9:p9"])
        self.assertEqual([r for _, _, r, _ in got], [str(i) for i in range(7)])

    def test_77_plain_pane_no_assignment_contiguous_ranks(self):
        plain = {"pane_id": "w9:pPlain", "title": "shell",
                 "workspace_id": "w9", "tab_id": "w9:t1"}
        rows = self._rows() + [plain]
        expected = [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False),
            ("w6:p3", "\u2060        ● └─ worker-alpha", "2", True),
            ("w7:p1", "● Angel w7", "3", False),
            ("w7:p2", "\u2060    ● └─ foreman-beta", "4", False),
            ("w7:p3", "\u2060        ● └─ worker-beta", "5", False),
            ("w9:p9", "\u2060    ● └─ stranger-x", "6", False),
        ]
        self.assertEqual(sidebar(self._reg(), rows), expected)
        snapshot = {"panes": rows, "agents": self._rows()}
        with mock.patch.object(at, "_sidebar_exclude", return_value=set()):
            self.assertEqual(sidebar(self._reg(), snapshot), expected)
        # _sync level: plain pane in panes but not in snapshot agents -> no token
        with mock.patch.object(at, "_snapshot", return_value=snapshot), \
                mock.patch.object(at, "_registry", return_value=self._reg()), \
                mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                mock.patch.object(at, "_apply_agent_view", return_value=0), \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        called = [c.args[0] for c in run.call_args_list]
        self.assertEqual([argv[2] for argv in called], [p for p, _, _, _ in expected])
        self.assertNotIn("w9:pPlain", [argv[2] for argv in called])
        self.assertEqual([next(a for a in argv if a.startswith("tree_rank=")) for argv in called],
                         [f"tree_rank={r}" for _, _, r, _ in expected])

    def test_78_agent_view_reply_validation_failopen(self):
        cases = [
            (b'{"active":true}\n', ""),
            (b'{"result":{"active":true}}\n', ""),
            (b'{"data":{"active":true}}\n', ""),
            (b'{"error":"boom-err"}\n', "boom-err"),
            (b'{"active":false}\n', "inactive"),
            (b'{}\n', "missing-active"),
            (b'not-json\n', "invalid"),
            (b'', "empty"),
        ]
        for reply, needle in cases:
            with self.subTest(reply=reply):
                class FakeSock:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def settimeout(self, value):
                        pass

                    def connect(self, path):
                        pass

                    def sendall(self, data):
                        pass

                    def recv(self, size):
                        if getattr(self, "_seen", False):
                            return b""
                        self._seen = True
                        return reply

                err = io.StringIO()
                with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                        mock.patch.object(at.socket, "socket", return_value=FakeSock()), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(at._apply_agent_view(), 0)
                if needle:
                    self.assertIn("agent.view.set", err.getvalue())
                    self.assertIn(needle, err.getvalue())
                else:
                    self.assertEqual(err.getvalue(), "")
        # chunked reply across recv calls still parses
        chunks = iter([b'{"active":', b'true}\n'])

        class ChunkSock:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                pass

            def connect(self, path):
                pass

            def sendall(self, data):
                pass

            def recv(self, size):
                return next(chunks, b"")

        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                mock.patch.object(at.socket, "socket", return_value=ChunkSock()), \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._apply_agent_view(), 0)
        self.assertEqual(err.getvalue(), "")

    def test_79_agent_view_nested_error_warns(self):
        cases = [
            (b'{"result":{"error":"boom","active":true}}\n', "boom"),
            (b'{"result":{"error":"boom"}}\n', "boom"),
            (b'{"data":{"error":"boom-data","active":true}}\n', "boom-data"),
        ]
        for reply, needle in cases:
            with self.subTest(reply=reply):
                class FakeSock:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def settimeout(self, value):
                        pass

                    def connect(self, path):
                        pass

                    def sendall(self, data):
                        pass

                    def recv(self, size):
                        if getattr(self, "_seen", False):
                            return b""
                        self._seen = True
                        return reply

                err = io.StringIO()
                with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                        mock.patch.object(at.socket, "socket", return_value=FakeSock()), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(at._apply_agent_view(), 0)
                self.assertIn("agent.view.set error", err.getvalue())
                self.assertIn(needle, err.getvalue())
                self.assertNotIn("missing-active", err.getvalue())

    def test_80_agent_view_oversized_reply_warns_and_terminates(self):
        class StreamSock:
            def __init__(self):
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                pass

            def connect(self, path):
                pass

            def sendall(self, data):
                pass

            def recv(self, size):
                self.calls += 1
                if self.calls > 25:
                    return b""
                return b"x" * 4096

        sock = StreamSock()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                mock.patch.object(at.socket, "socket", return_value=sock), \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._apply_agent_view(), 0)
        self.assertIn("agent.view.set", err.getvalue())
        self.assertIn("oversized", err.getvalue())
        self.assertLessEqual(sock.calls, 25)

    def test_81_markerless_snapshot_agent_pane_syncs(self):
        marker = {"pane_id": "w6:pMarker", "workspace_id": "w6", "tab_id": "w6:t1"}
        snapshot = {"panes": [dict(marker)], "agents": [dict(marker)]}
        empty_state = {"folded": [], "opt_out_tabs": [], "tree_panes": {}}
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w6:pMarker"}), \
                mock.patch.object(at, "_load_state", return_value=empty_state), \
                mock.patch.object(at, "_snapshot", return_value=snapshot), \
                mock.patch.object(at, "_registry", return_value={}), \
                mock.patch.object(at, "_apply_agent_view", return_value=0), \
                mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ["pane", "report-metadata", "w6:pMarker", "--source", "agenttree",
             "--token", "tree=\u2060    ◌ \u2514\u2500 w6:pMarker", "--token", "tree_rank=0",
             "--clear-token", "worktree", "--clear-token", "branch",
             "--clear-token", "tree_count", "--clear-token", "tree_gap"],
        ])

    def test_82_agent_view_overall_read_deadline_times_out(self):
        class DripSock:
            def __init__(self):
                self.calls = 0
                self.timeouts = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                self.timeouts.append(value)

            def connect(self, path):
                pass

            def sendall(self, data):
                pass

            def recv(self, size):
                self.calls += 1
                if self.calls > 10:
                    return b""
                return b"x"

        mono_calls = {"n": 0}

        def fake_monotonic():
            mono_calls["n"] += 1
            if mono_calls["n"] == 1:
                return 0.0
            if mono_calls["n"] == 2:
                return 0.5
            return 3.0

        sock = DripSock()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/tmp/fake-herdr.sock"}), \
                mock.patch.object(at.socket, "socket", return_value=sock), \
                mock.patch.object(at.time, "monotonic", side_effect=fake_monotonic), \
                contextlib.redirect_stderr(err):
            self.assertEqual(at._apply_agent_view(), 0)
        self.assertIn("agent.view.set failed:", err.getvalue())
        self.assertIn("timeout", err.getvalue())
        self.assertEqual(sock.calls, 1)
        self.assertLessEqual(sock.calls, 10)
        self.assertTrue(sock.timeouts)
        self.assertTrue(all(t <= 2.0 for t in sock.timeouts))
        self.assertIn(1.5, sock.timeouts)

    def test_83_sidebar_text_trim_safe_hierarchy(self):
        # Herdr trims leading whitespace: space-leading rows carry a U+2060
        # anchor instead; roots are bare, children start at column 0.
        reg68 = {
            "aaa": record("working", {"foreman-aaa": {"role": "foreman"},
                                        "worker-aaa": {"role": "worker"}}),
            "zzz": record("working", {"foreman-zzz": {"role": "foreman"},
                                        "worker-zzz": {"role": "worker"},
                                        "scout-zzz": {"role": "scout"}}),
        }
        rows68 = [angel("w6"),
                  agent("foreman-aaa", "w6:p3", "idle"), agent("worker-aaa", "w6:p4", "idle"),
                  agent("foreman-zzz", "w6:p2", "blocked"), agent("worker-zzz", "w6:p5", "blocked")]
        scenarios = [sidebar(self._reg(), self._rows()),
                     sidebar(reg68, rows68)]
        glyphs = set(at.STATUS_ICON.values())
        for got in scenarios:
            texts = [t for _, t, _, _ in got]
            for text in texts:
                self.assertFalse(text.startswith(" "), text)
                body = text[1:] if text.startswith("\u2060") else text
                self.assertEqual(body.startswith(" "), text.startswith("\u2060"), text)
            children = [t for t in texts if "Angel" not in t]
            self.assertTrue(children)
            for child in children:
                body = child[1:] if child.startswith("\u2060") else child
                stripped = body.lstrip(" ")
                pos = next(i for i, ch in enumerate(stripped) if ch in glyphs)
                self.assertIn(stripped[pos + 2:pos + 4], ("\u251c\u2500", "\u2514\u2500"), child)
                self.assertTrue(all(ch in glyphs or ch in " \u2502" for ch in stripped[:pos]), child)
            self.assertTrue(any("\u251c\u2500" in t or "\u2514\u2500" in t for t in texts))
            self.assertTrue(any("foreman" in t for t in texts))
        # roots carry the glyph then the label; no rail at column 0 under the last root
        texts = [t for _, t, _, _ in scenarios[0]]
        self.assertIn("\u25cf Angel w6", texts)
        self.assertIn("\u25cf Angel w7", texts)
        self.assertFalse(any("\u2500 Angel" in t for t in texts))
        last_block = texts[texts.index("\u25cf Angel w7"):]
        self.assertFalse(any("\u2502" in t for t in last_block), last_block)
        self.assertTrue(any(t.endswith("\u2514\u2500 foreman-beta") for t in texts))

    def test_84_approved_fixture_exact(self):
        reg = {
            "alpha": record("working", {"foreman-alpha": {"role": "foreman"}, "worker-alpha": {"role": "worker"}, "reviewer-alpha": {"role": "reviewer"}, "scout-alpha": {"role": "scout"}}),
            "beta": record("working", {"foreman-beta": {"role": "foreman"}, "worker-beta": {"role": "worker"}}),
            "gamma": record("working", {"foreman-gamma": {"role": "foreman"}, "worker-gamma": {"role": "worker"}, "scout-gamma": {"role": "scout"}}),
            "delta": record("working", {"foreman-delta": {"role": "foreman"}, "worker-delta": {"role": "worker"}, "reviewer-delta": {"role": "reviewer"}, "scout-delta": {"role": "scout"}, "planner-delta": {"role": "planner"}}),
        }
        rows = [angel("w6"), angel("w7", kind="pi"), angel("w9"),
                agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3"), agent("reviewer-alpha", "w6:p4"),
                agent("foreman-beta", "w6:p5"), agent("worker-beta", "w6:p6"),
                agent("foreman-gamma", "w7:p2"), agent("worker-gamma", "w7:p3"),
                agent("foreman-delta", "w9:p2"), agent("worker-delta", "w9:p3"), agent("reviewer-delta", "w9:p4"),
                agent("foreman-question", "w9:p5")]
        got = sidebar(reg, rows)
        self.assertEqual(got, [
            ("w6:p1", "● Angel w6", "00", False),
            ("w6:p2", "\u2060    ● ├─ foreman-alpha", "01", False),
            ("w6:p3", "\u2060      │ ● ├─ worker-alpha", "02", False),
            ("w6:p4", "\u2060      │ ● └─ reviewer-alpha", "03", False),
            ("w6:p5", "\u2060    ● └─ foreman-beta", "04", False),
            ("w6:p6", "\u2060        ● └─ worker-beta", "05", True),
            ("w7:p1", "● Angel w7", "06", False),
            ("w7:p2", "\u2060    ● └─ foreman-gamma", "07", False),
            ("w7:p3", "\u2060        ● └─ worker-gamma", "08", True),
            ("w9:p1", "● Angel w9", "09", False),
            ("w9:p2", "\u2060    ● ├─ foreman-delta", "10", False),
            ("w9:p3", "\u2060      │ ● ├─ worker-delta", "11", False),
            ("w9:p4", "\u2060      │ ● └─ reviewer-delta", "12", False),
            ("w9:p5", "\u2060    ● └─ foreman-question", "13", False),
        ])
        self.assertEqual([r for _, _, r, _ in got], [f"{i:02d}" for i in range(14)])
        texts = [t for _, t, _, _ in got]
        start = texts.index("● Angel w7")
        end = texts.index("● Angel w9")
        self.assertFalse(any("\u2502" in t for t in texts[start:end]), texts[start:end])
        self.assertNotIn("\u2502", next(t for t in texts if "foreman-question" in t))
        self.assertNotIn("\u2502", next(t for t in texts if "worker-beta" in t))
        self.assertNotIn("\u2502", next(t for t in texts if "worker-gamma" in t))

    def test_85_sync_tree_gap_on_last_row_of_nonlast_tree(self):
        with mock.patch.object(at, "_snapshot", return_value=self._snapshot()), mock.patch.object(at, "_registry", return_value=self._reg()), mock.patch.object(at, "_sidebar_exclude", return_value=set()), mock.patch.object(at, "_apply_agent_view", return_value=None), mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual(at._sync(), 0)
        by_pane = {argv[2]: argv for argv in (c.args[0] for c in run.call_args_list)}
        self.assertIn("tree_gap=\u2060", by_pane["w6:p3"])
        self.assertFalse(any(a == "--clear-token" and b == "tree_gap"
                             for a, b in zip(by_pane["w6:p3"], by_pane["w6:p3"][1:])))
        self.assertEqual(sum("tree_gap=\u2060" in argv for argv in by_pane.values()), 1)
        for pane, argv in by_pane.items():
            if pane == "w6:p3":
                continue
            self.assertIn("--clear-token", argv, pane)
            self.assertIn("tree_gap", argv, pane)
            self.assertNotIn("tree_gap=\u2060", argv, pane)

    def test_86_anchor_exactly_where_leading_space_and_cap(self):
        got = sidebar(self._reg(), self._rows())
        for _, text, _, _ in got:
            body = text[1:] if text.startswith("\u2060") else text
            self.assertEqual(text.startswith("\u2060"), body.startswith(" "), text)
            self.assertLessEqual(len(text), 80)
        long_name = "worker-" + "x" * 100
        reg = {"long": record("working", {"foreman-long": {"role": "foreman"}, long_name: {"role": "worker"}})}
        rows = [angel("w1"), agent("foreman-long", "w1:p2"), agent(long_name, "w1:p3")]
        got2 = sidebar(reg, rows)
        leaf = next(t for _, t, _, _ in got2 if "worker-" in t)
        self.assertEqual(len(leaf), 80)
        self.assertTrue(leaf.startswith("\u2060"))
        self.assertEqual(leaf[1], " ")

    def test_87_strip_controls_preserves_word_joiner(self):
        self.assertEqual(at._strip_controls("a\u2060b\x1bc\x00d\x7fe"), "a\u2060bcde")
        self.assertEqual(at._strip_controls("\u2060"), "\u2060")

    def test_88_fallback_trim_safe_visible_only_connectors(self):
        reg = {"x": record("working", {"foreman-x": {"role": "foreman"}, "worker-x": {"role": "worker"}, "worker-x2": {"role": "worker"}, "scout-x": {"role": "scout"}})}
        rows = [agent("foreman-x", "w1:p1"), agent("worker-x", "w1:p2"), agent("worker-x2", "-bad:p2")]
        got = sidebar(reg, rows)
        self.assertEqual(got, [
            ("w1:p1", "\u2060    ● └─ foreman-x", "0", False),
            ("w1:p2", "\u2060        ● └─ worker-x", "1", False),
        ])
        self.assertFalse(any("\u251c" in t for _, t, _, _ in got))
        rows2 = [agent(None, "w2:p9", "idle", "Shell\x1bTitle")]
        got2 = sidebar({}, rows2)
        self.assertEqual(got2, [("w2:p9", "\u2060    ○ └─ w2:p9 ShellTitle", "0", False)])
        self.assertFalse(got2[0][1].startswith(" "))

    def test_98_gap_on_last_child_of_nonlast_tree(self):
        reg = {
            "alpha": record("working", {"foreman-alpha": {"role": "foreman"}, "worker-alpha": {"role": "worker"}, "reviewer-alpha": {"role": "reviewer"}}),
            "beta": record("working", {"foreman-beta": {"role": "foreman"}, "worker-beta": {"role": "worker"}}),
        }
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3"), agent("reviewer-alpha", "w6:p4"),
                angel("w7"), agent("foreman-beta", "w7:p2"), agent("worker-beta", "w7:p3")]
        self.assertEqual(sidebar(reg, rows), [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False),
            ("w6:p3", "\u2060        ● ├─ worker-alpha", "2", False),
            ("w6:p4", "\u2060        ● └─ reviewer-alpha", "3", True),
            ("w7:p1", "● Angel w7", "4", False),
            ("w7:p2", "\u2060    ● └─ foreman-beta", "5", False),
            ("w7:p3", "\u2060        ● └─ worker-beta", "6", False),
        ])

    def test_99_gap_on_root_of_rootonly_nonlast_tree(self):
        reg = {"beta": record("working", {"foreman-beta": {"role": "foreman"}, "worker-beta": {"role": "worker"}})}
        rows = [angel("w6"), angel("w7"), agent("foreman-beta", "w7:p2"), agent("worker-beta", "w7:p3")]
        self.assertEqual(sidebar(reg, rows), [
            ("w6:p1", "● Angel w6", "0", True),
            ("w7:p1", "● Angel w7", "1", False),
            ("w7:p2", "\u2060    ● └─ foreman-beta", "2", False),
            ("w7:p3", "\u2060        ● └─ worker-beta", "3", False),
        ])

    def test_100_gap_three_root_mixed(self):
        reg = {
            "beta": record("working", {"foreman-beta": {"role": "foreman"}, "worker-beta": {"role": "worker"}}),
            "gamma": record("working", {"foreman-gamma": {"role": "foreman"}, "worker-gamma": {"role": "worker"}}),
        }
        rows = [angel("w6"), angel("w7"), agent("foreman-beta", "w7:p2"), agent("worker-beta", "w7:p3"),
                angel("w8"), agent("foreman-gamma", "w8:p2"), agent("worker-gamma", "w8:p3")]
        self.assertEqual(sidebar(reg, rows), [
            ("w6:p1", "● Angel w6", "0", True),
            ("w7:p1", "● Angel w7", "1", False),
            ("w7:p2", "\u2060    ● └─ foreman-beta", "2", False),
            ("w7:p3", "\u2060        ● └─ worker-beta", "3", True),
            ("w8:p1", "● Angel w8", "4", False),
            ("w8:p2", "\u2060    ● └─ foreman-gamma", "5", False),
            ("w8:p3", "\u2060        ● └─ worker-gamma", "6", False),
        ])

    def test_101_gap_failed_emit_edges(self):
        # Unsafe last leaf: gap lands on the last successfully emitted row.
        reg = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}, "worker-alpha": {"role": "worker"}, "reviewer-alpha": {"role": "reviewer"}})}
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3"), agent("reviewer-alpha", "-bad:p4"), angel("w7")]
        self.assertEqual(sidebar(reg, rows), [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False),
            ("w6:p3", "\u2060        ● └─ worker-alpha", "2", True),
            ("w7:p1", "● Angel w7", "3", False),
        ])
        # Trailing root emits nothing (unsafe pane, no children): no dangling gap.
        reg2 = {"beta": record("working", {"foreman-beta": {"role": "foreman"}, "worker-beta": {"role": "worker"}})}
        rows2 = [angel("w6"), agent("foreman-beta", "w6:p2"), agent("worker-beta", "w6:p3"), angel("w7", pane="-bad:p1")]
        self.assertEqual(sidebar(reg2, rows2), [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-beta", "1", False),
            ("w6:p3", "\u2060        ● └─ worker-beta", "2", False),
        ])

    def test_102_branch_counts_children_only(self):
        reg = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"},
                                          "worker-alpha": {"role": "worker"}})}
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3")]
        branch = at.build_tree(reg, rows)[0].children[0]
        self.assertEqual((branch.live_children, branch.total_children), (1, 1))
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2")]
        branch = at.build_tree(reg, rows)[0].children[0]
        self.assertEqual((branch.live_children, branch.total_children), (0, 1))
        self.assertEqual(sidebar(reg, rows), [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False),
        ])
        # duplicate same-label foreman rows: only one own-foreman leaf is excluded
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"),
                agent("foreman-alpha", "w6:p3"), agent("worker-alpha", "w6:p4")]
        branch = at.build_tree(reg, rows)[0].children[0]
        self.assertEqual((branch.live_children, branch.total_children), (2, 2))


class SyntheticGroupTests(unittest.TestCase):
    def test_89_unregistered_sidepanelv5_group(self):
        rows = [angel("w7"),
                agent("foreman-sidepanelv5", "w7:p2"),
                agent("worker-sidepanelv5", "w7:p3"),
                agent("reviewer-sidepanelv5", "w7:p4"),
                agent("scout-sidepanelv5", "w7:p5")]
        roots = at.build_tree({}, rows)
        self.assertEqual([r.id for r in roots], ["angel:w7"])
        self.assertEqual(len(roots[0].children), 1)
        branch = roots[0].children[0]
        self.assertEqual(branch.label, "foreman-sidepanelv5")
        self.assertEqual((branch.live_children, branch.total_children), (3, 3))
        self.assertEqual(branch.kind, "branch")
        self.assertEqual(branch.depth, 1)
        self.assertEqual([l.label for l in branch.children],
                         ["foreman-sidepanelv5", "worker-sidepanelv5",
                          "reviewer-sidepanelv5", "scout-sidepanelv5"])
        for leaf in branch.children:
            self.assertEqual(leaf.depth, 2)
            self.assertEqual(leaf.branch_id, branch.id)
            self.assertNotEqual(leaf.branch_id, "unassigned")
        self.assertIn(branch.id, at.toggle_fold(set(), branch.id))
        self.assertNotIn("unassigned", branch_ids(roots))
        self.assertEqual(sidebar({}, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● └─ foreman-sidepanelv5", "1", False),
            ("w7:p3", "\u2060        ● ├─ worker-sidepanelv5", "2", False),
            ("w7:p4", "\u2060        ● ├─ reviewer-sidepanelv5", "3", False),
            ("w7:p5", "\u2060        ● └─ scout-sidepanelv5", "4", False),
        ])

    def test_90_sliced_digit_slug_group(self):
        rows = [angel("w7"),
                agent("foreman-sidepanelv5", "w7:p2"),
                agent("worker-sidepanelv5-2", "w7:p3")]
        roots = at.build_tree({}, rows)
        branch = roots[0].children[0]
        self.assertEqual(branch.label, "foreman-sidepanelv5")
        self.assertEqual((branch.live_children, branch.total_children), (1, 1))
        self.assertEqual([l.label for l in branch.children],
                         ["foreman-sidepanelv5", "worker-sidepanelv5-2"])
        self.assertEqual(sidebar({}, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● └─ foreman-sidepanelv5", "1", False),
            ("w7:p3", "\u2060        ● └─ worker-sidepanelv5-2", "2", False),
        ])
        # repeated slice components collapse to the base slug
        roots2 = at.build_tree({}, [angel("w7"),
                                    agent("worker-foo-2-2", "w7:p2"),
                                    agent("scout-foo", "w7:p3")])
        branch2 = roots2[0].children[0]
        self.assertEqual(branch2.label, "foo")
        self.assertEqual([l.label for l in branch2.children],
                         ["worker-foo-2-2", "scout-foo"])

    def test_91_no_foreman_group_depth1(self):
        rows = [angel("w7"),
                agent("worker-foo", "w7:p2"),
                agent("scout-foo", "w7:p3")]
        roots = at.build_tree({}, rows)
        branch = roots[0].children[0]
        self.assertEqual(branch.label, "foo")
        self.assertEqual((branch.live_children, branch.total_children), (2, 2))
        self.assertEqual(sidebar({}, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● ├─ worker-foo", "1", False),
            ("w7:p3", "\u2060    ● └─ scout-foo", "2", False),
        ])

    def test_92_cross_workspace_not_merged(self):
        rows = [angel("w6"), angel("w7"),
                agent("foreman-foo", "w6:p2"), agent("worker-foo", "w6:p3"),
                agent("scout-foo", "w7:p2"), agent("reviewer-foo", "w7:p3")]
        roots = at.build_tree({}, rows)
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w7"])
        branches = [r.children[0] for r in roots]
        self.assertEqual([b.label for b in branches], ["foreman-foo", "foo"])
        self.assertEqual([(b.live_children, b.total_children) for b in branches], [(1, 1), (2, 2)])
        self.assertNotEqual(branches[0].id, branches[1].id)
        for root, branch in zip(roots, branches):
            for leaf in branch.children:
                self.assertEqual(leaf.branch_id, branch.id)
        self.assertEqual(sidebar({}, rows), [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● └─ foreman-foo", "1", False),
            ("w6:p3", "\u2060        ● └─ worker-foo", "2", True),
            ("w7:p1", "● Angel w7", "3", False),
            ("w7:p3", "\u2060    ● ├─ reviewer-foo", "4", False),
            ("w7:p2", "\u2060    ● └─ scout-foo", "5", False),
        ])

    def test_93_dead_counts_coexist_with_synthetic(self):
        reg = {"alpha": record("working", {
            "foreman-alpha": {"role": "foreman"},
            "worker-alpha": {"role": "worker"},
            "scout-alpha": {"role": "scout"}})}
        rows = [angel("w7"),
                agent("foreman-alpha", "w7:p2"), agent("worker-alpha", "w7:p3"),
                agent("foreman-gamma", "w7:p4"), agent("worker-gamma", "w7:p5"),
                agent("reviewer-gamma", "w7:p6"), agent("scout-gamma", "w7:p7")]
        roots = at.build_tree(reg, rows)
        by_id = {b.id: b for b in roots[0].children}
        known = by_id["slug:alpha"]
        self.assertEqual(known.label, "foreman-alpha")
        self.assertEqual((known.live_children, known.total_children), (1, 2))
        dead = [l for l in known.children if l.pane_id is None]
        self.assertEqual([l.label for l in dead], ["scout-alpha"])
        self.assertEqual(dead[0].branch_id, "slug:alpha")
        synth = [b for b in roots[0].children if b.id != "slug:alpha"][0]
        self.assertEqual(synth.label, "foreman-gamma")
        self.assertEqual((synth.live_children, synth.total_children), (3, 3))
        self.assertEqual(sidebar(reg, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● ├─ foreman-alpha", "1", False),
            ("w7:p3", "\u2060      │ ● └─ worker-alpha", "2", False),
            ("w7:p4", "\u2060    ● └─ foreman-gamma", "3", False),
            ("w7:p5", "\u2060        ● ├─ worker-gamma", "4", False),
            ("w7:p6", "\u2060        ● ├─ reviewer-gamma", "5", False),
            ("w7:p7", "\u2060        ● └─ scout-gamma", "6", False),
        ])

    def test_94_paneless_pair_no_synthetic_branch(self):
        def paneless(name):
            row = agent(name, "w7:p9")
            row["pane_id"] = None
            return row
        rows = [angel("w7"), paneless("worker-foo"), paneless("scout-foo")]
        roots = at.build_tree({}, rows)
        branches = [b for r in roots for b in r.children]
        self.assertNotIn("foo", [b.label for b in branches])
        unassigned = [b for b in branches if b.id == "unassigned"]
        self.assertEqual(len(unassigned), 1)
        self.assertEqual([l.label for l in unassigned[0].children],
                         ["worker-foo", "scout-foo"])
        self.assertTrue(all(l.branch_id == "unassigned"
                            for l in unassigned[0].children))
        self.assertEqual(sidebar({}, rows),
                         [("w7:p1", "● Angel w7", "0", False)])

    def test_95_paneless_excluded_from_synthetic_branch(self):
        def paneless(name):
            row = agent(name, "w7:p9")
            row["pane_id"] = None
            return row
        rows = [angel("w7"),
                agent("foreman-foo", "w7:p2"), agent("worker-foo", "w7:p3"),
                paneless("scout-foo")]
        roots = at.build_tree({}, rows)
        synth = [b for r in roots for b in r.children if b.id != "unassigned"]
        self.assertEqual(len(synth), 1)
        branch = synth[0]
        self.assertEqual(branch.label, "foreman-foo")
        self.assertEqual((branch.live_children, branch.total_children), (1, 1))
        self.assertEqual([l.label for l in branch.children],
                         ["foreman-foo", "worker-foo"])
        stray = by_label(roots, "scout-foo")
        self.assertEqual(len(stray), 1)
        self.assertEqual(stray[0].branch_id, "unassigned")
        self.assertIsNone(stray[0].pane_id)
        self.assertEqual(sidebar({}, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● └─ foreman-foo", "1", False),
            ("w7:p3", "\u2060        ● └─ worker-foo", "2", False),
        ])

    def test_96_slug_without_family_synthetic_group(self):
        reg = {"build": record("working", {})}
        rows = [angel("w7"),
                agent("foreman-build", "w7:p2"), agent("worker-build", "w7:p3")]
        roots = at.build_tree(reg, rows)
        self.assertEqual(len(roots[0].children), 1)
        branch = roots[0].children[0]
        self.assertEqual(branch.label, "foreman-build")
        self.assertEqual(branch.id, "slug:2:w7:build")
        self.assertEqual((branch.live_children, branch.total_children), (1, 1))
        self.assertEqual([l.label for l in branch.children],
                         ["foreman-build", "worker-build"])
        for leaf in branch.children:
            self.assertEqual(leaf.branch_id, branch.id)
        self.assertIn(branch.id, at.toggle_fold(set(), branch.id))
        self.assertEqual(sidebar(reg, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● └─ foreman-build", "1", False),
            ("w7:p3", "\u2060        ● └─ worker-build", "2", False),
        ])

    def test_97_digit_suffix_shares_base_branch(self):
        rows = [angel("w7"),
                agent("worker-build", "w7:p2"), agent("scout-build", "w7:p3"),
                agent("worker-build-2", "w7:p4"), agent("scout-build-2", "w7:p5")]
        roots = at.build_tree({}, rows)
        self.assertEqual(len(roots[0].children), 1)
        branch = roots[0].children[0]
        self.assertEqual(branch.label, "build")
        self.assertEqual((branch.live_children, branch.total_children), (4, 4))
        self.assertEqual([l.label for l in branch.children],
                         ["worker-build", "worker-build-2",
                          "scout-build", "scout-build-2"])
        for leaf in branch.children:
            self.assertEqual(leaf.branch_id, branch.id)
        self.assertEqual(sidebar({}, rows), [
            ("w7:p1", "● Angel w7", "0", False),
            ("w7:p2", "\u2060    ● ├─ worker-build", "1", False),
            ("w7:p4", "\u2060    ● ├─ worker-build-2", "2", False),
            ("w7:p3", "\u2060    ● ├─ scout-build", "3", False),
            ("w7:p5", "\u2060    ● └─ scout-build-2", "4", False),
        ])


class SidebarTokenTests(unittest.TestCase):
    """Two-line tree geometry: title token, detail (worktree) token, branch."""

    def _repo(self, base, branch="main", name="repo"):
        path = Path(base) / name
        (path / ".git").mkdir(parents=True)
        (path / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        return path

    def _linked(self, base, branch="feature-x"):
        main = Path(base) / "main"
        (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
        (main / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (main / ".git" / "worktrees" / "wt" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        wt = Path(base) / "wt"
        (wt / "sub").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: ../main/.git/worktrees/wt\n")  # relative to wt
        return wt

    def _tail(self, registry, rows):
        return {row[0]: row[4:] for row in at.sidebar_assignments(registry, rows)}

    @staticmethod
    def _detail(depth, rails, worktree):
        """Detail token: 6+4d prefix (rails by prefix index), U+2060 anchored."""
        prefix = [" "] * (6 + 4 * depth)
        for index, char in rails.items():
            prefix[index] = char
        return "\u2060" + "".join(prefix) + worktree

    def test_shape_is_six_tuples_without_tree_count(self):
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2")]
        got = at.sidebar_assignments({}, rows)
        self.assertTrue(got)
        for row in got:
            self.assertEqual(len(row), 6)

    def test_tree_text_has_no_counts(self):
        reg = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"},
                                          "worker-alpha": {"role": "worker"},
                                          "scout-alpha": {"role": "scout"}})}
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3")]
        for _, text, _, _, _, _ in at.sidebar_assignments(reg, rows):
            self.assertNotIn("[", text)
            self.assertNotIn("/", text)

    def test_golden_two_line_rows(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, "master")
            reg = {"alpha": record("working", {
                "foreman-alpha": {"role": "foreman"},
                "worker-alpha": {"role": "worker"},
                "worker-alpha-2": {"role": "worker"}})}
            rows = [angel("w6"),
                    agent("foreman-alpha", "w6:p2", cwd=str(repo)),
                    agent("worker-alpha", "w6:p3", cwd=str(repo)),
                    agent("worker-alpha-2", "w6:p4", cwd=str(repo))]
            rows[0]["cwd"] = str(repo)
            with mock.patch.dict(os.environ, {"HOME": str(repo)}):
                got = at.sidebar_assignments(reg, rows)
            self.assertEqual(got, [
                ("w6:p1", "● Angel w6", "0", False,
                 "\u2060    │ ~", "master"),
                ("w6:p2", "\u2060    ● └─ foreman-alpha", "1", False,
                 "\u2060        │ ~", "master"),
                ("w6:p3", "\u2060        ● ├─ worker-alpha", "2", False,
                 "\u2060        │     ~", "master"),
                ("w6:p4", "\u2060        ● └─ worker-alpha-2", "3", False,
                 "\u2060              ~", "master"),
            ])
            # herdr composes two rows per agent: row 0 is a 1-space indent
            # plus the title token, row 1 a 3-space indent plus the tokens
            # joined by " · ".
            rendered = []
            for _, title, _, _, detail, branch in got:
                rendered.append(" " + title)
                rendered.append("   " + " · ".join(t for t in (detail, branch) if t is not None))
            self.assertEqual(rendered, [
                " ● Angel w6",
                "   \u2060    │ ~ · master",
                " \u2060    ● └─ foreman-alpha",
                "   \u2060        │ ~ · master",
                " \u2060        ● ├─ worker-alpha",
                "   \u2060        │     ~ · master",
                " \u2060        ● └─ worker-alpha-2",
                "   \u2060              ~ · master",
            ])

    def test_ancestor_rails_when_branch_not_last(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            reg = {"aaa": record("working", {"foreman-aaa": {"role": "foreman"},
                                            "worker-aaa": {"role": "worker"}}),
                   "zzz": record("working", {"foreman-zzz": {"role": "foreman"}})}
            rows = [angel("w6"), agent("foreman-aaa", "w6:p2"),
                    agent("worker-aaa", "w6:p3", cwd=str(repo)),
                    agent("foreman-zzz", "w6:p4")]
            got = {r[0]: r for r in at.sidebar_assignments(reg, rows)}
            # aaa is not the last branch: its child keeps the ancestor rail
            # in both lines (title prefix 6, detail prefix 4).
            self.assertEqual(got["w6:p3"][1], "\u2060      │ ● └─ worker-aaa")
            self.assertEqual(got["w6:p3"][4], self._detail(2, {4: "│"}, "repo"))

    def test_dead_foreman_leaf_uses_depth_one_geometry(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            reg = {"delta": record("working", {"foreman-delta": {"role": "foreman"},
                                              "worker-delta": {"role": "worker"},
                                              "worker-delta-2": {"role": "worker"}})}
            rows = [angel("w6"), agent("worker-delta", "w6:p2", cwd=str(repo)),
                    agent("worker-delta-2", "w6:p3", cwd=str(repo))]
            got = {r[0]: r for r in at.sidebar_assignments(reg, rows)}
            self.assertEqual(got["w6:p2"][1], "\u2060    ● ├─ worker-delta")
            # depth-1 detail: own-level rail at prefix 4, no children rail.
            self.assertEqual(got["w6:p2"][4], self._detail(1, {4: "│"}, "repo"))
            self.assertEqual(got["w6:p3"][1], "\u2060    ● └─ worker-delta-2")
            self.assertEqual(got["w6:p3"][4], self._detail(1, {}, "repo"))

    def test_dead_foreman_single_leaf_has_no_children_rail(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            reg = {"delta": record("working", {"foreman-delta": {"role": "foreman"},
                                              "worker-delta": {"role": "worker"}})}
            rows = [angel("w6"), agent("worker-delta", "w6:p2", cwd=str(repo))]
            got = {r[0]: r for r in at.sidebar_assignments(reg, rows)}
            self.assertEqual(got["w6:p2"][1], "\u2060    ● └─ worker-delta")
            # no branch row and no children rail on the leaf row.
            self.assertEqual(got["w6:p2"][4], self._detail(1, {}, "repo"))

    def test_detail_token_capped_at_80_with_anchor(self):
        with tempfile.TemporaryDirectory() as td:
            name = "d" * 100
            path = Path(td) / name
            path.mkdir()
            rows = [angel("w6"), agent("foreman-a", "w6:p2", cwd=str(path))]
            got = {r[0]: r for r in at.sidebar_assignments({}, rows)}
            detail = got["w6:p2"][4]
            self.assertEqual(detail, "\u2060" + " " * 10 + "d" * 69)
            self.assertEqual(len(detail), 80)  # includes the U+2060 anchor
            self.assertGreater(len(self._detail(1, {}, name)), 80)  # cap is load-bearing

    def test_branch_anchor_attached_and_fallback_titles(self):
        # foo is a synthetic branch with one leaf; stranger-x attaches to the
        # w7 Angel and stray-y defers to the paneless fallback root.
        rows = [angel("w7"),
                agent("foreman-foo", "w7:p2"), agent("worker-foo", "w7:p3"),
                agent("stranger-x", "w7:p4"), agent("stray-y", "w8:p9")]
        got = {row[0]: row for row in at.sidebar_assignments({}, rows)}
        self.assertEqual(got["w7:p2"],
                         ("w7:p2", "\u2060    ● ├─ foreman-foo", "1", False, None, None))
        self.assertEqual(got["w7:p3"],
                         ("w7:p3", "\u2060      │ ● └─ worker-foo", "2", False, None, None))
        self.assertEqual(got["w7:p4"],
                         ("w7:p4", "\u2060    ● └─ stranger-x", "3", False, None, None))
        self.assertEqual(got["w8:p9"],
                         ("w8:p9", "\u2060    ● └─ stray-y", "4", False, None, None))

    def test_worktree_basename_home_and_foreground_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            rows = [angel("w6"),
                    agent("foreman-alpha", "w6:p2", cwd=str(repo)),
                    agent("worker-alpha", "w6:p3", cwd=str(repo) + "/"),
                    agent("scout-alpha", "w6:p4")]
            rows[-1]["foreground_cwd"] = str(repo)
            tail = self._tail({}, rows)
            for pane in ("w6:p2", "w6:p3", "w6:p4"):
                self.assertTrue(tail[pane][0].endswith("repo"), tail[pane])
                self.assertEqual(tail[pane][1], "main")
            self.assertEqual(tail["w6:p1"], (None, None))  # no cwd: absent
            with mock.patch.dict(os.environ, {"HOME": td}):
                home = self._tail({}, [angel("w6"),
                                       agent("foreman-alpha", "w6:p2", cwd=td)])
            self.assertTrue(home["w6:p2"][0].endswith("~"))

    def test_branch_from_git_dir_file_absent_cases(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, "trunk")
            wt = self._linked(td)
            plain = Path(td) / "plain"
            plain.mkdir()
            detached = self._repo(td, "main", name="detached")
            (detached / ".git" / "HEAD").write_text("0123abcd\n")
            rows = [angel("w6"),
                    agent("foreman-a", "w6:p2", cwd=str(repo)),
                    agent("worker-b", "w6:p3", cwd=str(wt / "sub")),
                    agent("scout-c", "w6:p4", cwd=str(plain)),
                    agent("reviewer-d", "w6:p5", cwd=str(detached))]
            tail = self._tail({}, rows)
            self.assertEqual(tail["w6:p2"][1], "trunk")
            self.assertEqual(tail["w6:p3"][1], "feature-x")  # .git file, walks up
            self.assertIsNone(tail["w6:p4"][1])  # no repo
            self.assertIsNone(tail["w6:p5"][1])  # detached HEAD

    def test_absent_cwd_keeps_detail_token_absent(self):
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "plain"
            plain.mkdir()
            got = self._tail({}, [angel("w6"), agent("foreman-a", "w6:p2")])
            self.assertEqual(got["w6:p2"], (None, None))
            got = self._tail({}, [angel("w6"),
                                  agent("foreman-a", "w6:p2", cwd=str(plain))])
            self.assertEqual(got["w6:p2"], (self._detail(1, {}, "plain"), None))

    def test_sync_tokens_present_and_cleared(self):
        def meta(argv):
            out = {}
            for i, arg in enumerate(argv[:-1]):
                if arg == "--token":
                    key, _, val = argv[i + 1].partition("=")
                    out[key] = val
                elif arg == "--clear-token":
                    out[argv[i + 1]] = None
            return out

        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td)
            rows = [angel("w6"), agent("foreman-alpha", "w6:p2", cwd=str(repo)),
                    agent("worker-alpha", "w6:p3")]
            snapshot = {"panes": rows, "agents": rows}
            reg = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"},
                                              "worker-alpha": {"role": "worker"}})}
            with mock.patch.object(at, "_snapshot", return_value=snapshot), \
                    mock.patch.object(at, "_registry", return_value=reg), \
                    mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                    mock.patch.object(at, "_apply_agent_view", return_value=None), \
                    mock.patch.object(at, "_run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
                self.assertEqual(at._sync(), 0)
            by_pane = {argv[2]: meta(argv) for argv in (c.args[0] for c in run.call_args_list)}
        self.assertEqual(by_pane["w6:p2"], {"tree": "\u2060    ● └─ foreman-alpha",
                                             "tree_rank": "1",
                                             "worktree": self._detail(1, {8: "│"}, "repo"),
                                             "branch": "main",
                                             "tree_count": None,
                                             "tree_gap": None})
        self.assertEqual(by_pane["w6:p3"], {"tree": "\u2060        ● └─ worker-alpha",
                                             "tree_rank": "2", "worktree": None,
                                             "branch": None, "tree_count": None,
                                             "tree_gap": None})
        # --clear-token tree_count is sent for every assigned pane.
        for pane, values in by_pane.items():
            self.assertIn("tree_count", values, pane)
            self.assertIsNone(values["tree_count"], pane)

    def test_depth_two_title_rail_space_glyph(self):
        reg = {"aaa": record("working", {"foreman-aaa": {"role": "foreman"},
                                        "worker-aaa": {"role": "worker"}}),
               "zzz": record("working", {"foreman-zzz": {"role": "foreman"}})}
        rows = [angel("w6"), agent("foreman-aaa", "w6:p2"),
                agent("worker-aaa", "w6:p3"), agent("foreman-zzz", "w6:p4")]
        title = {row[0]: row[1] for row in at.sidebar_assignments(reg, rows)}["w6:p3"]
        self.assertEqual(title, "\u2060      │ ● └─ worker-aaa")
        self.assertNotIn("\u2502\u25cf", title)  # no adjacent rail+glyph
        rail = title.index("\u2502")
        # rail, space, glyph, space, connector, bar, space, label
        self.assertEqual(title[rail:rail + 7], "\u2502 ● └─ ")
        self.assertEqual(title[rail + 7:], "worker-aaa")

    def test_dead_foreman_family_depth1_siblings(self):
        reg = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}}),
               "delta": record("working", {"foreman-delta": {"role": "foreman"},
                                           "worker-delta": {"role": "worker"},
                                           "worker-delta-2": {"role": "worker"}})}
        rows = [angel("w6"), agent("foreman-alpha", "w6:p2"),
                agent("worker-delta", "w6:p3"),
                agent("worker-delta-2", "w6:p4"),
                agent("stranger-x", "w6:p5")]
        got = sidebar(reg, rows)
        self.assertEqual(got, [
            ("w6:p1", "● Angel w6", "0", False),
            ("w6:p2", "\u2060    ● ├─ foreman-alpha", "1", False),
            ("w6:p3", "\u2060    ● ├─ worker-delta", "2", False),
            ("w6:p4", "\u2060    ● ├─ worker-delta-2", "3", False),
            ("w6:p5", "\u2060    ● └─ stranger-x", "4", False),
        ])
        texts = [t for _, t, _, _ in got]
        self.assertFalse(any("foreman-delta" in t for t in texts))  # no branch row
        # is_last spans all depth-1 siblings: the family's last leaf is not
        # last because the attached stranger follows it.
        self.assertNotIn("\u2514", next(t for t in texts if "worker-delta-2" in t))
        self.assertIn("\u2514", next(t for t in texts if "stranger-x" in t))

    def test_deferred_leaf_is_last_depth1_sibling_of_fallback_root(self):
        # Fallback root (no real Angel) holding a branch depth-1 sibling and a
        # deferred stray leaf: only the last deferred leaf is a last sibling.
        reg = {"foo": record("working", {"foreman-foo": {"role": "foreman"}})}
        rows = [agent("foreman-foo", "w1:p2"), agent("stray-y", "w8:p9")]
        self.assertEqual(sidebar(reg, rows), [
            ("w1:p2", "\u2060    ● ├─ foreman-foo", "0", False),
            ("w8:p9", "\u2060    ● └─ stray-y", "1", False),
        ])


class RegistrySourceTests(unittest.TestCase):
    """Per-workspace state roots: discovery, scoping, ids, fallback and read-only sync."""

    def test_default_state_trees_dir_is_home_relative(self):
        self.assertEqual(at.STATE_TREES_DIR,
                         str(Path.home() / ".local" / "state" / "ordo" / "trees"))

    def _trees(self, root, files):
        """Write trees/<name>/tasks.json; a None value leaves tasks.json missing."""
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            path = root / name
            path.mkdir(parents=True, exist_ok=True)
            if data is not None:
                (path / "tasks.json").write_text(
                    data if isinstance(data, str) else json.dumps(data))
        return root

    def _env(self, **values):
        env = {"ORDO_PI_TMP": "", "HERDR_WORKSPACE_ID": "", "HERDR_PANE_ID": ""}
        env.update(values)
        return mock.patch.dict(os.environ, env, clear=False)

    def test_a_two_roots_same_slug_get_composite_ids_and_scoped_families(self):
        with tempfile.TemporaryDirectory() as td, self._env():
            trees = self._trees(Path(td) / "trees", {
                "w6": {"extload": record("working", {
                    "foreman-extload": {"role": "foreman"},
                    "worker-extload-1": {"role": "worker"}})},
                "w7": {"extload": record("working", {
                    "foreman-extload": {"role": "foreman"},
                    "worker-extload-2": {"role": "worker"}})},
            })
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(Path(td) / "live.json")):
                reg = at._registry()
            self.assertIsInstance(reg, at.RegistrySet)
            rows = [angel("w6"), angel("w7"),
                    agent("foreman-extload", "w6:p2"), agent("worker-extload-1", "w6:p3"),
                    agent("foreman-extload", "w7:p2"), agent("worker-extload-2", "w7:p3")]
            roots = at.build_tree(reg, rows)
            self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w7"])
            self.assertEqual(sorted(branch_ids(roots)),
                             ["slug:live:2:w6:extload", "slug:live:2:w7:extload"])
            w6 = next(r for r in roots if r.id == "angel:w6")
            w7 = next(r for r in roots if r.id == "angel:w7")
            self.assertEqual(sorted(l.label for b in w6.children for l in b.children),
                             ["foreman-extload", "worker-extload-1"])
            self.assertEqual(sorted(l.label for b in w7.children for l in b.children),
                             ["foreman-extload", "worker-extload-2"])

    def test_b_row_cannot_resolve_another_workspaces_family(self):
        with tempfile.TemporaryDirectory() as td, self._env(HERDR_WORKSPACE_ID="w7"):
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}})}})
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(Path(td) / "live.json")):
                reg = at._registry()
            roots = at.build_tree(reg, [angel("w6"), agent("foreman-alpha", "w7:p2")])
            foreign = next(l for l in leaves(roots) if l.pane_id == "w7:p2")
            self.assertEqual(foreign.branch_id, "unassigned")
            self.assertIn(foreign, [l for r in roots for b in r.children
                                    if b.branch_id == "unassigned" for l in b.children])
            alpha = [b for r in roots if r.id == "angel:w6" for b in r.children
                     if b.id == "slug:alpha"]
            self.assertEqual(len(alpha), 1)
            self.assertNotIn("w7:p2", [l.pane_id for l in alpha[0].children])

    def test_c_missing_workspace_root_is_empty_and_never_live_fallback(self):
        with tempfile.TemporaryDirectory() as td, self._env(HERDR_WORKSPACE_ID="w8"):
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}})}})
            live = Path(td) / "live.json"
            live.write_text(json.dumps(
                {"stale": record("working", {"foreman-stale": {"role": "foreman"}})}))
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                reg = at._registry()
            self.assertIsInstance(reg, at.RegistrySet)
            self.assertEqual(reg.by_ws.get("w8", {}), {})
            roots = at.build_tree(reg, [angel("w8"), agent("foreman-stale", "w8:p2")])
            leaf = next(l for l in leaves(roots) if l.pane_id == "w8:p2")
            self.assertEqual(leaf.branch_id, "unassigned")
            self.assertNotIn("slug:stale", branch_ids(roots))

    def test_d_zero_state_roots_returns_flat_live_registry(self):
        with tempfile.TemporaryDirectory() as td, self._env(HERDR_WORKSPACE_ID="w6"):
            trees = self._trees(Path(td) / "trees", {})
            live_data = {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}})}
            live = Path(td) / "live.json"
            live.write_text(json.dumps(live_data))
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                reg = at._registry()
            self.assertEqual(reg, live_data)
            rows = [angel("w6"), angel("w7"), agent("foreman-alpha", "w7:p2")]
            roots = at.build_tree(reg, rows)
            w7 = next(r for r in roots if r.id == "angel:w7")
            self.assertEqual([b.id for b in w7.children], ["slug:alpha"])

    def test_e_corrupt_or_non_dict_tasks_json_ignored(self):
        with tempfile.TemporaryDirectory() as td, self._env():
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}})},
                "w7": "{not json",
                "w8": [1, 2],
                "w9": None,
            })
            live_data = {"stale": record("working", {})}
            live = Path(td) / "live.json"
            live.write_text(json.dumps(live_data))
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                self.assertEqual(sorted(at._state_roots()), ["w6"])
                self.assertEqual(at._registry().by_ws, at._state_roots())
            bad = self._trees(Path(td) / "bad", {"w7": "{not json", "w8": [1, 2]})
            with mock.patch.object(at, "STATE_TREES_DIR", str(bad)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                self.assertEqual(at._registry(), live_data)
            empty = self._trees(Path(td) / "empty", {"w6": {}})
            with mock.patch.object(at, "STATE_TREES_DIR", str(empty)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                reg = at._registry()  # a valid empty root blocks live fallback
                self.assertIsInstance(reg, at.RegistrySet)
                self.assertEqual(reg.by_ws, {"w6": {}})
            odd = self._trees(Path(td) / "odd", {
                "w 6": {"gamma": record("working", {"foreman-gamma": {"role": "foreman"}})}})
            with mock.patch.object(at, "STATE_TREES_DIR", str(odd)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)):
                self.assertEqual(sorted(at._state_roots()), ["w_6"])  # dir name normalized
                roots = at.build_tree(at._registry(), [angel("w 6"),
                                                      agent("foreman-gamma", "w 6:p2")])
                self.assertEqual([b.id for r in roots if r.id == "angel:w 6"
                                  for b in r.children], ["slug:gamma"])
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)), \
                    mock.patch("pathlib.Path.iterdir", side_effect=OSError("boom")):
                self.assertEqual(at._state_roots(), {})  # unreadable dir scan is not fatal
                self.assertEqual(at._registry(), live_data)

    def test_f_ordo_pi_tmp_override_and_guards(self):
        with tempfile.TemporaryDirectory() as td:
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {"foreman-alpha": {"role": "foreman"}})}})
            override = Path(td) / "override"
            override.mkdir()
            (override / "tasks.json").write_text(json.dumps(
                {"beta": record("working", {"foreman-beta": {"role": "foreman"}})}))
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)):
                got = at._state_roots({"ORDO_PI_TMP": str(override),
                                       "HERDR_WORKSPACE_ID": "w6", "HERDR_PANE_ID": ""})
                self.assertEqual(sorted(got), ["w6"])
                self.assertIn("beta", got["w6"])
                self.assertNotIn("alpha", got["w6"])
                got = at._state_roots({"ORDO_PI_TMP": str(override),
                                       "HERDR_WORKSPACE_ID": "", "HERDR_PANE_ID": ""})
                self.assertIn("beta", got["unscoped"])
                self.assertIn("alpha", got["w6"])
                for raw in ("relative-root", str(Path.home() / ".local" / "state" / "angel")):
                    got = at._state_roots({"ORDO_PI_TMP": raw,
                                           "HERDR_WORKSPACE_ID": "w6", "HERDR_PANE_ID": ""})
                    self.assertEqual(sorted(got), ["w6"])
                    self.assertIn("alpha", got["w6"])
                    self.assertNotIn("beta", got["w6"])

    def test_g_scoped_dead_agents_unique_ids_and_footer(self):
        with tempfile.TemporaryDirectory() as td, self._env():
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {"shared-dead": {"role": "worker"}})},
                "w7": {"beta": record("working", {"shared-dead": {"role": "worker"}})},
            })
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(Path(td) / "live.json")):
                reg = at._registry()
            roots = at.build_tree(reg, [angel("w6"), angel("w7")])
            self.assertEqual(at.footer_counts(roots)["dead"], 2)
            w6 = next(r for r in roots if r.id == "angel:w6")
            w7 = next(r for r in roots if r.id == "angel:w7")
            self.assertEqual([l.id for b in w6.children for l in b.children],
                             ["leaf:dead:w6:shared-dead"])
            self.assertEqual([l.id for b in w7.children for l in b.children],
                             ["leaf:dead:w7:shared-dead"])

    def test_h_sync_uses_scoped_assignments_and_registry_is_read_only(self):
        with tempfile.TemporaryDirectory() as td, self._env(HERDR_WORKSPACE_ID="w6"):
            trees = self._trees(Path(td) / "trees", {
                "w6": {"alpha": record("working", {
                    "foreman-alpha": {"role": "foreman"},
                    "worker-alpha": {"role": "worker"}})}})
            live = Path(td) / "live.json"
            live.write_text(json.dumps(
                {"stale": record("working", {"foreman-stale": {"role": "foreman"}})}))
            tasks = trees / "w6" / "tasks.json"
            before = (tasks.read_bytes(), tasks.stat().st_mtime_ns)
            rows = [angel("w6"), agent("foreman-alpha", "w6:p2"), agent("worker-alpha", "w6:p3")]
            snapshot = {"panes": rows, "agents": rows}
            with mock.patch.object(at, "STATE_TREES_DIR", str(trees)), \
                    mock.patch.object(at, "REGISTRY_PATH", str(live)), \
                    mock.patch.object(at, "_snapshot", return_value=snapshot), \
                    mock.patch.object(at, "_sidebar_exclude", return_value=set()), \
                    mock.patch.object(at, "_apply_agent_view", return_value=None), \
                    mock.patch.object(at, "_run", return_value=SimpleNamespace(
                        returncode=0, stdout="", stderr="")) as run:
                self.assertEqual(at._sync(), 0)
                expected = sync_argv(at.sidebar_assignments(at._registry(), rows))
            self.assertEqual([c.args[0] for c in run.call_args_list], expected)
            self.assertEqual((tasks.read_bytes(), tasks.stat().st_mtime_ns), before)


class ParentNestTests(unittest.TestCase):
    """Recorded `parent` names nest live leaves; bad links stay flat."""

    @staticmethod
    def _all(roots):
        out = []

        def walk(nodes):
            for node in nodes:
                out.append(node)
                walk(node.children)

        for root in roots or []:
            for branch in root.children:
                walk(branch.children)
        return out

    def test_depth3_scout_under_planner_exact(self):
        reg = {"nest": record("working", {
            "foreman-nest": {"role": "foreman"},
            "planner-nest": {"role": "planner"},
            "scout-nest": {"role": "scout", "parent": "planner-nest"}})}
        rows = [angel("w6"), agent("foreman-nest", "w6:p2"),
                agent("planner-nest", "w6:p3"), agent("scout-nest", "w6:p4")]
        roots = at.build_tree(reg, rows)
        depths = {leaf.label: leaf.depth for leaf in self._all(roots)}
        self.assertEqual((depths["planner-nest"], depths["scout-nest"]), (2, 3))
        got = at.sidebar_assignments(reg, rows)
        self.assertEqual([row[0] for row in got], ["w6:p1", "w6:p2", "w6:p3", "w6:p4"])
        text = {row[0]: row[1] for row in got}
        glyph = at.STATUS_ICON["working"]
        self.assertEqual(text["w6:p2"], "\u2060    " + glyph + " \u2514\u2500 foreman-nest")
        self.assertEqual(text["w6:p3"], "\u2060        " + glyph + " \u2514\u2500 planner-nest")
        self.assertEqual(text["w6:p4"], "\u2060            " + glyph + " \u2514\u2500 scout-nest")
        # depth >= 3 with a non-last ancestor: rails, is_last and has_children
        with tempfile.TemporaryDirectory() as td:
            reg = {"nest": record("working", {
                "foreman-nest": {"role": "foreman"},
                "planner-nest": {"role": "planner"},
                "planner-nest-2": {"role": "planner"},
                "worker-nest": {"role": "worker", "parent": "planner-nest"},
                "scout-nest": {"role": "scout", "parent": "planner-nest"}})}
            rows = [angel("w6"), agent("foreman-nest", "w6:p2"),
                    agent("planner-nest", "w6:p3", cwd=td),
                    agent("planner-nest-2", "w6:p4"),
                    agent("worker-nest", "w6:p5", cwd=td),
                    agent("scout-nest", "w6:p6", cwd=td)]
            got = {row[0]: row for row in at.sidebar_assignments(reg, rows)}
            name = Path(td).name
            self.assertEqual(got["w6:p3"][1],
                             "\u2060        " + glyph + " \u251c\u2500 planner-nest")
            self.assertEqual(got["w6:p3"][4],
                             "\u2060" + " " * 8 + "\u2502" + "   " + "\u2502" + " " + name)
            self.assertEqual(got["w6:p5"][1],
                             "\u2060" + " " * 10 + "\u2502 " + glyph + " \u251c\u2500 worker-nest")
            self.assertEqual(got["w6:p5"][4],
                             "\u2060" + " " * 8 + "\u2502" + "   " + "\u2502" + "     " + name)
            self.assertEqual(got["w6:p6"][1],
                             "\u2060" + " " * 10 + "\u2502 " + glyph + " \u2514\u2500 scout-nest")
            self.assertEqual(got["w6:p6"][4],
                             "\u2060" + " " * 8 + "\u2502" + "         " + name)

    def test_sibling_and_child_order_preorder(self):
        reg = {"ord": record("working", {
            "foreman-ord": {"role": "foreman"},
            "planner-ord": {"role": "planner"},
            "planner-ord-2": {"role": "planner"},
            "worker-ord": {"role": "worker", "parent": "planner-ord"},
            "reviewer-ord": {"role": "reviewer", "parent": "planner-ord"},
            "scout-ord": {"role": "scout", "parent": "planner-ord"}})}
        rows = [angel("w6"), agent("foreman-ord", "w6:p2"),
                agent("planner-ord", "w6:p3"), agent("planner-ord-2", "w6:p4"),
                agent("scout-ord", "w6:p5"), agent("worker-ord", "w6:p6"),
                agent("reviewer-ord", "w6:p7")]
        roots = at.build_tree(reg, rows)
        branch = next(b for r in roots for b in r.children if b.id == "slug:ord")
        self.assertEqual([leaf.label for leaf in branch.children],
                         ["foreman-ord", "planner-ord", "planner-ord-2"])
        planner = next(leaf for leaf in branch.children if leaf.label == "planner-ord")
        self.assertEqual([leaf.label for leaf in planner.children],
                         ["worker-ord", "reviewer-ord", "scout-ord"])
        self.assertEqual([row[0] for row in sidebar(reg, rows)],
                         ["w6:p1", "w6:p2", "w6:p3", "w6:p6", "w6:p7", "w6:p5", "w6:p4"])

    def test_arbitrary_depth_chain_and_head_parent_flat(self):
        reg = {"chain": record("working", {
            "foreman-chain": {"role": "foreman"},
            "planner-chain": {"role": "planner", "parent": "foreman-chain"},
            "worker-chain": {"role": "worker", "parent": "planner-chain"},
            "scout-chain": {"role": "scout", "parent": "worker-chain"},
            "reviewer-chain": {"role": "reviewer", "parent": "scout-chain"}})}
        names = ["foreman-chain", "planner-chain", "worker-chain",
                 "scout-chain", "reviewer-chain"]
        rows = [angel("w6")] + [agent(name, f"w6:p{i + 2}") for i, name in enumerate(names)]
        depths = {leaf.label: leaf.depth for leaf in self._all(at.build_tree(reg, rows))}
        self.assertEqual([depths[name] for name in names[1:]], [2, 3, 4, 5])
        text = {row[0]: row[1] for row in sidebar(reg, rows)}
        glyph = at.STATUS_ICON["working"]
        self.assertEqual(text["w6:p3"], "\u2060        " + glyph + " \u2514\u2500 planner-chain")
        self.assertEqual(text["w6:p4"], "\u2060            " + glyph + " \u2514\u2500 worker-chain")
        self.assertEqual(text["w6:p5"], "\u2060                " + glyph + " \u2514\u2500 scout-chain")
        self.assertEqual(text["w6:p6"], "\u2060                    " + glyph + " \u2514\u2500 reviewer-chain")

    def test_dead_missing_and_cross_scope_parent_fallback_flat(self):
        reg = at.RegistrySet(by_ws={
            "w6": {"alpha": record("working", {
                "foreman-alpha": {"role": "foreman"},
                "planner-alpha": {"role": "planner", "parent": "ghost-alpha"},
                "worker-alpha": {"role": "worker", "parent": "dead-alpha"},
                "scout-alpha": {"role": "scout", "parent": "planner-beta"},
                "reviewer-alpha": {"role": "reviewer", "parent": None},
                "dead-alpha": {"role": "worker"}})},
            "w7": {"beta": record("working", {
                "foreman-beta": {"role": "foreman"},
                "planner-beta": {"role": "planner"}})}})
        rows = [angel("w6"), angel("w7"),
                agent("foreman-alpha", "w6:p2"), agent("planner-alpha", "w6:p3"),
                agent("worker-alpha", "w6:p4"), agent("scout-alpha", "w6:p5"),
                agent("reviewer-alpha", "w6:p6"),
                agent("foreman-beta", "w7:p2"), agent("planner-beta", "w7:p3")]
        roots = at.build_tree(reg, rows)
        alpha = next(b for r in roots if r.id == "angel:w6" for b in r.children
                     if b.id == "slug:alpha")
        self.assertEqual([leaf.label for leaf in alpha.children],
                         ["foreman-alpha", "planner-alpha", "worker-alpha",
                          "reviewer-alpha", "scout-alpha", "dead-alpha"])
        self.assertTrue(all(leaf.children == [] for leaf in alpha.children))
        beta = next(b for r in roots if r.id == "angel:w7" for b in r.children
                    if b.id == "slug:beta")
        planner_beta = next(leaf for leaf in beta.children if leaf.label == "planner-beta")
        self.assertEqual(planner_beta.children, [])
        text = {row[0]: row[1] for row in sidebar(reg, rows)}
        self.assertEqual(sorted(text), ["w6:p1", "w6:p2", "w6:p3", "w6:p4", "w6:p5",
                                        "w6:p6", "w7:p1", "w7:p2", "w7:p3"])
        # parent links stay inside their family record (alpha's b-alpha has none)
        reg2 = at.RegistrySet(by_ws={"w6": {
            "alpha": record("working", {"foreman-alpha": {"role": "foreman"},
                                         "a-alpha": {"role": "planner"},
                                         "b-alpha": {"role": "worker"}}),
            "beta": record("working", {"b-alpha": {"role": "worker",
                                                    "parent": "a-alpha"}})}})
        rows2 = [angel("w6"), agent("foreman-alpha", "w6:p2"),
                 agent("a-alpha", "w6:p3"), agent("b-alpha", "w6:p4")]
        roots2 = at.build_tree(reg2, rows2)
        alpha2 = next(b for r in roots2 if r.id == "angel:w6" for b in r.children
                      if b.id == "slug:alpha")
        self.assertEqual([leaf.label for leaf in alpha2.children],
                         ["foreman-alpha", "a-alpha", "b-alpha"])
        self.assertTrue(all(leaf.children == [] for leaf in alpha2.children))
        # only live-stage records with non-empty string parents contribute
        self.assertEqual(at.build_parent_index({
            "live": record("working", {"a-x": {"parent": "b-x"},
                                        "c-x": {"parent": 42},
                                        "d-x": {"parent": ""},
                                        "e-x": {"parent": None},
                                        "f-x": {}}),
            "done": record("done", {"g-x": {"parent": "a-x"}})}),
            {"a-x": "b-x"})

    def test_dead_or_unsafe_foreman_nests_children_at_depth2(self):
        reg = {"delta": record("working", {
            "foreman-delta": {"role": "foreman"},
            "planner-delta": {"role": "planner"},
            "scout-delta": {"role": "scout", "parent": "planner-delta"}})}
        glyph = at.STATUS_ICON["working"]
        # dead foreman: no live head row
        rows = [angel("w6"), agent("planner-delta", "w6:p2"),
                agent("scout-delta", "w6:p3")]
        text = {row[0]: row[1] for row in sidebar(reg, rows)}
        self.assertEqual(text["w6:p2"], "\u2060    " + glyph + " \u2514\u2500 planner-delta")
        self.assertEqual(text["w6:p3"], "\u2060        " + glyph + " \u2514\u2500 scout-delta")
        # unsafe foreman pane id: same no-head geometry
        bad = agent("foreman-delta", "-w6:p9")
        bad["workspace_id"] = "w6"
        rows = [angel("w6"), bad, agent("planner-delta", "w6:p2"),
                agent("scout-delta", "w6:p3")]
        text = {row[0]: row[1] for row in sidebar(reg, rows)}
        self.assertEqual(text["w6:p2"], "\u2060    " + glyph + " \u2514\u2500 planner-delta")
        self.assertEqual(text["w6:p3"], "\u2060        " + glyph + " \u2514\u2500 scout-delta")

    def test_cycle_and_self_parent_keeps_every_leaf_once(self):
        reg = {"cyc": record("working", {
            "foreman-cyc": {"role": "foreman"},
            "a-cyc": {"role": "planner", "parent": "b-cyc"},
            "b-cyc": {"role": "worker", "parent": "a-cyc"},
            "c-cyc": {"role": "planner", "parent": "d-cyc"},
            "d-cyc": {"role": "worker", "parent": "e-cyc"},
            "e-cyc": {"role": "scout", "parent": "c-cyc"},
            "self-cyc": {"role": "scout", "parent": "self-cyc"}})}
        rows = [angel("w6"), agent("foreman-cyc", "w6:p2"), agent("a-cyc", "w6:p3"),
                agent("b-cyc", "w6:p4"), agent("c-cyc", "w6:p5"),
                agent("d-cyc", "w6:p6"), agent("e-cyc", "w6:p7"),
                agent("self-cyc", "w6:p8")]
        roots = at.build_tree(reg, rows)
        branch = next(b for r in roots for b in r.children if b.id == "slug:cyc")
        self.assertEqual(sorted(leaf.label for leaf in branch.children),
                         ["a-cyc", "b-cyc", "c-cyc", "d-cyc", "e-cyc",
                          "foreman-cyc", "self-cyc"])
        self.assertTrue(all(leaf.children == [] for leaf in branch.children))
        got = [row[0] for row in sidebar(reg, rows)]
        self.assertEqual(sorted(got), [f"w6:p{i}" for i in range(1, 9)])
        self.assertEqual(len(got), len(set(got)))

    def test_workspace_scoped_roots_and_branch_ids_preserved(self):
        family = {"extload": record("working", {
            "foreman-extload": {"role": "foreman"},
            "planner-extload": {"role": "planner"},
            "scout-extload": {"role": "scout", "parent": "planner-extload"}})}
        reg = at.RegistrySet(by_ws={"w6": family, "w7": family})
        rows = [angel("w6"), angel("w7")]
        for ws in ("w6", "w7"):
            rows += [agent("foreman-extload", f"{ws}:p2"),
                     agent("planner-extload", f"{ws}:p3"),
                     agent("scout-extload", f"{ws}:p4")]
        roots = at.build_tree(reg, rows)
        self.assertEqual([r.id for r in roots], ["angel:w6", "angel:w7"])
        self.assertEqual(sorted(branch_ids(roots)),
                         ["slug:live:2:w6:extload", "slug:live:2:w7:extload"])
        for ws in ("w6", "w7"):
            root = next(r for r in roots if r.id == f"angel:{ws}")
            branch = next(b for b in root.children if b.id == f"slug:live:2:{ws}:extload")
            self.assertEqual([leaf.label for leaf in branch.children],
                             ["foreman-extload", "planner-extload"])
            planner = next(leaf for leaf in branch.children if leaf.label == "planner-extload")
            self.assertEqual([leaf.label for leaf in planner.children], ["scout-extload"])
        ids = [r.id for r in at.visible_rows(roots, {"slug:live:2:w6:extload"})]
        self.assertNotIn("leaf:w6:p3", ids)
        self.assertNotIn("leaf:w6:p4", ids)
        self.assertIn("leaf:w7:p3", ids)
        self.assertIn("leaf:w7:p4", ids)

    def test_visible_rows_fold_hides_nested_subtree_and_counts_once(self):
        reg = {"vis": record("working", {
            "foreman-vis": {"role": "foreman"},
            "planner-vis": {"role": "planner"},
            "scout-vis": {"role": "scout", "parent": "planner-vis"},
            "worker-vis": {"role": "worker"}})}
        rows = [angel("w6"), agent("foreman-vis", "w6:p2"),
                agent("planner-vis", "w6:p3"), agent("scout-vis", "w6:p4")]
        roots = at.build_tree(reg, rows)
        self.assertEqual([r.id for r in at.visible_rows(roots, frozenset())],
                         ["angel:w6", "slug:vis", "leaf:w6:p2", "leaf:w6:p3",
                          "leaf:w6:p4", "leaf:dead:worker-vis"])
        counts = at.footer_counts(roots)
        self.assertEqual((counts["live"], counts["dead"]), (3, 1))
        self.assertEqual(sum(counts[k] for k in
                             ("blocked", "working", "done", "idle", "unknown")), 3)
        self.assertEqual([r.id for r in at.visible_rows(roots, {"slug:vis"})],
                         ["angel:w6", "slug:vis"])
        self.assertEqual([r.id for r in at.visible_rows(roots, {"angel:w6"})],
                         ["angel:w6"])


class QuestionMarkTest(unittest.TestCase):
    def test_blocked_with_pending_token_renders_question(self):
        reg = {"fam": record("working", {"foreman-fam": {"role": "foreman"}})}
        rows = [angel("w1"), agent("foreman-fam", "w1:p2", "blocked")]
        rows[1]["tokens"] = {"pending_question": "1"}
        roots = at.build_tree(reg, rows)
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertEqual(lines, [">? Angel w1", "   ? foreman-fam [0/0]",
                                 "     ? foreman-fam", "F"])
        leaf = by_label(roots, "foreman-fam")[0]
        self.assertTrue(leaf.question)
        self.assertEqual(leaf.status, "blocked")
        got = {row[0]: row[1] for row in at.sidebar_assignments(reg, rows)}
        self.assertEqual(got["w1:p2"], "\u2060    ? \u2514\u2500 foreman-fam")

    def test_blocked_without_token_renders_x(self):
        reg = {"fam": record("working", {"foreman-fam": {"role": "foreman"}})}
        rows = [angel("w1"), agent("foreman-fam", "w1:p2", "blocked")]
        roots = at.build_tree(reg, rows)
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertEqual(lines, [">✗ Angel w1", "   ✗ foreman-fam [0/0]",
                                 "     ✗ foreman-fam", "F"])
        self.assertFalse(by_label(roots, "foreman-fam")[0].question)
        got = {row[0]: row[1] for row in at.sidebar_assignments(reg, rows)}
        self.assertEqual(got["w1:p2"], "\u2060    ✗ \u2514\u2500 foreman-fam")

    def test_stale_token_on_working_and_idle_ignored(self):
        reg = {"fam": record("working", {
            "foreman-fam": {"role": "foreman"},
            "worker-fam": {"role": "worker"}})}
        rows = [angel("w1"), agent("foreman-fam", "w1:p2", "working"),
                agent("worker-fam", "w1:p3", "idle")]
        for row in rows[1:]:
            row["tokens"] = {"pending_question": "1"}
        roots = at.build_tree(reg, rows)
        for label in ("foreman-fam", "worker-fam"):
            self.assertFalse(by_label(roots, label)[0].question)
            self.assertIn(at.STATUS_ICON[by_label(roots, label)[0].status],
                          ("●", "○"))
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertTrue(all("?" not in line for line in lines))
        got = at.sidebar_assignments(reg, rows)
        self.assertTrue(all("?" not in row[1] for row in got))

    def test_branch_and_root_aggregate_pending_question(self):
        reg = {
            "a": record("working", {"foreman-a": {"role": "foreman"}}),
            "b": record("working", {"foreman-b": {"role": "foreman"}}),
        }
        rows = [angel("w1"), agent("foreman-a", "w1:p2", "working"),
                agent("foreman-b", "w1:p3", "blocked")]
        rows[2]["tokens"] = {"pending_question": "1"}
        roots = at.build_tree(reg, rows)
        root = roots[0]
        branch_a = next(b for b in root.children if b.id == "slug:a")
        branch_b = next(b for b in root.children if b.id == "slug:b")
        self.assertEqual((root.status, root.question), ("blocked", True))
        self.assertEqual((branch_a.status, branch_a.question), ("working", False))
        self.assertEqual((branch_b.status, branch_b.question), ("blocked", True))
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertEqual(lines[0], ">? Angel w1")
        branch_b_line = next(line for line in lines if "foreman-b [" in line)
        self.assertIn("   ? foreman-b", branch_b_line)

    def test_footer_counts_keep_blocked_and_narrow_uses_unknown_icon(self):
        reg = {"fam": record("working", {"foreman-fam": {"role": "foreman"}})}
        rows = [angel("w1"), agent("foreman-fam", "w1:p2", "blocked"),
                agent("stranger-u", "w1:p3", "unknown")]
        rows[1]["tokens"] = {"pending_question": "1"}
        roots = at.build_tree(reg, rows)
        counts = at.footer_counts(roots)
        self.assertEqual(counts, {"blocked": 1, "working": 0, "done": 0, "idle": 0,
                                  "unknown": 1, "live": 2, "dead": 0,
                                  "unassigned": 1})
        self.assertEqual(at.format_footer(counts, 64),
                         "blocked 1 · working 0 · done 0 · idle 0 · unknown 1 · dead 0 · unassigned 1")
        self.assertEqual(at.format_footer(counts, 32),
                         "✗1 ●0 ✓0 ○0 ◌1 dead:0 unass:1")

    def test_dead_leaf_renders_unknown_icon(self):
        self.assertEqual(at.STATUS_ICON["unknown"], "◌")
        reg = {"fam": record("working", {
            "foreman-fam": {"role": "foreman"},
            "worker-fam": {"role": "worker"}})}
        rows = [angel("w1"), agent("foreman-fam", "w1:p2", "working")]
        roots = at.build_tree(reg, rows)
        dead = by_label(roots, "worker-fam")[0]
        self.assertIsNone(dead.pane_id)
        self.assertEqual(dead.status, "unknown")
        self.assertFalse(dead.question)
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        dead_line = next(line for line in lines if "worker-fam" in line)
        self.assertIn("◌", dead_line)
        self.assertNotIn("?", dead_line)

    def test_synthetic_and_unassigned_branches_aggregate_question(self):
        # synthetic branch: two unregistered leaves with the same canonical slug
        rows = [angel("w1"), agent("worker-nest", "w1:p2", "blocked"),
                agent("scout-nest", "w1:p3", "working")]
        rows[1]["tokens"] = {"pending_question": "1"}
        roots = at.build_tree({}, rows)
        root = roots[0]
        synthetic = root.children[0]
        self.assertEqual((synthetic.status, synthetic.question), ("blocked", True))
        self.assertEqual((root.status, root.question), ("blocked", True))
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertEqual(lines[0], ">? Angel w1")
        self.assertIn("   ? nest [2/2]", lines)
        self.assertIn("     ? worker-nest", lines)
        # unassigned branch under the fallback root
        rows = [angel("w1"), agent("stranger-x", "w1:p2", "blocked")]
        rows[1]["tokens"] = {"pending_question": "1"}
        roots = at.build_tree({}, rows)
        fallback = next(r for r in roots if r.id == "angel")
        unassigned = next(b for b in fallback.children if b.id == "unassigned")
        self.assertEqual((unassigned.status, unassigned.question), ("blocked", True))
        self.assertEqual((fallback.status, fallback.question), ("blocked", True))
        lines, _ = at.render_lines(at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
        self.assertIn(" ? Angel", lines)
        self.assertIn("   ? Unassigned [1/1]", lines)
        self.assertIn("     ? stranger-x", lines)

    def test_blocked_with_malformed_tokens_is_not_question(self):
        for bad_tokens in ("1", []):
            with self.subTest(tokens=bad_tokens):
                reg = {"fam": record("working", {"foreman-fam": {"role": "foreman"}})}
                rows = [angel("w1"), agent("foreman-fam", "w1:p2", "blocked")]
                rows[1]["tokens"] = bad_tokens
                roots = at.build_tree(reg, rows)
                leaf = by_label(roots, "foreman-fam")[0]
                self.assertFalse(leaf.question)
                self.assertFalse(roots[0].question)
                lines, _ = at.render_lines(
                    at.visible_rows(roots, frozenset()), 80, 20, 0, 0, "F")
                self.assertEqual(lines, [">✗ Angel w1", "   ✗ foreman-fam [0/0]",
                                         "     ✗ foreman-fam", "F"])
                self.assertTrue(all("?" not in line for line in lines))


if __name__ == "__main__":
    unittest.main()
