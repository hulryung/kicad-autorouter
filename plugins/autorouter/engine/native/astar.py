"""One connection: A* from every cell of the source cluster to any cell of
the target cluster, across routable layers with vias.

Costs are integers: 10 per straight cell along the layer's preferred
direction, 15 against it, 18 per diagonal,
plus a small turn penalty and the via cost. The heuristic is octile distance
to the nearest target anchor, so it stays admissible for in-layer moves.
"""
import heapq
import os
import time as _time
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .grid import BLOCKED, BODY_LANE, Grid

# Costs per move. Against the layer's preferred direction a straight move costs
# 1.5x; a diagonal is half along, half against, so it costs the mean of the
# two straight costs times sqrt(2): 14 * 1.25 = 17.5 -> 18. That keeps a
# straight run against the preferred direction (15 per cell) cheaper than a
# zig-zag of diagonals (18 per cell), while a true 45-degree move is still
# cheaper than an L (18 vs 25).
STRAIGHT, DIAGONAL, AGAINST_STRAIGHT = 10, 18, 15
LANE_PENALTY = 60                               # per cell inside another pad's outlet lane (6 straight cells)
BODY_PENALTY = 10                               # per cell under an IC body on its own layer: that run counts double
LAST = {"expansions": 0, "capped": False}       # what the last search did (debugging)
TOTALS = {"searches": 0, "expansions": 0, "capped": 0, "seconds": 0.0}   # over the process (profiling)
# Search work over the process: expansions plus a share per search, and whether
# a search is under way (its expansions so far are in LAST)
WORK = [0, False]
SEARCH_WORK = 50
# A search still going after PROBE_AT expansions checks whether its goal end
# is walled in (a pin whose outlet other copper took): a flood back from the
# goals of at most PROBE_CELLS cells. A walled-in goal then fails at once
# instead of after the whole board is searched up to the cap.
PROBE_AT = 20_000
PROBE_CELLS = 20_000
WORK_RATE = float(os.environ.get("KICAD_AUTOROUTER_WORK_RATE") or 0)


def clock() -> float:
    """Seconds for the time limits: a monotonic clock, or, with
    KICAD_AUTOROUTER_WORK_RATE set (expansions per second), the search work
    done so far at that rate. Benchmarks use it: the same input then gives the
    same result on a busy, sleeping or slower machine."""
    if WORK_RATE > 0:
        return (WORK[0] + (LAST["expansions"] if WORK[1] else 0)) / WORK_RATE
    return _time.perf_counter()

# (dx, dy, is_diagonal)
MOVES = ((1, 0, False), (-1, 0, False), (0, 1, False), (0, -1, False),
         (1, 1, True), (1, -1, True), (-1, 1, True), (-1, -1, True))


def route(*args, **kwargs) -> Optional[List[int]]:
    """_route, counting its work for clock()."""
    spacing = kwargs.pop("min_via_spacing", 0)
    if spacing > 0:
        return _spaced_route(args, kwargs, spacing)
    LAST.update(expansions=0, capped=False, outcome="search_exhausted", via_spacing_retries=0)
    WORK[1] = True
    try:
        return _route(*args, **kwargs)
    finally:
        WORK[0] += LAST["expansions"] + SEARCH_WORK
        WORK[1] = False


