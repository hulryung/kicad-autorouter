#!/usr/bin/env python3
"""Admissibility, consistency, and optimality tests for A*'s 3D anisotropic heuristic."""
import heapq
import os
import random
import sys
import unittest
from array import array
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

os.environ.setdefault("KICAD_AUTOROUTER_NO_REGISTER", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

from autorouter.engine.native import astar  # noqa: E402
from autorouter.engine.native.grid import BLOCKED, Grid  # noqa: E402

PITCH = 100_000


def _path_cost(
    grid: Grid,
    path: Sequence[int],
    horizontal: Sequence[bool],
    via_cost: int,
    turn_cost: int = 0,
    layer_extra: Optional[Sequence[int]] = None,
    relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    relief_share: int = 4,
    soft_owners=None,
    soft_routed=None,
    rip_penalty: int = 0,
    net: int = 1,
    history=None,
    neck_owners=None,
    neck_region: Optional[Set[int]] = None,
    neck_routed=None,
) -> int:
    nlayers = grid.layers
    plane = grid.plane
    w = grid.w
    via_step = via_cost * astar.STRAIGHT
    le = list(layer_extra) if layer_extra and any(layer_extra) else [0] * nlayers
    de = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in le]
    rel = list(relief) if relief and any(le) else None
    if rel:
        re_ = [e // relief_share for e in le]
        rd = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in re_]
    else:
        re_ = le
        rd = de
    move_map = {(dx, dy): m for m, (dx, dy, _) in enumerate(astar.MOVES)}
    necked = neck_owners is not None and bool(neck_region)
    total = 0
    prev_move = -1
    for i in range(len(path) - 1):
        a, b = path[i], path[i + 1]
        la, ra = divmod(a, plane)
        lb, rb = divmod(b, plane)
        if la != lb:
            step = via_step
            prev_move = 8
        else:
            ya, xa = divmod(ra, w)
            yb, xb = divmod(rb, w)
            dx, dy = xb - xa, yb - ya
            m = move_map[(dx, dy)]
            lx, dx_extra = le[la], de[la]
            if rel and lx:
                for rx0, ry0, rx1, ry1 in rel:
                    if rx0 <= xa <= rx1 and ry0 <= ya <= ry1:
                        lx, dx_extra = re_[la], rd[la]
                        break
            if dx != 0 and dy != 0:
                step = astar.DIAGONAL + dx_extra
            else:
                along = (dy == 0) if horizontal[la] else (dx == 0)
                step = (astar.STRAIGHT if along else astar.AGAINST_STRAIGHT) + lx
            if prev_move != -1 and prev_move != m:
                step += turn_cost
            prev_move = m
        ex = 0
        if soft_owners is not None and soft_routed is not None:
            in_neck = necked and b in neck_region
            o_here = neck_owners[b] if in_neck else soft_owners[b]
            r_here = (neck_routed if in_neck and neck_routed is not None else soft_routed)[b]
            if o_here not in (0, net) and r_here != 0:
                ex += rip_penalty
        if history is not None:
            ex += history[b]
        total += step + ex
    return total


