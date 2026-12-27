#!/usr/bin/env python3
"""Deterministic synthetic benchmark suite for native A* and rip-up routing.

Runs three suites with KICAD_AUTOROUTER_WORK_RATE (default 85000):
  A. astar_multilayer: direct multi-layer A* queries (cross-layer, against-
     preferred 0-via and 2-via, mixed-layer goals, goal_bounds, layer_extra
     with/without relief, via_goals_only).
  B. qfp_congested_escape: 4-layer board with a central 32-pin fine-pitch QFP,
     inner plane layer, crossing bundles, obstacles, and necked owner maps.
  C. enclosed_outlet_negotiation: decoy blocked corridor (_undo_rip), 2-hop
     displacement chain, and adjacent fine-pitch necked escapes.

Usage:
    KICAD_AUTOROUTER_WORK_RATE=85000 /usr/bin/python3 scripts/bench_routing_algorithms.py \
        --json /tmp/kicad-synth-baseline.json
"""
import argparse
import json
import math
import os
import random
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

os.environ.setdefault("KICAD_AUTOROUTER_NO_REGISTER", "1")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins"))

from autorouter.engine.native import astar, router  # noqa: E402
from autorouter.engine.native.grid import BLOCKED, Grid  # noqa: E402
from autorouter.engine.native.problem import (  # noqa: E402
    Cluster,
    Connection,
    LayerInfo,
    NativeOptions,
    NetInfo,
    NetRules,
    RoutingProblem,
)

PITCH = 100_000  # 0.1 mm


def _reset_counters() -> None:
    astar.TOTALS.clear()
    astar.TOTALS.update({"searches": 0, "expansions": 0, "capped": 0, "seconds": 0.0})
    astar.WORK[0] = 0
    astar.WORK[1] = False


def path_cost(
    grid: Grid,
    path: Sequence[int],
    horizontal: Sequence[bool],
    via_cost: int,
    turn_cost: int = 2,
    layer_extra: Optional[Sequence[int]] = None,
    relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    relief_share: int = 4,
) -> int:
    """Compute exact search cost of a cell path under _route's move rules."""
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
    total = 0
    prev_move = -1
    for i in range(len(path) - 1):
        a = path[i]
        b = path[i + 1]
        la, ra = divmod(a, plane)
        lb, rb = divmod(b, plane)
        if la != lb:
            total += via_step
            prev_move = 8
            continue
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
        total += step
        prev_move = m
    return total


def _add_wall_with_gaps(
    grid: Grid,
    owners,
    layer: int,
    x: int,
    y0: int,
    y1: int,
    gaps: Sequence[Tuple[int, int]],
) -> None:
    gap_set: Set[int] = set()
    for gy0, gy1 in gaps:
        gap_set.update(range(gy0, gy1 + 1))
    cells = [grid.index(layer, x, y) for y in range(y0, y1 + 1) if y not in gap_set]
    grid.mark(owners, cells, BLOCKED)


def _add_hwall_with_gaps(
    grid: Grid,
    owners,
    layer: int,
    y: int,
    x0: int,
    x1: int,
    gaps: Sequence[Tuple[int, int]],
) -> None:
    gap_set: Set[int] = set()
    for gx0, gx1 in gaps:
        gap_set.update(range(gx0, gx1 + 1))
    cells = [grid.index(layer, x, y) for x in range(x0, x1 + 1) if x not in gap_set]
    grid.mark(owners, cells, BLOCKED)