def _spaced_route(args, kwargs, spacing):
    """Retry a path whose own new holes violate the drill spacing.

    The ordinary via mask covers existing holes. It cannot cover holes that
    are still part of the current search. Reserve the first conflicting via's
    surroundings before retrying, keeping that site's own cell available.
    The retries share the original expansion budget and cancellation callback.
    """
    positional = list(args)
    named = dict(kwargs)
    grid = positional[0] if positional else named["grid"]
    original = positional[2] if len(positional) > 2 else named["via_block"]
    cap = positional[11] if len(positional) > 11 else named["max_expansions"]
    cancelled = positional[13] if len(positional) > 13 else named.get("cancelled")
    used = 0
    blocked = None
    for attempt in range(8):
        if cancelled and cancelled():
            LAST.update(
                expansions=used,
                capped=False,
                outcome=getattr(cancelled, "reason", "interrupted"),
            )
            return None
        remaining = max(0, cap - used)
        if len(positional) > 11:
            positional[11] = remaining
        else:
            named["max_expansions"] = remaining
        path = route(*positional, **named)
        used += LAST["expansions"]
        if path is None:
            LAST["expansions"] = used
            return None
        via_cells = list(
            dict.fromkeys(
                a % grid.plane
                for a, b in zip(path, path[1:])
                if a // grid.plane != b // grid.plane
            )
        )
        conflict = None
        for index, cell in enumerate(via_cells):
            y, x = divmod(cell, grid.w)
            for other in via_cells[index + 1 :]:
                oy, ox = divmod(other, grid.w)
                if ((x - ox) * grid.pitch) ** 2 + (
                    (y - oy) * grid.pitch
                ) ** 2 < spacing**2:
                    conflict = (cell, x, y)
                    break
            if conflict is not None:
                break
        if conflict is None:
            LAST.update(expansions=used, via_spacing_retries=attempt)
            return path
        if blocked is None:
            blocked = bytearray(original[i] for i in range(grid.plane))
            if len(positional) > 2:
                positional[2] = blocked
            else:
                named["via_block"] = blocked
        cell, x, y = conflict
        for index in grid.disc_cells(0, grid.nm_x(x), grid.nm_y(y), spacing):
            if index != cell:
                blocked[index] = 1
        if used >= cap:
            break
    LAST.update(expansions=used, capped=used >= cap, outcome="via_spacing_rejected")
    return None