def _dijkstra_oracle(
    grid: Grid,
    owners,
    via_block: bytearray,
    net: int,
    sources: Set[int],
    goals: Set[int],
    horizontal: Sequence[bool],
    via_cost: int,
    allow_vias: bool,
    via_reach: int,
    turn_cost: int = 0,
    routable: Optional[Sequence[bool]] = None,
    layer_extra: Optional[Sequence[int]] = None,
    relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    relief_share: int = 4,
    via_goals_only: bool = False,
    routed=None,
    rippable=None,
    rip_penalty: int = 0,
    history=None,
    neck_owners=None,
    neck_region: Optional[Set[int]] = None,
    neck_routed=None,
) -> Optional[int]:
    """Exact Dijkstra (h = 0) over the identical transition graph (including move id when turn_cost > 0)."""
    w, gh, plane, nlayers = grid.w, grid.h, grid.plane, grid.layers
    via_step = via_cost * astar.STRAIGHT
    routable = list(routable) if routable is not None else [True] * nlayers
    le = list(layer_extra) if layer_extra and any(layer_extra) else [0] * nlayers
    de = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in le]
    rel = list(relief) if relief and any(le) else None
    if rel:
        re_ = [e // relief_share for e in le]
        rd = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in re_]
    soft = routed is not None and rippable is not None
    necked = neck_owners is not None and bool(neck_region)

    def passable(idx: int) -> bool:
        in_neck = necked and idx in neck_region
        o = neck_owners[idx] if in_neck else owners[idx]
        if o == 0 or o == net or idx in goals:
            return True
        if soft:
            pid = (neck_routed if in_neck and neck_routed is not None else routed)[idx]
            return pid != 0 and rippable(pid)
        return False

    def extra(idx: int) -> int:
        c = 0
        if soft:
            in_neck = necked and idx in neck_region
            o_here = neck_owners[idx] if in_neck else owners[idx]
            r_here = (neck_routed if in_neck and neck_routed is not None else routed)[idx]
            if o_here not in (0, net) and r_here != 0:
                c += rip_penalty
        if history is not None:
            c += history[idx]
        return c

    reach2 = via_reach * via_reach
    disc = [(dx, dy) for dx in range(-via_reach, via_reach + 1)
            for dy in range(-via_reach, via_reach + 1) if dx * dx + dy * dy <= reach2]
    disc_offsets = [l * plane + dy * w + dx for l in range(nlayers) for dx, dy in disc]

    def via_ok(cx: int, cy: int, rest: int) -> bool:
        if via_block[rest]:
            return False
        if cx < via_reach or cy < via_reach or cx >= w - via_reach or cy >= gh - via_reach:
            return False
        for off in disc_offsets:
            i = rest + off
            o = owners[i]
            if o != 0 and o != net:
                if soft and routed[i] != 0 and rippable(routed[i]):
                    continue
                return False
        return True

    use_move_state = turn_cost > 0
    dist: Dict[Tuple[int, int], int] = {}
    heap: List[Tuple[int, int, int]] = []
    for s in sources:
        state = (s, -1)
        dist[state] = 0
        heapq.heappush(heap, (0, s, -1))
    while heap:
        gc, idx, move = heapq.heappop(heap)
        st = (idx, move)
        if gc != dist.get(st, 1 << 60):
            continue
        if idx in goals:
            return gc
        layer, rest = divmod(idx, plane)
        cy, cx = divmod(rest, w)
        if not routable[layer]:
            continue
        base = layer * plane
        horiz = horizontal[layer]
        lx, dx_extra = le[layer], de[layer]
        if rel and lx:
            for rx0, ry0, rx1, ry1 in rel:
                if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
                    lx, dx_extra = re_[layer], rd[layer]
                    break
        for m, (dx, dy, diag) in enumerate(astar.MOVES):
            nx, ny = cx + dx, cy + dy
            if nx < 0 or ny < 0 or nx >= w or ny >= gh:
                continue
            nidx = base + ny * w + nx
            if not passable(nidx):
                continue
            if diag:
                if not (passable(base + cy * w + nx) and passable(base + ny * w + cx)):
                    continue
                step = astar.DIAGONAL + dx_extra
            else:
                along = (dy == 0) if horiz else (dx == 0)
                step = (astar.STRAIGHT if along else astar.AGAINST_STRAIGHT) + lx
            if move != -1 and move != m:
                step += turn_cost
            ng = gc + step + extra(nidx)
            nst = (nidx, m if use_move_state else -1)
            if ng < dist.get(nst, 1 << 60):
                dist[nst] = ng
                heapq.heappush(heap, (ng, nidx, nst[1]))
        if allow_vias and nlayers > 1 and via_ok(cx, cy, rest):
            for other in range(nlayers):
                if other == layer or not routable[other]:
                    continue
                nidx = other * plane + rest
                if (via_goals_only and nidx not in goals) or not passable(nidx):
                    continue
                ng = gc + via_step + extra(nidx)
                nst = (nidx, 8 if use_move_state else -1)
                if ng < dist.get(nst, 1 << 60):
                    dist[nst] = ng
                    heapq.heappush(heap, (ng, nidx, nst[1]))
    return None