def suite_astar_multilayer() -> Dict[str, object]:
    """Suite A: 48 deterministic multi-layer A* queries."""
    _reset_counters()
    rng = random.Random(42)
    w, h, nlayers = 220, 180, 4
    grid = Grid(0, 0, PITCH, w, h, nlayers)
    owners = grid.new_owner_map()
    via_block = bytearray(grid.plane)
    horizontal = [True, False, True, False]

    # Deterministic obstacle walls with narrow gaps on each layer.
    for layer in range(nlayers):
        for wx in (55, 110, 165):
            g1 = rng.randint(15, 65)
            g2 = rng.randint(105, 155)
            _add_wall_with_gaps(grid, owners, layer, wx, 5, h - 6, [(g1, g1 + 6), (g2, g2 + 6)])
        for wy in (45, 90, 135):
            g1 = rng.randint(15, 80)
            g2 = rng.randint(120, 195)
            _add_hwall_with_gaps(grid, owners, layer, wy, 5, w - 6, [(g1, g1 + 8), (g2, g2 + 8)])

    # Ensure endpoints are unblocked on all layers.
    def clear_disc(cx: int, cy: int, r: int = 3) -> None:
        cells = []
        for layer in range(nlayers):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if grid.inside(cx + dx, cy + dy):
                        cells.append(grid.index(layer, cx + dx, cy + dy))
        grid.mark(owners, cells, 0)

    queries: List[Tuple[str, dict]] = []

    # 1. Cross-layer point-to-point (18 queries: 6 pairs x 3 cross-layer combos, 2 via costs).
    pairs = [
        ((15, 20), (195, 155)),
        ((20, 150), (190, 25)),
        ((30, 80), (180, 100)),
        ((40, 25), (140, 160)),
        ((70, 15), (175, 145)),
        ((25, 120), (200, 60)),
    ]
    for i, ((sx, sy), (gx, gy)) in enumerate(pairs):
        clear_disc(sx, sy)
        clear_disc(gx, gy)
        sl, gl = [(0, 3), (0, 2), (1, 3)][i % 3]
        for vc in (25, 40):
            queries.append((
                f"cross_L{sl}_L{gl}_vc{vc}_{i}",
                dict(
                    sources={grid.index(sl, sx, sy)},
                    goals={grid.index(gl, gx, gy)},
                    anchors=[(gx, gy)],
                    via_cost=vc,
                    turn_cost=2,
                    layer_extra=None,
                    relief=None,
                    goal_bounds=None,
                    via_goals_only=False,
                ),
            ))
    # 6 additional long cross-layer L0 -> L3 queries with via_cost=60
    for i, ((sx, sy), (gx, gy)) in enumerate(pairs):
        queries.append((
            f"cross_L0_L3_vc60_{i}",
            dict(
                sources={grid.index(0, sx, sy)},
                goals={grid.index(3, gx, gy)},
                anchors=[(gx, gy)],
                via_cost=60,
                turn_cost=2,
                layer_extra=None,
                relief=None,
                goal_bounds=None,
                via_goals_only=False,
            ),
        ))

    # 2. Same-layer against-preferred (10 queries: short 0-via vs long 2-via regimes).
    against_cases = [
        (0, (100, 20), (100, 50), 25),
        (0, (100, 20), (100, 110), 25),
        (0, (100, 20), (100, 165), 25),
        (0, (100, 20), (100, 165), 40),
        (0, (145, 15), (145, 160), 25),
        (1, (20, 75), (80, 75), 25),
        (1, (20, 75), (195, 75), 25),
        (1, (20, 75), (195, 75), 40),
        (2, (75, 15), (75, 160), 25),
        (3, (15, 115), (200, 115), 25),
    ]
    for i, (lay, (sx, sy), (gx, gy), vc) in enumerate(against_cases):
        clear_disc(sx, sy)
        clear_disc(gx, gy)
        queries.append((
            f"against_L{lay}_vc{vc}_{i}",
            dict(
                sources={grid.index(lay, sx, sy)},
                goals={grid.index(lay, gx, gy)},
                anchors=[(gx, gy)],
                via_cost=vc,
                turn_cost=2,
                layer_extra=None,
                relief=None,
                goal_bounds=None,
                via_goals_only=False,
            ),
        ))

    # 3. Mixed-layer multi-goal queries (6 queries: different (x, y) per layer).
    mixed_specs = [
        ((20, 25), [(0, 140, 140), (2, 185, 40)], 25),
        ((15, 155), [(0, 190, 150), (3, 120, 35)], 40),
        ((35, 65), [(1, 170, 125), (2, 130, 25)], 25),
        ((190, 25), [(0, 30, 150), (1, 80, 40), (3, 25, 30)], 25),
        ((15, 95), [(0, 185, 95), (2, 150, 160)], 40),
        ((120, 165), [(1, 40, 30), (3, 195, 20)], 25),
    ]
    for i, ((sx, sy), gspec, vc) in enumerate(mixed_specs):
        clear_disc(sx, sy)
        for _, gx, gy in gspec:
            clear_disc(gx, gy)
        goals = {grid.index(gl, gx, gy) for gl, gx, gy in gspec}
        anchors = [(gx, gy) for _, gx, gy in gspec]
        queries.append((
            f"mixed_vc{vc}_{i}",
            dict(
                sources={grid.index(i % nlayers, sx, sy)},
                goals=goals,
                anchors=anchors,
                via_cost=vc,
                turn_cost=2,
                layer_extra=None,
                relief=None,
                goal_bounds=None,
                via_goals_only=False,
            ),
        ))

    # 4. goal_bounds queries (4 queries).
    bounds_specs = [
        (0, (15, 20), 2, (175, 130, 195, 150), 25),
        (0, (25, 155), 3, (165, 20, 185, 35), 40),
        (1, (195, 30), 2, (20, 130, 40, 155), 25),
        (0, (100, 15), 0, (90, 145, 115, 165), 25),
    ]
    for i, (sl, (sx, sy), gl, box, vc) in enumerate(bounds_specs):
        clear_disc(sx, sy)
        x0, y0, x1, y1 = box
        goals = set()
        for gy in range(y0, y1 + 1, 5):
            for gx in range(x0, x1 + 1, 5):
                clear_disc(gx, gy, r=1)
                goals.add(grid.index(gl, gx, gy))
        queries.append((
            f"bounds_L{sl}_L{gl}_vc{vc}_{i}",
            dict(
                sources={grid.index(sl, sx, sy)},
                goals=goals,
                anchors=[(x0, y0)],
                via_cost=vc,
                turn_cost=2,
                layer_extra=None,
                relief=None,
                goal_bounds=box,
                via_goals_only=False,
            ),
        ))

    # 5. layer_extra with and without relief (6 queries).
    extra_specs = [
        (0, (20, 20), 3, (190, 155), [0, 8, 8, 0], None, 25),
        (0, (20, 150), 2, (195, 25), [0, 8, 8, 0], None, 25),
        (1, (25, 30), 1, (185, 145), [0, 8, 8, 0], None, 40),
        (0, (20, 20), 3, (190, 155), [0, 8, 8, 0], [(40, 40, 160, 120)], 25),
        (0, (20, 150), 2, (195, 25), [0, 8, 8, 0], [(60, 20, 150, 150)], 25),
        (1, (25, 30), 1, (185, 145), [0, 8, 8, 0], [(20, 20, 190, 160)], 40),
    ]
    for i, (sl, (sx, sy), gl, (gx, gy), le, rel, vc) in enumerate(extra_specs):
        clear_disc(sx, sy)
        clear_disc(gx, gy)
        queries.append((
            f"layer_extra_{'rel' if rel else 'uni'}_{i}",
            dict(
                sources={grid.index(sl, sx, sy)},
                goals={grid.index(gl, gx, gy)},
                anchors=[(gx, gy)],
                via_cost=vc,
                turn_cost=2,
                layer_extra=le,
                relief=rel,
                goal_bounds=None,
                via_goals_only=False,
            ),
        ))

    # 6. via_goals_only fanout queries (4 queries).
    vgo_specs = [
        (0, (20, 20), 1, (140, 120), 25),
        (0, (20, 150), 2, (165, 35), 25),
        (3, (190, 150), 1, (55, 45), 40),
        (0, (100, 20), 1, (100, 150), 25),
    ]
    for i, (sl, (sx, sy), gl, (gx, gy), vc) in enumerate(vgo_specs):
        clear_disc(sx, sy)
        clear_disc(gx, gy)
        queries.append((
            f"via_goals_only_L{sl}_L{gl}_{i}",
            dict(
                sources={grid.index(sl, sx, sy)},
                goals={grid.index(gl, gx, gy)},
                anchors=[(gx, gy)],
                via_cost=vc,
                turn_cost=2,
                layer_extra=None,
                relief=None,
                goal_bounds=None,
                via_goals_only=True,
            ),
        ))

    assert len(queries) == 48, len(queries)

    found = 0
    total_cost = 0
    total_exp = 0
    per_group: Dict[str, List[int]] = {}
    t0 = time.perf_counter()
    for name, q in queries:
        path = astar.route(
            grid,
            owners,
            via_block,
            1,
            q["sources"],
            q["goals"],
            q["anchors"],
            horizontal,
            q["via_cost"],
            True,
            1,
            400_000,
            turn_cost=q["turn_cost"],
            layer_extra=q["layer_extra"],
            relief=q["relief"],
            goal_bounds=q["goal_bounds"],
            via_goals_only=q["via_goals_only"],
        )
        exp = astar.LAST["expansions"]
        total_exp += exp
        grp = name.split("_")[0]
        bucket = per_group.setdefault(grp, [0, 0, 0])
        bucket[1] += exp
        if path is not None:
            found += 1
            c = path_cost(
                grid,
                path,
                horizontal,
                q["via_cost"],
                turn_cost=q["turn_cost"],
                layer_extra=q["layer_extra"],
                relief=q["relief"],
            )
            total_cost += c
            bucket[0] += 1
            bucket[2] += c
    elapsed = time.perf_counter() - t0
    return {
        "queries": len(queries),
        "found": found,
        "total_cost": total_cost,
        "expansions": total_exp,
        "wall_seconds": round(elapsed, 4),
        "expansions_per_sec": round(total_exp / elapsed, 1) if elapsed > 0 else 0.0,
        "groups": {k: {"found": v[0], "expansions": v[1], "cost": v[2]} for k, v in sorted(per_group.items())},
    }