def _build_heuristic(
    grid: Grid,
    sources: Sequence[int],
    goals: Set[int],
    raw_anchors: Sequence[Tuple[int, int]],
    horizontal: Sequence[bool],
    via_cost: int,
    allow_vias: bool,
    routable: Sequence[bool],
    layer_extra: Sequence[int],
    relief: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    relief_share: int = 4,
    via_goals_only: bool = False,
    goal_bounds: Optional[Tuple[int, int, int, int]] = None,
):
    """Build exact admissible and consistent 3D anisotropic heuristic closures.

    Returns ``(h_layer_fns, h_2d, goal_layers, can_via)``.
    """
    w, plane, nlayers = grid.w, grid.plane, grid.layers
    via_step = via_cost * STRAIGHT
    eff_via = via_step if via_step > 0 else 0
    can_via = bool(allow_vias and nlayers > 1)
    diag_extra = [(e * DIAGONAL + STRAIGHT // 2) // STRAIGHT for e in layer_extra]
    has_relief = bool(relief and any(layer_extra))
    if has_relief:
        relief_extra = [e // relief_share for e in layer_extra]
        relief_diag = [(e * DIAGONAL + STRAIGHT // 2) // STRAIGHT for e in relief_extra]

    goal_layers = [False] * nlayers
    for g_idx in goals:
        goal_layers[g_idx // plane] = True
    num_goal_layers = sum(1 for flag in goal_layers if flag)

    x_layer: List[int] = []
    y_layer: List[int] = []
    d_layer: List[int] = []
    dx_layer: List[int] = []
    dy_layer: List[int] = []
    for l_idx in range(nlayers):
        min_e = relief_extra[l_idx] if has_relief else layer_extra[l_idx]
        if min_e < 0:
            min_e = 0
        min_de = relief_diag[l_idx] if has_relief else diag_extra[l_idx]
        if min_de < 0:
            min_de = 0
        s_c = STRAIGHT + min_e
        a_c = AGAINST_STRAIGHT + min_e
        d_c = DIAGONAL + min_de
        if horizontal[l_idx]:
            xl, yl = s_c, a_c
        else:
            xl, yl = a_c, s_c
        x_layer.append(xl)
        y_layer.append(yl)
        d_layer.append(d_c)
        dx_layer.append(d_c - xl)
        dy_layer.append(d_c - yl)

    routable_indices = [l_idx for l_idx in range(nlayers) if routable[l_idx]]
    if routable_indices:
        x_glob = min(x_layer[l_idx] for l_idx in routable_indices)
        y_glob = min(y_layer[l_idx] for l_idx in routable_indices)
        d_glob = min(d_layer[l_idx] for l_idx in routable_indices)
    else:
        x_glob, y_glob, d_glob = STRAIGHT, STRAIGHT, DIAGONAL
    dx_glob = d_glob - x_glob
    dy_glob = d_glob - y_glob

    g_min_x = g_min_y = 0
    g_step_x = g_step_y = 1

    def _pack_target(pts: Set[Tuple[int, int]]):
        if len(pts) == 1:
            return ("pt", next(iter(pts)))
        if len(pts) <= 16:
            return ("pts", tuple(pts))
        buckets: Dict[Tuple[int, int], List[int]] = {}
        for px, py in pts:
            key = ((px - g_min_x) // g_step_x, (py - g_min_y) // g_step_y)
            box = buckets.get(key)
            if box is None:
                buckets[key] = [px, py, px, py]
            else:
                if px < box[0]:
                    box[0] = px
                elif px > box[2]:
                    box[2] = px
                if py < box[1]:
                    box[1] = py
                elif py > box[3]:
                    box[3] = py
        if len(buckets) == 1:
            b0 = next(iter(buckets.values()))
            return ("box", (b0[0], b0[1], b0[2], b0[3]))
        return ("boxes", tuple((b[0], b[1], b[2], b[3]) for b in buckets.values()))

    per_layer_targets: Optional[List[Optional[Tuple[str, tuple]]]] = None
    global_target: Tuple[str, tuple]
    if goal_bounds is not None:
        global_target = ("box", tuple(goal_bounds))
    else:
        g_by_layer: List[Set[Tuple[int, int]]] = [set() for _ in range(nlayers)]
        all_g: Set[Tuple[int, int]] = set()
        for g_idx in goals:
            gl, grest = divmod(g_idx, plane)
            gy, gx = divmod(grest, w)
            pt = (gx, gy)
            g_by_layer[gl].add(pt)
            all_g.add(pt)
        source_xy = {(s % plane % w, (s % plane) // w) for s in sources}
        is_source_proxy = bool(
            raw_anchors
            and all_g.isdisjoint(raw_anchors)
            and (via_goals_only or set(raw_anchors).issubset(source_xy))
        )
        if is_source_proxy:
            global_target = ("pt", raw_anchors[0]) if len(raw_anchors) == 1 else ("pts", tuple(raw_anchors))
        else:
            # Reuse one shared global 4x4 partition grid across all_g and every
            # g_by_layer[l_idx] so each layer's sub-boxes stay a subset of the
            # global sub-boxes, guaranteeing cross-layer via consistency.
            if len(all_g) > 16:
                xs_all = [p[0] for p in all_g]
                ys_all = [p[1] for p in all_g]
                g_min_x, g_max_x = min(xs_all), max(xs_all)
                g_min_y, g_max_y = min(ys_all), max(ys_all)
                g_step_x = max(1, (g_max_x - g_min_x + 4) // 4)
                g_step_y = max(1, (g_max_y - g_min_y + 4) // 4)
            per_layer_targets = [
                _pack_target(g_by_layer[l_idx]) if g_by_layer[l_idx] else None
                for l_idx in range(nlayers)
            ]
            global_target = _pack_target(all_g)

    via_cap_on_goal = (0 if (not can_via or (via_goals_only and num_goal_layers == 1))
                       else (eff_via if num_goal_layers > 1 else 2 * eff_via))
    use_via_cap = not (not can_via or (via_goals_only and num_goal_layers == 1))

    def _make_dist(target: Tuple[str, tuple], xc: int, yc: int, dxc: int, dyc: int):
        kind, data = target
        if kind == "box":
            x0, y0, x1, y1 = data

            def _box_d(cx: int, cy: int) -> int:
                dx = x0 - cx if cx < x0 else (cx - x1 if cx > x1 else 0)
                dy = y0 - cy if cy < y0 else (cy - y1 if cy > y1 else 0)
                return (xc * dx + dxc * dy) if dx >= dy else (yc * dy + dyc * dx)

            return _box_d
        if kind == "boxes":

            def _boxes_d(cx: int, cy: int) -> int:
                best = -1
                for x0, y0, x1, y1 in data:
                    dx = x0 - cx if cx < x0 else (cx - x1 if cx > x1 else 0)
                    dy = y0 - cy if cy < y0 else (cy - y1 if cy > y1 else 0)
                    d = (xc * dx + dxc * dy) if dx >= dy else (yc * dy + dyc * dx)
                    if d == 0:
                        return 0
                    if best < 0 or d < best:
                        best = d
                return best if best >= 0 else 0

            return _boxes_d
        if kind == "pt":
            ax, ay = data

            def _single_d(cx: int, cy: int) -> int:
                dx = ax - cx if ax >= cx else cx - ax
                dy = ay - cy if ay >= cy else cy - ay
                return (xc * dx + dxc * dy) if dx >= dy else (yc * dy + dyc * dx)

            return _single_d

        def _multi_d(cx: int, cy: int) -> int:
            best = -1
            for ax, ay in data:
                dx = ax - cx if ax >= cx else cx - ax
                dy = ay - cy if ay >= cy else cy - ay
                d = (xc * dx + dxc * dy) if dx >= dy else (yc * dy + dyc * dx)
                if best < 0 or d < best:
                    best = d
            return best if best >= 0 else 0

        return _multi_d

    d_glob_fn = _make_dist(global_target, x_glob, y_glob, dx_glob, dy_glob)
    h_layer_fns = []
    for l_idx in range(nlayers):
        if not goal_layers[l_idx]:
            if not can_via:
                h_layer_fns.append(lambda cx, cy: 1 << 50)
            else:
                def _h_non_goal(cx: int, cy: int, _dg=d_glob_fn, _ev=eff_via) -> int:
                    return _dg(cx, cy) + _ev
                h_layer_fns.append(_h_non_goal)
        else:
            tgt_l = per_layer_targets[l_idx] if per_layer_targets is not None else global_target
            dl_fn = _make_dist(tgt_l, x_layer[l_idx], y_layer[l_idx], dx_layer[l_idx], dy_layer[l_idx])
            if not use_via_cap:
                h_layer_fns.append(dl_fn)
            else:
                def _h_goal(cx: int, cy: int, _dl=dl_fn, _dg=d_glob_fn, _vc=via_cap_on_goal) -> int:
                    dl = _dl(cx, cy)
                    v_cap = _dg(cx, cy) + _vc
                    return dl if dl <= v_cap else v_cap
                h_layer_fns.append(_h_goal)

    h_2d = _make_dist(global_target, STRAIGHT, STRAIGHT, DIAGONAL - STRAIGHT, DIAGONAL - STRAIGHT)
    return h_layer_fns, h_2d, goal_layers, can_via


def _route(grid: Grid, owners, via_block: bytearray, net: int,
          sources: Iterable[int], goals: Set[int], anchors: Sequence[Tuple[int, int]],
          horizontal: Sequence[bool], via_cost: int, allow_vias: bool, via_reach: int,
          max_expansions: int, turn_cost: int = 2,
          cancelled=None, routed=None, rippable=None, rip_penalty: int = 0,
          also_ok: int = 0, source_costs=None, routable=None,
          neck_owners=None, neck_region=None, neck_routed=None, fixed=None, neck_fixed=None, sites_done=None,
          via_guard=None, lane_guard=None,
          history=None, via_lead: int = 0, lead_from=None, layer_extra=None,
          via_goals_only: bool = False, goal_bounds=None, site_guard=None, via_owners=None,
          relief=None, relief_share: int = 4) -> Optional[List[int]]:
    """The cell path (grid indices, source to goal) or None.

    With `routed` (cell -> path id of routed copper, 0 for none) and
    `rippable(pid)`, cells of other paths that may be ripped up are passable
    at rip_penalty per cell: the result then says which paths are in the way.
    `history` (cell -> extra cost) is what earlier rip-ups learnt about
    contested cells: a route pays it so two nets stop fighting over one spot.
    `via_lead` keeps vias at least that many cells from the goals and from
    `lead_from` (a cell, or a pair of cells for the stretch between them; the
    first source when not given): a coupled pair needs a straight lead to
    flare out to its vias.
    `via_goals_only` permits a layer change only directly into a goal cell:
    a pad-to-plane fanout writes no tracks on the destination layer.
    `layer_extra` (per layer, per straight cell) is the surcharge for running
    on that layer (another net's plane); a diagonal pays it scaled like its step.
    `relief` (cell boxes) are spots where `layer_extra` is cut to a
    `relief_share`-th: beside a dense-row connector's outward pair fans, a
    pin those fans wall in on the outer layers passes under them on the
    plane layer.
    `via_owners` optionally supplies obstacles inflated by the via diameter.
    Hard searches check its centre on every layer, avoiding a second radius
    rounding; soft searches retain the track-map checks for rip-up ownership.
    `site_guard` (cell -> net whose pin via site it is) keeps other nets off
    those cells, even in a rip-up search.
    """
    TOTALS["searches"] += 1
    if not goals:
        return None
    w, plane, nlayers = grid.w, grid.plane, grid.layers
    sources = list(sources)
    via_step = via_cost * STRAIGHT
    eff_via = via_step if via_step > 0 else 0
    can_via = bool(allow_vias and nlayers > 1)
    soft = routed is not None and rippable is not None
    routable = list(routable) if routable is not None else [True] * nlayers
    raw_anchors = list(anchors)
    layer_extra = list(layer_extra) if layer_extra and any(layer_extra) else [0] * nlayers
    diag_extra = [(e * DIAGONAL + STRAIGHT // 2) // STRAIGHT for e in layer_extra]
    relief = list(relief) if relief and any(layer_extra) else None
    if relief:
        relief_extra = [e // relief_share for e in layer_extra]
        relief_diag = [(e * DIAGONAL + STRAIGHT // 2) // STRAIGHT for e in relief_extra]

    h_layer_fns, h_2d, goal_layers, can_via = _build_heuristic(
        grid, sources, goals, raw_anchors, horizontal, via_cost, allow_vias,
        routable, layer_extra, relief=relief, relief_share=relief_share,
        via_goals_only=via_goals_only, goal_bounds=goal_bounds,
    )

    necked = neck_owners is not None and bool(neck_region)
    simple_hard = not soft and not necked and site_guard is None

    if simple_hard:
        def passable(idx: int) -> bool:
            o = owners[idx]
            return o == 0 or o == net or o == also_ok or idx in goals
    else:
        def passable(idx: int) -> bool:
            # near a fine-pitch pin the track is narrower: judge those cells by
            # the neck-width owner map, and who claimed them by its routed map
            in_neck = necked and idx in neck_region
            o = neck_owners[idx] if in_neck else owners[idx]
            if site_guard is not None and o != net:
                # another pin's via site, kept for that pin alone
                s = site_guard[idx]
                if s > 0 and s != net and s != also_ok and idx not in goals \
                        and not (sites_done is not None and s in sites_done):
                    return False
            if o == 0 or o == net or o == also_ok or idx in goals:
                return True
            if soft:
                pid = (neck_routed if in_neck and neck_routed is not None else routed)[idx]
                if pid == 0 or not rippable(pid):
                    return False
                # ripping that path frees the cell only if nothing fixed of
                # another net lies under it (it may be this net's own room)
                f = neck_fixed if in_neck and neck_fixed is not None else fixed
                return f is None or f[idx] in (0, net)
            return False

    has_extra = (lane_guard is not None) or soft or (history is not None)
    if not has_extra:
        def extra(idx: int) -> int:
            return 0
    elif lane_guard is not None and not soft and history is None:
        def extra(idx: int) -> int:
            lg = lane_guard[idx]
            if lg == BODY_LANE:
                return BODY_PENALTY
            if lg and lg != net and lg != also_ok:
                return LANE_PENALTY
            return 0
    else:
        def extra(idx: int) -> int:
            """Rip-up penalty for stepping onto another path's cell, and the
            price of running through another pad's outlet lane (allowed, but a
            detour of a few millimetres is preferred)."""
            cost = 0
            if lane_guard is not None:
                lg = lane_guard[idx]
                if lg == BODY_LANE:
                    # the room inside an IC's pin ring on the part's layer: a
                    # designer runs a track there only to reach a via of a pin
                    # whose way out is under the body, not along the pin rows
                    cost += BODY_PENALTY
                elif lg and lg != net and lg != also_ok:
                    cost += LANE_PENALTY
            if soft:
                in_neck = necked and idx in neck_region
                o_here = neck_owners[idx] if in_neck else owners[idx]
                r_here = (neck_routed if in_neck and neck_routed is not None else routed)[idx]
                if o_here not in (0, net) and r_here != 0:
                    cost += rip_penalty
            if history is not None:
                cost += history[idx]
            return cost

    # The via barrel reaches via_reach cells beyond the track half-width the
    # owner maps already account for: every cell of that disc must be free of
    # other nets on every layer.
    reach2 = via_reach * via_reach
    disc = [(dx, dy) for dx in range(-via_reach, via_reach + 1)
            for dy in range(-via_reach, via_reach + 1) if dx * dx + dy * dy <= reach2]

    # the disc as offsets from its centre on each layer; a disc that would
    # leave the board is refused up front (it reaches via_reach along the axes)
    disc_offsets = [layer * plane + dy * w + dx for layer in range(nlayers) for dx, dy in disc]
    gh = grid.h
    # owners do not change during one search: a spot's answer holds for every
    # layer the search reaches it on (the search expands a spot once per layer)
    via_memo: Dict[int, bool] = {}
    lead_cost = via_lead * STRAIGHT
    if via_lead:
        if lead_from is None:
            lead_from = list(sources)[:1]
        elif not isinstance(lead_from, (tuple, list)):
            lead_from = [lead_from]
        src = [grid.unpack(s)[1:] for s in lead_from]
        (sx0, sy0), (sx1, sy1) = src[0], src[-1]
        sdx, sdy = sx1 - sx0, sy1 - sy0
        slen2 = sdx * sdx + sdy * sdy

    def near_end(cx: int, cy: int) -> bool:
        if not via_lead:
            return False
        if h_2d(cx, cy) < lead_cost:
            return True
        # distance to the source stretch
        t = 0.0 if slen2 == 0 else max(0.0, min(1.0, ((cx - sx0) * sdx + (cy - sy0) * sdy) / slen2))
        dx, dy = abs(sx0 + sdx * t - cx), abs(sy0 + sdy * t - cy)
        return STRAIGHT * max(dx, dy) + (DIAGONAL - STRAIGHT) * min(dx, dy) < lead_cost

    def via_ok(cx: int, cy: int) -> bool:
        rest = cy * w + cx
        known = via_memo.get(rest)
        if known is not None:
            return known
        ok = _via_ok(cx, cy, rest)
        via_memo[rest] = ok
        return ok

    def _via_ok(cx: int, cy: int, rest: int) -> bool:
        if via_block[rest]:
            return False
        if via_guard is not None:
            # the outlet of another net's pad escape: no via barrel there
            g = via_guard[rest]
            if g and g != net and g != also_ok:
                return False
        if cx < via_reach or cy < via_reach or cx >= w - via_reach or cy >= gh - via_reach:
            return False
        if via_owners is not None and not soft:
            return all(via_owners[layer * plane + rest] in (0, net, also_ok) for layer in range(nlayers))
        for off in disc_offsets:
            i = rest + off
            o = owners[i]
            if o != 0 and o != net and o != also_ok:
                if soft and routed[i] != 0 and rippable(routed[i]) and (fixed is None or fixed[i] in (0, net)):
                    continue
                return False
        return True

    source_set = set(sources)

    def enclosed() -> Tuple[bool, int]:
        """(True, steps) when the cells the search could reach the goals
        from are a closed pocket: a flood back from the goals, by the
        search's own rules but looser (corners may be cut, vias go up to
        the lead), runs out without meeting a source or a cell the search
        has reached. (False, steps) when it meets one or grows past
        PROBE_CELLS."""
        seen = {c for c in goals if routable[c // plane]}
        todo = list(seen)
        steps = 0
        while todo:
            x = todo.pop()
            steps += 1
            if steps > PROBE_CELLS:
                return False, steps
            layer, rest = divmod(x, plane)
            cy, cx = divmod(rest, w)
            base = layer * plane
            near = []
            for dx, dy, _ in MOVES:
                nx, ny = cx + dx, cy + dy
                if 0 <= nx < w and 0 <= ny < gh:
                    near.append(base + ny * w + nx)
            if allow_vias and nlayers > 1 and via_ok(cx, cy):
                near.extend(other * plane + rest for other in range(nlayers) if other != layer)
            for y in near:
                if y in seen:
                    continue
                if y in g or y in source_set:
                    return False, steps            # the search's side is in reach
                if routable[y // plane] and passable(y):
                    seen.add(y)
                    todo.append(y)
        return True, steps

    _t0 = _time.time()
    heappush = heapq.heappush
    heappop = heapq.heappop
    INF = 1 << 60
    g: Dict[int, int] = {}
    g_get = g.get
    came: Dict[int, Tuple[int, int]] = {}      # idx -> (prev idx, move id)
    heap = []
    closed: Set[int] = set()
    closed_add = closed.add
    other_layer_targets = [
        tuple((other, other * plane) for other in range(nlayers) if other != l_idx and routable[other])
        for l_idx in range(nlayers)
    ]
    move_tables = [
        tuple(
            (m, dx, dy, diag,
             (DIAGONAL + diag_extra[l_idx]) if diag
             else (((STRAIGHT if ((dy == 0) if horizontal[l_idx] else (dx == 0)) else AGAINST_STRAIGHT))
                   + layer_extra[l_idx]))
            for m, (dx, dy, diag) in enumerate(MOVES)
        )
        for l_idx in range(nlayers)
    ]
    relief_move_tables = (
        [
            tuple(
                (m, dx, dy, diag,
                 (DIAGONAL + relief_diag[l_idx]) if diag
                 else (((STRAIGHT if ((dy == 0) if horizontal[l_idx] else (dx == 0)) else AGAINST_STRAIGHT))
                       + relief_extra[l_idx]))
                for m, (dx, dy, diag) in enumerate(MOVES)
            )
            for l_idx in range(nlayers)
        ]
        if relief else None
    )

    for s in sources:
        sl, srest = divmod(s, plane)
        if not can_via and not goal_layers[sl]:
            continue
        sy, sx = divmod(srest, w)
        g0 = source_costs.get(s, 0) if source_costs else 0
        g[s] = g0
        came[s] = (-1, -1)
        heappush(heap, (g0 + h_layer_fns[sl](sx, sy), -g0, s, -1))
    expansions = 0
    LAST["capped"] = False

    try:
        if cancelled is not None and cancelled():
            LAST["outcome"] = getattr(cancelled, "reason", "interrupted")
            return None
        while heap:
            f, neg_gc, idx, move = heappop(heap)
            gc = -neg_gc
            if idx in closed:
                continue
            if idx in goals:
                path = [idx]
                prev = came[idx][0]
                while prev != -1:
                    path.append(prev)
                    prev = came[prev][0]
                path.reverse()
                LAST["outcome"] = "found"
                TOTALS["expansions"] += expansions
                TOTALS["seconds"] += _time.time() - _t0
                return path
            closed_add(idx)
            expansions += 1
            if expansions == PROBE_AT:
                # a long search: is the goal end walled in? Then no amount of
                # searching from this side reaches it (it would wander the board
                # to the cap); the flood's own steps count as search work
                shut, steps = enclosed()
                expansions += steps
                if shut:
                    LAST["outcome"] = "enclosed_goal"
                    TOTALS["expansions"] += expansions
                    TOTALS["enclosed"] = TOTALS.get("enclosed", 0) + 1
                    TOTALS["seconds"] += _time.time() - _t0
                    return None
            if expansions > max_expansions:
                LAST["outcome"] = "expansion_limit"
                LAST["capped"] = True
                TOTALS["capped"] += 1
                TOTALS["expansions"] += expansions
                TOTALS["seconds"] += _time.time() - _t0
                return None
            if cancelled is not None and expansions % 4000 == 0:
                LAST["expansions"] = expansions
                if cancelled():
                    LAST["outcome"] = getattr(cancelled, "reason", "interrupted")
                    return None

            layer = idx // plane
            if not routable[layer]:
                continue                       # a pad exit on an excluded layer: nowhere to go
            rest = idx - layer * plane
            cy, cx = divmod(rest, w)
            base = layer * plane
            hl_fn = h_layer_fns[layer]
            row_off = base + cy * w
            if relief and layer_extra[layer]:
                moves = move_tables[layer]
                for rx0, ry0, rx1, ry1 in relief:
                    if rx0 <= cx <= rx1 and ry0 <= cy <= ry1:
                        moves = relief_move_tables[layer]
                        break
            else:
                moves = move_tables[layer]

            if simple_hard:
                if has_extra:
                    for m, dx, dy, diag, step in moves:
                        nx = cx + dx
                        ny = cy + dy
                        if nx < 0 or ny < 0 or nx >= w or ny >= gh:
                            continue
                        nidx = base + ny * w + nx
                        if nidx in closed:
                            continue
                        o = owners[nidx]
                        if o != 0 and o != net and o != also_ok and nidx not in goals:
                            continue
                        if diag:
                            c1 = row_off + nx
                            o1 = owners[c1]
                            if o1 != 0 and o1 != net and o1 != also_ok and c1 not in goals:
                                continue
                            c2 = base + ny * w + cx
                            o2 = owners[c2]
                            if o2 != 0 and o2 != net and o2 != also_ok and c2 not in goals:
                                continue
                        ng = gc + step + extra(nidx)
                        if move != -1 and move != m:
                            ng += turn_cost
                        if ng < g_get(nidx, INF):
                            g[nidx] = ng
                            came[nidx] = (idx, m)
                            heappush(heap, (ng + hl_fn(nx, ny), -ng, nidx, m))
                else:
                    for m, dx, dy, diag, step in moves:
                        nx = cx + dx
                        ny = cy + dy
                        if nx < 0 or ny < 0 or nx >= w or ny >= gh:
                            continue
                        nidx = base + ny * w + nx
                        if nidx in closed:
                            continue
                        o = owners[nidx]
                        if o != 0 and o != net and o != also_ok and nidx not in goals:
                            continue
                        if diag:
                            c1 = row_off + nx
                            o1 = owners[c1]
                            if o1 != 0 and o1 != net and o1 != also_ok and c1 not in goals:
                                continue
                            c2 = base + ny * w + cx
                            o2 = owners[c2]
                            if o2 != 0 and o2 != net and o2 != also_ok and c2 not in goals:
                                continue
                        ng = gc + step
                        if move != -1 and move != m:
                            ng += turn_cost
                        if ng < g_get(nidx, INF):
                            g[nidx] = ng
                            came[nidx] = (idx, m)
                            heappush(heap, (ng + hl_fn(nx, ny), -ng, nidx, m))
            else:
                for m, dx, dy, diag, step in moves:
                    nx = cx + dx
                    ny = cy + dy
                    if nx < 0 or ny < 0 or nx >= w or ny >= gh:
                        continue
                    nidx = base + ny * w + nx
                    if nidx in closed or not passable(nidx):
                        continue
                    if diag:
                        # no corner cutting: both orthogonal neighbours must be free
                        if not (passable(row_off + nx) and passable(base + ny * w + cx)):
                            continue
                    ng = gc + step + (extra(nidx) if has_extra else 0)
                    if move != -1 and move != m:
                        ng += turn_cost
                    if ng < g_get(nidx, INF):
                        g[nidx] = ng
                        came[nidx] = (idx, m)
                        heappush(heap, (ng + hl_fn(nx, ny), -ng, nidx, m))

            if can_via:
                # the layers a via here could go on to, before the costly barrel check
                gc_via = gc + via_step
                targets = None
                for other, obase in other_layer_targets[layer]:
                    nidx = obase + rest
                    if nidx in closed or (via_goals_only and nidx not in goals):
                        continue
                    if gc_via >= g_get(nidx, INF):
                        continue
                    if simple_hard:
                        o = owners[nidx]
                        if o != 0 and o != net and o != also_ok and nidx not in goals:
                            continue
                    elif not passable(nidx):
                        continue
                    if targets is None:
                        targets = [(other, nidx)]
                    else:
                        targets.append((other, nidx))
                if targets is None or near_end(cx, cy) or not via_ok(cx, cy):
                    continue
                for other, nidx in targets:
                    ng = gc_via + (extra(nidx) if has_extra else 0)
                    if ng < g_get(nidx, INF):
                        g[nidx] = ng
                        came[nidx] = (idx, 8)
                        heappush(heap, (ng + h_layer_fns[other](cx, cy), -ng, nidx, 8))
        return None
    finally:
        LAST["expansions"] = expansions
