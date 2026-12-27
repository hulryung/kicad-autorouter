#!/usr/bin/env python3
"""Deterministic tests for neck-region soft-search consistency, protected-net
preservation in _blockers, rips rollback on _undo_rip, and high-g tie-breaking."""
import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("KICAD_AUTOROUTER_NO_REGISTER", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from autorouter.engine.native import astar, router  # noqa: E402
from autorouter.engine.native.grid import BLOCKED, Grid  # noqa: E402
from autorouter.engine.native.problem import (  # noqa: E402
    Cluster,
    Connection,
    ExistingPath,
    LayerInfo,
    NativeOptions,
    NetInfo,
    NetRules,
    RoutedPath,
    RoutingProblem,
)

PITCH = 100_000


class NegotiatedRipupTests(unittest.TestCase):
    def test_neck_region_soft_escape_preserves_adjacent_necked_track(self):
        """With net.endpoints active, a soft search running inside neck_region
        uses neck_owners/neck_routed for both passability and rip penalty, and
        _blockers does not rip an adjacent track whose full-width aura overlaps
        only the interior neck-width lane."""
        grid = Grid(0, 0, PITCH, 60, 30, 1)
        rules = NetRules(width=200_000, clearance=150_000, via_diameter=500_000, via_drill=250_000)
        neck_w = 100_000
        neck_key = (neck_w, rules.clearance)
        own_main = grid.new_owner_map()
        own_neck = grid.new_owner_map()
        opts = NativeOptions(
            pitch_mm=0.1,
            allow_vias=False,
            rip_up=True,
            rip_rounds=4,
            rip_limit=3,
            retry_failed=False,
            flat_first=False,
            neck_length_mm=1.5,
            protect_groups=False,
            max_expansions=50_000,
        )
        p = RoutingProblem(
            grid,
            [LayerInfo(0, 0, "F.Cu", True, True, 0)],
            {rules.key: own_main, neck_key: own_neck},
            bytearray(grid.plane),
            {},
            [],
            opts,
        )
        # Adjacent net A runs horizontally at y=12 (x=10..22).
        net_a = NetInfo(1, "ADJ_A", rules)
        ca0, ca1 = grid.index(0, 10, 12), grid.index(0, 22, 12)
        net_a.clusters = [Cluster(cells={ca0}, anchors=[(10, 12)], tight=True), Cluster(cells={ca1}, anchors=[(22, 12)])]
        net_a.endpoints[ca0] = (grid.nm_x(10), grid.nm_y(12), grid.nm_x(10), grid.nm_y(12), neck_w)
        grid.mark(own_main, [ca0, ca1], 1)
        grid.mark(own_neck, [ca0, ca1], 1)
        p.nets[1] = net_a

        # Target net B exits at (10, 15) inside neck_region (radius 15) where
        # own_neck is free along y=15..16, while own_main is overlapped by A.
        net_b = NetInfo(2, "ESC_B", rules)
        cb0, cb1 = grid.index(0, 10, 15), grid.index(0, 50, 15)
        net_b.clusters = [Cluster(cells={cb0}, anchors=[(10, 15)], tight=True), Cluster(cells={cb1}, anchors=[(50, 15)])]
        net_b.endpoints[cb0] = (grid.nm_x(10), grid.nm_y(15), grid.nm_x(10), grid.nm_y(15), neck_w)
        grid.mark(own_main, [cb0, cb1], 2)
        grid.mark(own_neck, [cb0, cb1], 2)
        p.nets[2] = net_b

        conn_a = Connection(1, 0, 1, 12, priority=0, width=rules.width, neck=neck_w)
        conn_b = Connection(2, 0, 1, 40, priority=0, width=rules.width, neck=neck_w)
        p.connections = [conn_b]
        rt = router.Router(p)
        rt._commit(conn_a, [grid.index(0, x, 12) for x in range(10, 23)], None)
        # Ensure B's interior neck cell (12, 15) is overlapped in main map by A,
        # but free in neck map.
        c_test = grid.index(0, 12, 15)
        self.assertEqual(own_main[c_test], 1)
        self.assertEqual(own_neck[c_test], 0)
        self.assertIn(c_test, rt._neck_region(conn_b))

        # Construct a path staying at y=15 inside neck_region, then stepping to
        # y=17 once outside A's full-width clearance.
        cells = (
            [grid.index(0, x, 15) for x in range(10, 25)]
            + [grid.index(0, 25, 16), grid.index(0, 25, 17)]
            + [grid.index(0, x, 17) for x in range(26, 51)]
            + [grid.index(0, 50, 16), grid.index(0, 50, 15)]
        )
        self.assertEqual(rt._blockers(conn_b, cells), set())
        # Verify soft A* charges 0 rip penalty on the free neck lane.
        path = rt._search(conn_b, 25, 50_000, True, None)
        self.assertIsNotNone(path)
        self.assertEqual(rt._blockers(conn_b, path), set())

    def test_blockers_never_rips_protected_group_path(self):
        """A soft route starting on its own pad cell overlapped by a protected
        group path's clearance zone must never include that path in _blockers."""
        grid = Grid(0, 0, PITCH, 80, 40, 1)
        rules = NetRules(width=200_000, clearance=150_000, via_diameter=500_000, via_drill=250_000)
        neck_w = 100_000
        own_main = grid.new_owner_map()
        own_neck = grid.new_owner_map()
        opts = NativeOptions(
            pitch_mm=0.1,
            allow_vias=False,
            rip_up=True,
            rip_rounds=4,
            rip_limit=3,
            retry_failed=True,
            flat_first=False,
            neck_length_mm=1.5,
            protect_groups=True,
            max_expansions=50_000,
        )
        p = RoutingProblem(
            grid,
            [LayerInfo(0, 0, "F.Cu", True, True, 0)],
            {rules.key: own_main, (neck_w, rules.clearance): own_neck},
            bytearray(grid.plane),
            {},
            [],
            opts,
        )
        n_a = NetInfo(1, "PAIR_P", rules, group="pairs", rank=0)
        n_a.clusters = [
            Cluster(cells={grid.index(0, 10, 16)}, anchors=[(10, 16)], tight=True),
            Cluster(cells={grid.index(0, 40, 16)}, anchors=[(40, 16)]),
        ]
        grid.mark(own_main, [grid.index(0, 10, 16), grid.index(0, 40, 16)], 1)
        grid.mark(own_neck, [grid.index(0, 10, 16), grid.index(0, 40, 16)], 1)
        p.nets[1] = n_a

        n_b = NetInfo(2, "SIG_B", rules, group="signal", rank=2)
        n_b.clusters = [
            Cluster(cells={grid.index(0, 10, 19)}, anchors=[(10, 19)], tight=True),
            Cluster(cells={grid.index(0, 70, 19)}, anchors=[(70, 19)]),
        ]
        grid.mark(own_main, [grid.index(0, 10, 19), grid.index(0, 70, 19)], 2)
        grid.mark(own_neck, [grid.index(0, 10, 19), grid.index(0, 70, 19)], 2)
        p.nets[2] = n_b

        n_d = NetInfo(3, "SIG_D", rules, group="signal", rank=2)
        n_d.clusters = [
            Cluster(cells={grid.index(0, 50, 10)}, anchors=[(50, 10)]),
            Cluster(cells={grid.index(0, 50, 30)}, anchors=[(50, 30)]),
        ]
        grid.mark(own_main, [grid.index(0, 50, 10), grid.index(0, 50, 30)], 3)
        grid.mark(own_neck, [grid.index(0, 50, 10), grid.index(0, 50, 30)], 3)
        p.nets[3] = n_d

        for x in range(8, 22):
            grid.mark(own_main, [grid.index(0, x, 22)], BLOCKED)
            grid.mark(own_neck, [grid.index(0, x, 22)], BLOCKED)
        for y in range(15, 23):
            grid.mark(own_main, [grid.index(0, 8, y)], BLOCKED)
            grid.mark(own_neck, [grid.index(0, 8, y)], BLOCKED)
        for y in range(0, 40):
            if 17 <= y <= 21:
                continue
            grid.mark(own_main, [grid.index(0, 50, y)], BLOCKED)
            grid.mark(own_neck, [grid.index(0, 50, y)], BLOCKED)

        ca = Connection(1, 0, 1, 30, priority=0, width=rules.width, neck=neck_w, rank=0)
        cb = Connection(2, 0, 1, 60, priority=0, width=rules.width, neck=neck_w, rank=2)
        cd = Connection(3, 0, 1, 20, priority=1, width=rules.width, rank=2)
        p.connections = [cb]
        rt = router.Router(p)
        pa = rt._commit(ca, [grid.index(0, x, 16) for x in range(10, 41)], None)
        pd = rt._commit(cd, [grid.index(0, 50, y) for y in range(10, 31)], None)
        grid.mark(own_neck, [grid.index(0, 10, 19)], 2)

        self.assertFalse(rt._rippable(pa.pid, cb))
        self.assertTrue(rt._rippable(pd.pid, cb))
        res = rt.run()
        self.assertIn(pa.pid, rt.paths)
        self.assertEqual(res.ripped, 1)

    def test_undo_rip_rolls_back_rip_counts_while_keeping_history(self):
        """An undone rip-up must restore self.rips so restored blockers do not
        burn rip_limit, while retaining self.history penalties."""
        grid = Grid(0, 0, PITCH, 40, 24, 1)
        rules = NetRules(width=100_000, clearance=100_000, via_diameter=400_000, via_drill=200_000)
        own = grid.new_owner_map()
        opts = NativeOptions(
            pitch_mm=0.1,
            allow_vias=False,
            rip_up=True,
            rip_rounds=1,
            rip_limit=2,
            retry_failed=False,
            flat_first=False,
            max_expansions=50_000,
        )
        p = RoutingProblem(
            grid,
            [LayerInfo(0, 0, "F.Cu", True, True, 0)],
            {rules.key: own},
            bytearray(grid.plane),
            {},
            [],
            opts,
        )
        # Box A1 and A2 into straight vertical channels crossing B at y=12;
        # close top/bottom so ripping both fails to reroute either (-> _undo_rip).
        for y in range(0, 24):
            if y != 12:
                grid.mark(own, [grid.index(0, 20, y)], BLOCKED)
        for x in range(12, 29):
            grid.mark(own, [grid.index(0, x, 8)], BLOCKED)
            grid.mark(own, [grid.index(0, x, 16)], BLOCKED)
        for x in (14, 18, 22, 26):
            for y in (9, 10, 11, 13, 14, 15):
                grid.mark(own, [grid.index(0, x, y)], BLOCKED)

        for code, (a, b) in ((1, ((16, 9), (16, 15))), (2, ((24, 9), (24, 15))), (3, ((5, 12), (35, 12)))):
            net = NetInfo(code, f"N{code}", rules)
            ca, cb = grid.index(0, a[0], a[1]), grid.index(0, b[0], b[1])
            net.clusters = [Cluster(cells={ca}, anchors=[a]), Cluster(cells={cb}, anchors=[b])]
            grid.mark(own, [ca, cb], code)
            p.nets[code] = net

        c1 = Connection(1, 0, 1, 6)
        c2 = Connection(2, 0, 1, 6)
        c3 = Connection(3, 0, 1, 30)
        p.connections = [c3]
        rt = router.Router(p)
        rt._commit(c1, [grid.index(0, 16, y) for y in range(9, 16)], None)
        rt._commit(c2, [grid.index(0, 24, y) for y in range(9, 16)], None)
        rt.run()
        self.assertGreaterEqual(rt.undone, 1)
        self.assertEqual(rt.rips, {})
        self.assertIsNotNone(rt.history)
        self.assertTrue(any(v > 0 for v in rt.history))

    def test_high_g_tie_break_minimizes_plateau_expansions(self):
        """With an exact admissible heuristic, (f, -g) expands the optimal
        straight/cross-layer corridor with minimal plateau expansions."""
        grid = Grid(0, 0, PITCH, 400, 80, 2)
        src = grid.index(0, 10, 40)
        dst = grid.index(1, 350, 40)
        path = astar.route(
            grid,
            grid.new_owner_map(),
            bytearray(grid.plane),
            1,
            {src},
            {dst},
            [(350, 40)],
            [True, True],
            5,
            True,
            1,
            5000,
            turn_cost=0,
        )
        self.assertIsNotNone(path)
        self.assertEqual((path[0], path[-1]), (src, dst))
        self.assertEqual(astar.LAST["expansions"], 341)

    def test_neck_entry_boundary_respects_protected_pair_clearance(self):
        """Entering neck_region from outside must switch to neck width before
        entering the cell where only neck_owners was checked, so full-width
        segment caps never violate clearance against protected copper."""
        grid = Grid(0, 0, PITCH, 70, 32, 1)
        rules = NetRules(width=300_000, clearance=150_000, via_diameter=500_000, via_drill=250_000)
        neck_w = 100_000
        neck_key = (neck_w, rules.clearance)
        own_main = grid.new_owner_map()
        own_neck = grid.new_owner_map()
        opts = NativeOptions(
            pitch_mm=0.1,
            allow_vias=False,
            direct_links=False,
            rip_up=True,
            rip_rounds=4,
            rip_limit=3,
            retry_failed=False,
            flat_first=False,
            neck_length_mm=1.5,
            protect_groups=True,
            max_expansions=50_000,
        )
        p = RoutingProblem(
            grid,
            [LayerInfo(0, 0, "F.Cu", True, True, 0)],
            {rules.key: own_main, neck_key: own_neck},
            bytearray(grid.plane),
            {},
            [],
            opts,
        )
        # Protected pair track at y=11 (x=37..45): full-width clearance overlaps
        # neck-entry cell (35, 15) while neck clearance leaves it free.
        n_pair = NetInfo(1, "PAIR_P", rules, group="pairs", rank=0)
        n_pair.clusters = [
            Cluster(cells={grid.index(0, 37, 11)}, anchors=[(37, 11)]),
            Cluster(cells={grid.index(0, 45, 11)}, anchors=[(45, 11)]),
        ]
        grid.mark(own_main, [grid.index(0, 37, 11), grid.index(0, 45, 11)], 1)
        grid.mark(own_neck, [grid.index(0, 37, 11), grid.index(0, 45, 11)], 1)
        p.nets[1] = n_pair

        n_sig = NetInfo(2, "SIG_N", rules, group="signal", rank=2)
        c_src, c_dst = grid.index(0, 10, 15), grid.index(0, 50, 15)
        n_sig.clusters = [
            Cluster(cells={c_src}, anchors=[(10, 15)], tight=True),
            Cluster(cells={c_dst}, anchors=[(50, 15)], tight=True),
        ]
        n_sig.endpoints[c_src] = (grid.nm_x(10), grid.nm_y(15), grid.nm_x(10), grid.nm_y(15), neck_w)
        n_sig.endpoints[c_dst] = (grid.nm_x(50), grid.nm_y(15), grid.nm_x(50), grid.nm_y(15), neck_w)
        grid.mark(own_main, [c_src, c_dst], 2)
        grid.mark(own_neck, [c_src, c_dst], 2)
        p.nets[2] = n_sig

        # Wall off the bottom detour around x=35 so the path enters the destination
        # neck region right through (34, 15) -> (35, 15).
        for y in range(16, 32):
            grid.mark(own_main, [grid.index(0, 35, y)], BLOCKED)
            grid.mark(own_neck, [grid.index(0, 35, y)], BLOCKED)

        ca = Connection(1, 0, 1, 8, priority=0, width=rules.width, rank=0)
        cb = Connection(2, 0, 1, 40, priority=0, width=rules.width, neck=neck_w, rank=2)
        p.connections = [cb]
        rt = router.Router(p)
        pa = rt._commit(ca, [grid.index(0, x, 11) for x in range(37, 46)], None)
        entry_cell = grid.index(0, 35, 15)
        self.assertEqual(own_main[entry_cell], 1)
        self.assertEqual(own_neck[entry_cell], 0)
        self.assertIn(entry_cell, rt._neck_region(cb))
        res = rt.run()
        self.assertIn(pa.pid, rt.paths)
        sig_paths = [rp for rp in res.paths if rp.net == 2]
        self.assertTrue(sig_paths)
        for rp in sig_paths:
            for seg in rp.segments:
                seg_w = seg[5] if len(seg) > 5 else rp.width
                for pseg in pa.path.segments:
                    pseg_w = pseg[5] if len(pseg) > 5 else pa.path.width
                    gap = router._segment_distance(seg[1:5], pseg[1:5]) - (seg_w + pseg_w) / 2
                    self.assertGreaterEqual(
                        gap,
                        rules.clearance,
                        f"gap {gap:.1f} nm < {rules.clearance} nm between {seg} and {pseg}",
                    )

    def test_plane_via_in_the_only_corridor_is_ripped(self):
        """The second soft search may cross a plane net's movable pad via; the
        via must then be named as a blocker and ripped, or the search is for
        nothing and the walled-in signal stays open."""
        grid = Grid(0, 0, PITCH, 60, 41, 2)
        rules = NetRules(width=100_000, clearance=100_000, via_diameter=400_000, via_drill=200_000)
        own = grid.new_owner_map()
        opts = NativeOptions(pitch_mm=0.1, allow_vias=False, rip_up=True, rip_rounds=3, flat_first=False,
                             direct_links=False, max_expansions=50_000)
        problem = RoutingProblem(grid, [LayerInfo(0, 0, "F.Cu", True, True, 0), LayerInfo(1, 2, "B.Cu", True, True, 0)],
                                 {rules.key: own}, bytearray(grid.plane), {}, [], opts)
        for y in range(41):
            if not 18 <= y <= 22:
                for layer in (0, 1):
                    own[grid.index(layer, 30, y)] = BLOCKED
        spot = grid.index(0, 30, 20)
        gnd = NetInfo(1, "GND", rules, route=False)
        gnd.clusters = [Cluster(cells={spot}, anchors=[(30, 20)])]
        gnd.endpoints[spot] = (grid.nm_x(30), grid.nm_y(20), grid.nm_x(30), grid.nm_y(20), 100_000)
        start, end = grid.index(0, 5, 20), grid.index(0, 55, 20)
        sig = NetInfo(2, "SIG", rules)
        sig.clusters = [Cluster(cells={start}, anchors=[(5, 20)]), Cluster(cells={end}, anchors=[(55, 20)])]
        own[start] = own[end] = 2
        problem.nets = {1: gnd, 2: sig}
        via = RoutedPath(1, rules.width, [], [(grid.nm_x(30), grid.nm_y(20))], rules.via_diameter, rules.via_drill, pid=1)
        problem.existing = [ExistingPath(via, [], 0, [spot], [], pad_exits=[[spot]])]
        problem.connections = [Connection(2, 0, 1, 50)]
        removed = []
        result = router.Router(problem).run(on_remove=removed.append)
        self.assertEqual((result.routed, len(result.failed), removed), (1, 0, [1]))


if __name__ == "__main__":
    unittest.main()