def _compute_h_values(
    grid: Grid,
    goals: Set[int],
    anchors: Sequence[Tuple[int, int]],
    horizontal: Sequence[bool],
    via_cost: int,
    allow_vias: bool,
    routable: Optional[Sequence[bool]] = None,
    layer_extra: Optional[Sequence[int]] = None,
    relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    relief_share: int = 4,
    via_goals_only: bool = False,
    goal_bounds: Optional[Tuple[int, int, int, int]] = None,
    sources: Sequence[int] = (),
) -> Dict[int, int]:
    """Evaluate the exact production heuristic closures from astar._build_heuristic."""
    nlayers = grid.layers
    routable_l = list(routable) if routable is not None else [True] * nlayers
    le = list(layer_extra) if layer_extra and any(layer_extra) else [0] * nlayers
    rel = list(relief) if relief and any(le) else None
    h_layer_fns, _, _, _ = astar._build_heuristic(
        grid, sources, goals, list(anchors), horizontal, via_cost, allow_vias,
        routable_l, le, relief=rel, relief_share=relief_share,
        via_goals_only=via_goals_only, goal_bounds=goal_bounds,
    )
    out: Dict[int, int] = {}
    for l_idx in range(nlayers):
        fn = h_layer_fns[l_idx]
        for cy in range(grid.h):
            for cx in range(grid.w):
                out[grid.index(l_idx, cx, cy)] = fn(cx, cy)
    return out