def _route_wirelength_mm(paths) -> float:
    total_nm = 0.0
    for rp in paths:
        for seg in rp.segments:
            total_nm += math.hypot(seg[3] - seg[1], seg[4] - seg[2])
    return round(total_nm / 1e6, 2)


def _check_no_illegal_overlap(problem: RoutingProblem, result) -> int:
    """Verify no two routed nets claim the same cell without BLOCKED marker."""
    grid = problem.grid
    seen: Dict[tuple, Dict[int, int]] = {}
    overlaps = 0
    for rp in result.paths:
        net = problem.nets[rp.net]
        key = (rp.width, net.rules.clearance)
        used = seen.setdefault(key, {})
        for seg in rp.segments:
            cells = grid.segment_cells(seg[0], seg[1], seg[2], seg[3], seg[4], 1)
            for c in cells:
                prev = used.get(c)
                if prev is not None and prev != rp.net:
                    overlaps += 1
                else:
                    used[c] = rp.net
    return overlaps


def suite_qfp_congested_escape() -> Dict[str, object]:
    """Suite B: 4-layer 32-pin fine-pitch QFP with inner plane and crossing bundles."""
    _reset_counters()
    w, h, nlayers = 180, 180, 4
    grid = Grid(0, 0, PITCH, w, h, nlayers)
    rules = NetRules(width=200_000, clearance=150_000, via_diameter=500_000, via_drill=250_000)
    neck_w = 100_000
    neck_key = (neck_w, rules.clearance)
    owners_main = grid.new_owner_map()
    owners_neck = grid.new_owner_map()
    infos = [
        LayerInfo(0, 0, "F.Cu", True, True, 0),
        LayerInfo(1, 1, "In1.GND", False, True, 99),
        LayerInfo(2, 2, "In2.Sig", False, True, 0),
        LayerInfo(3, 3, "B.Cu", True, True, 0),
    ]
    opts = NativeOptions(
        pitch_mm=0.1,
        via_cost=25,
        plane_layer_cost=8,
        rip_up=True,
        rip_rounds=8,
        rip_limit=5,
        retry_failed=True,
        neck_length_mm=1.5,
        max_expansions=200_000,
    )
    problem = RoutingProblem(
        grid,
        infos,
        {rules.key: owners_main, neck_key: owners_neck},
        bytearray(grid.plane),
        {},
        [],
        opts,
    )

    # Central QFP body keepout (on F.Cu inside pin ring) and small board obstacles.
    body = [grid.index(0, x, y) for y in range(74, 107) for x in range(74, 107)]
    grid.mark(owners_main, body, BLOCKED)
    grid.mark(owners_neck, body, BLOCKED)
    obstacles = [
        (0, 40, 40, 46, 58),
        (0, 134, 122, 140, 140),
        (2, 52, 120, 60, 132),
        (2, 122, 46, 130, 58),
        (3, 86, 30, 94, 42),
        (3, 86, 138, 94, 150),
    ]
    for lay, x0, y0, x1, y1 in obstacles:
        blk = [grid.index(lay, x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]
        grid.mark(owners_main, blk, BLOCKED)
        grid.mark(owners_neck, blk, BLOCKED)

    # 32 QFP pins: 8 pins per side at 5-cell pitch around (90, 90).
    # Connect across crossing bundles to perimeter connectors.
    qfp_pins: List[Tuple[int, int, str]] = []
    offs = [72 + i * 5 for i in range(8)]  # 72..107
    for x in offs:
        qfp_pins.append((x, 68, "N"))
    for y in offs:
        qfp_pins.append((112, y, "E"))
    for x in reversed(offs):
        qfp_pins.append((x, 112, "S"))
    for y in reversed(offs):
        qfp_pins.append((68, y, "W"))

    # Deliberately rotated/crossing destinations on opposite/adjacent edges.
    targets: List[Tuple[int, int, int]] = []
    for i in range(8):
        targets.append((165, 22 + i * 16, 0 if i % 2 == 0 else 3))
    for i in range(8):
        targets.append((25 + i * 18, 165, 3 if i % 2 == 0 else 2))
    for i in range(8):
        targets.append((15, 158 - i * 16, 0 if i % 2 == 0 else 2))
    for i in range(8):
        targets.append((155 - i * 18, 15, 2 if i % 2 == 0 else 3))

    for idx, ((qx, qy, _side), (tx, ty, tl)) in enumerate(zip(qfp_pins, targets), start=1):
        net = NetInfo(idx, f"QFP_{idx:02d}", rules)
        qc = grid.index(0, qx, qy)
        tc = grid.index(tl, tx, ty)
        cl_q = Cluster(cells={qc}, anchors=[(qx, qy)], refs={"U1"}, tight=True)
        cl_t = Cluster(cells={tc}, anchors=[(tx, ty)], refs={f"J{idx % 4 + 1}"}, tight=False)
        net.clusters = [cl_q, cl_t]
        grid.mark(owners_main, [qc, tc], idx)
        grid.mark(owners_neck, [qc, tc], idx)
        problem.nets[idx] = net
        est = abs(qx - tx) + abs(qy - ty)
        problem.connections.append(Connection(idx, 0, 1, est, priority=0, width=rules.width, neck=neck_w))

    t0 = time.perf_counter()
    rt = router.Router(problem)
    res = rt.run()
    elapsed = time.perf_counter() - t0
    overlaps = _check_no_illegal_overlap(problem, res)
    return {
        "total": len(problem.connections),
        "routed": res.routed,
        "failed": len(res.failed),
        "expansions": astar.WORK[0],
        "searches": astar.TOTALS["searches"],
        "ripped": res.ripped,
        "undone": rt.undone,
        "vias": sum(len(rp.vias) for rp in res.paths),
        "wirelength_mm": _route_wirelength_mm(res.paths),
        "illegal_overlaps": overlaps,
        "wall_seconds": round(elapsed, 4),
    }


def _add_pre_routed(rt: router.Router, code: int, cells: Sequence[int], priority: int = 1, neck: int = 0) -> None:
    problem = rt.p
    grid = problem.grid
    rules = problem.nets[code].rules
    conn = Connection(code, 0, 1, len(cells), priority=priority, width=rules.width, neck=neck)
    rt._commit(conn, list(cells), None)


def suite_enclosed_outlet_negotiation() -> Dict[str, object]:
    """Suite C: decoy blocked corridor, 2-hop displacement chain, and necked pin escape."""
    _reset_counters()
    total = routed = failed = ripped = undone = vias = 0
    wl = 0.0
    cases: Dict[str, dict] = {}
    t0 = time.perf_counter()

    # Case 1: Boxed-in pin B with two soft-rip corridors on 1 layer:
    # - Short decoy corridor (y=20) crosses A1 and A2, which are both pinned in
    #   narrow fixed channels so ripping [A1, A2] cannot reroute both (-> _undo_rip!).
    # - Slightly longer corridor (y=12) crosses A3 alone, which CAN detour around.
    grid1 = Grid(0, 0, PITCH, 70, 42, 1)
    rules1 = NetRules(width=100_000, clearance=100_000, via_diameter=400_000, via_drill=200_000)
    own1 = grid1.new_owner_map()
    infos1 = [LayerInfo(0, 0, "F.Cu", True, True, 0)]
    opts1 = NativeOptions(pitch_mm=0.1, allow_vias=False, rip_up=True, rip_rounds=6, rip_limit=3,
                          retry_failed=True, flat_first=False, max_expansions=50_000)
    p1 = RoutingProblem(grid1, infos1, {rules1.key: own1}, bytearray(grid1.plane), {}, [], opts1)

    def add_2pin(p, code, a, b, layer=0, priority=1, neck=0):
        g = p.grid
        r = next(iter(p.nets.values())).rules if p.nets else rules1
        net = NetInfo(code, f"N{code}", r)
        for cx, cy in (a, b):
            idx = g.index(layer, cx, cy)
            net.clusters.append(Cluster(cells={idx}, anchors=[(cx, cy)], tight=(neck > 0)))
            for m in p.owners.values():
                g.mark(m, [idx], code)
        p.nets[code] = net
        return Connection(code, 0, 1, abs(a[0] - b[0]) + abs(a[1] - b[1]),
                          priority=priority, width=r.width, neck=neck)

    # Vertical barrier at x=35 separating left (B start) from right (B end):
    # only open through y=12..14 (A3 corridor) and y=20 (decoy corridor).
    for y in range(0, 42):
        if y in (12, 13, 14, 20):
            continue
        grid1.mark(own1, [grid1.index(0, 35, y)], BLOCKED)
    # Horizontal barrier at y=16 separating A1/A2 below from A3 above, except far left/right.
    for x in range(18, 53):
        grid1.mark(own1, [grid1.index(0, x, 16)], BLOCKED)
    # Horizontal barrier at y=24 closing bottom of A1/A2 region so they cannot loop under.
    for x in range(18, 53):
        grid1.mark(own1, [grid1.index(0, x, 24)], BLOCKED)
    # Box left/right ends of y=17..23? Leave y=20 open at x=20..50 for B, while
    # A1 sits at x=31 and A2 sits at x=39 between y=17 and y=23 (their only vertical
    # path through y=17..23 is straight along x=31 / x=39 — blocked by B once B takes y=20!).
    for x in (29, 33, 37, 41):
        for y in (17, 18, 19, 21, 22, 23):
            grid1.mark(own1, [grid1.index(0, x, y)], BLOCKED)

    c_a1 = add_2pin(p1, 1, (31, 17), (31, 23))
    c_a2 = add_2pin(p1, 2, (39, 17), (39, 23))
    c_a3 = add_2pin(p1, 3, (35, 9), (35, 15))
    c_b = add_2pin(p1, 4, (12, 20), (58, 20), priority=0)
    p1.connections = [c_b]
    rt1 = router.Router(p1)
    _add_pre_routed(rt1, 1, [grid1.index(0, 31, y) for y in range(17, 24)])
    _add_pre_routed(rt1, 2, [grid1.index(0, 39, y) for y in range(17, 24)])
    _add_pre_routed(rt1, 3, [grid1.index(0, 35, y) for y in range(9, 16)])
    r1 = rt1.run()
    # Count net 1..4 connectivity (existing 3 + target 1).
    joined1 = sum(1 for c in (c_a1, c_a2, c_a3, c_b) if rt1._find(c.net, c.a) == rt1._find(c.net, c.b))
    cases["decoy_undo_corridor"] = {"routed": joined1, "total": 4, "ripped": r1.ripped, "undone": rt1.undone}
    total += 4
    routed += joined1
    failed += 4 - joined1
    ripped += r1.ripped
    undone += rt1.undone
    vias += sum(len(rp.vias) for rp in r1.paths)
    wl += _route_wirelength_mm(r1.paths)

    # Case 2: 2-hop displacement chain on 1 layer:
    # B (priority 0) must displace A (y=26) through the narrow gap at x=35 (y=25..29);
    # A can only reroute upward by displacing C (y=19) into open room at y<16.
    grid2 = Grid(0, 0, PITCH, 70, 50, 1)
    rules2 = NetRules(width=100_000, clearance=100_000, via_diameter=400_000, via_drill=200_000)
    own2 = grid2.new_owner_map()
    infos2 = [LayerInfo(0, 0, "F.Cu", True, True, 0)]
    opts2 = NativeOptions(pitch_mm=0.1, allow_vias=False, rip_up=True, rip_rounds=8, rip_limit=5,
                          retry_failed=True, flat_first=False, max_expansions=50_000)
    p2 = RoutingProblem(grid2, infos2, {rules2.key: own2}, bytearray(grid2.plane), {}, [], opts2)
    for y in range(0, 50):
        if y <= 14 or 19 <= y <= 21 or 25 <= y <= 29:
            continue
        grid2.mark(own2, [grid2.index(0, 35, y)], BLOCKED)
    c2_a = add_2pin(p2, 1, (20, 26), (50, 26))
    c2_c = add_2pin(p2, 2, (20, 20), (50, 20))
    c2_b = add_2pin(p2, 3, (12, 27), (58, 27), priority=0)
    # Force B to use the y=25..29 gap (block B from y<24 on the left/right? Wait: keep A/C only
    # separated by walls at x=35 so straight through B crosses A directly!).
    for x in range(15, 56):
        grid2.mark(own2, [grid2.index(0, x, 31)], BLOCKED)
    p2.connections = [c2_b]
    rt2 = router.Router(p2)
    _add_pre_routed(rt2, 1, [grid2.index(0, x, 26) for x in range(20, 51)])
    _add_pre_routed(rt2, 2, [grid2.index(0, x, 20) for x in range(20, 51)])
    r2 = rt2.run()
    joined2 = sum(1 for c in (c2_a, c2_c, c2_b) if rt2._find(c.net, c.a) == rt2._find(c.net, c.b))
    cases["two_hop_chain"] = {"routed": joined2, "total": 3, "ripped": r2.ripped, "undone": rt2.undone}
    total += 3
    routed += joined2
    failed += 3 - joined2
    ripped += r2.ripped
    undone += rt2.undone
    vias += sum(len(rp.vias) for rp in r2.paths)
    wl += _route_wirelength_mm(r2.paths)

    # Case 3: Adjacent fine-pitch necked escapes.
    # A (protected group, already routed) sits parallel to B's necked exit.
    # B's full-width clearance overlaps A in owners_main, but owners_neck is free!
    # Remote blocker D crosses B outside neck_region and IS rippable.
    grid3 = Grid(0, 0, PITCH, 80, 40, 1)
    rules3 = NetRules(width=200_000, clearance=150_000, via_diameter=500_000, via_drill=250_000)
    neck3 = 100_000
    own3_main = grid3.new_owner_map()
    own3_neck = grid3.new_owner_map()
    infos3 = [LayerInfo(0, 0, "F.Cu", True, True, 0)]
    opts3 = NativeOptions(pitch_mm=0.1, allow_vias=False, rip_up=True, rip_rounds=6, rip_limit=3,
                          retry_failed=True, flat_first=False, neck_length_mm=1.5,
                          protect_groups=True, max_expansions=50_000)
    p3 = RoutingProblem(grid3, infos3, {rules3.key: own3_main, (neck3, rules3.clearance): own3_neck},
                        bytearray(grid3.plane), {}, [], opts3)
    # Net 1 (A): protected pair net running along y=16 from x=10..40 (blocks B at full width along y=19).
    n_a = NetInfo(1, "PAIR_P", rules3, group="pairs", rank=0)
    n_a.clusters = [Cluster(cells={grid3.index(0, 10, 16)}, anchors=[(10, 16)], tight=True),
                    Cluster(cells={grid3.index(0, 40, 16)}, anchors=[(40, 16)])]
    grid3.mark(own3_main, [grid3.index(0, 10, 16), grid3.index(0, 40, 16)], 1)
    grid3.mark(own3_neck, [grid3.index(0, 10, 16), grid3.index(0, 40, 16)], 1)
    p3.nets[1] = n_a
    # Net 2 (B): signal net escaping from (10, 19) to (70, 19), narrow neck near (10, 19).
    n_b = NetInfo(2, "SIG_B", rules3, group="signal", rank=2)
    n_b.clusters = [Cluster(cells={grid3.index(0, 10, 19)}, anchors=[(10, 19)], tight=True),
                    Cluster(cells={grid3.index(0, 70, 19)}, anchors=[(70, 19)])]
    grid3.mark(own3_main, [grid3.index(0, 10, 19), grid3.index(0, 70, 19)], 2)
    grid3.mark(own3_neck, [grid3.index(0, 10, 19), grid3.index(0, 70, 19)], 2)
    p3.nets[2] = n_b
    # Net 3 (D): remote rippable blocker at x=50 spanning y=10..30 (across B outside neck region).
    n_d = NetInfo(3, "SIG_D", rules3, group="signal", rank=2)
    n_d.clusters = [Cluster(cells={grid3.index(0, 50, 10)}, anchors=[(50, 10)]),
                    Cluster(cells={grid3.index(0, 50, 30)}, anchors=[(50, 30)])]
    grid3.mark(own3_main, [grid3.index(0, 50, 10), grid3.index(0, 50, 30)], 3)
    grid3.mark(own3_neck, [grid3.index(0, 50, 10), grid3.index(0, 50, 30)], 3)
    p3.nets[3] = n_d
    # Wall off B's outlet at y=22 and behind x=8 so B must exit beside A inside neck_region.
    for x in range(8, 22):
        grid3.mark(own3_main, [grid3.index(0, x, 22)], BLOCKED)
        grid3.mark(own3_neck, [grid3.index(0, x, 22)], BLOCKED)
    for y in range(15, 23):
        grid3.mark(own3_main, [grid3.index(0, 8, y)], BLOCKED)
        grid3.mark(own3_neck, [grid3.index(0, 8, y)], BLOCKED)
    # Wall off x=50 top and bottom except y=17..21 so B MUST cross D at x=50.
    for y in range(0, 40):
        if 17 <= y <= 21:
            continue
        grid3.mark(own3_main, [grid3.index(0, 50, y)], BLOCKED)
        grid3.mark(own3_neck, [grid3.index(0, 50, y)], BLOCKED)

    c3_a = Connection(1, 0, 1, 30, priority=0, width=rules3.width, neck=neck3, rank=0)
    c3_b = Connection(2, 0, 1, 60, priority=0, width=rules3.width, neck=neck3, rank=2)
    c3_d = Connection(3, 0, 1, 20, priority=1, width=rules3.width, rank=2)
    p3.connections = [c3_b]
    rt3 = router.Router(p3)
    rt3._commit(c3_a, [grid3.index(0, x, 16) for x in range(10, 41)], None)
    rt3._commit(c3_d, [grid3.index(0, 50, y) for y in range(10, 31)], None)
    # Restore B's own pad cells on own3_neck in case A's full-width claim overlapped only main.
    grid3.mark(own3_neck, [grid3.index(0, 10, 19)], 2)
    r3 = rt3.run()
    joined3 = sum(1 for c in (c3_a, c3_b, c3_d) if rt3._find(c.net, c.a) == rt3._find(c.net, c.b))
    cases["necked_adjacent_escape"] = {"routed": joined3, "total": 3, "ripped": r3.ripped, "undone": rt3.undone}
    total += 3
    routed += joined3
    failed += 3 - joined3
    ripped += r3.ripped
    undone += rt3.undone
    vias += sum(len(rp.vias) for rp in r3.paths)
    wl += _route_wirelength_mm(r3.paths)

    elapsed = time.perf_counter() - t0
    return {
        "total": total,
        "routed": routed,
        "failed": failed,
        "expansions": astar.WORK[0],
        "searches": astar.TOTALS["searches"],
        "ripped": ripped,
        "undone": undone,
        "vias": vias,
        "wirelength_mm": round(wl, 2),
        "wall_seconds": round(elapsed, 4),
        "cases": cases,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", type=Path, default=None, help="Write metrics JSON to this path")
    args = ap.parse_args()
    os.environ.setdefault("KICAD_AUTOROUTER_WORK_RATE", "85000")
    report = {
        "work_rate": astar.WORK_RATE or None,
        "astar_multilayer": suite_astar_multilayer(),
        "qfp_congested_escape": suite_qfp_congested_escape(),
        "enclosed_outlet_negotiation": suite_enclosed_outlet_negotiation(),
    }
    text = json.dumps(report, indent=2)
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