class Astar3DHeuristicTests(unittest.TestCase):
    def _assert_matches_oracle(
        self,
        grid: Grid,
        owners,
        via_block: bytearray,
        sources: Set[int],
        goals: Set[int],
        anchors: Sequence[Tuple[int, int]],
        horizontal: Sequence[bool],
        via_cost: int,
        allow_vias: bool = True,
        via_reach: int = 0,
        turn_cost: int = 0,
        routable: Optional[Sequence[bool]] = None,
        layer_extra: Optional[Sequence[int]] = None,
        relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
        via_goals_only: bool = False,
        goal_bounds: Optional[Tuple[int, int, int, int]] = None,
        routed=None,
        rippable=None,
        rip_penalty: int = 0,
        history=None,
        neck_owners=None,
        neck_region: Optional[Set[int]] = None,
        neck_routed=None,
        msg: str = "",
    ) -> Optional[List[int]]:
        expected = _dijkstra_oracle(
            grid, owners, via_block, 1, sources, goals, horizontal, via_cost, allow_vias, via_reach,
            turn_cost=turn_cost, routable=routable, layer_extra=layer_extra, relief=relief,
            via_goals_only=via_goals_only, routed=routed, rippable=rippable, rip_penalty=rip_penalty,
            history=history, neck_owners=neck_owners, neck_region=neck_region, neck_routed=neck_routed,
        )
        path = astar.route(
            grid, owners, via_block, 1, sources, goals, anchors, horizontal, via_cost, allow_vias,
            via_reach, 200_000, turn_cost=turn_cost, routable=routable, layer_extra=layer_extra,
            relief=relief, via_goals_only=via_goals_only, goal_bounds=goal_bounds,
            routed=routed, rippable=rippable, rip_penalty=rip_penalty, history=history,
            neck_owners=neck_owners, neck_region=neck_region, neck_routed=neck_routed,
        )
        if expected is None:
            self.assertIsNone(path, msg)
            return None
        self.assertIsNotNone(path, msg)
        actual = _path_cost(
            grid, path, horizontal, via_cost, turn_cost=turn_cost, layer_extra=layer_extra,
            relief=relief, soft_owners=owners if routed is not None else None,
            soft_routed=routed, rip_penalty=rip_penalty, net=1, history=history,
            neck_owners=neck_owners, neck_region=neck_region, neck_routed=neck_routed,
        )
        self.assertEqual(actual, expected, f"{msg}: astar={actual} != dijkstra={expected}")
        return path

    def test_cross_layer_randomized_matches_dijkstra(self):
        rng = random.Random(101)
        for trial in range(25):
            nlayers = rng.choice([2, 3, 4])
            w, h = 24, 18
            grid = Grid(0, 0, PITCH, w, h, nlayers)
            owners = grid.new_owner_map()
            for l_idx in range(nlayers):
                for _ in range(rng.randint(15, 45)):
                    owners[grid.index(l_idx, rng.randrange(w), rng.randrange(h))] = BLOCKED
            horizontal = [rng.choice([True, False]) for _ in range(nlayers)]
            via_cost = rng.choice([0, 2, 10, 25, 60])
            sl = rng.randrange(nlayers)
            gl = (sl + rng.randint(1, nlayers - 1)) % nlayers
            sx, sy = rng.randrange(w), rng.randrange(h)
            gx, gy = rng.randrange(w), rng.randrange(h)
            src = grid.index(sl, sx, sy)
            dst = grid.index(gl, gx, gy)
            owners[src] = 0
            owners[dst] = 0
            self._assert_matches_oracle(
                grid, owners, bytearray(grid.plane), {src}, {dst}, [(gx, gy)],
                horizontal, via_cost, msg=f"cross_trial_{trial}",
            )

    def test_same_layer_against_preferred_zero_and_two_via_regimes(self):
        # Regime 1: short against-preferred run -> 0-via anisotropic path wins.
        grid = Grid(0, 0, PITCH, 20, 40, 2)
        owners = grid.new_owner_map()
        src, dst = grid.index(0, 10, 2), grid.index(0, 10, 20)
        path_short = self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst}, [(10, 20)],
            [True, False], via_cost=25, msg="against_short_0via",
        )
        self.assertTrue(all(c // grid.plane == 0 for c in path_short))

        # Regime 2: long against-preferred run -> 2-via orthogonal-layer shortcut wins!
        grid2 = Grid(0, 0, PITCH, 20, 160, 2)
        owners2 = grid2.new_owner_map()
        src2, dst2 = grid2.index(0, 10, 5), grid2.index(0, 10, 145)
        path_long = self._assert_matches_oracle(
            grid2, owners2, bytearray(grid2.plane), {src2}, {dst2}, [(10, 145)],
            [True, False], via_cost=25, msg="against_long_2via",
        )
        self.assertTrue(any(c // grid2.plane == 1 for c in path_long))

    def test_mixed_layer_goals_different_coordinates(self):
        grid = Grid(0, 0, PITCH, 30, 24, 3)
        owners = grid.new_owner_map()
        src = grid.index(0, 3, 12)
        g0 = grid.index(0, 25, 22)
        g2 = grid.index(2, 22, 4)
        for anchors in ([(25, 22), (22, 4)], []):
            self._assert_matches_oracle(
                grid, owners, bytearray(grid.plane), {src}, {g0, g2}, anchors,
                [True, False, True], via_cost=30, msg=f"mixed_anchors_{bool(anchors)}",
            )

    def test_layer_extra_uniform_and_with_relief(self):
        grid = Grid(0, 0, PITCH, 28, 22, 4)
        owners = grid.new_owner_map()
        src = grid.index(0, 2, 2)
        dst = grid.index(3, 25, 19)
        le = [0, 8, 8, 0]
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst}, [(25, 19)],
            [True, False, True, False], via_cost=20, layer_extra=le, msg="layer_extra_uniform",
        )
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst}, [(25, 19)],
            [True, False, True, False], via_cost=20, layer_extra=le,
            relief=[(6, 6, 20, 16)], msg="layer_extra_relief",
        )

    def test_via_goals_only_goal_bounds_and_no_vias(self):
        grid = Grid(0, 0, PITCH, 28, 22, 3)
        owners = grid.new_owner_map()
        src = grid.index(0, 2, 2)
        dst_l2 = grid.index(2, 22, 18)
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst_l2}, [(22, 18)],
            [True, False, True], via_cost=25, via_goals_only=True, msg="via_goals_only",
        )
        goals = {grid.index(2, x, y) for x in (20, 24) for y in (14, 18)}
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, goals, [(20, 14)],
            [True, False, True], via_cost=25, goal_bounds=(20, 14, 24, 18), msg="goal_bounds",
        )
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst_l2}, [(22, 18)],
            [True, False, True], via_cost=25, allow_vias=False, msg="no_vias_cross",
        )
        dst_l0 = grid.index(0, 22, 18)
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst_l0}, [(22, 18)],
            [True, False, True], via_cost=25, allow_vias=False, msg="no_vias_same",
        )

    def test_soft_history_neck_and_turn_cost(self):
        grid = Grid(0, 0, PITCH, 24, 18, 2)
        owners = grid.new_owner_map()
        neck_owners = grid.new_owner_map()
        routed = array("i", [0]) * grid.size
        history = array("i", [0]) * grid.size
        for y in range(18):
            idx = grid.index(0, 12, y)
            owners[idx] = 2
            routed[idx] = 7
            history[idx] = 30
        neck_region = {grid.index(0, x, y) for x in range(10, 15) for y in range(7, 11)}
        src, dst = grid.index(0, 2, 9), grid.index(1, 21, 9)
        self._assert_matches_oracle(
            grid, owners, bytearray(grid.plane), {src}, {dst}, [(21, 9)],
            [True, False], via_cost=20, turn_cost=2, routed=routed,
            rippable=lambda pid: pid == 7, rip_penalty=400, history=history,
            neck_owners=neck_owners, neck_region=neck_region, msg="soft_history_neck_turn",
        )

    def test_via_lead_uses_2d_distance_not_3d_via_step(self):
        # Cross-layer goal is only 2 cells away in 2D, but via_step is 250 (> lead_cost=50).
        # If near_end used the 3D heuristic, a via would be wrongly allowed at the source.
        grid = Grid(0, 0, PITCH, 16, 16, 2)
        owners = grid.new_owner_map()
        src = grid.index(0, 6, 8)
        dst = grid.index(1, 8, 8)
        path = astar.route(
            grid, owners, bytearray(grid.plane), 1, {src}, {dst}, [(8, 8)],
            [True, False], via_cost=25, allow_vias=True, via_reach=0,
            max_expansions=50_000, turn_cost=0, via_lead=5,
        )
        self.assertIsNotNone(path)
        via_idx = next(i for i in range(len(path) - 1) if path[i] // grid.plane != path[i + 1] // grid.plane)
        _, vx, vy = grid.unpack(path[via_idx])
        dx, dy = abs(vx - 8), abs(vy - 8)
        dist_2d = astar.STRAIGHT * max(dx, dy) + (astar.DIAGONAL - astar.STRAIGHT) * min(dx, dy)
        self.assertGreaterEqual(dist_2d, 5 * astar.STRAIGHT)

    def test_edge_consistency_all_transitions(self):
        grid = Grid(0, 0, PITCH, 14, 10, 3)
        horizontal = [True, False, True]
        via_cost = 25
        via_step = via_cost * astar.STRAIGHT
        le = [0, 8, 0]
        de = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in le]
        rel = [(3, 3, 9, 7)]
        re_ = [e // 4 for e in le]
        rd = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in re_]
        goals = {grid.index(0, 11, 2), grid.index(2, 2, 8)}
        anchors = [(11, 2), (2, 8)]
        hv = _compute_h_values(
            grid, goals, anchors, horizontal, via_cost, True,
            layer_extra=le, relief=rel,
        )
        for g in goals:
            self.assertEqual(hv[g], 0)
        for l_idx in range(grid.layers):
            for cy in range(grid.h):
                for cx in range(grid.w):
                    u = grid.index(l_idx, cx, cy)
                    in_rel = any(x0 <= cx <= x1 and y0 <= cy <= y1 for x0, y0, x1, y1 in rel)
                    lx = re_[l_idx] if in_rel else le[l_idx]
                    dxe = rd[l_idx] if in_rel else de[l_idx]
                    for dx, dy, diag in astar.MOVES:
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < grid.w and 0 <= ny < grid.h:
                            v = grid.index(l_idx, nx, ny)
                            if diag:
                                cost = astar.DIAGONAL + dxe
                            else:
                                along = (dy == 0) if horizontal[l_idx] else (dx == 0)
                                cost = (astar.STRAIGHT if along else astar.AGAINST_STRAIGHT) + lx
                            self.assertLessEqual(hv[u], cost + hv[v], (u, v, hv[u], cost, hv[v]))
                    for other in range(grid.layers):
                        if other != l_idx:
                            v = grid.index(other, cx, cy)
                            self.assertLessEqual(hv[u], via_step + hv[v], (u, v, hv[u], via_step, hv[v]))

    def test_steiner_multilayer_goals_with_pad_subset_anchors_matches_dijkstra(self):
        # Exact audit counterexample: component pads on L0 joined by a routed
        # track on L1, with strict pad-only anchors passed in.
        grid = Grid(0, 0, PITCH, 110, 24, 2)
        owners = grid.new_owner_map()
        horizontal = [True, False]
        goals = {grid.index(0, 10, 10), grid.index(0, 100, 10)}
        goals.update(grid.index(1, x, 10) for x in range(10, 101))
        anchors = [(10, 10), (100, 10)]
        src = grid.index(0, 42, 12)
        path = astar.route(
            grid, owners, bytearray(grid.plane), 1, {src}, goals, anchors,
            horizontal, via_cost=5, allow_vias=True, via_reach=0,
            max_expansions=50_000, turn_cost=0,
        )
        self.assertIsNotNone(path)
        self.assertEqual(
            _path_cost(grid, path, horizontal, via_cost=5, turn_cost=0), 70
        )

        # 50 randomized multi-layer Steiner track + pad queries (len(goals) > 64)
        # with pad-only and offset escape-stub anchors vs exact Dijkstra.
        rng = random.Random(20261227)
        for trial in range(50):
            gw = rng.randint(40, 64)
            gh = rng.randint(24, 36)
            nl = rng.randint(2, 3)
            g2 = Grid(0, 0, PITCH, gw, gh, nl)
            own = g2.new_owner_map()
            horiz = [bool(rng.randint(0, 1)) for _ in range(nl)]
            via_cost = rng.choice([5, 10, 25])
            le = [rng.choice([0, 4, 12]) for _ in range(nl)]
            gl_t = rng.randrange(nl)
            y0 = rng.randint(4, gh - 5)
            x_start = rng.randint(2, 8)
            x_end = rng.randint(gw - 9, gw - 3)
            pad_l = (gl_t + 1) % nl
            g_set = {
                g2.index(pad_l, x_start, y0),
                g2.index(pad_l, x_end, y0),
            }
            for x in range(x_start, x_end + 1):
                g_set.add(g2.index(gl_t, x, y0))
            if rng.randint(0, 1):
                for y in range(max(2, y0 - 6), min(gh - 2, y0 + 7)):
                    g_set.add(g2.index(gl_t, (x_start + x_end) // 2, y))
            # Pad-only subset, or offset escape-stub anchors 4 cells away.
            if trial % 2 == 0:
                trial_anchors = [(x_start, y0), (x_end, y0)]
            else:
                trial_anchors = [(max(0, x_start - 4), y0), (min(gw - 1, x_end + 4), y0)]
            for _ in range(rng.randint(10, 30)):
                ol = rng.randrange(nl)
                ox, oy = rng.randint(0, gw - 1), rng.randint(0, gh - 1)
                idx = g2.index(ol, ox, oy)
                if idx not in g_set:
                    own[idx] = BLOCKED
            sl = rng.randrange(nl)
            for _ in range(20):
                sx, sy = rng.randint(0, gw - 1), rng.randint(0, gh - 1)
                s_idx = g2.index(sl, sx, sy)
                if s_idx not in g_set and own[s_idx] == 0:
                    break
            else:
                continue
            oracle = _dijkstra_oracle(
                g2, own, bytearray(g2.plane), 1, {s_idx}, g_set, horiz,
                via_cost=via_cost, allow_vias=True, via_reach=0, turn_cost=0,
                layer_extra=le,
            )
            got_path = astar.route(
                g2, own, bytearray(g2.plane), 1, {s_idx}, g_set, trial_anchors,
                horiz, via_cost=via_cost, allow_vias=True, via_reach=0,
                max_expansions=100_000, turn_cost=0, layer_extra=le,
            )
            if oracle is None:
                self.assertIsNone(got_path, f"steiner trial {trial}")
            else:
                self.assertIsNotNone(got_path, f"steiner trial {trial}")
                got_cost = _path_cost(
                    g2, got_path, horiz, via_cost=via_cost, turn_cost=0,
                    layer_extra=le,
                )
                self.assertEqual(got_cost, oracle, f"steiner trial {trial}")

    def test_subbox_multilayer_via_consistency_and_dijkstra(self):
        # 100 randomized 3-layer Steiner track (> 16 goals on L') plus
        # shifted-bounds goals on another layer L'' verifying shared global 4x4
        # sub-box partitioning keeps h(g)==0, edge consistency everywhere, and
        # exact Dijkstra optimality at turn_cost=0.
        rng = random.Random(20261228)
        for trial in range(100):
            gw = rng.randint(22, 30)
            gh = rng.randint(14, 20)
            g2 = Grid(0, 0, PITCH, gw, gh, 3)
            own = g2.new_owner_map()
            horiz = [bool(rng.randint(0, 1)) for _ in range(3)]
            via_cost = rng.choice([5, 10, 20, 25])
            via_step = via_cost * astar.STRAIGHT
            le = [rng.choice([0, 4, 8]) for _ in range(3)]
            de = [(e * astar.DIAGONAL + astar.STRAIGHT // 2) // astar.STRAIGHT for e in le]
            l_track = rng.randrange(3)
            l_stub = (l_track + rng.choice([1, 2])) % 3
            g_set: Set[int] = set()
            # > 16 points on l_track spanning a wide horizontal/vertical region.
            y_t = rng.randint(2, gh - 3)
            x0 = rng.randint(1, 3)
            x1 = rng.randint(gw - 6, gw - 2)
            for x in range(x0, x1 + 1):
                g_set.add(g2.index(l_track, x, y_t))
            for y in range(max(1, y_t - 4), min(gh - 1, y_t + 5)):
                g_set.add(g2.index(l_track, (x0 + x1) // 2, y))
            # Shift global bounds with stub/pad points on l_stub.
            sx_stub = rng.randint(0, gw - 1)
            sy_stub = rng.choice([0, gh - 1])
            g_set.add(g2.index(l_stub, sx_stub, sy_stub))
            if rng.randint(0, 1):
                g_set.add(g2.index((l_track + 1) % 3, rng.randint(0, gw - 1), rng.randint(0, gh - 1)))
            self.assertGreater(sum(1 for idx in g_set if idx // g2.plane == l_track), 16)

            hv = _compute_h_values(g2, g_set, (), horiz, via_cost, True, layer_extra=le)
            for g in g_set:
                self.assertEqual(hv[g], 0, f"trial {trial}: h(goal) != 0")
            for l_idx in range(3):
                lx, dxe = le[l_idx], de[l_idx]
                for cy in range(gh):
                    for cx in range(gw):
                        u = g2.index(l_idx, cx, cy)
                        hu = hv[u]
                        for dx, dy, diag in astar.MOVES:
                            nx, ny = cx + dx, cy + dy
                            if 0 <= nx < gw and 0 <= ny < gh:
                                v = g2.index(l_idx, nx, ny)
                                if diag:
                                    cost = astar.DIAGONAL + dxe
                                else:
                                    along = (dy == 0) if horiz[l_idx] else (dx == 0)
                                    cost = (astar.STRAIGHT if along else astar.AGAINST_STRAIGHT) + lx
                                self.assertLessEqual(hu, cost + hv[v], (trial, u, v, hu, cost, hv[v]))
                        for other in range(3):
                            if other != l_idx:
                                v = g2.index(other, cx, cy)
                                self.assertLessEqual(hu, via_step + hv[v], (trial, u, v, hu, via_step, hv[v]))

            # Also compare A* vs exact Dijkstra from a random non-goal source.
            for _ in range(rng.randint(5, 15)):
                ol = rng.randrange(3)
                idx = g2.index(ol, rng.randint(0, gw - 1), rng.randint(0, gh - 1))
                if idx not in g_set:
                    own[idx] = BLOCKED
            for _ in range(20):
                s_idx = g2.index(rng.randrange(3), rng.randint(0, gw - 1), rng.randint(0, gh - 1))
                if s_idx not in g_set and own[s_idx] == 0:
                    break
            else:
                continue
            oracle = _dijkstra_oracle(
                g2, own, bytearray(g2.plane), 1, {s_idx}, g_set, horiz,
                via_cost=via_cost, allow_vias=True, via_reach=0, turn_cost=0,
                layer_extra=le,
            )
            got_path = astar.route(
                g2, own, bytearray(g2.plane), 1, {s_idx}, g_set, (),
                horiz, via_cost=via_cost, allow_vias=True, via_reach=0,
                max_expansions=100_000, turn_cost=0, layer_extra=le,
            )
            if oracle is None:
                self.assertIsNone(got_path, f"subbox dijkstra trial {trial}")
            else:
                self.assertIsNotNone(got_path, f"subbox dijkstra trial {trial}")
                got_cost = _path_cost(
                    g2, got_path, horiz, via_cost=via_cost, turn_cost=0,
                    layer_extra=le,
                )
                self.assertEqual(got_cost, oracle, f"subbox dijkstra trial {trial}")


if __name__ == "__main__":
    unittest.main()
