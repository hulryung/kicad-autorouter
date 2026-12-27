"""Reading the board into a RoutingProblem through pcbnew (main thread only)."""
from ..compat import is_pour, zone_filler

from ..compat import connected_items

from ..compat import board_outline
import fnmatch
import math
import os
from array import array
import time
from collections import Counter
from dataclasses import replace
from typing import Dict, List, Optional, Set, Tuple

import pcbnew

import logging

from .raster_cache import RasterCache, shape_key

from . import constraints
from . import dru
from . import watchdog
from .grid import BLOCKED, BODY_LANE, Grid, OffsetCells, jog
from .problem import (ExistingPath, Cluster, Connection, LayerInfo, NativeOptions, NetInfo, NetRules,
                      RoutedPath, RoutingProblem, SCOPE_BOARD, SCOPE_SELECTION, SCOPE_SHEETS,
                      SIZE_AUTO, SIZE_CURRENT, SIZE_FIXED)

logger = logging.getLogger(__name__)

MARGIN_NM = 500_000
WIDE_RULE_NM = 1_000_000     # a custom-rule clearance this wide is rasterized from the item's box



def scoped_grid_bounds(board, options, layer_of=None):
    """Scope geometry plus a routing margin, in board coordinates."""
    if not options.scoped_grid or options.scope == SCOPE_BOARD or options.shove_margin_mm <= 0:
        return None
    refs, names = set(options.scope_refs), set(options.scope_nets)
    if options.scope == SCOPE_SHEETS:
        refs = {f.GetReference() for f in board.GetFootprints() if sheet_of(f) in options.scope_sheets}
        names = set()
    if layer_of is None:
        layer_of = {l.kicad_id: l.index for l in copper_layers(board, options)}
    by_code = board.GetNetsByNetcode()
    plane_codes = _plane_nets(board, layer_of) if options.plane_nets else set()
    skipped_codes = {c for c, n in by_code.items() if c > 0 and _skip_net(n, options)}
    named_codes = {c for c, n in by_code.items() if c > 0 and n.GetNetname() in names}
    signal_codes = {c for c in named_codes if c not in plane_codes and c not in skipped_codes}
    for fp in board.GetFootprints():
        if fp.GetReference() in refs:
            signal_codes.update(
                p.GetNetCode() for p in fp.Pads()
                if p.GetNetCode() > 0 and p.GetNetCode() not in plane_codes and p.GetNetCode() not in skipped_codes
            )
    boxes = []
    if signal_codes or refs:
        codes = signal_codes
    elif options.stray_pads:
        wanted = set(options.stray_pads)
        all_pads = list(board.GetPads())
        strays = [p for p in all_pads if str(p.m_Uuid.AsString()) in wanted]
        if strays:
            codes = set()
            zones_by_net: Dict[int, list] = {}
            for zone in board.Zones():
                if is_pour(zone) and zone.GetNetCode() > 0:
                    if any(l in layer_of for l in zone.GetLayerSet().CuStack()):
                        zones_by_net.setdefault(zone.GetNetCode(), []).append(zone)
            for sp in strays:
                fp = sp.GetParentFootprint()
                if fp is not None:
                    boxes.extend(_bbox(p) for p in fp.Pads())
                else:
                    boxes.append(_bbox(sp))
                sp_code = sp.GetNetCode()
                sp_pos = sp.GetPosition()
                others = [p for p in all_pads if p.GetNetCode() == sp_code and str(p.m_Uuid.AsString()) not in wanted]
                zones = zones_by_net.get(sp_code, ())
                covered = [p for p in others if any(_zone_covers(z, p.GetPosition().x, p.GetPosition().y, 1_500_000) for z in zones)]
                pool = covered or others
                if pool:
                    nearest = min(pool, key=lambda p: (p.GetPosition().x - sp_pos.x) ** 2 + (p.GetPosition().y - sp_pos.y) ** 2)
                    nfp = nearest.GetParentFootprint()
                    if nfp is not None:
                        boxes.extend(_bbox(p) for p in nfp.Pads())
                    else:
                        boxes.append(_bbox(nearest))
        else:
            codes = named_codes - skipped_codes
    else:
        codes = named_codes - skipped_codes
    for fp in board.GetFootprints():
        pads = list(fp.Pads())
        if fp.GetReference() in refs or any(p.GetNetCode() in codes for p in pads):
            # Keep the whole pin ring, including inward escape space.
            boxes.extend(_bbox(p) for p in pads)
    transient = set(options.movable_uuids) | set(getattr(options, "_job_uuids", ()))
    boxes.extend(
        _bbox(t) for t in board.GetTracks()
        if t.GetNetCode() in codes and (not transient or str(t.m_Uuid.AsString()) not in transient)
    )
    if not boxes:
        return None
    use_fanout_reach = bool(
        options.fanout_vias
        or getattr(options, "_fanout_margin", False)
        or options.movable_uuids
        or options.escape_sides
    )
    margin = int(round(max(options.shove_margin_mm, options.plane_fanout_reach_mm if use_fanout_reach else 0) * 1e6))
    return (min(b[0] for b in boxes) - margin, min(b[1] for b in boxes) - margin,
            max(b[2] for b in boxes) + margin, max(b[3] for b in boxes) + margin)


def rule_areas(board):
    """Every rule area (keepout) on the board: the board's own and the ones a
    footprint carries (a battery's "no copper under the cell", a card socket's
    keepouts). board.Zones() lists only the board's."""
    areas = [z for z in board.Zones() if z.GetIsRuleArea()]
    for fp in board.GetFootprints():
        try:
            areas += [z for z in fp.Zones() if z.GetIsRuleArea()]
        except Exception:
            pass
    return areas

def _poly_rings(poly) -> List[Tuple[List[Tuple[int, int]], List[List[Tuple[int, int]]]]]:
    """[(outline points, [hole points, ...]), ...] of a SHAPE_POLY_SET."""
    out = []
    for i in range(poly.OutlineCount()):
        ring = poly.Outline(i)
        pts = [(ring.CPoint(k).x, ring.CPoint(k).y) for k in range(ring.PointCount())]
        holes = []
        for j in range(poly.HoleCount(i)):
            hole = poly.Hole(i, j)
            holes.append([(hole.CPoint(k).x, hole.CPoint(k).y) for k in range(hole.PointCount())])
        out.append((pts, holes))
    return out


def protected_pour_regions(board, layer_of):
    """Zone territories, with higher-priority foreign zones and fill keepouts cut out.

    Use outlines rather than current fills: a new track must not exploit a
    clearance cut in an old fill to sever a power corridor. Polygon failures
    propagate rather than silently disabling an explicitly requested guard.
    """
    zones = [z for z in board.Zones() if is_pour(z) and z.GetNetCode() > 0]
    keepouts = rule_areas(board)
    for zone in zones:
        for lid in zone.GetLayerSet().CuStack():
            if lid not in layer_of:
                continue
            area = pcbnew.SHAPE_POLY_SET(zone.Outline())
            for other in zones:
                if (other.IsOnLayer(lid) and other.GetNetCode() != zone.GetNetCode()
                        and other.HigherPriority(zone)):
                    area.BooleanSubtract(pcbnew.SHAPE_POLY_SET(other.Outline()))
            for other in keepouts:
                forbids_fill = (other.GetDoNotAllowZoneFills() if hasattr(other, "GetDoNotAllowZoneFills")
                                else other.GetDoNotAllowCopperPour())
                if other.IsOnLayer(lid) and forbids_fill:
                    area.BooleanSubtract(pcbnew.SHAPE_POLY_SET(other.Outline()))
            yield layer_of[lid], zone.GetNetCode(), area


def local_clearance_warnings(board, rules, net_items, probes):
    """Report local pad/footprint overrides smaller than applicable custom rules.

    This is an intent warning, not a DRC violation. Evaluate the winning
    rule against real board net/item profiles and the pad's copper layers.
    """
    probes = set(probes) | {rules.normalise(dru.Item(n.netclass, n.netname, "", "Via"))
                            for n in net_items.values()}
    groups = {}
    for pad in board.GetPads():
        fp = pad.GetParentFootprint()
        if fp is None or pad.GetNetCode() not in net_items:
            continue
        local = pad.GetLocalClearance()
        source = "pad"
        if local is None or local < 0:
            local = fp.GetLocalClearance()
            source = "footprint"
        if local is None or local < 0:
            continue
        base = net_items[pad.GetNetCode()]
        me = rules.normalise(dru.Item(base.netclass, base.netname, fp.GetReference(), "Pad"))
        for lid in pad.GetLayerSet().CuStack():
            layer = str(pcbnew.BOARD.GetStandardLayerName(lid))
            for other in probes:
                if other.netname == me.netname:
                    continue
                rule = rules.rule_between(me, other, layer)
                if rule is None or rule.clearance <= local:
                    continue
                key = (fp.GetReference(), source, int(local), rule.name, rule.clearance)
                pads, layers = groups.setdefault(key, (set(), set()))
                pads.add(pad.GetNumber())
                layers.add(layer)
    return [f"{ref}: {source} local clearance {local / 1e6:g} mm is below custom rule "
            f"'{name}' {clearance / 1e6:g} mm on {len(pads)} pad(s) "
            f"({', '.join(sorted(pads))}; {', '.join(sorted(layers))}); review the local override"
            for (ref, source, local, name, clearance), (pads, layers) in sorted(groups.items())]


def _filled_goal_cells(grid, poly, keep, inset):
    """Rasterize the five-point landing margin once per connected fill.

    Shift the sampling grid instead of walking a detailed filled polygon
    separately for every point and every pad of an isolated component.
    """
    goals = set()
    for index in keep:
        # Scanline filling includes some hole boundary cells that KiCad's
        # containment test excludes. A 10 nm erosion keeps those out while
        # leaving the physical landing margin effectively unchanged.
        interior = pcbnew.SHAPE_POLY_SET(poly.Outline(index))
        for hole in range(poly.HoleCount(index)):
            interior.AddHole(poly.Hole(index, hole), 0)
        interior.Inflate(-10, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, 1)
        for outline, holes in _poly_rings(interior):
            inside = None
            for dx, dy in ((0, 0), (inset, 0), (-inset, 0), (0, inset), (0, -inset)):
                sample = Grid(grid.ox + dx, grid.oy + dy, grid.pitch, grid.w, grid.h, grid.layers)
                cells = set(sample.polygon_cells(0, outline, holes))
                if inside is None:
                    inside = cells
                else:
                    inside.intersection_update(cells)
                if not inside:
                    break
            goals.update(inside or ())
    return goals


def _box(shape) -> Tuple[int, int, int, int]:
    bb = shape.BBox()
    return bb.GetX(), bb.GetY(), bb.GetX() + bb.GetWidth(), bb.GetY() + bb.GetHeight()


def board_sizes(board) -> dict:
    """KiCad's routing size settings: the net classes' defaults are per net, but
    the board also carries pre-defined track widths and via sizes (Board Setup
    > Pre-defined Sizes) and the editor's current track/via choice."""
    ds = board.GetDesignSettings()
    widths = sorted({int(w) for w in ds.m_TrackWidthList if int(w) > 0})
    vias = sorted({(int(v.m_Diameter), int(v.m_Drill)) for v in ds.m_ViasDimensionsList if int(v.m_Diameter) > 0})
    return {"track_widths": widths, "via_sizes": vias,
            "current_track_width": int(ds.GetCurrentTrackWidth()),
            "current_via": (int(ds.GetCurrentViaSize()), int(ds.GetCurrentViaDrill())),
            "custom_sizes": bool(ds.UseCustomTrackViaSize()),
            "min_track_width": int(ds.m_TrackMinWidth), "min_via": int(ds.m_ViasMinSize),
            "min_clearance": int(ds.m_MinClearance)}


class BoardHints:
    """What the board already says about each net's track width: the width
    of tracks it carries today and the narrowest pad it lands on."""
    def __init__(self, board):
        self.existing: Dict[int, Counter] = {}
        self.pad_min: Dict[int, int] = {}
        for item in board.GetTracks():
            if item.GetClass() == "PCB_TRACK" and item.GetNetCode() > 0:
                self.existing.setdefault(item.GetNetCode(), Counter())[int(item.GetWidth())] += 1
        for pad in board.GetPads():
            code = pad.GetNetCode()
            if code <= 0:
                continue
            size = pad.GetSize()
            short = min(int(size.x), int(size.y))
            if short > 0:
                self.pad_min[code] = min(self.pad_min.get(code, short), short)

    def existing_width(self, code: int) -> Optional[int]:
        counts = self.existing.get(code)
        return counts.most_common(1)[0][0] if counts else None


def auto_width(board, net, nc, hints: BoardHints, options: NativeOptions) -> int:
    """The width a designer would pick, never below the net class width (a
    class wider than Default is a deliberate choice: chassis, high current,
    HV; the fine-pitch neck-down is drawn later, from this width):
    1. tracks already on the board for this net: their usual width;
    2. a power net (by name): the widest pre-defined width that still fits the
       narrowest pad it lands on;
    3. otherwise the net class width (explicit classes included).
    A CHASSIS net (class 0.5 mm) whose board carried mostly 0.2 mm stubs used
    to be routed at 0.2 mm for 300 mm along the board edge (issue #11)."""
    code = net.GetNetCode()
    name = net.GetNetname()
    floor = int(nc.GetTrackWidth())
    existing = hints.existing_width(code)
    if existing:
        return max(existing, floor)
    if any(fnmatch.fnmatchcase(name, pat) or fnmatch.fnmatchcase(name.upper(), pat.upper())
           for pat in options.power_patterns):
        # power: as wide as the narrowest pad allows, never below the class
        sizes = board_sizes(board)
        pad = hints.pad_min.get(code, 0)
        fitting = [w for w in sizes["track_widths"] if w <= pad]
        if fitting:
            return max(max(fitting), floor)
    return floor


def net_rules(board, net, options: Optional[NativeOptions] = None,
              hints: Optional[BoardHints] = None) -> NetRules:
    """Width, clearance and via of a net: the effective net class (which is
    how KiCad resolves netclass assignments and patterns), overridden by the
    editor's current sizes or a fixed size when the options say so, and never
    below the board's minimums."""
    ds = board.GetDesignSettings()
    nc = ds.m_NetSettings.GetEffectiveNetClass(net.GetNetname())
    width, via_d, via_drill = nc.GetTrackWidth(), nc.GetViaDiameter(), nc.GetViaDrill()
    if options is not None:
        if options.track_mode == SIZE_AUTO and hints is not None:
            width = auto_width(board, net, nc, hints, options)
        elif options.track_mode == SIZE_CURRENT:
            width = ds.GetCurrentTrackWidth()
        elif options.track_mode == SIZE_FIXED and options.track_width > 0:
            width = options.track_width
        if options.via_mode == SIZE_CURRENT:
            via_d, via_drill = ds.GetCurrentViaSize(), ds.GetCurrentViaDrill()
        elif options.via_mode == SIZE_FIXED and options.via_diameter > 0:
            via_d, via_drill = options.via_diameter, options.via_drill or nc.GetViaDrill()
    if options is not None:
        # a routing guide's sizes for the class (the widths and vias a designer really draws)
        cls = str(net.GetNetClassName() or "Default")
        if options.class_widths.get(cls):
            width = options.class_widths[cls]
        if options.class_vias.get(cls):
            via_d, via_drill = options.class_vias[cls]
        # one net's own width beats its class's (an analog supply ring round
        # a fine-pitch part, narrower than the rest of the power class)
        name = str(net.GetNetname())
        for pattern, w in (options.net_widths or {}).items():
            if w and (pattern == name or fnmatch.fnmatchcase(name, pattern)):
                width = w
                break
    return NetRules(width=max(int(width), ds.m_TrackMinWidth),
                    clearance=max(nc.GetClearance(), ds.m_MinClearance),
                    via_diameter=max(int(via_d), ds.m_ViasMinSize),
                    via_drill=max(int(via_drill), 1))


def class_widths(board) -> List[int]:
    """The track widths of the board's net classes (Default included)."""
    out: Set[int] = set()
    try:
        ns = board.GetDesignSettings().m_NetSettings
        classes = list(ns.GetNetclasses().values()) + [ns.GetDefaultNetclass()]
        for nc in classes:
            w = int(nc.GetTrackWidth())
            if w > 0:
                out.add(w)
    except Exception:
        pass
    return sorted(out)


def neck_width(board, rules: NetRules) -> int:
    """The narrowest pre-defined track width the board offers (not below the
    board minimum). A board with no pre-defined width narrower than the net's
    (an empty Board Setup > Pre-defined Sizes list) necks to its narrowest
    net-class width instead: a 0.5 mm PWR rail at a 0.5 mm pitch pin goes
    down to the Default class's 0.2 mm. The net's own width if there is
    nothing narrower."""
    sizes = board_sizes(board)
    candidates = [w for w in sizes["track_widths"] if sizes["min_track_width"] <= w < rules.width]
    if not candidates:
        candidates = [w for w in class_widths(board) if sizes["min_track_width"] <= w < rules.width]
    return min(candidates) if candidates else rules.width


def tight_pads(fp, limit: int) -> Set[str]:
    """Pad numbers of a footprint that have another pad closer than limit
    (centre to centre): fine-pitch pins whose escapes need care."""
    pads = [(p.GetNumber(), p.GetPosition().x, p.GetPosition().y) for p in fp.Pads()]
    tight: Set[str] = set()
    limit2 = limit * limit
    for i, (ni, xi, yi) in enumerate(pads):
        for nj, xj, yj in pads[i + 1:]:
            if (xi - xj) ** 2 + (yi - yj) ** 2 < limit2:
                tight.add(ni)
                tight.add(nj)
    return tight


def pad_escape(pad, fp, rules: NetRules, pitch: int,
               towards: Optional[Tuple[int, int]] = None,
               then: Optional[Tuple[int, int]] = None, outward: bool = False) -> Optional[List[Tuple[int, int]]]:
    """Where a track may leave an SMD pad: points on the pad's long axis, just
    far enough past either pad end that the track is clear of the neighbouring
    pads (clearance + half width + one cell). The side facing `towards` (the
    nearest other pad of the net) comes first, else the side pointing away
    from the footprint centre. When `towards` sits beside the pad rather than
    off one of its ends (a USB-C receptacle's A6 next to B6), it says nothing
    about the side and `then` (the nearest pad of the net on another
    footprint) decides instead. With outward (a two-pin part: resistor,
    capacitor, LED), the side of the pad facing away from the part is an
    exit too: that is how a designer leaves a chip resistor, straight out of
    its end, rather than off the corners of the pad. None for through-hole
    pads, which can be entered from any side."""
    if pad.GetAttribute() not in (pcbnew.PAD_ATTRIB_SMD, pcbnew.PAD_ATTRIB_CONN):
        return None
    size = pad.GetSize()
    sx, sy = int(size.x), int(size.y)
    if sx <= 0 or sy <= 0:
        return None
    angle = math.radians(pad.GetOrientationDegrees())
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    if sx >= sy:
        axis, half = (cos_a, sin_a), sx / 2
    else:
        axis, half = (-sin_a, cos_a), sy / 2
    reach = half + rules.clearance + rules.width / 2 + pitch
    pos = pad.GetPosition()
    centre = fp.GetPosition() if fp is not None else pos
    if towards is not None and then is not None \
            and abs(axis[0] * (towards[0] - pos.x) + axis[1] * (towards[1] - pos.y)) <= pitch:
        towards = then
    dirs = [(axis[0], axis[1], reach), (-axis[0], -axis[1], reach)]
    if outward:
        # the short axis, on the side away from the part's centre
        nx, ny = -axis[1], axis[0]
        if nx * (pos.x - centre.x) + ny * (pos.y - centre.y) < 0:
            nx, ny = -nx, -ny
        short = min(sx, sy) / 2
        if abs(nx * (pos.x - centre.x) + ny * (pos.y - centre.y)) > short / 2:
            dirs.append((nx, ny, short + rules.clearance + rules.width / 2 + pitch))
    options = []
    for ux, uy, r in dirs:
        ex = pos.x + ux * r
        ey = pos.y + uy * r
        if towards is not None:
            score = -((ex - towards[0]) ** 2 + (ey - towards[1]) ** 2)   # nearer the target first
        else:
            score = (ex - centre.x) ** 2 + (ey - centre.y) ** 2          # away from the centre first
        options.append((score, int(round(ex)), int(round(ey))))
    options.sort(reverse=True)
    return [(ex, ey) for _, ex, ey in options]


_DEBUG = bool(os.environ.get("AUTOROUTER_DEBUG"))

OUTLET_NM = 600_000          # how far past a pad exit stays clear of other nets' vias and tracks
LINK_NM = 4_000_000          # two exits of a net on one layer this close keep the run between them open

PAIR_SUFFIXES = (("+", "-"), ("_P", "_N"), ("_p", "_n"), ("DP", "DN"), ("DP", "DM"), ("D+", "D-"), ("P", "N"))


def _auto_net_parts(name: str) -> Optional[Tuple[str, str, str]]:
    """A net KiCad named after one pin, "Net-(J7-TD+)" or with a sheet path
    "/eth/Net-(J7-TD+)": (head "…Net-(J7-", pin name "TD+", tail ")"); None
    for any other name."""
    i = name.rfind("Net-(")
    if i < 0 or not name.endswith(")"):
        return None
    inner = name[i + 5:-1]
    ref, dash, pin = inner.partition("-")
    if not ref or not dash or not pin:
        return None
    return name[:i + 5] + ref + "-", pin, ")"


def pair_partner(name: str, names: Set[str]) -> Optional[str]:
    """The other net of a differential pair, found by the usual name
    conventions (USB_DP/USB_DN or USB_DM, TX+/TX-, RX_P/RX_N, D+/D-); None if none.
    A net KiCad named after a pin ("Net-(J7-TD+)") is matched on the pin
    name, so Net-(J7-TD+) pairs with Net-(J7-TD-) on the same footprint and
    Net-(U1-DP) with Net-(U1-DM); a pin named only "+" or "P" (a battery's
    "+"/"-") is not a pair."""
    auto = _auto_net_parts(name)
    head, stem, tail = auto if auto else ("", name, "")
    for a, b in PAIR_SUFFIXES:
        for first, second in ((a, b), (b, a)):
            # a whole pin name may be the suffix when it says enough (pins DP
            # and DM), not when it is one sign or letter (a battery's + and -)
            if stem.endswith(first) and len(stem) > len(first) - (1 if auto and len(first) > 1 else 0):
                base = stem[:-len(first)]
                if first in ("P", "N") and (not base or base[-1].isalpha() and base[-1] not in "DXR"):
                    continue                     # STOP/STON are not a pair
                other = head + base + second + tail
                if other in names and other != name:
                    return other
    return None


def _pick_pair_ends(nets: Dict[int, NetInfo], connections: List[Connection]) -> None:
    """Choose which pads a differential pair's run between two footprints
    lands on. A USB-C receptacle has each line twice (A6/B6 for D+, A7/B7
    for D-), and the spanning tree picks whichever is nearest per net on its
    own: the two ends can come out 1.5 mm apart with the other pins between
    them, or swapped so the pair would have to cross. A designer takes the
    two adjacent pins that keep the pair's sides the same at both ends and
    bridges the duplicates at the connector; so here the cross-footprint
    connection of each net is moved to the pins that are closest to the
    partner's without crossing, where the spanning tree allows it."""

    def anchor(code, ci):
        return nets[code].clusters[ci].anchors[0]

    def dist(p, q):
        dx, dy = abs(p[0] - q[0]), abs(p[1] - q[1])
        return max(dx, dy) + min(dx, dy) // 2

    def crosses(p1, p2, q1, q2):
        def orient(a, b, c):
            v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            return (v > 0) - (v < 0)
        return (orient(p1, p2, q1) * orient(p1, p2, q2) < 0
                and orient(q1, q2, p1) * orient(q1, q2, p2) < 0)

    def side_of(code, conn_list, ca, end_a, end_b):
        """Is a tree still spanning with `ca` replaced by (end_a, end_b)?"""
        k = len(nets[code].clusters)
        parent = list(range(k))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for c in conn_list:
            if c is not ca:
                parent[find(c.a)] = find(c.b)
        return find(end_a) == find(ca.a) and find(end_b) == find(ca.b) and find(end_a) != find(end_b)

    by_net: Dict[int, List[Connection]] = {}
    for c in connections:
        by_net.setdefault(c.net, []).append(c)
    for code_a in sorted(by_net):
        net_a = nets[code_a]
        code_b = net_a.partner
        if not code_b or code_b < code_a or code_b not in by_net:
            continue
        net_b = nets[code_b]
        for ca in by_net[code_a]:
            ra1, ra2 = net_a.clusters[ca.a].refs, net_a.clusters[ca.b].refs
            if not ra1 or not ra2 or ra1 & ra2:
                continue                                   # a bridge within one footprint
            cb, flip = None, False
            for c in by_net[code_b]:
                rb1, rb2 = net_b.clusters[c.a].refs, net_b.clusters[c.b].refs
                if rb1 & rb2:
                    continue
                if ra1 & rb1 and ra2 & rb2:
                    cb, flip = c, False
                    break
                if ra1 & rb2 and ra2 & rb1:
                    cb, flip = c, True
                    break
            if cb is None:
                continue
            b1, b2 = (cb.b, cb.a) if flip else (cb.a, cb.b)
            # candidate pads at each end: the net's clusters on the shared footprints
            fp1 = ra1 & net_b.clusters[b1].refs
            fp2 = ra2 & net_b.clusters[b2].refs
            cand_a1 = [ca.a] + [i for i, cl in enumerate(net_a.clusters) if i != ca.a and cl.refs & fp1]
            cand_a2 = [ca.b] + [i for i, cl in enumerate(net_a.clusters) if i != ca.b and cl.refs & fp2]
            cand_b1 = [b1] + [i for i, cl in enumerate(net_b.clusters) if i != b1 and cl.refs & fp1]
            cand_b2 = [b2] + [i for i, cl in enumerate(net_b.clusters) if i != b2 and cl.refs & fp2]
            if len(cand_a1) * len(cand_a2) * len(cand_b1) * len(cand_b2) == 1:
                continue
            best = None
            for a1 in cand_a1:
                for a2 in cand_a2:
                    if (a1, a2) != (ca.a, ca.b) and not side_of(code_a, by_net[code_a], ca, a1, a2):
                        continue
                    for x1 in cand_b1:
                        for x2 in cand_b2:
                            if (x1, x2) != (b1, b2) and not side_of(code_b, by_net[code_b], cb, x1, x2):
                                continue
                            pa1, pa2 = anchor(code_a, a1), anchor(code_a, a2)
                            pb1, pb2 = anchor(code_b, x1), anchor(code_b, x2)
                            score = (crosses(pa1, pa2, pb1, pb2),
                                     dist(pa1, pb1) + dist(pa2, pb2),
                                     dist(pa1, pa2) + dist(pb1, pb2))
                            if best is None or score < best[0]:
                                best = (score, a1, a2, x1, x2)
            _, a1, a2, x1, x2 = best
            for conn, net, e1, e2 in ((ca, net_a, a1, a2), (cb, net_b, *((x2, x1) if flip else (x1, x2)))):
                if (e1, e2) == (conn.a, conn.b):
                    continue
                conn.a, conn.b = e1, e2
                conn.estimate = dist(net.clusters[e1].anchors[0], net.clusters[e2].anchors[0])
                conn.priority = 0 if (net.clusters[e1].tight or net.clusters[e2].tight) else 1



DENSE_PITCH_NM = 700_000     # a row of pins closer than this cannot take a via between two outlets
DENSE_ROW_GAP_NM = 5_000_000 # two such rows this close face each other (a connector, not a QFP)
DEEP_OUTLET_NM = 1_400_000   # every other pin of a dense row keeps vias this far off (staggered depths)
DENSE_OUT_TARGET_NM = 3_000_000   # a channel-side pin whose target is this far past its row's outer side leaves outward
DENSE_OUT_OUTLET_NM = 2_000_000   # ...and keeps its via past both outward neighbours' (0.6 / 1.4 mm)


def _dense_rows(fp) -> Dict[str, Tuple[int, Optional[Tuple[float, float]]]]:
    """For a part with rows of pins too fine for a via between two outlets
    (a 0.4 mm board-to-board connector): pad number -> (index along its
    row, unit vector toward the facing row or None). Rows are the pads'
    lines along x or y; only rows of ten or more count."""
    pads = list(fp.Pads())
    if len(pads) < 20:
        return {}
    out: Dict[str, Tuple[int, Optional[Tuple[float, float]]]] = {}
    for axis in (1, 0):                      # rows along x (same y) first, then along y
        rows: Dict[int, list] = {}
        for pad in pads:
            pp = pad.GetPosition()
            key = (pp.y if axis == 1 else pp.x) // 50_000
            rows.setdefault(key, []).append(pad)
        dense = []
        for key, members in rows.items():
            if len(members) < 10:
                continue
            members.sort(key=lambda q: q.GetPosition().x if axis == 1 else q.GetPosition().y)
            coords = [q.GetPosition().x if axis == 1 else q.GetPosition().y for q in members]
            gaps = sorted(b - a for a, b in zip(coords, coords[1:]))
            if gaps[len(gaps) // 2] < DENSE_PITCH_NM:
                dense.append((key * 50_000, members))
        if not dense:
            continue
        for level, members in dense:
            facing = [lv for lv, _ in dense if lv != level and abs(lv - level) <= DENSE_ROW_GAP_NM]
            inward = None
            if facing:
                other = min(facing, key=lambda lv: abs(lv - level))
                sign = 1.0 if other > level else -1.0
                inward = (0.0, sign) if axis == 1 else (sign, 0.0)
            for i, pad in enumerate(members):
                out[pad.GetNumber()] = (i, inward)
        break
    return out


def _faces_pair(fp, pos, inward: Tuple[float, float], nets) -> bool:
    """Does the pad at pos face a pin of a differential pair across the
    channel of a two-row connector (the nearest pad of the facing row, in
    line with this one within half a millimetre)?"""
    best = None
    for other in fp.Pads():
        q = other.GetPosition()
        vx, vy = q.x - pos.x, q.y - pos.y
        along = vx * inward[0] + vy * inward[1]
        beside = abs(vx * inward[1] - vy * inward[0])
        if 300_000 < along <= DENSE_ROW_GAP_NM and beside < 500_000:
            if best is None or (beside, along) < best[0]:
                best = ((beside, along), other)
    if best is None:
        return False
    net = nets.get(best[1].GetNetCode())
    return bool(net is not None and net.partner and net.route)


# At a dense-row connector whose pair pins fan outward (see _faces_pair), a
# signal pays only a quarter of the plane-layer surcharge inside the box of
# the connector's rows plus DENSE_RELIEF_MARGIN_NM: the pins the fans wall
# in drop to the inner plane layer right there and pass under the fans, as a
# designer runs GNSS_TX / RS485_DE on In2 at a CM5. Power nets, pairs and
# plane nets keep the full surcharge (a +5v run that took the cheap plane
# layer east past the connector left two +5v joins open).
EP_ARRAY_MIN_NM = 2_400_000          # an SMD plane pad this big both ways gets a 2x2 via array
DENSE_RELIEF_MARGIN_NM = 1_500_000   # (the share: astar's relief_share)


BODY_STRAIGHT_NM = 300_000   # the straight neck past an IC pin's pad before the track may turn, when the lane is free
BODY_MIN_PADS = 6           # an IC body: this many SMD pins or more round a package
BODY_BEHIND_NM = 1_500_000   # a body pin's target this far behind the pad (on the body's side) keeps the inward exit
BODY_ROUND_GROUPS = ("signal", "power")   # ...except for these routing groups: they go round the body outside
# A coarse body (an SOIC, not a QFP or a SOT-23): its pin ring spans this
# much both ways and its pins sit this far apart. The room inside such a
# ring is a channel a track could run along, and its pads are wide enough
# to be entered from under the body; both are kept for the pins' own way out.
BODY_MIN_SPAN = 3_000_000
BODY_MIN_PITCH = 1_000_000


def _pin_ring(fp) -> Optional[Tuple[int, int, int, int]]:
    """The nm box of an IC's pin ring: the bounding box of the pad centres
    of a QFP, QFN or SOIC, for telling a pin's inward exit (under the body)
    from its outward one. None for parts with fewer than BODY_MIN_PADS SMD
    pads (a resistor, a crystal) or whose pads lie in one line."""
    pads = [p for p in fp.Pads() if p.GetAttribute() in (pcbnew.PAD_ATTRIB_SMD, pcbnew.PAD_ATTRIB_CONN)]
    if len(pads) < BODY_MIN_PADS:
        return None
    xs = [p.GetPosition().x for p in pads]
    ys = [p.GetPosition().y for p in pads]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    if x1 - x0 < 500_000 or y1 - y0 < 500_000:
        return None
    return x0, y0, x1, y1


def _pin_pitch(fp) -> int:
    """The closest two SMD pad centres of a footprint, in nm (its pin pitch)."""
    pts = [(p.GetPosition().x, p.GetPosition().y) for p in fp.Pads()
           if p.GetAttribute() in (pcbnew.PAD_ATTRIB_SMD, pcbnew.PAD_ATTRIB_CONN)]
    best = 1 << 60
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            d = (pts[i][0] - pts[j][0]) ** 2 + (pts[i][1] - pts[j][1]) ** 2
            if d < best:
                best = d
    return int(math.sqrt(best)) if best < (1 << 60) else 0


def coarse_body(fp, box: Optional[Tuple[int, int, int, int]]) -> bool:
    """An SOIC-like body: a pin ring at least BODY_MIN_SPAN both ways whose
    pins are BODY_MIN_PITCH or more apart (not a QFP, not a SOT-23)."""
    return box is not None and box[2] - box[0] >= BODY_MIN_SPAN and box[3] - box[1] >= BODY_MIN_SPAN \
        and _pin_pitch(fp) >= BODY_MIN_PITCH


def _inward_exit(box: Optional[Tuple[int, int, int, int]], pos, x: int, y: int) -> bool:
    """Does an exit of a pin on an IC's pin ring point under the body:
    inside the ring and nearer its centre than the pad?"""
    if box is None or not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
        return False
    cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    return (x - cx) ** 2 + (y - cy) ** 2 < (pos.x - cx) ** 2 + (pos.y - cy) ** 2


def _faces_row(fp, pad, pos, exit_pt, reach: int = 4_000_000) -> bool:
    """Does leaving the pad toward exit_pt head into another row of the
    footprint's pads close by (the inside of a two-row connector)?"""
    ux, uy = exit_pt[0] - pos.x, exit_pt[1] - pos.y
    norm = math.hypot(ux, uy)
    if not norm:
        return False
    ux, uy = ux / norm, uy / norm
    for other in fp.Pads():
        q = other.GetPosition()
        vx, vy = q.x - pos.x, q.y - pos.y
        along = vx * ux + vy * uy
        if norm < along <= reach and abs(vx * uy - vy * ux) < 1_000_000:
            return True
    return False

def _target_ahead(px: int, py: int, ex: int, ey: int, target: Tuple[int, int],
                  depth_nm: int = 2_000_000, half_nm: int = 750_000) -> bool:
    """Does the net's target pad sit in the lane past this exit (within
    depth ahead, half beside)? The room beyond is then no reason to leave
    the other way: the track ends at that pad. An SOIC power pin with its
    decoupling capacitor right below has the capacitor's ground pad beside
    the lane, which makes the strip look boxed in."""
    dx, dy = ex - px, ey - py
    n = math.hypot(dx, dy) or 1.0
    ux, uy = dx / n, dy / n
    tx, ty = target[0] - ex, target[1] - ey
    along = tx * ux + ty * uy
    beside = abs(ty * ux - tx * uy)
    return -half_nm <= along <= depth_nm and beside <= half_nm


def _room_beyond(grid, own, layer: int, code: int, px: int, py: int, ex: int, ey: int, pitch: int,
                 depth_nm: int = 2_000_000, half_nm: int = 400_000, holders: Optional[dict] = None) -> float:
    """How open the board is past a pad exit: the share of free cells (or the
    net's own) in a 2 mm deep, 0.8 mm wide strip continuing the escape
    direction. Low when a neighbouring part sits right outside the lane.
    With `holders`, the owners met in the strip are collected there."""
    dx, dy = ex - px, ey - py
    n = math.hypot(dx, dy) or 1.0
    ux, uy = dx / n, dy / n
    depth, half = max(1, depth_nm // pitch), max(0, half_nm // pitch)
    free = total = 0
    ahead = depth                                  # free cells straight ahead on the lane centre
    for d in range(1, depth + 1):
        for o in range(-half, half + 1):
            x = ex + (ux * d - uy * o) * pitch
            y = ey + (uy * d + ux * o) * pitch
            cx, cy = grid.cell_x(int(x)), grid.cell_y(int(y))
            total += 1
            if grid.inside(cx, cy) and own[grid.index(layer, cx, cy)] in (0, code):
                free += 1
            else:
                if o == 0 and ahead == depth:
                    ahead = d - 1
                if holders is not None and grid.inside(cx, cy):
                    holders[own[grid.index(layer, cx, cy)]] = holders.get(own[grid.index(layer, cx, cy)], 0) + 1
    if holders is not None:
        holders["ahead"] = round(ahead / depth, 2)
    return free / total if total else 0.0


def _collides(shape, stub, clearance: int) -> bool:
    """Does a copper shape come within clearance of a stub (SHAPE_SEGMENT)?
    Not every SHAPE class accepts another shape in Python (SHAPE_CIRCLE only
    takes a SEG), so fall back to the stub's centreline plus half its width."""
    try:
        return bool(shape.Collide(stub, clearance))
    except TypeError:
        return bool(shape.Collide(stub.GetSeg(), clearance + stub.GetWidth() // 2))


def _shapes_touch(pad_shape, shape, pad) -> bool:
    """Does a pad's copper touch a drawn shape? (Not every pair of SHAPE
    classes collides in Python: the pad's centre decides then.)"""
    for a, b in ((pad_shape, shape), (shape, pad_shape)):
        try:
            return bool(a.Collide(b, 0))
        except TypeError:
            continue
    size = pad.GetSize()
    return bool(shape.Collide(pad.GetPosition(), min(size.x, size.y) // 2))


_CONVEX_PADS = {getattr(pcbnew, n) for n in ("PAD_SHAPE_CIRCLE", "PAD_SHAPE_RECTANGLE", "PAD_SHAPE_RECT",
                                              "PAD_SHAPE_OVAL", "PAD_SHAPE_TRAPEZOID", "PAD_SHAPE_ROUNDRECT",
                                              "PAD_SHAPE_CHAMFERED_RECT") if hasattr(pcbnew, n)}


def _convex_pad(pad, kicad_layer) -> bool:
    """Is the pad's copper on this layer a convex shape (Grid.cells_where's
    convex walk)? Custom pads, and anything not known, are not."""
    try:
        try:
            shape = pad.GetShape(kicad_layer)          # KiCad 9+: per-layer pad stacks
        except TypeError:
            shape = pad.GetShape()
        if shape not in _CONVEX_PADS:
            return False
        if shape == getattr(pcbnew, "PAD_SHAPE_TRAPEZOID", None):
            # a delta past the pad's size crosses the sides over (a bow tie)
            try:
                delta, size = pad.GetDelta(kicad_layer), pad.GetSize(kicad_layer)
            except TypeError:
                delta, size = pad.GetDelta(), pad.GetSize()
            return abs(delta.x) < size.y and abs(delta.y) < size.x
        return True
    except Exception:
        return False


def footprint_of(pad):
    parent = pad.GetParentFootprint()
    if parent is None:
        return None
    try:
        return pcbnew.Cast_to_FOOTPRINT(parent)
    except Exception:
        return parent


def sheet_of(fp) -> str:
    """The schematic sheet a footprint came from, e.g. '/Power/'; '/' is the root."""
    try:
        name = fp.GetSheetname()
    except Exception:
        name = ""
    return name or "/"


def sheets(board) -> List[Tuple[str, int]]:
    """(sheet name, footprint count), sorted by name."""
    counts: Dict[str, int] = {}
    for fp in board.GetFootprints():
        name = sheet_of(fp)
        counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items())


def selection_scope(board, items) -> Tuple[List[str], List[str]]:
    """Footprint references and net names covered by a set of selected board
    items: footprints and pads give footprints, tracks/vias/zones give nets."""
    refs, nets = set(), set()
    for item in items:
        cls = item.GetClass()
        if cls == "FOOTPRINT":
            refs.add(pcbnew.Cast_to_FOOTPRINT(item).GetReference())
        elif cls == "PAD":
            fp = footprint_of(pcbnew.Cast_to_PAD(item))
            if fp is not None:
                refs.add(fp.GetReference())
        else:
            try:
                code = item.GetNetCode()
                if code > 0:
                    nets.add(board.FindNet(code).GetNetname())
            except Exception:
                pass
    return sorted(refs), sorted(nets)


def copper_layers(board, options: NativeOptions) -> List[LayerInfo]:
    """Every enabled copper layer. Layers the options exclude stay in the
    model (a via goes through them, so their copper matters) but are marked
    not routable, so no track is searched on them."""
    stack = list(board.GetEnabledLayers().CuStack())
    layers = []
    for i, lid in enumerate(stack):
        routable = not (options.routable_layers and i < len(options.routable_layers) and not options.routable_layers[i])
        if options.horizontal_layers and i < len(options.horizontal_layers):
            horizontal = bool(options.horizontal_layers[i])
        else:
            horizontal = (i % 2 == 0)
        layers.append(LayerInfo(len(layers), lid, board.GetLayerName(lid), horizontal, routable))
    if not any(l.routable for l in layers):
        for l in layers:
            l.routable = True
    return layers



def ground_plane_layers(board) -> List[int]:
    """Indices (in the copper stack) of the inner layers that are a ground
    plane: a ground net's pour over most of the board. A track there cuts
    the return path of every signal above and below it, so they are left
    out of routing unless the designer asks for them."""
    try:
        box = board.GetBoardEdgesBoundingBox()
        area = float(box.GetWidth()) * float(box.GetHeight())
    except Exception:
        return []
    if area <= 0:
        return []
    stack = list(board.GetEnabledLayers().CuStack())
    out = []
    for i, lid in enumerate(stack):
        if i == 0 or i == len(stack) - 1:
            continue
        for zone in board.Zones():
            if not is_pour(zone) or zone.GetNetCode() <= 0 or not zone.IsOnLayer(lid):
                continue
            if "GND" not in zone.GetNetname().upper():
                continue
            try:
                covered = float(zone.Outline().Area()) / area
            except Exception:
                continue
            if covered >= 0.7:
                out.append(i)
                break
    return out


def mark_plane_layers(board, layers: List[LayerInfo]) -> None:
    """Set plane_net on the inner layers one net's pour covers most of
    (a power plane, say +3.3V on In2): the search charges other nets for
    running there."""
    try:
        box = board.GetBoardEdgesBoundingBox()
        area = float(box.GetWidth()) * float(box.GetHeight())
    except Exception:
        return
    if area <= 0:
        return
    zones = [z for z in board.Zones() if is_pour(z) and z.GetNetCode() > 0]
    for layer in layers[1:-1]:
        cover: Dict[int, float] = {}
        for zone in zones:
            if not zone.IsOnLayer(layer.kicad_id):
                continue
            try:
                cover[zone.GetNetCode()] = cover.get(zone.GetNetCode(), 0.0) + float(zone.Outline().Area()) / area
            except Exception:
                continue
        best = max(cover.items(), key=lambda kv: (kv[1], -kv[0]), default=None)
        if best and best[1] >= 0.7:
            layer.plane_net = best[0]

def _zone_covers(zone, x: int, y: int, margin: int = 0) -> bool:
    """Is the point inside (or within margin of) the zone's outline?"""
    try:
        return bool(zone.Outline().Collide(pcbnew.VECTOR2I(x, y), margin))
    except Exception:
        return False


def _plane_nets(board, layer_of: Dict[int, int]) -> Set[int]:
    """Net codes whose pour (on a routable layer) covers at least half of
    the net's pads, with a via's reach of slack."""
    zones_by_net: Dict[int, list] = {}
    for zone in board.Zones():
        if not is_pour(zone) or zone.GetNetCode() <= 0:
            continue
        if any(l in layer_of for l in zone.GetLayerSet().CuStack()):
            zones_by_net.setdefault(zone.GetNetCode(), []).append(zone)
    pads_by_net: Dict[int, list] = {}
    for pad in board.GetPads():
        if pad.GetNetCode() in zones_by_net:
            pads_by_net.setdefault(pad.GetNetCode(), []).append(pad.GetPosition())
    out: Set[int] = set()
    for code, zones in zones_by_net.items():
        pads = pads_by_net.get(code, [])
        if not pads:
            continue
        covered = sum(1 for pos in pads if any(_zone_covers(z, pos.x, pos.y, 1_500_000) for z in zones))
        if covered * 2 >= len(pads):
            out.add(code)
    return out


def _skip_net(net, options: NativeOptions) -> bool:
    name = net.GetNetname()
    if net.GetNetClassName() in options.ignore_net_classes:
        return True
    return any(fnmatch.fnmatchcase(name, pat) or name == pat for pat in options.skip_nets)


def _assign_groups(board, nets: Dict[int, NetInfo], options: NativeOptions, plane_codes: Set[int]) -> None:
    """Each routed net's routing group and its place in the routing order:
    pairs, nets on memory parts, high-speed names (and every net with an
    impedance or length rule), clocks, routed power nets, the rest."""
    from .. import si
    order = [g for g in (options.route_order or si.DEFAULT_ORDER) if g in si.DEFAULT_ORDER]
    order += [g for g in si.DEFAULT_ORDER if g not in order]
    rank = {g: i for i, g in enumerate(order)}
    patterns = {g: list(si.GROUP_PATTERNS.get(g, [])) + list(options.route_groups.get(g, []))
                for g in si.DEFAULT_ORDER}
    memory_codes: Set[int] = set()
    for fp in board.GetFootprints():
        if si.is_memory_part(fp):
            memory_codes |= {p.GetNetCode() for p in fp.Pads() if p.GetNetCode() > 0}
    tuned = {n for g in options.length_groups for n in g.get("nets", [])}
    for n in nets.values():
        power = any(fnmatch.fnmatchcase(n.name.upper(), pat.upper()) or
                    fnmatch.fnmatchcase(n.name.rsplit("/", 1)[-1].upper(), pat.upper())
                    for pat in options.power_patterns)
        if n.partner or si.matches(n.name, patterns[si.GROUP_PAIRS]):
            group = si.GROUP_PAIRS
        elif si.matches(n.name, patterns[si.GROUP_MEMORY]) or (n.code in memory_codes and not power):
            group = si.GROUP_MEMORY
        elif si.matches(n.name, patterns[si.GROUP_HIGH_SPEED]) or n.name in options.impedance or n.name in tuned:
            group = si.GROUP_HIGH_SPEED
        elif si.matches(n.name, patterns[si.GROUP_CLOCK]):
            group = si.GROUP_CLOCK
        elif power or si.matches(n.name, patterns[si.GROUP_POWER]):
            group = si.GROUP_POWER
        else:
            group = si.GROUP_SIGNAL
        if si.matches(n.name, patterns[si.GROUP_SIGNAL]):
            group = si.GROUP_SIGNAL                 # the user's override
        n.group, n.rank = group, rank[group]


def _pad_component_key(pad) -> Tuple[int, int, int]:
    # Opposite-side SMD pads can share XY and net without being connected.
    return pad.GetPosition().x, pad.GetPosition().y, pad.GetLayer()


def _main_pad_components(board, conn) -> Dict[int, Set[Tuple[int, int, int]]]:
    """Largest connected pad component per net, with a geometric tie-break."""
    main_components = {}
    visited = set()
    for pad in board.GetPads():
        code = pad.GetNetCode()
        pos = _pad_component_key(pad)
        if code <= 0 or (code, pos) in visited:
            continue
        try:
            members = {_pad_component_key(item)
                       for item in connected_items(conn, pad) if item.GetClass() == "PAD"}
        except Exception:
            continue
        members.add(pos)
        visited.update((code, xy) for xy in members)
        previous = main_components.get(code, set())
        if not previous or (-len(members), sorted(members)) < (-len(previous), sorted(previous)):
            main_components[code] = members
    return main_components


def extract(board, options: NativeOptions, status=None, *, bounds_nm=None) -> RoutingProblem:
    t0 = time.time()
    shown = status or (lambda text: None)

    def say(text: str) -> None:
        # each step is a watchdog stage: timed, its stack logged if it stalls,
        # and stopped (Overrun) past the job's hard deadline
        watchdog.stage("board read: " + text)
        watchdog.check()
        shown(text)
    pitch = max(10_000, int(round(options.pitch_mm * 1_000_000)))
    layers = copper_layers(board, options)
    if not layers:
        raise RuntimeError("No routable copper layer is enabled.")
    mark_plane_layers(board, layers)
    layer_of: Dict[int, int] = {l.kicad_id: l.index for l in layers}

    refilled = False                       # the fills (and connectivity) show this job's tracks
    if options.pours_only and (options.repair_islands_only or (options.fanout_vias and options.fanout_only_unconnected)):
        # The pour pass decides which pads still need a via from the pours
        # as the tracks now on the board leave them: refilled, so an island
        # the new tracks cut off the pour shows as one (the fills a board
        # carries are from before this job's tracks).
        say("Refilling the pours...")
        try:
            zones = [z for z in board.Zones() if not z.GetIsRuleArea()]
            if zones:
                zone_filler(board).Fill(board.Zones())
                board.BuildConnectivity()
                refilled = True
        except Exception:
            pass

    outline = pcbnew.SHAPE_POLY_SET()
    if not board_outline(board, outline, True) or outline.OutlineCount() == 0:
        # No usable Edge.Cuts: fall back to the bounding box of what is there.
        bb = board.GetBoardEdgesBoundingBox()
        if bb.GetWidth() <= 0 or bb.GetHeight() <= 0:
            bb = board.ComputeBoundingBox(False)
        if bb.GetWidth() <= 0 or bb.GetHeight() <= 0:
            raise RuntimeError("The board needs a closed outline on Edge.Cuts.")
        outline = pcbnew.SHAPE_POLY_SET()
        outline.NewOutline()
        for x, y in ((bb.GetX(), bb.GetY()), (bb.GetX() + bb.GetWidth(), bb.GetY()),
                     (bb.GetX() + bb.GetWidth(), bb.GetY() + bb.GetHeight()),
                     (bb.GetX(), bb.GetY() + bb.GetHeight())):
            outline.Append(x, y)
    bb = outline.BBox()
    bounds = bounds_nm if bounds_nm is not None else scoped_grid_bounds(board, options, layer_of=layer_of)
    coarse = max(10_000, int(round(getattr(options, "coarse_pitch_mm", 0.0) * 1_000_000)))
    cap_cells = getattr(options, "grid_cells_cap", 0)
    while True:
        ox, oy = bb.GetX() - MARGIN_NM, bb.GetY() - MARGIN_NM
        w = int(math.ceil((bb.GetWidth() + 2 * MARGIN_NM) / pitch)) + 1
        h = int(math.ceil((bb.GetHeight() + 2 * MARGIN_NM) / pitch)) + 1
        full_grid_cells = w * h * len(layers)
        windowed = False
        if bounds is not None:
            x0 = max(0, int(math.floor((bounds[0] - ox) / pitch)))
            y0 = max(0, int(math.floor((bounds[1] - oy) / pitch)))
            x1 = min(w - 1, int(math.ceil((bounds[2] - ox) / pitch)))
            y1 = min(h - 1, int(math.ceil((bounds[3] - oy) / pitch)))
            if x0 < x1 and y0 < y1 and (x1 - x0 + 1) * (y1 - y0 + 1) < w * h:
                ox, oy = ox + x0 * pitch, oy + y0 * pitch
                w, h = x1 - x0 + 1, y1 - y0 + 1
                windowed = True
        if cap_cells and coarse > pitch and w * h * len(layers) > cap_cells:
            # The finer second pass with its opens spread over the board: the
            # read of such a grid (rasters, plane goals, every track claimed
            # for shove) took the whole pass's time on a 200 x 100 mm board
            # and no connection was tried. The pass keeps the first pass's
            # pitch there, with all else it brings (neck width, cheaper
            # vias, either pad end, shove).
            say(f"Grid of {w} x {h} cells per layer at {pitch / 1e6:g} mm is too big to read in this pass's time: "
                f"keeping the {coarse / 1e6:g} mm grid")
            pitch = coarse
            continue
        break
    if windowed:
        say(f"Scoped grid: {w} x {h} cells per layer ({w * h * len(layers) / full_grid_cells:.1%} of full board); "
            f"{options.shove_margin_mm:g} mm routing margin")
    grid = Grid(ox, oy, pitch, w, h, len(layers))
    window = (ox, oy, grid.nm_x(w - 1), grid.nm_y(h - 1))

    # Copper zones: a net with a pour on some layer is a plane net; its pads
    # on other layers can be tied to the plane with a via instead of a track.
    zone_layers: Dict[int, Set[int]] = {}
    for zone in board.Zones():
        if not is_pour(zone) or zone.GetNetCode() <= 0:
            continue
        for lid in zone.GetLayerSet().CuStack():
            if lid in layer_of:
                zone_layers.setdefault(zone.GetNetCode(), set()).add(layer_of[lid])

    # Nets, their rules and the owner maps those rules need. Skipped nets that
    # have a pour stay in the model (so their pads get escapes and vias) but
    # are not routed with tracks.
    say("Reading nets and design rules...")
    hints = BoardHints(board)
    nets: Dict[int, NetInfo] = {}
    # A net whose copper pour lies under at least half of its pads is a plane
    # (a +3V3 layer, a local power pour): its pads get vias to the pour and
    # no tracks are drawn, the way a designer uses a plane.
    plane_codes = _plane_nets(board, layer_of) if options.plane_nets else set()
    # the plane nets' pad vias an earlier pass of this job dropped: movable
    # pieces (a signal walled in by one may rip it up; the pour pass puts it
    # back), so their nets stay in the model even in a pass without pours
    job_items: Set[str] = set(options.movable_uuids)
    locked_items: Set[str] = set(options.locked_uuids)
    job_codes: Set[int] = set()
    if job_items:
        job_codes = {t.GetNetCode() for t in board.GetTracks() if str(t.m_Uuid.AsString()) in job_items}
    # the pours of each plane net, to tell the pads they reach from the strays
    pour_zones: Dict[int, list] = {}
    for zone in board.Zones():
        if is_pour(zone) and zone.GetNetCode() in plane_codes \
                and any(l in layer_of for l in zone.GetLayerSet().CuStack()):
            pour_zones.setdefault(zone.GetNetCode(), []).append(zone)
    user_skipped: Set[int] = set()
    for code, net in board.GetNetsByNetcode().items():
        if code <= 0:
            continue
        if _skip_net(net, options):
            user_skipped.add(code)
        skipped = code in user_skipped or code in plane_codes
        # a plane net the user did not leave to the pours stays in the model
        # in every pass: the pads its pour does not reach are routed
        stray_plane = code in plane_codes and code not in user_skipped
        if skipped and not ((options.fanout_vias or options.repair_islands_only) and code in zone_layers) and code not in job_codes and not stray_plane:
            continue
        nets[code] = NetInfo(code, net.GetNetname(), net_rules(board, net, options, hints), route=not skipped)
    island_stitch = None
    if options.repair_islands_only:
        from .islands import stitch_candidates
        main = _main_pad_components(board, board.GetConnectivity()) if refilled else {}
        island_stitch = (stitch_candidates(board, grid, nets, main)
                         if refilled and options.scope == SCOPE_BOARD else [])
        if not island_stitch:
            say("No isolated copper needs a stitch.")
            # No path will be searched or emitted, so there is no need to
            # rasterize all of the board's existing tracks into owner maps.
            return RoutingProblem(grid, layers, {}, bytearray(grid.plane), {}, [], options,
                                  stats={"stranded_pads": 0, "island_stitch": 0})

    # Controlled impedance: the width each layer needs for the net's target.
    # The search clears for the widest of them; each segment is drawn at its
    # own layer's width. It overrides every other width choice (the finer
    # pass's neck width included): a 90 ohm pair at the wrong width is wrong.
    ds = board.GetDesignSettings()
    for n in nets.values():
        z = options.impedance.get(n.name)
        if not z or not n.route:
            continue
        per_layer = {l.index: int(z["widths"][l.kicad_id]) for l in layers
                     if l.routable and l.kicad_id in z["widths"]}
        if not per_layer:
            continue
        n.layer_widths = per_layer
        n.rules = NetRules(max(max(per_layer.values()), ds.m_TrackMinWidth), n.rules.clearance,
                           n.rules.via_diameter, n.rules.via_drill)
    # Differential pairs: both nets take the net class's pair width and gap
    # (the designer's impedance choice in Board Setup) and are routed together.
    ds = board.GetDesignSettings()
    if options.diff_pairs:
        by_name = {n.name: n for n in nets.values() if n.route}
        for n in list(by_name.values()):
            if n.partner:
                continue
            other = pair_partner(n.name, set(by_name))
            if other is None or by_name[other].partner:
                continue
            m = by_name[other]
            nc = ds.m_NetSettings.GetEffectiveNetClass(n.name)
            width = nc.GetDiffPairWidth() if nc.GetDiffPairWidth() > 0 else n.rules.width
            gap = max(nc.GetDiffPairGap(), n.rules.clearance)
            z = options.impedance.get(n.name)
            if z and z.get("diff"):
                # the coupled run goes on the first routable layer: its sizes
                top = next((l for l in layers if l.routable), layers[0])
                width = int(z["widths"].get(top.kicad_id, width))
                gap = int(z["gaps"].get(top.kicad_id, gap))
            for a, b in ((n, m), (m, n)):
                a.partner = b.code
                a.pair_gap = gap
                a.pair_width = max(width, ds.m_TrackMinWidth)
                a.rules = NetRules(max(width, max(a.layer_widths.values() or [0]), ds.m_TrackMinWidth),
                                   a.rules.clearance, a.rules.via_diameter, a.rules.via_drill)
    _assign_groups(board, nets, options, plane_codes)
    # shove mode in a scoped job: the pairs and length-group nets outside the
    # scope keep their tracks (read as locked copper, not movable paths)
    scope_frozen: Set[int] = _scope_frozen(board, nets, options) if options.shove else set()
    region = _shove_region(board, nets, options)       # ...and the other nets' tracks far from it
    far_kept = 0
    # The board's custom clearance rules (.kicad_dru): nets the rules treat
    # differently (an HV net 8 mm from logic, the nets of a fine-pitch HV part
    # 0.14 mm apart) get owner maps of their own, told apart by a clearance a
    # few nanometres off their class's, and each obstacle is inflated by the
    # clearance the rules ask between it and that map's nets.
    rules = None
    rule_rep: Dict[int, "dru.Item"] = {}       # key clearance -> the moving net as the rules see it
    if getattr(options, "custom_rules", True):
        try:
            rules = dru.for_board(board)
        except Exception as e:
            logger.exception("Reading the custom rules failed")
            say(f"Custom rules: reading the .kicad_dru failed ({e}): net-class clearances only")
            rules = None
        if rules is None and dru.LAST_PROBLEM:
            # never silently: an isolation rule lost here is a safety gap on the board
            logger.warning("%s", dru.LAST_PROBLEM)
            say("Custom rules: " + dru.LAST_PROBLEM)
    net_item: Dict[int, "dru.Item"] = {}
    # each grid layer's canonical name, as a rule's (layer ...) clause names it
    rule_layer: List[str] = []
    for l in layers:
        try:
            rule_layer.append(str(pcbnew.BOARD.GetStandardLayerName(l.kicad_id)))
        except Exception:
            rule_layer.append(l.name)
    sig_layers: List[Optional[str]] = [None]
    if rules is not None and rules.layered:
        seen_prof: Dict[int, str] = {}
        for name in rule_layer:
            seen_prof.setdefault(rules.profile(name), name)
        sig_layers = list(seen_prof.values())
    if rules is not None:
        for code, ni in board.GetNetsByNetcode().items():
            if code > 0:
                net_item[code] = dru.Item(str(ni.GetNetClassName()) or "Default", str(ni.GetNetname()), "", "Track")
        probes = set(net_item.values())
        for pad in board.GetPads():
            fp = pad.GetParentFootprint()
            code = pad.GetNetCode()
            base = net_item.get(code, dru.Item())
            probes.add(rules.normalise(dru.Item(base.netclass, base.netname, fp.GetReference() if fp else "", "Pad")))
        probes = sorted(probes, key=lambda it: (it.netclass, it.netname, it.ref, it.kind))
        for warning in local_clearance_warnings(board, rules, net_item, probes):
            logger.warning("%s", warning)
            say("Custom rules warning: " + warning)
        # (layer inner) / (layer outer) rules: one clearance per layer class.
        # Nets are told apart by what they ask on every routing layer.
        offsets: Dict[int, Dict[tuple, int]] = {}
        for code in sorted(nets):
            n = nets[code]
            me = net_item.get(code, dru.Item())
            sig = tuple(rules.between(me, other, name) for name in sig_layers for other in probes)
            seen = offsets.setdefault(n.rules.clearance, {})
            off = seen.setdefault(sig, len(seen))
            clr = n.rules.clearance + off
            if off:
                n.rules = NetRules(n.rules.width, clr, n.rules.via_diameter, n.rules.via_drill)
            rule_rep.setdefault(clr, me)
        say(f"Custom rules: {len(rules.rules)} clearance rules, "
            f"{sum(len(v) for v in offsets.values())} rule groups of nets")
        for line in rules.skipped:
            logger.warning("custom rule not used by the router: %s", line)
        if rules.skipped:
            say(f"Custom rules: {len(rules.skipped)} not fully used by the router "
                f"({'; '.join(rules.skipped[:2])}{'; ...' if len(rules.skipped) > 2 else ''})")

    def rule_clearance(key_clr: int, other, fallback: int, layer: Optional[int] = None) -> int:
        """The clearance between the nets of an owner map (by its key's
        clearance) and an obstacle item on a grid layer (None: the strictest
        over the layers, as a via spanning them needs); fallback without rules."""
        if rules is None or other is None:
            return fallback
        me = rule_rep.get(key_clr)
        if me is None:
            return fallback
        return rules.between(me, other, rule_layer[layer] if layer is not None else None)

    pair_cache: Dict[Tuple[int, int, Optional[int]], int] = {}

    def track_pair(key_clr: int, code: int, layer: Optional[int] = None) -> int:
        """The clearance the nets of an owner map keep from a routed track of
        net `code` on a grid layer (None: the strictest over the layers)."""
        ck = (key_clr, code, layer)
        got = pair_cache.get(ck)
        if got is None:
            fallback = max(key_clr, nets[code].rules.clearance if code in nets else 0)
            got = rule_clearance(key_clr, net_item.get(code), fallback, layer)
            pair_cache[ck] = got
        return got

    def pad_item(pad, code: int):
        if rules is None:
            return None
        fp = pad.GetParentFootprint()
        base = net_item.get(code, dru.Item())
        return rules.normalise(dru.Item(base.netclass, base.netname, fp.GetReference() if fp else "", "Pad"))

    def track_item(code: int, kind: str = "Track"):
        if rules is None:
            return None
        base = net_item.get(code, dru.Item())
        return rules.normalise(dru.Item(base.netclass, base.netname, "", kind))
    # Connections that end on fine-pitch pins are routed at the board's
    # narrowest pre-defined width (the neck width), as a designer would, so
    # the escapes and the tracks between the pins have room. Those widths
    # need owner maps of their own.
    keys = {n.rules.key for n in nets.values()}
    # Signal vias need their own clearance footprint; growing the rounded
    # track map a second time can close otherwise legal narrow via sites.
    if options.allow_vias and not options.pours_only:
        keys.update((n.rules.via_diameter, n.rules.clearance) for n in nets.values())
    for n in nets.values():
        if n.partner:
            keys.add((2 * (n.pair_width or n.rules.width) + n.pair_gap, n.rules.clearance))
    if options.neck_down:
        for n in nets.values():
            narrow = neck_width(board, n.rules)
            if narrow < n.rules.width:
                keys.add((narrow, n.rules.clearance))
    keys = sorted(keys) or [(board.GetDesignSettings().m_TrackMinWidth, board.GetDesignSettings().m_MinClearance)]
    owners = {key: grid.new_owner_map() for key in keys}
    via_block = bytearray(grid.plane)
    ds = board.GetDesignSettings()
    edge_clr = max(ds.m_CopperEdgeClearance, 0)

    hole_clr = max(getattr(ds, "m_HoleClearance", 0), 0)
    hole_to_hole = max(getattr(ds, "m_HoleToHoleMin", 0), 0)
    pth_clr = int(getattr(options, "pth_hole_clearance_mm", 0.0) * 1_000_000)
    max_via_drill = max([n.rules.via_drill for n in nets.values()] or [0])

    def block_vias_near_hole(x: int, y: int, hole_radius: int) -> None:
        """No via may drill within the hole-to-hole minimum of this hole."""
        r = hole_radius + hole_to_hole + max_via_drill // 2
        for idx in grid.disc_cells(0, x, y, r):
            via_block[idx] = 1

    def clearance_of(code: int) -> int:
        return nets[code].rules.clearance if code in nets else ds.m_MinClearance

    def item_clearance(item, kicad_layer: int, code: int) -> int:
        """The clearance KiCad applies to this item: local overrides and net
        class included, which is what the DRC will measure against."""
        try:
            own = item.GetOwnClearance(kicad_layer)
        except Exception:
            own = 0
        return max(own, clearance_of(code))

    # Paths run between cell centres, and a diagonal step passes up to a few
    # micrometres closer to an obstacle than either of its end cells. A small
    # safety margin on every obstacle keeps the DRC exact.
    safety = max(pitch // 5, 10_000)

    # Isolation rings open toward the pads the placement already put inside
    # the gap: an 8 mm HV-to-logic rule on a board whose logic pads sit 3 mm
    # from an HV part would otherwise wall those pads in. Behind each such
    # pad (on the side away from the obstacle) a widening corridor is freed,
    # never closer to the obstacle than the pad itself; everywhere else the
    # ring keeps the rule's full width ("no closer than the placement
    # already is", per direction).
    RING_BUCKET = 5_000_000
    RING_FAN = 1_000_000            # how fast the corridor behind a pad widens
    # A pad opens a ring only on the copper layers it is on: an SMD part on
    # F.Cu sitting over a locked In2.Cu lane is no reason to let another
    # net's via come closer to that lane on In2.Cu (it did, 0.2 mm from a
    # 1.0 mm inner-layer rule). Each entry carries the pad's layer mask.
    all_layers_mask = (1 << len(layers)) - 1
    ring_pads: Dict[int, Dict[Tuple[int, int], List[Tuple[int, int, int, int, int, int]]]] = {}
    if rules is not None:
        for pad in board.GetPads():
            code = pad.GetNetCode()
            if code not in nets:
                continue
            bb = pad.GetBoundingBox()
            if pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                mask = all_layers_mask                 # its hole is on every layer, as the pad claims are
            else:
                mask = 0
                for l in pad.GetLayerSet().CuStack():
                    if l in layer_of:
                        mask |= 1 << layer_of[l]
            if not mask:
                continue
            pb = (bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom(), code, mask)
            buckets = ring_pads.setdefault(nets[code].rules.clearance, {})
            for bx in range(pb[0] // RING_BUCKET, pb[2] // RING_BUCKET + 1):
                for by in range(pb[1] // RING_BUCKET, pb[3] // RING_BUCKET + 1):
                    buckets.setdefault((bx, by), []).append(pb)

    def _box_dist(box, x: float, y: float) -> float:
        return math.hypot(max(0, box[0] - x, x - box[2]), max(0, box[1] - y, y - box[3]))

    def ring_close(key_clr: int, box, reach: int, code: int, layer: Optional[int] = None) -> List[Tuple[tuple, float]]:
        """(pad box, distance) of the pads of other nets in the owner map's
        rule group within reach of an obstacle's box, on a grid layer (None:
        on any layer)."""
        buckets = ring_pads.get(key_clr)
        if not buckets:
            return []
        bit = all_layers_mask if layer is None else 1 << layer
        x0, y0, x1, y1 = box[0] - reach, box[1] - reach, box[2] + reach, box[3] + reach
        out, seen = [], set()
        for bx in range(x0 // RING_BUCKET, x1 // RING_BUCKET + 1):
            for by in range(y0 // RING_BUCKET, y1 // RING_BUCKET + 1):
                for pb in buckets.get((bx, by), ()):
                    if pb[4] == code or not (pb[5] & bit) or pb in seen:
                        continue
                    seen.add(pb)
                    dx = max(0, pb[0] - box[2], box[0] - pb[2])
                    dy = max(0, pb[1] - box[3], box[1] - pb[3])
                    d = math.hypot(dx, dy)
                    if d < reach:
                        out.append((pb, d))
        return out

    def ring_free(key_clr: int, r: int, box, code: int, layer: Optional[int] = None):
        """None, or a function taking a ring's cells (track centres within r
        of the obstacle's box) and returning them without the corridors
        behind the map's pads that already sit inside the ring. layer: the
        grid layer of the ring's cells; only pads on that layer open one."""
        if box is None:
            return None
        close = ring_close(key_clr, box, r, code, layer)
        if not close:
            return None
        cones = []
        for pb, d in close:
            lo = d - pitch                       # no track centre closer to the obstacle than this
            reach = r - d + RING_FAN             # the corridor lies within this of the pad
            cones.append((pb, d, lo, (pb[0] - reach, pb[1] - reach, pb[2] + reach, pb[3] + reach)))
        ox, oy, gp, gw, plane = grid.ox, grid.oy, grid.pitch, grid.w, grid.plane

        def freed(x: int, y: int, row_cones) -> bool:
            do = None
            for pb, d, lo, bb in row_cones:
                if not (bb[0] <= x <= bb[2]):
                    continue
                if do is None:
                    do = _box_dist(box, x, y)
                if do >= lo and _box_dist(pb, x, y) + d <= do + RING_FAN:
                    return True
            return False

        def keep_row(out, a: int, n: int) -> None:
            """cells a .. a+n-1 of one row."""
            rest = a % plane
            cy, cx0 = divmod(rest, gw)
            y = oy + cy * gp
            row_cones = [c for c in cones if c[3][1] <= y <= c[3][3]]
            if not row_cones:
                out.extend(range(a, a + n))
                return
            lo_x = min(c[3][0] for c in row_cones)
            hi_x = max(c[3][2] for c in row_cones)
            for k in range(n):
                x = ox + (cx0 + k) * gp
                if lo_x <= x <= hi_x and freed(x, y, row_cones):
                    continue
                out.append(a + k)

        def keep(cells):
            out: List[int] = []
            spans = getattr(cells, "spans", None)
            if spans is not None:                  # a SpanCells holds its cells as spans only
                for a, b in spans:
                    keep_row(out, a, b - a)
                return out
            rest = cells
            # loose cells, grouped by runs of one row
            i, n = 0, len(rest)
            while i < n:
                j = i + 1
                while j < n and rest[j] == rest[j - 1] + 1 and rest[j] // gw == rest[i] // gw:
                    j += 1
                keep_row(out, rest[i], j - i)
                i = j
            return out
        return keep

    cache = getattr(options, "_raster_cache", None)
    cache_limit = max(0, int(options.raster_cache_mb * 1024 * 1024))
    if cache is None or cache.max_bytes != cache_limit:
        cache = options._raster_cache = RasterCache(cache_limit)
    cache_start = cache.hits, cache.misses
    raster_grid = grid.ox, grid.oy, grid.pitch, grid.w, grid.h, grid.layers

    def claim(layer: int, code: int, cells_for, own_clr: Optional[int] = None, item=None, floor_clr: int = 0,
              box=None, exact: bool = False, geometry=None) -> None:
        """cells_for(r) -> cells; one radius per owner map. item: the obstacle
        as the custom rules see it (then the rules' clearance replaces the net
        classes', floor_clr kept as a minimum: a hole's clearance). box: the
        obstacle's bounding box, rasterized by row spans when a rule's
        clearance is wide (isolation gaps of millimetres); exact: cells_for
        is fast at any radius (a straight track's capsule), so the box only
        places the ring's per-direction cut."""
        if own_clr is None:
            own_clr = clearance_of(code)
        def raw(radius, wide_box=False):
            build = (lambda: grid.rounded_box_cells(layer, box, radius)) if wide_box else (lambda: cells_for(radius))
            key = ("box", box) if wide_box else geometry
            return cache.get((raster_grid, layer, key, radius), build) if key is not None and cache.max_bytes and not wide_box and key[0] != "segment" else build()
        done: Dict[Tuple[int, bool], List[int]] = {}       # maps of the same radius share the cells
        for (width, clearance), own in owners.items():
            plain = max(clearance, own_clr)
            need = max(rule_clearance(clearance, item, plain, layer), floor_clr)
            r = need + width // 2 + safety
            isolation = need > plain and need >= WIDE_RULE_NM
            wide = box is not None and isolation
            cut = ring_free(clearance, r, box, code, layer) if wide else None
            ck = (r, wide, clearance if cut else None)
            cells = done.get(ck)
            if cells is None:
                cells = raw(r, wide and not exact)
                if cut:
                    cells = cut(cells)
                done[ck] = cells
            if isolation:
                if cut:                            # the corridors keep the plain clearance
                    r_plain = max(plain, floor_clr) + width // 2 + safety
                    grid.mark(own, raw(r_plain), code if code > 0 and code in nets else BLOCKED)
                grid.block(own, cells)             # no net of this map may come that close
            else:
                grid.mark(own, cells, code if code > 0 and code in nets else BLOCKED)

    # Board edge: everything outside, plus the edge clearance band.
    say("Rasterizing the board outline...")
    rings = _poly_rings(outline)
    main_outline, holes = rings[0]
    for extra, _ in rings[1:]:
        pass                                            # multiple outlines: route inside the first
    outline_pts = tuple(main_outline)
    hole_pts = tuple(tuple(hole) for hole in holes)
    edge_cells0: Dict[int, List[int]] = {}
    for (width, _), _own in owners.items():
        if width not in edge_cells0:
            r = edge_clr + width // 2
            outline_key = (raster_grid, 0, "outline", outline_pts, hole_pts, r)
            edge_cells0[width] = cache.get(
                outline_key,
                lambda r=r: grid.outside_polygon_cells(0, main_outline, holes, r),
            )
    for layer in layers:
        delta = layer.index * grid.plane
        shifted = ({w: OffsetCells(c, delta) for w, c in edge_cells0.items()}
                   if delta else edge_cells0)
        for (width, _), own in owners.items():
            grid.mark(own, shifted[width], BLOCKED)
    first_map = owners[keys[0]]
    for idx in range(grid.plane):
        if first_map[idx] == BLOCKED:
            via_block[idx] = 1

    # Temporary keepouts for this run (the assistant's "avoid" areas).
    for x0, y0, x1, y1 in options.keepouts:
        for layer in layers:
            bounds = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            for (width, _), own in owners.items():
                radius = width // 2 + safety
                cells = grid.cells_where(layer.index,
                                         (bounds[0] - radius, bounds[1] - radius,
                                          bounds[2] + radius, bounds[3] + radius),
                                         lambda x, y: True)
                grid.mark(own, cells, BLOCKED)
            for idx in grid.cells_where(layer.index, bounds, lambda x, y: True):
                via_block[idx % grid.plane] = 1

    # Layer-specific copper restrictions share the normal owner maps.
    for spec, bounds, margin, selected in constraints.rectangles(options.layer_keepouts, layers):
        if spec.get("nets") or spec.get("groups"):
            raise ValueError("layer_keepouts apply to all nets; use via_keepouts for net/group selection")
        for li in selected:
            for (width, _), own in owners.items():
                r = width // 2 + safety + margin
                cells = grid.cells_where(li, (bounds[0]-r,bounds[1]-r,bounds[2]+r,bounds[3]+r), lambda x,y: True)
                grid.mark(own, cells, BLOCKED)
    # Through vias cross every copper layer. A restriction on any named layer
    # applies to their full barrel, even if that layer is not routable.
    net_via_blocks = {}
    specs = list(constraints.rectangles(options.via_keepouts, layers))
    mask_cache = {}
    for code, net in nets.items():
        matched = tuple(i for i, (spec, _, _, selected) in enumerate(specs) if selected and constraints.applies(spec, net))
        if not matched:
            continue
        key = matched, net.rules.via_diameter
        if key not in mask_cache:
            mask = bytearray(grid.plane)
            for i in matched:
                _, bounds, margin, _ = specs[i]
                r = net.rules.via_diameter // 2 + safety + margin
                for cell in grid.cells_where(0, (bounds[0]-r,bounds[1]-r,bounds[2]+r,bounds[3]+r), lambda x,y: True):
                    mask[cell] = 1
            mask_cache[key] = mask
        net_via_blocks[code] = mask_cache[key]

    # Rule areas (keepouts), the footprints' included.
    for zone in rule_areas(board):
        zl = [layer_of[l] for l in zone.GetLayerSet().CuStack() if l in layer_of]
        if not zl:
            continue
        zrings = _poly_rings(zone.Outline())
        if zone.GetDoNotAllowTracks():
            for pts, zholes in zrings:
                for li in zl:
                    claim(li, 0, lambda r, pts=pts, zholes=zholes, li=li:
                          grid.polygon_cells(li, pts, zholes, r))
        if zone.GetDoNotAllowVias():
            for pts, zholes in zrings:
                for idx in grid.polygon_cells(0, pts, zholes, 0):
                    via_block[idx] = 1

    reserved_pours = []
    if options.protect_pour_regions:
        say("Reserving copper pour regions...")
        reserved_pours = list(protected_pour_regions(board, layer_of))
        for li, code, area in reserved_pours:
            watchdog.tick()
            for pts, holes in _poly_rings(area):
                claim(li, code, lambda r, li=li, pts=pts, holes=holes:
                      grid.polygon_cells(li, pts, holes, r))

    # Pads: obstacles for other nets, targets for their own.
    say("Rasterizing pads...")
    pad_cells: Dict[int, List[Tuple[object, Set[int], Tuple[int, int], str]]] = {}
    tight_by_fp: Dict[int, Set[str]] = {}
    dense_by_fp: Dict[str, Dict[str, Tuple[int, Optional[Tuple[float, float]]]]] = {}
    fanned_out: Dict[str, List[Tuple[int, int]]] = {}   # ref -> pair pins _faces_pair sent outward
    ring_by_fp: Dict[str, Optional[Tuple[int, int, int, int]]] = {}   # IC bodies: the pad ring, by reference
    coarse_by_fp: Dict[str, bool] = {}                                # ...which of them are SOIC-like
    body_layers: Dict[str, Set[int]] = {}                             # ...and the layers the coarse ones' pins are on
    pending = []
    pad_copper: Dict[Tuple[int, int, int], Set[int]] = {}   # (net, pad x, pad y) -> cells inside its copper
    # Every piece of copper as a KiCad shape, in 2 mm buckets per layer, for
    # exact collision tests when planning pad escapes.
    BUCKET = 2_000_000
    copper: Dict[Tuple[int, int, int], List[Tuple[object, int, int]]] = {}

    def add_copper(layer: int, shape, code: int, clr: int, box, item=None) -> None:
        bx0, by0 = box[0] // BUCKET, box[1] // BUCKET
        bx1, by1 = box[2] // BUCKET, box[3] // BUCKET
        for bx in range(bx0, bx1 + 1):
            for by in range(by0, by1 + 1):
                copper.setdefault((layer, bx, by), []).append((shape, code, clr, item))

    def copper_near(layer: int, box) -> List[Tuple[object, int, int, object]]:
        out = []
        for bx in range(box[0] // BUCKET, box[2] // BUCKET + 1):
            for by in range(box[1] // BUCKET, box[3] // BUCKET + 1):
                out.extend(copper.get((layer, bx, by), ()))
        return out
    # Escape necks use exact shapes rather than only the owner maps. Include
    # the reserved territories here too, so a narrow pad stub cannot carve
    # a route through a foreign pour's wall.
    for li, code, area in reserved_pours:
        if area.OutlineCount():
            add_copper(li, area, code, clearance_of(code), _box(area))
    small_pad_r: List[Optional[int]] = [None]     # via radius + 50 µm round a small SMD pad (once)
    for pad in board.GetPads():
        watchdog.tick()                                  # the hard stop reaches into a long step
        code = pad.GetNetCode()
        pl = [layer_of[l] for l in pad.GetLayerSet().CuStack() if l in layer_of]
        attr = pad.GetAttribute()
        if attr in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
            pl = [l.index for l in layers]               # a hole goes through every layer
        if not pl:
            continue
        pos = pad.GetPosition()
        centre = (grid.cell_x(pos.x), grid.cell_y(pos.y))
        own_cells: Set[int] = set()
        drill = pad.GetDrillSize()
        hole_radius = max(drill.x, drill.y) // 2 if attr in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH) else 0
        for li in pl:
            kicad_layer = layers[li].kicad_id
            shape = pad.GetEffectiveShape(kicad_layer)
            box = _box(shape)
            clr = item_clearance(pad, kicad_layer, code)
            p_item = pad_item(pad, code)
            convex = _convex_pad(pad, kicad_layer)
            add_copper(li, shape, code if code in nets else 0, clr, box, p_item)
            claim(li, code, lambda r, shape=shape, box=box, li=li, convex=convex:
                  grid.cells_where(li, (box[0] - r, box[1] - r, box[2] + r, box[3] + r),
                                   lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), r), convex), clr, p_item, box=box, geometry=shape_key(shape))
            if hole_radius:
                # the hole itself, under the hole-clearance rule, on every layer
                # (inner layers may carry no annular ring at all)
                claim(li, code, lambda r, li=li: grid.disc_cells(li, pos.x, pos.y, hole_radius + r),
                      max(clr, hole_clr, pth_clr if attr == pcbnew.PAD_ATTRIB_PTH else 0), p_item,
                      max(hole_clr, pth_clr if attr == pcbnew.PAD_ATTRIB_PTH else 0),
                      box=(pos.x - hole_radius, pos.y - hole_radius, pos.x + hole_radius, pos.y + hole_radius))
            if code in nets:
                inside = grid.cells_where(li, box, lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), 0), convex)
                own_cells.update(inside)
                if grid.inside(*centre):
                    own_cells.add(grid.index(li, *centre))
        if attr == pcbnew.PAD_ATTRIB_SMD and not options.via_in_small_pads and nets:
            # No via drilled into a small SMD pad, its own net's included: an open
            # via there wicks the solder off the joint (a 0603 cap, a SOT-23 pin).
            # Exposed and thermal pads (both sides >= via_in_pad_min_mm, 1.5 mm: a 3225 crystal pad is not one) keep their vias.
            size = pad.GetSize()
            if min(size.x, size.y) < int(options.via_in_pad_min_mm * 1_000_000):
                shape0 = pad.GetEffectiveShape(layers[pl[0]].kicad_id)
                box0 = _box(shape0)
                if small_pad_r[0] is None:          # once: the largest via any net may drill
                    small_pad_r[0] = max(n.rules.via_diameter for n in nets.values()) // 2 + 50_000
                r_via = small_pad_r[0]
                # a convex pad is walked by rows (its edge cells per row), not one collision per cell
                for idx in grid.cells_where(0, (box0[0] - r_via, box0[1] - r_via, box0[2] + r_via, box0[3] + r_via),
                                            lambda x, y: shape0.Collide(pcbnew.VECTOR2I(x, y), r_via),
                                            _convex_pad(pad, layers[pl[0]].kicad_id)):
                    via_block[idx] = 1
        if hole_radius:
            block_vias_near_hole(pos.x, pos.y, hole_radius)
            if attr == pcbnew.PAD_ATTRIB_PTH and pth_clr and pl:
                # the fab's plated-hole rule binds both ways: a via's hole keeps
                # that far from the plated pad's copper too, which can be more
                # than the copper clearance the via barrel already keeps
                r_hole = pth_clr + max_via_drill // 2 + safety
                r_copper = max(n.rules.via_diameter for n in nets.values()) // 2 + clearance_of(code) if nets else 0
                if r_hole > r_copper:
                    kicad_layer = layers[pl[0]].kicad_id
                    shape = pad.GetEffectiveShape(kicad_layer)
                    box = _box(shape)
                    for idx in grid.cells_where(0, (box[0] - r_hole, box[1] - r_hole, box[2] + r_hole, box[3] + r_hole),
                                                lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), r_hole)):
                        via_block[idx] = 1
        if code in nets:
            pending.append((pad, code, pl, pos, own_cells, centre))
            pad_copper.setdefault((code, pos.x, pos.y), set()).update(own_cells)

    # Existing tracks and vias.
    say("Rasterizing existing tracks...")
    existing_vias: Dict[int, List[Tuple[int, int]]] = {}     # net code -> via centres, for idempotent pours
    net_segs: Dict[int, List[Tuple[int, int, int, int]]] = {}  # net code -> track end points (pad-to-via ties)
    fixed_vias: Dict[int, List] = {}
    movable: Dict[int, List] = {}      # shove mode: net code -> unlocked tracks and vias the router may move
    fixed_tracks: Dict[int, List] = {} # ...and the locked ones of those nets (they still join pads)
    for n_item, item in enumerate(board.GetTracks()):
        if n_item % 200 == 0:
            watchdog.check()
        code = item.GetNetCode()
        cls = item.GetClass()
        if cls == "PCB_VIA":
            pos = item.GetPosition()
            existing_vias.setdefault(code, []).append((pos.x, pos.y))
        elif cls in ("PCB_TRACK", "PCB_ARC"):
            st, en = item.GetStart(), item.GetEnd()
            net_segs.setdefault(code, []).append((st.x, st.y, en.x, en.y))
        # shove mode: an unlocked track of a routable net enters the model as a
        # movable path (claimed by the router, rip-up-able), but stays in the
        # exact-shape copper index so pad escapes are planned around it
        is_movable = False
        if options.shove and code in nets and nets[code].route and cls in ("PCB_TRACK", "PCB_VIA"):
            # the pour passes rip nothing up: every track is fixed copper there
            far = options.pours_only
            if not far and region is not None and code not in region[0] and not item.IsLocked():
                bb = item.GetBoundingBox()
                far = not region[1]((bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom()))
                far_kept += far
            if windowed and not far:
                box = _bbox(item)
                far = box[0] < window[0] or box[1] < window[1] or box[2] > window[2] or box[3] > window[3]
                far_kept += far
            if far or item.IsLocked() or code in scope_frozen or \
                    (locked_items and str(item.m_Uuid.AsString()) in locked_items):
                fixed_tracks.setdefault(code, []).append(item)
            else:
                movable.setdefault(code, []).append(item)
                is_movable = True
        elif job_items and code in nets and not nets[code].route and cls in ("PCB_TRACK", "PCB_VIA") \
                and str(item.m_Uuid.AsString()) in job_items and not item.IsLocked() \
                and str(item.m_Uuid.AsString()) not in locked_items:
            movable.setdefault(code, []).append(item)
            is_movable = True
        if cls == "PCB_VIA":
            if not is_movable:
                fixed_vias.setdefault(code, []).append(item)
            vl = [layer_of[l] for l in item.GetLayerSet().CuStack() if l in layer_of]
            hole = item.GetDrillValue() // 2
            for li in vl:
                kicad_layer = layers[li].kicad_id
                try:
                    radius = item.GetWidth(kicad_layer) // 2      # KiCad 9+: per-layer via size
                except TypeError:
                    radius = item.GetWidth() // 2
                clr = item_clearance(item, kicad_layer, code)
                v_item = track_item(code, "Via")
                add_copper(li, pcbnew.SHAPE_CIRCLE(pcbnew.VECTOR2I(pos.x, pos.y), radius), code if code in nets else 0, clr,
                           (pos.x - radius, pos.y - radius, pos.x + radius, pos.y + radius), v_item)
                if not is_movable:
                    claim(li, code, lambda r, li=li, radius=radius: grid.disc_cells(li, pos.x, pos.y, radius + r), clr, v_item,
                          box=(pos.x - radius, pos.y - radius, pos.x + radius, pos.y + radius))
            if is_movable:
                continue
            for layer in layers:                         # the hole goes through everything
                claim(layer.index, code, lambda r, li=layer.index: grid.disc_cells(li, pos.x, pos.y, hole + r),
                      max(hole_clr, clearance_of(code)), track_item(code, "Via"), hole_clr)
            block_vias_near_hole(pos.x, pos.y, hole)
        else:
            li = layer_of.get(item.GetLayer())
            if li is None:
                continue
            shape = item.GetEffectiveShape()
            box = _box(shape)
            t_item = track_item(code)
            add_copper(li, shape, code if code in nets else 0, item_clearance(item, item.GetLayer(), code), box, t_item)
            if is_movable:
                continue
            if cls == "PCB_TRACK":
                # a straight track: its capsule in Python, not a KiCad
                # collision call per cell (a routed board read back with
                # 8 mm isolation rings once spent 15 minutes here)
                a, b, hw = item.GetStart(), item.GetEnd(), item.GetWidth() // 2
                claim(li, code, lambda r, li=li, a=a, b=b, hw=hw:
                      grid.segment_cells(li, a.x, a.y, b.x, b.y, hw + r),
                      item_clearance(item, item.GetLayer(), code), t_item, box=box, exact=True,
                      geometry=("segment", a.x, a.y, b.x, b.y, hw))
            else:
                claim(li, code, lambda r, shape=shape, box=box, li=li:
                      grid.cells_where(li, (box[0] - r, box[1] - r, box[2] + r, box[3] + r),
                                       lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), r)),
                      item_clearance(item, item.GetLayer(), code), t_item, box=box, geometry=shape_key(shape))

    # Copper graphics and text (board and footprint level): netless obstacles.
    say("Rasterizing copper graphics...")
    items = list(board.GetDrawings())
    tie_graphics = {}
    for fp in board.GetFootprints():
        graphics = list(fp.GraphicalItems())
        items.extend(graphics)
        if fp.IsNetTie():
            groups = {frozenset([pad.GetNumber()] + [other.GetNumber() for other in fp.GetNetTiePads(pad)])
                      for pad in fp.Pads()}
            for item in graphics:
                tie_graphics[str(item.m_Uuid.AsString())] = (list(fp.Pads()), groups)
    for item in items:
        watchdog.tick()                                  # the hard stop reaches into a long step
        for layer in layers:
            if not item.IsOnLayer(layer.kicad_id):
                continue
            try:
                shape = item.GetEffectiveShape(layer.kicad_id)
            except TypeError:
                shape = item.GetEffectiveShape()
            box = _box(shape)
            if box[2] - box[0] > 50_000_000 and box[3] - box[1] > 50_000_000:
                continue                                 # a huge frame: not a routing obstacle
            # A declared net-tie bridge belongs to both of its pad nets
            # inside their attachment area. Keep each pad's existing owner
            # cells there; do not turn the bridge into free copper for other
            # nets or erase obstacles already present before this graphic.
            pad_exits = []
            tie = tie_graphics.get(str(item.m_Uuid.AsString()))
            if tie:
                pads, groups = tie
                touching = [pad for pad in pads if pad.IsOnLayer(layer.kicad_id)
                            and shape.Collide(pad.GetEffectiveShape(layer.kicad_id), 0)]
                allowed = {str(pad.m_Uuid.AsString()) for group in groups
                           if len([pad for pad in touching if pad.GetNumber() in group]) >= 2
                           for pad in touching if pad.GetNumber() in group}
                for pad in touching:
                    if str(pad.m_Uuid.AsString()) not in allowed or pad.GetNetCode() <= 0:
                        continue
                    pad_shape = pad.GetEffectiveShape(layer.kicad_id)
                    pb = _box(pad_shape)
                    for key, owner in owners.items():
                        radius = key[0] // 2 + max(key[1], ds.m_MinClearance) + safety
                        cells = grid.cells_where(layer.index,
                            (pb[0]-radius,pb[1]-radius,pb[2]+radius,pb[3]+radius),
                            lambda x,y: pad_shape.Collide(pcbnew.VECTOR2I(x,y),radius))
                        pad_exits.extend((owner,idx,pad.GetNetCode()) for idx in cells
                                         if owner[idx] == pad.GetNetCode())
            add_copper(layer.index, shape, 0, ds.m_MinClearance, box)
            claim(layer.index, 0, lambda r, shape=shape, box=box, li=layer.index:
                  grid.cells_where(li, (box[0] - r, box[1] - r, box[2] + r, box[3] + r),
                                   lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), r)))
            for owner, idx, code in pad_exits:
                owner[idx] = code

    # Openings drawn on a solder mask layer (a logo, an exposed strip, a
    # custom pad's window): copper under one is bare, and DRC reports the
    # opening when it uncovers two nets ("solder mask aperture bridges items
    # with different nets"). A designer keeps tracks out of such windows. An
    # opening over the pads of one net belongs to that net; any other is
    # closed to tracks and vias on the outer copper layer below it.
    mask_openings = 0
    for mask_id, cu_id in ((pcbnew.F_Mask, pcbnew.F_Cu), (pcbnew.B_Mask, pcbnew.B_Cu)):
        if cu_id not in layer_of:
            continue
        li = layer_of[cu_id]
        side_pads = None
        for item in items:
            if not item.IsOnLayer(mask_id) or item.IsOnLayer(cu_id):
                continue
            try:
                shape = item.GetEffectiveShape(mask_id)
            except TypeError:
                shape = item.GetEffectiveShape()
            box = _box(shape)
            if box[2] - box[0] > 50_000_000 and box[3] - box[1] > 50_000_000:
                continue
            if side_pads is None:
                side_pads = [(p, _box(p.GetEffectiveShape(cu_id))) for p in board.GetPads() if p.IsOnLayer(cu_id)]
            under = {p.GetNetCode() for p, pb in side_pads
                     if pb[0] <= box[2] and pb[2] >= box[0] and pb[1] <= box[3] and pb[3] >= box[1]
                     and _shapes_touch(p.GetEffectiveShape(cu_id), shape, p)}
            # ...or to the pour it uncovers (a logo opened over the ground fill)
            mx, my = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
            if not under:
                under = {z.GetNetCode() for z in board.Zones()
                         if not z.GetIsRuleArea() and z.IsOnLayer(cu_id) and z.GetNetCode() > 0
                         and _zone_covers(z, mx, my)}
            if len(under) > 1:
                continue                                 # it bridges two nets as drawn: nothing to keep
            owner = next(iter(under)) if under else 0
            if owner <= 0 or owner not in nets:
                owner = 0
            mask_openings += 1
            add_copper(li, shape, owner, ds.m_MinClearance, box)
            claim(li, owner, lambda r, shape=shape, box=box, li=li:
                  grid.cells_where(li, (box[0] - r, box[1] - r, box[2] + r, box[3] + r),
                                   lambda x, y: shape.Collide(pcbnew.VECTOR2I(x, y), r)),
                  own_clr=ds.m_MinClearance)

    if _DEBUG and mask_openings:
        print(f"[mask] {mask_openings} solder mask openings kept clear of other nets", flush=True)

    # Pad escapes, now that every other piece of copper is on the maps: a stub
    # from the pad centre along the pad axis to an exit point, used only when
    # that lane is free of other nets' copper.
    say("Planning pad escapes...")
    problem_escape_sides: Dict[Tuple[str, str], Tuple[int, int]] = {}
    escape_stats: Dict[str, int] = {"straight": 0, "jog": 0, "jog_at_end": 0, "lane_blocked": 0}
    exit_owner: Dict[int, int] = {}            # exit cell -> net, to keep lanes apart
    outlets: List[Tuple[int, int, int, int, int, int]] = []   # (net, pad x, pad y, exit x, exit y, stub width)
    link_exits: List[Tuple[int, str, int, int, int, int]] = []   # (net, footprint, layer, exit x, exit y, stub width)
    # Other nets' track centrelines keep out of the first 0.6 mm past an exit
    # (per layer cell: the net it is kept for), so a neighbour's track hugging
    # the pad row cannot wall a pin in. Clearance zones may still overlap it.
    lane_guard = array("i", [0]) * grid.size
    # A fine-pitch IC pin's via site: the spot right at its exit where a
    # designer drops the pin's via (a USB hub's PWR_EN / nOC pins go down
    # there and run on an inner layer). The outlet lane above is a soft
    # charge, so a neighbour's track with no cheaper way past (a power stub
    # bending across the next pin's exit, a signal squeezed between the pin
    # row and a capacitor) took that spot and walled the pin in for good.
    # No other net's centreline may come within a via's reach of the exit
    # cell on the pad's layer; where two pins' sites meet, the cell stays
    # soft (the outlet lanes' charge).
    site_guard = array("i", [0]) * grid.size
    pin_sites: List[Tuple[int, int, int, int, int]] = []    # (net, layer, exit x, exit y, radius)
    max_width = max([n.rules.width for n in nets.values()] or [0])
    positions_by_net: Dict[int, List[Tuple[int, int]]] = {}
    refs_by_net: Dict[int, List[str]] = {}
    for pad, code, pl, pos, own_cells, centre in pending:
        watchdog.tick()                                  # the hard stop reaches into a long step
        positions_by_net.setdefault(code, []).append((pos.x, pos.y))
        fp = footprint_of(pad)
        refs_by_net.setdefault(code, []).append(fp.GetReference() if fp else "")
    board_conn = board.GetConnectivity()
    # A differential pair leaves a part side by side: the side its partner's
    # pin on the same footprint was given (the first of the two decides by
    # room), per (footprint, net): unit direction from the pad to its exit.
    # Chosen one pin at a time by local room, the two pins of a pair can be
    # sent opposite ways (one under the body, one out), and the coupled run
    # then has no common side to start from.
    pair_sides: Dict[Tuple[str, int], Tuple[float, float]] = {}

    def _already_wired(pad) -> bool:
        """Is the pad joined to tracks or vias on the board already? Its exit
        then needs no outlet reservation (in shove mode those tracks may
        move, so every pad keeps one)."""
        if options.shove:
            return False
        try:
            return any(item.GetClass() in ("PCB_TRACK", "PCB_VIA", "PCB_ARC") for item in connected_items(board_conn, pad))
        except Exception:
            return False

    def _touched_by_job(pad) -> bool:
        """Is the pad joined to a track or via an earlier pass of this job dropped?"""
        try:
            return any(str(item.m_Uuid.AsString()) in job_items for item in connected_items(board_conn, pad))
        except Exception:
            return False

    fit_sizes = board_sizes(board)
    fit_widths = sorted(set(fit_sizes["track_widths"]) | set(class_widths(board)))

    def centre_fit(pad, pos, pl, code: int, width: int) -> int:
        """The widest stub width up to `width` whose copper at the pad centre
        keeps its clearance to every other net's copper (checked exactly, as
        the DRC would): `width` itself, else a pre-defined or net-class width,
        else the pad's own narrow side (copper the pad already is)."""
        rules = nets[code].rules
        reach = width // 2 + rules.clearance + 2 * safety
        box = (pos.x - reach, pos.y - reach, pos.x + reach, pos.y + reach)
        nearby = [(shape, other_clr, other_item, li) for li in pl
                  for shape, other, other_clr, other_item in copper_near(li, box) if other != code]
        if not nearby:
            return width
        at = pcbnew.VECTOR2I(pos.x, pos.y)

        def clear(w: int) -> bool:
            dot = pcbnew.SHAPE_SEGMENT(at, at, w)
            for shape, other_clr, other_item, li in nearby:
                need = rule_clearance(rules.clearance, other_item, max(rules.clearance, other_clr), li) + safety
                if _collides(shape, dot, need):
                    return False
            return True
        if clear(width):
            return width
        floor_w = fit_sizes["min_track_width"]
        candidates = {w for w in fit_widths if floor_w <= w < width}
        if 0 < floor_w < width:
            candidates.add(floor_w)
        try:
            angle = pad.GetOrientationDegrees() % 90
            if angle < 1e-6 or angle > 90 - 1e-6:
                b = _box(pad.GetEffectiveShape(layers[pl[0]].kicad_id))
                narrow = min(b[2] - b[0], b[3] - b[1]) // 10_000 * 10_000
                if floor_w <= narrow < width:
                    candidates.add(narrow)
        except Exception:
            pass
        for w in sorted(candidates, reverse=True):
            if clear(w):
                escape_stats["centre_fit"] = escape_stats.get("centre_fit", 0) + 1
                return w
        return min(candidates) if candidates else width

    for pad, code, pl, pos, own_cells, centre in pending:
        watchdog.tick()                                  # the hard stop reaches into a long step
        fp = footprint_of(pad)
        net = nets[code]
        if not net.route and not options.fanout_vias and not (job_items and _touched_by_job(pad)):
            # a plane net in the model only for its movable vias: a pad with
            # none of them gets no escape lane (those exist for the via alone)
            pad_cells.setdefault(code, []).append((pad, own_cells, centre, fp.GetReference() if fp else "", False))
            continue
        own = owners[net.rules.key]
        wants_outlet = net.route and not _already_wired(pad)
        stub_w = net.rules.width
        others = [q for q in positions_by_net[code] if q != (pos.x, pos.y)]
        towards = min(others, key=lambda q: (q[0] - pos.x) ** 2 + (q[1] - pos.y) ** 2) if others else None
        ref = fp.GetReference() if fp else ""
        abroad = [q for q, r in zip(positions_by_net[code], refs_by_net[code]) if r != ref]
        then = min(abroad, key=lambda q: (q[0] - pos.x) ** 2 + (q[1] - pos.y) ** 2) if abroad else None
        two_pin = options.outward_exits and fp is not None and sum(1 for _ in fp.Pads()) <= 2
        # The side is chosen by the net's nearest pad on another footprint:
        # a chip's power pin leaves toward its decoupling capacitor, not
        # toward the same-net pin round the corner of the chip (those two
        # are joined outside, or by the plane). A same-footprint pad decides
        # only when the net has no other part.
        target = then if then is not None else towards
        escapes = pad_escape(pad, fp, net.rules, pitch, target, outward=two_pin)
        if escapes and fp is not None and options.neck_down:
            key = fp.GetReference()
            if key not in tight_by_fp:
                # neighbours closer than width + 2 * clearance + a cell of slack
                tight_by_fp[key] = tight_pads(fp, net.rules.width + 2 * net.rules.clearance + pitch + 60_000)
            if pad.GetNumber() in tight_by_fp[key]:
                stub_w = neck_width(board, net.rules)
        # Whatever leaves this pad (an escape stub, or a fanout via's stub and
        # a route from the centre cell when no lane is free) starts at the pad
        # centre, inside the pad's own cells, where the owner maps see only
        # this net. A stub wider than fits there grazed the neighbouring pin:
        # a 0.5 mm +3V3 stub on a 0.35 mm MSOP pin at 0.5 mm pitch came within
        # 0.075 mm of pin 2. The stub gets the widest width that clears.
        stub_w = centre_fit(pad, pos, pl, code, stub_w)
        # A narrow neck needs a narrow exit, too: sizing its offset and
        # obstacle check for the trunk can place the exit inside nearby copper.
        if escapes and stub_w < net.rules.width:
            escapes = pad_escape(pad, fp, replace(net.rules, width=stub_w), pitch, target, outward=two_pin)
        pad_key = (fp.GetReference() if fp else "", pad.GetNumber())
        remembered = options.escape_sides.get(pad_key)
        # A pin of a dense two-row connector: the pins alternate between
        # leaving outward and into the channel between the rows, and
        # neighbours on one side keep their vias at different depths, so
        # every pin has a lane of its own past the others' vias (a designer
        # fans such a connector out that way; a via dropped right past one
        # outlet would wall the next pin in)
        if fp is not None and ref not in dense_by_fp:
            dense_by_fp[ref] = _dense_rows(fp)
        dense_info = dense_by_fp.get(ref, {}).get(pad.GetNumber()) if fp is not None else None
        outlet_len = OUTLET_NM
        if dense_info is not None and dense_info[1] is not None and net.partner and dense_info[0] % 2 == 1 \
                and _faces_pair(fp, pos, dense_info[1], nets):
            # a pair pin sent outward below (_faces_pair), noted whichever
            # way its side is settled (a later pass keeps the remembered one)
            fanned_out.setdefault(ref, []).append((pos.x, pos.y))
        if dense_info is not None:
            outlet_len = DEEP_OUTLET_NM if (dense_info[0] // 2) % 2 else OUTLET_NM
        partner_side = pair_sides.get((ref, net.partner)) if (net.partner and ref and escapes) else None
        if partner_side is not None:
            # the escape running the partner's way, if this pad has one
            def _along(e):
                dx, dy = e[0] - pos.x, e[1] - pos.y
                norm = math.hypot(dx, dy) or 1.0
                return (dx * partner_side[0] + dy * partner_side[1]) / norm
            if max(_along(e) for e in escapes) < 0.7:
                partner_side = None
        # A pin of an IC body (QFP, QFN, SOIC): one of its two exits points
        # under the body. Known before the side is chosen, since a side an
        # earlier pass remembered is a body pin's side all the same.
        body_pin = False
        inward = [False, False]
        if escapes and len(escapes) == 2 and fp is not None:
            if ref not in ring_by_fp:
                ring_by_fp[ref] = _pin_ring(fp)
            inward = [_inward_exit(ring_by_fp[ref], pos, ex, ey) for ex, ey in escapes]
            body_pin = inward[0] != inward[1]
            if body_pin and ref not in coarse_by_fp:
                coarse_by_fp[ref] = coarse_body(fp, ring_by_fp[ref])
            if body_pin and coarse_by_fp[ref]:
                body_layers.setdefault(ref, set()).update(pl)
        if escapes and len(escapes) >= 2 and remembered is not None:
            # an earlier pass of this job chose the side before its vias went
            # in; keep it, so those vias do not flip the choice
            escapes.sort(key=lambda e: (e[0] - remembered[0]) ** 2 + (e[1] - remembered[1]) ** 2)
        elif escapes and len(escapes) >= 2 and partner_side is not None:
            escapes.sort(key=lambda e: -_along(e))
            if _DEBUG:
                print(f"[escape] {net.name} {ref}.{pad.GetNumber()} leaves with its pair partner: "
                      f"({escapes[0][0] / 1e6:.2f},{escapes[0][1] / 1e6:.2f})", flush=True)
        elif escapes and len(escapes) == 2 and dense_info is not None and dense_info[1] is not None:
            inward = dense_info[1]

            def _inward(e):
                dx, dy = e[0] - pos.x, e[1] - pos.y
                norm = math.hypot(dx, dy) or 1.0
                return (dx * inward[0] + dy * inward[1]) / norm
            want_in = dense_info[0] % 2 == 1
            if want_in and net.partner and _faces_pair(fp, pos, inward, nets):
                # a pair whose pin faces another pair's pin across the
                # channel: both would share the one 3 mm channel and one
                # loses its coupling (TRD2 against TRD0 on a CM5); the
                # designer fans both outward, side by side
                want_in = False
            elif want_in and not net.partner and net.group != "power" and target is not None \
                    and ((target[0] - pos.x) * inward[0] + (target[1] - pos.y) * inward[1]) < -DENSE_OUT_TARGET_NM:
                # a plain signal whose far end lies past the outer side of
                # its row does not cross the channel between the rows: the
                # designer takes it outward (CAN_SCK, LED2/LED3, GPIO7 on a
                # CM5) and keeps the channel for the nets that cross it. Its
                # neighbours leave outward too, so its via goes deeper than
                # either of theirs (the designer's sit 0.8 to 2.7 mm off).
                want_in = False
                outlet_len = DENSE_OUT_OUTLET_NM
            escapes.sort(key=lambda e: (-_inward(e) if want_in else _inward(e)))
            if _DEBUG:
                print(f"[dense] {net.name} {ref}.{pad.GetNumber()} pin {dense_info[0]} leaves "
                      f"{'inward' if want_in else 'outward'}, vias {outlet_len / 1e6:.1f} mm off", flush=True)
        elif escapes and len(escapes) == 2:
            # A pin of an IC body (QFP, QFN, SOIC) leaves outward on its own
            # layer, as a designer draws it, even when the net's other pad
            # lies on the far side of the chip: the inward exit ends under
            # the body, where only a via (or a run across the body) gets
            # out. Inward stays first when the target itself sits in that
            # lane within 2 mm (a same-net pin across an SOIC), or, for a
            # net of the groups routed first (pairs, memory, high speed,
            # clocks), well behind the pad on the body's side: the way
            # round the chip is the long one, and a designer spends the
            # room for vias under the body on those nets; a plain signal or
            # power track goes round outside.
            behind = False
            if body_pin and target is not None and net.group not in BODY_ROUND_GROUPS:
                ox, oy = escapes[1 if inward[0] else 0]
                norm = math.hypot(ox - pos.x, oy - pos.y) or 1.0
                behind = ((target[0] - pos.x) * (ox - pos.x) + (target[1] - pos.y) * (oy - pos.y)) / norm < -BODY_BEHIND_NM
            if body_pin and inward[0] and not behind \
                    and not (target is not None and _target_ahead(pos.x, pos.y, escapes[0][0], escapes[0][1], target)):
                escapes.reverse()
                inward.reverse()
                if _DEBUG:
                    print(f"[body] {net.name} {ref}.{pad.GetNumber()} leaves outward first", flush=True)
            # The side the nearest pad of the net points to comes first, but
            # not when the lane beyond it is boxed in (a crystal or resistor
            # right outside a QFP row) while the other side is open: a
            # designer takes the open side, often under the body to a via.
            holders = [{}, {}]
            room = [1.0 if target is not None and _target_ahead(pos.x, pos.y, ex, ey, target)
                    else _room_beyond(grid, own, pl[0], code, pos.x, pos.y, ex, ey, pitch, holders=h)
                    for (ex, ey), h in zip(escapes, holders)]
            if _DEBUG:
                print(f"[room] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} "
                      + " | ".join(f"({ex / 1e6:.2f},{ey / 1e6:.2f}) room {r:.2f} "
                                   + str({(nets[h].name if h in nets else h): c for h, c in hd.items()})
                                   for (ex, ey), r, hd in zip(escapes, room, holders)), flush=True)
            # (a body pin turns inward only when the way out is nearly shut:
            # a part right outside the row with under a third of the strip
            # free, or a crowded strip with less than 1 mm free straight
            # ahead; with more, the track leaves and turns along the row)
            if body_pin and not inward[0]:
                boxed = room[0] < 0.35 or (room[0] < 0.6 and holders[0].get("ahead", 1.0) < 0.5)
            else:
                boxed = room[0] < 0.6
            if boxed and room[1] > room[0] + 0.25:
                escapes.reverse()
            elif fp is not None and room[1] >= 0.8 and _faces_row(fp, pad, pos, escapes[0]) \
                    and not _faces_row(fp, pad, pos, escapes[1]):
                # a two-row connector: the channel between the rows is the
                # other row's way out too; the pins leave outward when they can
                escapes.reverse()
        if escapes and len(escapes) >= 2 and net.route and fp is not None:
            # An exit must not land on another pad of the net on the same
            # part: a flow-through ESD array has each line on two pins facing
            # each other across the body, and a pin that followed its pair
            # partner's side pointed straight into its twin. The search then
            # met the twin's copper at the exit cell and counted the two pins
            # joined with no track between them (TRD0 left open at U202). Such
            # a pin leaves the other way; the twins are joined straight
            # across, pad to pad, as a designer runs the line through the part.
            twins = [q for q in fp.Pads() if q.GetNetCode() == code
                     and (q.GetPosition().x, q.GetPosition().y) != (pos.x, pos.y)]

            def _lands_on_twin(e):
                stub = pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(pos.x, pos.y), pcbnew.VECTOR2I(e[0], e[1]), stub_w)
                for q in twins:
                    for li in pl:
                        kid = layers[li].kicad_id
                        if q.IsOnLayer(kid) and _collides(q.GetEffectiveShape(kid), stub, 0):
                            return True
                return False
            if twins:
                free = [e for e in escapes if not _lands_on_twin(e)]
                if free and len(free) < len(escapes):
                    if _DEBUG:
                        print(f"[escape] {net.name} {ref}.{pad.GetNumber()} exit would land on a twin pad: "
                              f"leaves by ({free[0][0] / 1e6:.2f},{free[0][1] / 1e6:.2f})", flush=True)
                    escapes = free
        if escapes:
            problem_escape_sides[pad_key] = escapes[0]
            if net.partner and ref and (ref, code) not in pair_sides:
                dx, dy = escapes[0][0] - pos.x, escapes[0][1] - pos.y
                norm = math.hypot(dx, dy) or 1.0
                pair_sides[(ref, code)] = (dx / norm, dy / norm)
        exit_cells: Set[int] = set()
        chosen: List[Tuple[int, int, int, int, int, int, list]] = []
        # A pin of an IC body runs straight on past its pad before it turns,
        # where the lane is free: a designer fans a QFP out with a short
        # straight neck on every pin, not with a bend at the pad's end. The
        # longer stub is tried first on an outward side, the plain one after.
        tries = [(k, e) for k, e in enumerate(escapes or [])]
        if escapes and body_pin and net.route and BODY_STRAIGHT_NM:
            tries = []
            for k, (ex, ey) in enumerate(escapes):
                if not _inward_exit(ring_by_fp[ref], pos, ex, ey):
                    n_ = math.hypot(ex - pos.x, ey - pos.y) or 1.0
                    tries.append((k, (int(round(ex + (ex - pos.x) / n_ * BODY_STRAIGHT_NM)),
                                      int(round(ey + (ey - pos.y) / n_ * BODY_STRAIGHT_NM)))))
                tries.append((k, (ex, ey)))
        sides_done: Set[int] = set()
        for side_k, (ex, ey) in tries:
            if side_k in sides_done:
                continue
            # Snap the exit to the grid by flooring on both axes, so the pins
            # of one row all shift the same way and keep their pitch.
            ecx = int(math.floor((ex - grid.ox) / pitch))
            ecy = int(math.floor((ey - grid.oy) / pitch))
            if not grid.inside(ecx, ecy):
                continue
            gx, gy = grid.nm_x(ecx), grid.nm_y(ecy)
            # the grid search must be able to start on the exit cell
            escape_owners = owners.get((stub_w, net.rules.clearance), own)
            if any(escape_owners[grid.index(li, ecx, ecy)] not in (0, code) for li in pl):
                if _DEBUG:
                    holder = [escape_owners[grid.index(li, ecx, ecy)] for li in pl]
                    print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} exit cell "
                          f"({gx / 1e6:.2f},{gy / 1e6:.2f}) taken by {[nets[h].name if h in nets else h for h in holder]}", flush=True)
                continue
            # nor may it be another pad's exit cell of the same net: two
            # resistors end to end (R511.2 facing R514.1, 0.6 mm apart) both
            # snapped onto the cell between them, the two pads' clusters
            # shared it, the search joined them with a zero-length path, and
            # the cell keeps one pad's stub only: the other pad was left
            # unconnected with no open connection reported (RADAR_TX_OUT).
            # This pin leaves the other way, or from its centre, and the
            # search draws the short link between the two.
            if any(grid.index(li, ecx, ecy) in net.endpoints
                   and net.endpoints[grid.index(li, ecx, ecy)][2:4] != (pos.x, pos.y) for li in pl):
                if _DEBUG:
                    print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} exit cell "
                          f"({gx / 1e6:.2f},{gy / 1e6:.2f}) is another pad's exit of the net", flush=True)
                continue
            # The stub is checked exactly, as the DRC would (the escape lane may
            # legally be narrower than what the owner maps assume). A single
            # straight piece from the pad centre to the grid cell is preferred,
            # as a designer would draw it; if that grazes a neighbour, the
            # on-axis piece plus a short jog is tried.
            margin = stub_w // 2 + net.rules.clearance + 2 * safety
            lane_box = (min(pos.x, ex, gx) - margin, min(pos.y, ey, gy) - margin,
                        max(pos.x, ex, gx) + margin, max(pos.y, ey, gy) + margin)
            nearby = [(shape, other, other_clr, other_item, li) for li in pl
                      for shape, other, other_clr, other_item in copper_near(li, lane_box) if other != code]

            def lane_clear(shapes):
                for shape, other, other_clr, other_item, li in nearby:
                    need = rule_clearance(net.rules.clearance, other_item, max(net.rules.clearance, other_clr), li) + safety
                    if any(_collides(shape, stub, need) for stub in shapes):
                        if _DEBUG:
                            print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} lane to "
                                  f"({gx / 1e6:.2f},{gy / 1e6:.2f}) grazes {nets[other].name if other in nets else other}", flush=True)
                        return False
                return True

            # The stub runs at 0, 45 or 90 degrees like hand-drawn copper: the
            # grid cell is seldom exactly on the pad axis, so the small offset
            # is taken up by a 45-degree jog, hidden inside the pad when the
            # lane allows it, else at the exit end.
            stub_shapes = None
            for at_end in (False, True):
                pts = jog(pos.x, pos.y, gx, gy, at_end=at_end)
                shapes = [pcbnew.SHAPE_SEGMENT(pcbnew.VECTOR2I(*pts[k]), pcbnew.VECTOR2I(*pts[k + 1]), stub_w)
                          for k in range(len(pts) - 1)]
                if lane_clear(shapes):
                    stub_shapes = shapes
                    ex, ey = pts[1] if len(pts) == 3 else (gx, gy)    # the exit point: the jog, or the cell
                    kind = "jog_at_end" if at_end else ("jog" if len(pts) == 3 else "straight")
                    escape_stats[kind] += 1
                    if _DEBUG:
                        print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} {kind} "
                              f"pad ({pos.x / 1e6:.3f},{pos.y / 1e6:.3f}) cell ({gx / 1e6:.2f},{gy / 1e6:.2f})", flush=True)
                    break
            if stub_shapes is None:
                escape_stats["lane_blocked"] += 1
                if _DEBUG:
                    print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} lane blocked "
                          f"pad ({pos.x / 1e6:.3f},{pos.y / 1e6:.3f}) cell ({gx / 1e6:.2f},{gy / 1e6:.2f})", flush=True)
                continue
            # and this lane's clearance zone must not cover another net's exit
            width, clearance = net.rules.key
            zone_r = max(clearance, ds.m_MinClearance) + width // 2 + safety + stub_w // 2
            zone = []
            for li in pl:
                zone += grid.segment_cells(li, pos.x, pos.y, ex, ey, zone_r)
                zone += grid.segment_cells(li, ex, ey, gx, gy, zone_r)
            if any(exit_owner.get(idx, code) != code for idx in zone):
                if _DEBUG:
                    print(f"[escape] {net.name} {fp.GetReference() if fp else '?'}.{pad.GetNumber()} exit "
                          f"({gx / 1e6:.2f},{gy / 1e6:.2f}) covers another net's exit", flush=True)
                continue
            chosen.append((ex, ey, ecx, ecy, gx, gy, stub_shapes))
            sides_done.add(side_k)
            # plane-net pads keep both exits: the fanout via goes to whichever
            # side still has room for it once the signals are routed (in a
            # pass without pours a pad is here for its movable via alone: one
            # exit, the via's side, so the other lane stays open for signals)
            if not (options.dual_escapes or (not net.route and code in zone_layers and options.fanout_vias)):
                break
        if chosen:
            half = stub_w // 2
            if body_pin and coarse_by_fp[ref] and net.route and len(chosen) == 1:
                # A coarse body's pin is entered from its chosen side only.
                # The pad's own copper is free ground to the search, so a
                # route could otherwise come in under the body, cross the
                # pad and leave by the outward exit (the trim at the pad
                # then keeps the inward entry): the escape side would be
                # planned for nothing, and an SOIC's power pin got its
                # track along the inside of the pin row. The half of the
                # pad behind its centre, seen from the exit, is a wall; the
                # exit stub (claimed next) and the pad centre stay the
                # net's own. (A QFP pin is too narrow to enter that way.)
                gx, gy = chosen[0][4], chosen[0][5]
                dx, dy = gx - pos.x, gy - pos.y
                norm = math.hypot(dx, dy) or 1.0
                wall = []
                for idx in own_cells:
                    _, cx, cy = grid.unpack(idx)
                    if ((grid.nm_x(cx) - pos.x) * dx + (grid.nm_y(cy) - pos.y) * dy) / norm < -(pitch // 2):
                        wall.append(idx)
                for own_map in owners.values():
                    grid.mark(own_map, wall, BLOCKED)
                escape_stats["walled"] = escape_stats.get("walled", 0) + 1
            # With dual escapes (the pipeline's pass for the nets left open)
            # both sides are exits and the search leaves by whichever is
            # cheaper; only the stub of the exit a route uses is written.
            for ex, ey, ecx, ecy, gx, gy, stub_shapes in chosen:
                for li in pl:
                    idx = grid.index(li, ecx, ecy)
                    exit_cells.add(idx)
                    exit_owner[idx] = code
                    net.endpoints[idx] = (ex, ey, pos.x, pos.y, stub_w)
                    # The stub (pad centre -> exit point -> grid cell) is this net's
                    # copper, with the track's own half width: nobody else may come
                    # within clearance of the escape lane.
                    claim(li, code, lambda r, li=li, ex=ex, ey=ey, gx=gx, gy=gy, half=half:
                          grid.segment_cells(li, pos.x, pos.y, ex, ey, r + half)
                          + grid.segment_cells(li, ex, ey, gx, gy, r + half), None, track_item(code))
                    for stub in stub_shapes:
                        add_copper(li, stub, code, net.rules.clearance, lane_box, track_item(code))
                    # ...and the first 0.6 mm past the exit is reserved for this
                    # net where it is still free: a neighbour's track hugging
                    # the pad row would otherwise wall the pin in.
                    if wants_outlet and towards is not None:
                        dx, dy = gx - pos.x, gy - pos.y
                        norm = math.hypot(dx, dy) or 1.0
                        fx, fy = int(round(gx + dx / norm * OUTLET_NM)), int(round(gy + dy / norm * OUTLET_NM))
                        r = max(net.rules.clearance, ds.m_MinClearance) + max_width // 2 + safety + half
                        for idx in grid.segment_cells(li, gx, gy, fx, fy, r):
                            cur = lane_guard[idx]
                            lane_guard[idx] = code if cur in (0, code) else -1   # two outlets: nobody's lane
                if wants_outlet and towards is not None:
                    outlets.append((code, pos.x, pos.y, gx, gy, stub_w, outlet_len))
                    link_exits.append((code, ref, pl[0], gx, gy, stub_w))
                    # The outlet's first exit is also where the pin drops its
                    # via: keep other nets' centrelines out of that spot on
                    # the layers the pad is not on, or an inner-layer track
                    # running across the pin row leaves the pin no via site.
                    ex, ey, ecx, ecy, gx, gy, _ = chosen[0]
                    dx, dy = gx - pos.x, gy - pos.y
                    norm = math.hypot(dx, dy) or 1.0
                    fx, fy = int(round(gx + dx / norm * OUTLET_NM)), int(round(gy + dy / norm * OUTLET_NM))
                    r = max(net.rules.clearance, ds.m_MinClearance) + max_width // 2 + safety + half
                    for li in range(grid.layers):
                        if li in pl:
                            continue
                        for idx in grid.segment_cells(li, gx, gy, fx, fy, r):
                            cur = lane_guard[idx]
                            lane_guard[idx] = code if cur in (0, code) else -1
                    if body_pin and not coarse_by_fp.get(ref) and dense_info is None and len(pl) == 1:
                        site_r = net.rules.via_diameter // 2 + max(net.rules.clearance, ds.m_MinClearance) \
                            + stub_w // 2 + safety
                        pin_sites.append((code, pl[0], gx, gy, site_r))
            target_cells = exit_cells
            centre = (chosen[0][2], chosen[0][3])
        else:
            target_cells = own_cells
            # No escape lane: the route leaves from the cell at the pad
            # centre, which is seldom on the pad axis. A fine-pitch pin keeps
            # the neck width there too, or a power track as wide as the pin
            # sits off-centre and grazes the neighbouring pad.
            for li in pl:
                if grid.inside(*centre):
                    net.endpoints[grid.index(li, *centre)] = (pos.x, pos.y, pos.x, pos.y, stub_w)
        pad_cells.setdefault(code, []).append((pad, target_cells, centre, fp.GetReference() if fp else "",
                                               stub_w < net.rules.width))

    for code, li, gx, gy, site_r in pin_sites:
        for idx in grid.disc_cells(li, gx, gy, site_r):
            cur = site_guard[idx]
            site_guard[idx] = code if cur in (0, code) else -1
    escape_stats["via_sites"] = len(pin_sites)

    # Outlet guards: the first 0.6 mm past each exit must stay free of other
    # nets' via barrels (and their holes), or a neighbour's via dropped right
    # past the exit boxes the pin in (a QFP pin whose escape then has nowhere
    # to go). Tracks may still pass there at normal clearance.
    via_guard = array("i", [0]) * grid.plane
    max_via_d = max([n.rules.via_diameter for n in nets.values()] or [0])
    for code, px, py, gx, gy, stub_w, outlet_len in outlets:
        dx, dy = gx - px, gy - py
        norm = math.hypot(dx, dy) or 1.0
        fx, fy = int(round(gx + dx / norm * outlet_len)), int(round(gy + dy / norm * outlet_len))
        reach = max(max_via_d // 2 + clearance_of(code), max_via_drill // 2 + hole_clr) + stub_w // 2 + safety + pitch
        for idx in grid.segment_cells(0, gx, gy, fx, fy, reach):
            cur = via_guard[idx]
            via_guard[idx] = code if cur in (0, code) else -1
    # ...but a pin keeps the line of its own outlet as a via site where its
    # guard overlaps a neighbour's: at a 0.5 mm QFN pitch the guards of
    # adjacent pins cover each other's outlets end to end, and a cell marked
    # nobody's (-1) refused the pin its own via too (a USB hub's PWR_EN / nOC
    # pins, which a designer takes down through staggered vias right past the
    # pad, were left open). A via centred on its own outlet line leaves the
    # neighbour's straight outlet its clearance; where two lines' cells meet,
    # the cell stays nobody's.
    core: Dict[int, int] = {}
    for code, px, py, gx, gy, stub_w, outlet_len in outlets:
        dx, dy = gx - px, gy - py
        norm = math.hypot(dx, dy) or 1.0
        fx, fy = int(round(gx + dx / norm * outlet_len)), int(round(gy + dy / norm * outlet_len))
        for idx in grid.segment_cells(0, gx, gy, fx, fy, pitch // 2):
            cur = core.get(idx, 0)
            core[idx] = code if cur in (0, code) else -1
    for idx, code in core.items():
        if code > 0 and via_guard[idx] == -1:
            via_guard[idx] = code

    # Short links: two exits of a net on different parts, on one layer and
    # within LINK_NM of each other, whose octilinear run between them is
    # still free, keep that run as the net's lane (and no other net's via
    # on it). A designer draws such a link straight (a USB connector's CC
    # pin to its pull-down a few millimetres up); routed late, after the
    # power and pair nets, the link would otherwise find a neighbour's via
    # or track across its lane and go the long way round.
    link_stats = {"kept": 0}
    by_net: Dict[int, List[Tuple[int, str, int, int, int, int]]] = {}
    for item in link_exits:
        by_net.setdefault(item[0], []).append(item)
    for code, items in by_net.items():
        if code not in nets or not nets[code].route or len(items) < 2:
            continue
        net = nets[code]
        own = owners[net.rules.key]

        def nearest(i: int) -> Optional[int]:
            _, ref_i, layer_i, xi, yi, _ = items[i]
            best, best_d = None, LINK_NM * LINK_NM + 1
            for j, (_, ref_j, layer_j, xj, yj, _) in enumerate(items):
                if j == i or ref_j == ref_i or layer_j != layer_i:
                    continue
                d = (xi - xj) ** 2 + (yi - yj) ** 2
                if d < best_d or (d == best_d and j < best):
                    best, best_d = j, d
            return best

        for i in range(len(items)):
            j = nearest(i)
            if j is None or j < i or nearest(j) != i:
                continue                                  # each pair once, and only mutual nearest
            _, _, layer, xa, ya, wa = items[i]
            _, _, _, xb, yb, wb = items[j]
            run = None
            for at_end in (False, True):
                pts = jog(xa, ya, xb, yb, at_end=at_end)
                cells = []
                for k in range(len(pts) - 1):
                    cells += grid.segment_cells(layer, *pts[k], *pts[k + 1], pitch // 2)
                # nor across another pin's outlet: a QFN pin's link to its
                # resistor that cuts diagonally past the next pin's exit walls
                # that pin in for good (the run is claimed as copper); the
                # search then routes it, and the outlet lane's cost sends it
                # straight out of the row first, as a designer draws it
                if all(own[idx] in (0, code) and (lane_guard[idx] <= 0 or lane_guard[idx] == code) for idx in cells):
                    run = pts
                    break
            if run is None:
                continue
            link_stats["kept"] += 1
            half = max(wa, wb) // 2
            via_r = max(max_via_d // 2 + clearance_of(code), max_via_drill // 2 + hole_clr) + half + safety + pitch
            for k in range(len(run) - 1):
                # the run is the net's copper already, as its escape stubs
                # are: no other net's track crosses it on this layer, and no
                # via lands on it
                claim(layer, code, lambda r, k=k: grid.segment_cells(layer, *run[k], *run[k + 1], r + half),
                      None, track_item(code))
                for idx in grid.segment_cells(0, *run[k], *run[k + 1], via_r):
                    cur = via_guard[idx]
                    via_guard[idx] = code if cur in (0, code) else -1
            if _DEBUG:
                print(f"[link] {net.name} keeps the run ({xa / 1e6:.2f},{ya / 1e6:.2f}) -> "
                      f"({xb / 1e6:.2f},{yb / 1e6:.2f}) open", flush=True)
    escape_stats["links_kept"] = link_stats["kept"]

    # Under a coarse IC body (an SOIC), on the part's own layer, a track
    # pays extra per cell (astar.BODY_PENALTY): the room between the pin
    # rows is for the pins whose way out is under the body (an exit there,
    # a short run to a via), not a channel along the inside of a row for a
    # track that could not get past the row outside; a designer takes two
    # vias for that. Cells that are a pin's own outlet lane keep that. (Under
    # a QFP the pocket is all via sites; a charge there sent routes through
    # the neighbouring pins' outlets instead.)
    body_cells = 0
    for ref, box in ring_by_fp.items():
        if ref not in body_layers:
            continue
        x0, y0, x1, y1 = box
        shrunk = (x0 + pitch, y0 + pitch, x1 - pitch, y1 - pitch)
        if shrunk[2] <= shrunk[0] or shrunk[3] <= shrunk[1]:
            continue
        for li in sorted(body_layers[ref]):
            for idx in grid.cells_where(li, shrunk, lambda x, y: True):
                if lane_guard[idx] == 0:
                    lane_guard[idx] = BODY_LANE
                    body_cells += 1
    escape_stats["body_cells"] = body_cells

    conn = board.GetConnectivity()
    net_pads: Dict[int, int] = Counter(p.GetNetCode() for p in board.GetPads()) if refilled else {}

    main_components = _main_pad_components(board, conn) if refilled else {}

    def _stranded(pad, items) -> bool:
        """A pour island may carry several pads and still miss the main net.

        Compare to the largest connected pad component, not merely to one
        neighbouring pad. All pads on a smaller island need a real plane
        tie; pads on the main component must not acquire duplicate vias.
        """
        if not refilled or net_pads.get(pad.GetNetCode(), 0) < 2:
            return False
        main = main_components.get(pad.GetNetCode())
        return main is not None and _pad_component_key(pad) not in main

    def _pour_ties(pad) -> bool:
        """Is this pad on a filled pour of its net (as the board's
        connectivity sees it, with the current fills) that is already tied
        to the net's copper on the other layers: a through-hole pad or a via
        of the net in the same piece of copper? A pour island the tracks
        cut off has neither, and needs a via of its own; so does a pad the
        pour does not reach at all."""
        try:
            items = list(connected_items(conn, pad))
        except Exception:
            return False
        if not any(item.GetClass() == "ZONE" for item in items) or _stranded(pad, items):
            return False
        for item in items:
            if item.GetClass() == "PCB_VIA":
                return True
            if item.GetClass() == "PAD" and item.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
                return True
        return False

    # Fanout candidates: pads of pour nets that are not routed with tracks and
    # that the pour on their own layer does not reach. The router drops a via
    # for each of them after the signal routing, where there is room left (a
    # via placed first would sit in the escape lanes the signals need).
    fanout: List[Tuple[int, int]] = []           # (net code, exit cell)
    fanout_alt: Dict[int, List[int]] = {}        # exit cell -> the same pad's other exits
    fanout_goals: Dict[int, Set[int]] = {}       # exit cell -> cells on the net's pour layers within 3 mm
    fanout_strict: Set[int] = set()              # exit cells whose via must land on those goals
    fanout_array: Dict[int, List[Tuple[int, int]]] = {}
    fanout_array_cells: Dict[int, Set[int]] = {}
    tied_pad_cells: Dict[int, Set[int]] = {}
    fanout_tie_only: Set[int] = set()

    def _beside_exposed_pad(pad, code) -> bool:
        """A fine-pitch pin (another pin within 0.8 mm) of a part that has a
        big SMD pad of the same plane net: a QFN's GND pin next to its EP."""
        fp = pad.GetParentFootprint()
        if fp is None:
            return False
        pads = list(fp.Pads())
        pos = pad.GetPosition()
        if not any(q.GetNumber() != pad.GetNumber() and
                   math.hypot(q.GetPosition().x - pos.x, q.GetPosition().y - pos.y) < 800_000 for q in pads):
            return False
        for q in pads:
            bb = q.GetBoundingBox()
            if q.GetNetCode() == code and q.GetAttribute() == pcbnew.PAD_ATTRIB_SMD \
                    and min(bb.GetWidth(), bb.GetHeight()) >= EP_ARRAY_MIN_NM:
                return True
        return False
    stranded_pads = 0

    def _via_near(code: int, x: int, y: int, within: int) -> bool:
        """Is a via of this net already within the distance (nm)? Then a
        fanout or stitch there would only stack on it (a second run of the
        router, or an AI route call, must not add vias again)."""
        for vx, vy in existing_vias.get(code, ()):
            if abs(vx - x) <= within and abs(vy - y) <= within and (vx - x) ** 2 + (vy - y) ** 2 <= within * within:
                return True
        return False

    def _via_tie(pad) -> int:
        """0: no via of the net on the pad's copper; 1: a via that reaches
        the rest of the net; 2: a via stranded with the pad alone (an island
        of the pour), which does not count."""
        try:
            items = list(connected_items(conn, pad))
        except Exception:
            return 0
        if not any(item.GetClass() == "PCB_VIA" for item in items):
            return 0
        return 2 if _stranded(pad, items) else 1

    seg_index: Dict[int, Dict[Tuple[int, int], List[int]]] = {}

    def _track_via(pad, code: int) -> bool:
        """Does a track run from the pad to a via of its net (tracks only,
        no pour on the way)? A pour join the signals may cut does not count."""
        segs, vias = net_segs.get(code), existing_vias.get(code)
        if not segs or not vias:
            return False
        if code not in seg_index:
            idx: Dict[Tuple[int, int], List[int]] = {}
            for i, (sx, sy, ex, ey) in enumerate(segs):
                idx.setdefault((sx, sy), []).append(i)
                idx.setdefault((ex, ey), []).append(i)
            seg_index[code] = idx
        idx, vset = seg_index[code], set(vias)
        bb = pad.GetBoundingBox()
        x0, y0, x1, y1 = bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom()
        todo = [i for i, (sx, sy, ex, ey) in enumerate(segs)
                if any(x0 <= x <= x1 and y0 <= y <= y1 and pad.HitTest(pcbnew.VECTOR2I(x, y))
                       for x, y in ((sx, sy), (ex, ey)))]
        seen = set(todo)
        while todo:
            sx, sy, ex, ey = segs[todo.pop()]
            for pt in ((sx, sy), (ex, ey)):
                if pt in vset:
                    return True
                for j in idx.get(pt, ()):
                    if j not in seen:
                        seen.add(j)
                        todo.append(j)
        return False

    scope_refs_set: Set[str] = set(options.scope_refs)
    scope_net_set: Set[str] = set(options.scope_nets)
    if options.scope == SCOPE_SHEETS:
        wanted_sheets = set(options.scope_sheets)
        scope_refs_set = {fp.GetReference() for fp in board.GetFootprints() if sheet_of(fp) in wanted_sheets}
        scope_net_set = set()

    plane_zones: Dict[int, list] = {}
    for zone in board.Zones():
        if is_pour(zone) and zone.GetNetCode() in nets:
            plane_zones.setdefault(zone.GetNetCode(), []).append(zone)

    def _pad_exits(code: int, pos) -> List[int]:
        """The pad's exit cells (its stub ends), the pad centre cell when it has no stub."""
        net = nets[code]
        mine = [i for i, e in net.endpoints.items() if e[2] == pos.x and e[3] == pos.y]
        return [i for i in mine if (net.endpoints[i][0], net.endpoints[i][1]) != (pos.x, pos.y)] or mine

    # Landing goals must belong to the main connected net, not just the
    # largest polygon of each individual zone (a whole zone can be isolated).
    main_copper_points = {}
    if refilled:
        representatives = {}
        for pad in board.GetPads():
            code = pad.GetNetCode()
            pos = _pad_component_key(pad)
            if code not in representatives and pos in main_components.get(code, set()):
                representatives[code] = pad
        for code, pad in representatives.items():
            for item in connected_items(conn, pad):
                kind = item.GetClass()
                if kind not in ("PAD", "PCB_VIA", "PCB_TRACK", "PCB_ARC"):
                    continue
                if kind in ("PAD", "PCB_VIA"):
                    lids = list(item.GetLayerSet().CuStack())
                    points = [item.GetPosition()]
                else:
                    lids = [item.GetLayer()]
                    points = [item.GetStart(), item.GetEnd()]
                for lid in lids:
                    main_copper_points.setdefault((code, lid), set()).update((p.x, p.y) for p in points)
        main_copper_points = {k: [pcbnew.VECTOR2I(x, y) for x, y in sorted(points)]
                              for k, points in main_copper_points.items()}

    def _main_fill(z, lid):
        """Filled polygons touching the main pad component's copper.

        Without connectivity evidence, retain the existing area heuristic.
        """
        try:
            polys = z.GetFilledPolysList(lid)
            areas = [abs(polys.Outline(i).Area()) for i in range(polys.OutlineCount())]
        except Exception:
            return None
        if not areas:
            return None
        if z.GetNetCode() in main_components:
            anchors = main_copper_points.get((z.GetNetCode(), lid), [])
            return polys, [i for i in range(len(areas)) if any(polys.Contains(p, i) for p in anchors)]
        big = max(areas)
        return polys, [i for i, a in enumerate(areas) if a * 4 >= big]

    def _main_pieces(polys):
        """The pieces of a polygon set that make a net's plane: those at least
        a quarter the size of the largest (not a pocket the other net's pour
        walls off, round one pin or via). None when it is empty. By size
        alone: before the plane's first vias nothing is joined to it, and the
        "main" pad component is any one pad."""
        n = polys.OutlineCount()
        if not n:
            return None
        areas = [abs(polys.Outline(i).Area()) for i in range(n)]
        big = max(areas)
        keep = [i for i in range(n) if areas[i] * 4 >= big]
        if len(keep) == n:
            return polys
        out = pcbnew.SHAPE_POLY_SET()
        for i in keep:
            piece = pcbnew.SHAPE_POLY_SET(polys.Outline(i))
            for hole in range(polys.HoleCount(i)):
                piece.AddHole(polys.Hole(i, hole), 0)
            out.Append(piece)
        return out

    pour_area_cache: Dict[Tuple[int, int], Optional[object]] = {}
    board_zones = [z for z in board.Zones()]

    def _erosion(z) -> int:
        """How far in from its outline a zone's fill stays: its clearance
        plus its minimum width."""
        try:
            return max(int(z.GetLocalClearance() or 0), 0) + max(int(z.GetMinThickness() or 0), 0)
        except Exception:
            return 0

    def _pour_area(z, lid):
        """Where the zone's pour can lie on a layer: its outline less the
        fill (or, unfilled, the outline) of every zone of another net there
        that takes priority over it, and less the keepouts that forbid fills.
        A spot inside the outline but under a +12V corridor of priority 1
        over a full-board +3V3 plane is +12V copper, whatever the +3V3
        outline says. Pulled in by the fill's clearance and width, and only
        the pieces at least a quarter the size of the largest (_main_pieces):
        a pocket the foreign pour walls off is not the plane. One
        SHAPE_POLY_SET; None when nothing is left, False when the polygon
        work failed (the caller judges by the outline). Judged from the
        outlines and the foreign fills, not from this zone's own fill: KiCad
        drops every piece of a plane no via reaches yet, so before the
        plane's first vias its own fill can be empty."""
        key = (id(z), lid)
        if key in pour_area_cache:
            return pour_area_cache[key]
        out = None
        try:
            area = pcbnew.SHAPE_POLY_SET(z.Outline())
            for other in board_zones:
                if other is z or not other.IsOnLayer(lid):
                    continue
                if other.GetIsRuleArea():
                    if not (other.GetDoNotAllowZoneFills() if hasattr(other, "GetDoNotAllowZoneFills")
                            else other.GetDoNotAllowCopperPour()):
                        continue
                    cut = other.Outline()
                elif other.GetNetCode() == z.GetNetCode() or not other.HigherPriority(z):
                    continue
                else:
                    cut = other.GetFilledPolysList(lid) if other.IsFilled() else None
                    if cut is None or not cut.OutlineCount():
                        cut = other.Outline()
                if cut.OutlineCount() and cut.BBox().Intersects(area.BBox()):
                    area.BooleanSubtract(pcbnew.SHAPE_POLY_SET(cut))
            # a strip left between the foreign pour and the outline's edge,
            # narrower than the fill's clearance plus its minimum width,
            # never fills
            erode = _erosion(z)
            if erode > 0:
                area.Inflate(-erode, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, 5_000)
            out = _main_pieces(area)
        except Exception:
            out = False                              # judged by the outline alone
        pour_area_cache[key] = out
        return out

    def _pour_reaches(zones, x: int, y: int, margin: int, skip_layers=()) -> bool:
        """Does the net's own pour (_pour_area) come within margin of the
        point on a layer of layer_of (other than skip_layers)? A spot inside
        the zone's outline may still be under a higher-priority pour of
        another net (a +12V corridor over a full-board +3V3 plane): a via
        there lands in that net's fill, an island of its own."""
        pt = pcbnew.VECTOR2I(x, y)
        for z in zones:
            for lid in z.GetLayerSet().CuStack():
                if lid not in layer_of or layer_of[lid] in skip_layers:
                    continue
                fill = _pour_area(z, lid)
                if fill is False:
                    if _zone_covers(z, x, y, margin):
                        return True
                elif fill is not None and fill.Collide(pt, margin + _erosion(z)):
                    return True             # (the margin as from the uneroded edge)
        return False

    def _pour_cluster(net, zones, strays) -> Optional[Cluster]:
        """The net's own pour (_pour_area) on its routable layers near the
        strays, as a cluster a stray's route may end in: the cells well
        inside it (a via there lands on the pour) within a box round the
        strays, and its nearest points to them, which are its anchors."""
        inset = 350_000
        found = []                                   # (layer index, fill)
        for z in zones:
            for lid in z.GetLayerSet().CuStack():
                li = layer_of.get(lid)
                if li is None or not layers[li].routable:
                    continue
                area = _pour_area(z, lid)
                if area is None or area is False:
                    continue
                # where the zone is filled already, its fill's own edge: the
                # area above is pulled in from the outline by the fill's
                # clearance and width. Only the fill along that area: the
                # board's fill may be stale, or hold just an island round a
                # through-hole pin of the net inside the other net's pour
                area = pcbnew.SHAPE_POLY_SET(area)
                try:
                    fill = z.GetFilledPolysList(lid) if z.IsFilled() else None
                    if fill is not None and fill.OutlineCount():
                        near = pcbnew.SHAPE_POLY_SET(area)
                        near.Inflate(_erosion(z) + grid.pitch, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, 5_000)
                        near.BooleanIntersection(pcbnew.SHAPE_POLY_SET(fill))
                        if near.OutlineCount():
                            area.BooleanAdd(near)
                except Exception:
                    pass
                found.append((li, area))
        if not found:
            return None
        points = [(grid.nm_x(ax), grid.nm_y(ay)) for i in strays for ax, ay in net.clusters[i].anchors]
        if not points:
            return None
        anchors: List[Tuple[int, int]] = []
        reach = 0
        for li, fill in found:
            for x, y in points:
                near = pcbnew.VECTOR2I(0, 0)
                try:
                    d2 = fill.SquaredDistance(pcbnew.VECTOR2I(x, y), False, near)
                except Exception:
                    continue
                reach = max(reach, int(math.sqrt(d2)))
                a = (grid.cell_x(near.x), grid.cell_y(near.y))
                if a not in anchors:
                    anchors.append(a)
        if not anchors:
            return None
        margin = reach + 3_000_000
        box = pcbnew.SHAPE_POLY_SET()
        box.NewOutline()
        bx0, by0 = min(x for x, _ in points) - margin, min(y for _, y in points) - margin
        bx1, by1 = max(x for x, _ in points) + margin, max(y for _, y in points) + margin
        for x, y in ((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)):
            box.Append(x, y)
        cells: Set[int] = set()
        for li, fill in found:
            part = pcbnew.SHAPE_POLY_SET(fill)
            try:
                part.BooleanIntersection(box)
            except TypeError:
                part.BooleanIntersection(box, pcbnew.SHAPE_POLY_SET.PM_FAST)
            if not part.OutlineCount():
                continue
            for idx in _filled_goal_cells(grid, part, range(part.OutlineCount()), inset):
                cells.add(li * grid.plane + idx)
        if not cells:
            return None
        return Cluster(cells=cells, anchors=anchors)

    fanout_far_goals = {}
    filled_goal_cells = {}
    plane_goal_areas = {}
    fanout_reach = max(3_000_000, int(options.plane_fanout_reach_mm * 1_000_000))

    def _plane_goals(code: int, pos, pl, filled: bool = False, reach_nm: int = 3_000_000, outer_only: bool = False) -> Set[int]:
        """Cells on the net's pour within reach_nm of the pad:
        where a search may end with a via when no spot next to the pad fits one.
        With `filled`, only cells well inside the fill's main pieces (not an
        island the tracks cut off)."""
        goals: Set[int] = set()
        r = int(reach_nm / pitch)
        cx0, cy0 = grid.cell_x(pos.x), grid.cell_y(pos.y)
        inset = 350_000
        for z in plane_zones.get(code, ()):
            zl = [(layer_of[l], l) for l in z.GetLayerSet().CuStack() if l in layer_of and layer_of[l] not in pl]
            if not zl:
                continue
            fills = {li: _main_fill(z, lid) for li, lid in zl} if filled else {}
            if filled:
                zl = [(li, lid) for li, lid in zl if fills[li] and fills[li][1]]
                if not zl:
                    continue  # an entirely isolated zone has no main-plane goals
            if not filled:
                for li, lid in zl:
                    key = (id(z), lid)
                    if key not in plane_goal_areas:
                        area = _pour_area(z, lid)
                        if area is not None and area is not False:
                            area = pcbnew.SHAPE_POLY_SET(area)
                            area.Inflate(-inset, pcbnew.CORNER_STRATEGY_ALLOW_ACUTE_CORNERS, 5_000)
                        plane_goal_areas[key] = area
                zl = [(li, lid) for li, lid in zl
                      if plane_goal_areas[(id(z), lid)] is not None
                      and plane_goal_areas[(id(z), lid)] is not False]
            box = z.GetBoundingBox()
            x0, x1 = max(0, cx0 - r, grid.cell_x(box.GetX()) - 1), min(grid.w - 1, cx0 + r, grid.cell_x(box.GetRight()) + 1)
            y0, y1 = max(0, cy0 - r, grid.cell_y(box.GetY()) - 1), min(grid.h - 1, cy0 + r, grid.cell_y(box.GetBottom()) + 1)
            stride = max(1, int(300_000 / pitch)) if outer_only else 1
            for cy in range(y0, y1 + 1, stride):
                for cx in range(x0, x1 + 1, stride):
                    distance2 = (cx - cx0) ** 2 + (cy - cy0) ** 2
                    if outer_only and distance2 <= (3_000_000 / pitch) ** 2:
                        continue
                    if distance2 > r * r:
                        continue
                    x, y = grid.nm_x(cx), grid.nm_y(cy)
                    if not _zone_covers(z, x, y, -600_000):
                        continue
                    for li, lid in zl:
                        if not filled and not plane_goal_areas[(id(z), lid)].Contains(pcbnew.VECTOR2I(x, y)):
                            continue
                        if filled:
                            key = (id(z), li)
                            if key not in filled_goal_cells:
                                polys, keep = fills[li]
                                filled_goal_cells[key] = _filled_goal_cells(grid, polys, keep, inset)
                            if cy * grid.w + cx not in filled_goal_cells[key]:
                                continue
                        goals.add(grid.index(li, cx, cy))
        return goals

    if job_items and not options.fanout_vias and zone_layers:
        # pads whose via from an earlier pass may be ripped up in this one:
        # the router drops the via again right after, from these exits
        for pad, code, pl, pos, own_cells, centre in pending:
            if code not in nets or nets[code].route or code not in zone_layers or not _touched_by_job(pad):
                continue
            exits = _pad_exits(code, pos)
            if not exits:
                continue
            if len(exits) > 1:
                fanout_alt[exits[0]] = exits[1:]
            goals = _plane_goals(code, pos, pl)
            if goals:
                for e in exits:
                    fanout_goals[e] = goals
    if options.fanout_vias and zone_layers:
        for pad, code, pl, pos, own_cells, centre in pending:
            if code not in zone_layers or code not in nets:
                continue
            if options.scope != SCOPE_BOARD:
                fp = pad.GetParentFootprint()
                ref = pcbnew.Cast_to_FOOTPRINT(fp).GetReference() if fp else ""
                if ref not in scope_refs_set and nets[code].name not in scope_net_set:
                    continue                      # pours follow the routing scope
            # the pad's own via, as the board's connectivity has it; with fills
            # and connectivity not fresh (shove mode without the refill), any
            # via of the net nearby. That one may sit beside the pad on
            # nothing of it (another pad's via 1.7 mm off a QFN's GND pin):
            # the pin then got no via at all
            if not options.fanout_only_unconnected:
                # every pad its own via (the plane pads before the signals):
                # one the board's connectivity finds through an outer pour,
                # which the signals will cut up, does not count; one by the pad,
                # or one a track runs to from the pad, does
                tie = int(_via_near(code, pos.x, pos.y, 1_000_000 + nets[code].rules.via_diameter)
                          or _track_via(pad, code))
            else:
                tie = _via_tie(pad) if (refilled or not options.shove) else \
                    int(_via_near(code, pos.x, pos.y, 1_500_000 + nets[code].rules.via_diameter))
            if tie == 1:
                bb = pad.GetBoundingBox()
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and min(bb.GetWidth(), bb.GetHeight()) >= EP_ARRAY_MIN_NM:
                    tied_pad_cells.setdefault(code, set()).update(own_cells)
                continue                          # a via already fans this pad out
            if nets[code].route and not (options.power_pours and len(zone_layers[code]) >= 1):
                continue                          # a routed net without a usable pour
            if pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                continue                          # through every layer already
            if not (zone_layers[code] - set(pl)):
                continue                          # no plane on another layer to tie to
            if tie == 2:
                # a via stranded in an island of the pour: the search below
                # bridges to the main fill, wherever the outline reaches
                if not any(_zone_covers(z, pos.x, pos.y, 1_500_000) for z in plane_zones.get(code, ())
                           if {layer_of[l] for l in z.GetLayerSet().CuStack() if l in layer_of} - set(pl)):
                    continue
            elif not _pour_reaches(plane_zones.get(code, ()), pos.x, pos.y, fanout_reach, skip_layers=set(pl)):
                # the pour's own fill does not come under this pad (its
                # outline may: another net's pour over it takes the spot,
                # and a via there is an island); a plane net routes it as
                # a stray to its pour instead
                continue
            if options.fanout_only_unconnected and _pour_ties(pad):
                continue                          # the pour on its own layer already connects it, through-hole pins or vias tie that pour
            exits = _pad_exits(code, pos)
            if exits and tie == 2:
                # its via sits in a pour island of its own: a second via,
                # searched for, that lands on the plane's main fill
                goals = _plane_goals(code, pos, pl, filled=True)
                if not goals:
                    # A split zone can leave the connected plane beyond the
                    # local fanout radius. Expand only for a proven island.
                    goals = _plane_goals(code, pos, pl, filled=True, reach_nm=40_000_000)
                if goals:
                    fanout.append((code, exits[0]))
                    fanout_goals[exits[0]] = goals
                    fanout_strict.add(exits[0])
                    stranded_pads += 1
            elif exits:                           # no stub: the via is sought around the pad itself
                fanout.append((code, exits[0]))
                if _beside_exposed_pad(pad, code):
                    fanout_tie_only.add(exits[0])
                bb = pad.GetBoundingBox()
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and min(bb.GetWidth(), bb.GetHeight()) >= EP_ARRAY_MIN_NM:
                    # an exposed pad: 2x2 vias at its quarter points
                    cxm, cym = bb.GetCenter().x, bb.GetCenter().y
                    qx, qy = bb.GetWidth() // 4, bb.GetHeight() // 4
                    fanout_array_cells[exits[0]] = set(own_cells)
                    fanout_array[exits[0]] = [(grid.cell_x(cxm + sx * qx), grid.cell_y(cym + sy * qy))
                                              for sx in (-1, 1) for sy in (-1, 1)]
                if len(exits) > 1:
                    fanout_alt[exits[0]] = exits[1:]
                goals = _plane_goals(code, pos, pl)
                far_goals = (_plane_goals(code, pos, pl, reach_nm=fanout_reach, outer_only=True)
                             if fanout_reach > 3_000_000 else set())
                for exit_cell in exits:
                    fanout_goals[exit_cell] = goals
                    if far_goals:
                        fanout_far_goals[exit_cell] = far_goals

    # Via stitching candidates: for unrouted pour nets whose zones span two or
    # more layers (ground), a grid of points inside the zone outlines on at
    # least two of those layers. The router drops vias there after everything
    # else, where they still fit, to shorten return paths.
    stitch: Dict[int, List[Tuple[int, int]]] = {}
    if options.stitch_vias and options.scope == SCOPE_BOARD:
        step = max(grid.pitch, int(options.stitch_pitch_mm * 1_000_000))
        step_cells = max(1, step // grid.pitch)
        for code, lset in zone_layers.items():
            if code not in nets or len(lset) < 2:
                continue
            if nets[code].route and not options.power_pours:
                continue
            # power pours get a coarser grid than ground
            cells_here = step_cells if not nets[code].route else step_cells * 2
            cover: Dict[int, int] = {}                 # 2-D cell -> number of layers with this net's zone
            for zone in board.Zones():
                if not is_pour(zone) or zone.GetNetCode() != code:
                    continue
                zl = {layer_of[l] for l in zone.GetLayerSet().CuStack() if l in layer_of}
                for pts, zholes in _poly_rings(zone.Outline()):
                    for idx in grid.polygon_cells(0, pts, zholes, 0):
                        cover[idx] = cover.get(idx, 0) + len(zl)
            spots = []
            half = cells_here * grid.pitch // 2
            for cy in range(cells_here // 2, grid.h, cells_here):
                for cx in range(cells_here // 2, grid.w, cells_here):
                    if cover.get(cy * grid.w + cx, 0) >= 2 and not _via_near(code, grid.nm_x(cx), grid.nm_y(cy), half):
                        spots.append((cx, cy))
            if spots:
                stitch[code] = spots

    # Clusters (pads already joined by copper) and the connections between them.
    say("Building the connection list...")
    connections: List[Connection] = []
    existing: List[ExistingPath] = []
    zones_by_net: Dict[int, List] = {}
    if options.shove:
        say("Reading the existing tracks as movable paths...")
        for zone in board.Zones():
            if is_pour(zone) and zone.GetNetCode() in nets:
                zones_by_net.setdefault(zone.GetNetCode(), []).append(zone)
        # a plane net's tracks and vias (not this job's own pad vias) are not
        # moved either: they join its pads, to each other and to its pours,
        # like the locked tracks of a routed net. Left out, an F.Cu pad whose
        # stub and via reach an In2 plane read as a stray of its own and was
        # tied to the next stray with a track the plane made redundant
        for item in board.GetTracks():
            code = item.GetNetCode()
            if code in nets and not nets[code].route and item.GetClass() in ("PCB_TRACK", "PCB_ARC", "PCB_VIA") \
                    and str(item.m_Uuid.AsString()) not in job_items:
                fixed_tracks.setdefault(code, []).append(item)
    # The board's own tracks and vias of each routed net (not this job's: its
    # paths join pads whole). A route of the designer's that stops short of
    # the far pad, or a piece with no pad at all, is where the rest of the
    # route starts or ends: left out, the search ran pad to pad again on top
    # of it and left its open end in the air.
    wired_items: Dict[int, List] = {}
    if not options.shove:
        for item in board.GetTracks():
            code = item.GetNetCode()
            # plane nets too (their strays are routed to the pour), not the
            # nets the user left to the pours alone
            if code in nets and code not in user_skipped and item.GetClass() in ("PCB_TRACK", "PCB_ARC", "PCB_VIA") \
                    and str(item.m_Uuid.AsString()) not in job_items:
                wired_items.setdefault(code, []).append(item)

    def _wired_cells(item) -> Set[int]:
        """Cells whose centre lies in the item's copper: a route ending there
        ends on it."""
        out: Set[int] = set()
        if item.GetClass() == "PCB_VIA":
            pos = item.GetPosition()
            for kl in item.GetLayerSet().CuStack():
                li = layer_of.get(kl)
                if li is None or not layers[li].routable:
                    continue
                try:
                    radius = item.GetWidth(kl) // 2
                except TypeError:
                    radius = item.GetWidth() // 2
                out.update(grid.disc_cells(li, pos.x, pos.y, max(0, radius - 5_000)))
            return out
        li = layer_of.get(item.GetLayer())
        if li is None or not layers[li].routable:
            return out
        r = max(0, item.GetWidth() // 2 - 5_000)
        s, e = item.GetStart(), item.GetEnd()
        pts = [(s.x, s.y), (e.x, e.y)]
        if item.GetClass() == "PCB_ARC":
            # chords short enough to stay inside the arc's copper
            m, c = item.GetMid(), item.GetCenter()
            rad = math.hypot(s.x - c.x, s.y - c.y)
            a0, am, a1 = (math.atan2(p.y - c.y, p.x - c.x) for p in (s, m, e))
            sweep = (a1 - a0) % (2 * math.pi)
            if (am - a0) % (2 * math.pi) > sweep:       # the arc runs the other way round
                sweep -= 2 * math.pi
            n = max(2, int(abs(sweep) * rad / 100_000) + 1)
            pts = [(c.x + rad * math.cos(a0 + sweep * k / n), c.y + rad * math.sin(a0 + sweep * k / n))
                   for k in range(n + 1)]
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            out.update(grid.segment_cells(li, int(x1), int(y1), int(x2), int(y2), r))
        return out

    pour_joined: Dict[int, int] = {}                   # net -> pad groups, where a pour gave goal cells

    def _attach_pour(net, code, entries, find, cluster_index) -> None:
        """A filled pour of the net on a routable layer is copper its pads'
        group already has: a route to that group ends where it reaches the
        pour, not at a pad somewhere inside it with a track laid across the
        fill on the way."""
        zones = [z for z in board.Zones() if is_pour(z) and z.GetNetCode() == code and z.IsFilled()]
        if not zones:
            return
        pad_owned: Dict[int, int] = {}
        for ci, cl in enumerate(net.clusters):
            for c in cl.cells | cl.copper:
                pad_owned[c] = ci
        for z in zones:
            for kl in z.GetLayerSet().CuStack():
                li = layer_of.get(kl)
                if li is None or not layers[li].routable:
                    continue
                poly = z.GetFilledPolysList(kl)
                rings = _poly_rings(poly)
                for i in range(poly.OutlineCount()):
                    reached = set()
                    for k, (pad, _, _, _, _) in enumerate(entries):
                        if pad.IsOnLayer(kl) and poly.Contains(pad.GetPosition(), i):
                            reached.add(cluster_index[find(k)])
                    if not reached:
                        continue
                    pts, holes = rings[i]
                    inside = set(grid.polygon_cells(li, pts, holes, 0))
                    # a cell in from the edge: the track end lands in the fill
                    cells = {c for c in inside
                             if c + 1 in inside and c - 1 in inside and c + grid.w in inside and c - grid.w in inside
                             and (c not in pad_owned or pad_owned[c] in reached)}
                    step = max(20, int(math.ceil(math.sqrt(len(cells) / 24.0))))
                    marks = [(c % grid.plane % grid.w, c % grid.plane // grid.w) for c in cells]
                    marks = [(x, y) for x, y in marks if x % step == 0 and y % step == 0]
                    if cells:
                        pour_joined[code] = len(cluster_index)
                    for ci in reached:
                        net.clusters[ci].cells |= cells
                        net.clusters[ci].anchors += [a for a in marks if a not in net.clusters[ci].anchors]

    def _attach_wired(net, code, entries, find, cluster_index) -> None:
        items = wired_items.get(code)
        if not items:
            return
        uid_of = lambda it: str(it.m_Uuid.AsString())
        index = {uid_of(it): k for k, it in enumerate(items)}
        pad_index = {(pad.GetPosition().x, pad.GetPosition().y, pad.GetNumber()): i
                     for i, (pad, _, _, _, _) in enumerate(entries)}
        root = list(range(len(items)))

        def top(k):
            while root[k] != k:
                root[k] = root[root[k]]
                k = root[k]
            return k

        touches: Dict[int, Set[int]] = {}              # piece (its first item) -> pad entries it reaches
        seen: Set[int] = set()
        for k, it in enumerate(items):
            if k in seen:
                continue                               # one call returns the whole connected piece
            try:
                linked = list(connected_items(conn, it))
            except Exception:
                linked = []
            for other in linked:
                kind = other.GetClass()
                if kind == "PAD":
                    pos = other.GetPosition()
                    i = pad_index.get((pos.x, pos.y, other.GetNumber()))
                    if i is not None:
                        touches.setdefault(k, set()).add(i)
                elif kind in ("PCB_TRACK", "PCB_ARC", "PCB_VIA"):
                    j = index.get(uid_of(other))
                    if j is not None:
                        seen.add(j)
                        root[top(j)] = top(k)
        pieces: Dict[int, List[int]] = {}
        for k in range(len(items)):
            pieces.setdefault(top(k), []).append(k)
        # the pads' own cells (their exits) stay theirs: a piece of track that
        # ends on another pad's exit cell would read as joined to that pad
        # with no copper drawn between them
        pad_owned: Dict[int, int] = {}
        for ci, cl in enumerate(net.clusters):
            for c in cl.cells | cl.copper:
                pad_owned[c] = ci
        for members in pieces.values():
            cells: Set[int] = set()
            for k in members:
                cells |= _wired_cells(items[k])
            reached = {cluster_index[find(i)] for k in members for i in touches.get(k, ())}
            cells = {c for c in cells if c not in pad_owned or pad_owned[c] in reached}
            if not cells:
                continue
            ends = []
            for k in members:
                it = items[k]
                pts = [it.GetPosition()] if it.GetClass() == "PCB_VIA" else [it.GetStart(), it.GetEnd()]
                for p in pts:
                    a = (grid.cell_x(p.x), grid.cell_y(p.y))
                    if a not in ends:
                        ends.append(a)
            if len(ends) > 16:                         # spread along the piece
                ends = [ends[(k * (len(ends) - 1)) // 15] for k in range(16)]
            if reached:
                for ci in reached:                     # one, unless the copper alone joins them
                    net.clusters[ci].cells |= cells
                    # the search steers by anchors: the piece's ends are where
                    # the rest of the route meets this group, not its pads
                    net.clusters[ci].anchors += [a for a in ends if a not in net.clusters[ci].anchors]
                continue
            # a piece of route with no pad: a cluster of its own, to be joined
            net.clusters.append(Cluster(cells=cells, anchors=ends))

    def _attach_fixed(net, fixed, find, cluster_index):
        # In shove mode native connectivity includes movable tracks, so use
        # only the components _fixed_links built from immovable copper.
        groups = {}
        for anchor in fixed.get("anchors", []):
            item = anchor.get("item")
            if item is not None:
                groups.setdefault(anchor["group"], []).append(item)
        pad_owned = {cell: ci for ci, cl in enumerate(net.clusters)
                     for cell in cl.cells | cl.copper}
        for group, items in groups.items():
            reached = {cluster_index[find(i)] for i in fixed["pads"].get(group, [])}
            if not reached:
                continue  # no fixed connection to a pad cluster to extend
            cells, ends = set(), []
            for item in items:
                cells.update(_wired_cells(item))
                points = [item.GetPosition()] if item.GetClass() == "PCB_VIA" else [item.GetStart(), item.GetEnd()]
                for point in points:
                    xy = (grid.cell_x(point.x), grid.cell_y(point.y))
                    if grid.inside(*xy) and xy not in ends:
                        ends.append(xy)
            cells = {c for c in cells if c not in pad_owned or pad_owned[c] in reached}
            if not cells:
                continue
            for ci in reached:
                net.clusters[ci].cells.update(cells)
                if windowed:
                    net.clusters[ci].anchors = [xy for xy in net.clusters[ci].anchors if grid.inside(*xy)]
                net.clusters[ci].anchors += [xy for xy in ends if xy not in net.clusters[ci].anchors]
                if not net.clusters[ci].anchors:
                    net.clusters[ci].anchors.append(grid.unpack(min(cells))[1:])

    # plane-net pads to route as strays whatever the pour's outline says (the
    # pipeline's pass for pads the job's copper cut off their pour)
    forced_strays: Set[Tuple[int, int, int]] = set()
    if options.stray_pads:
        wanted_strays = set(options.stray_pads)
        forced_strays = {(p.GetNetCode(), p.GetPosition().x, p.GetPosition().y) for p in board.GetPads()
                         if str(p.m_Uuid.AsString()) in wanted_strays}
    for code, entries in pad_cells.items():
        net = nets[code]
        pads = [pad for pad, _, _, _, _ in entries]
        parent = list(range(len(entries)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        pieces = []
        on_fill: Set[int] = set()                 # pads whose fixed copper reaches a main piece of the net's fill
        fixed: dict = {}
        if options.shove:
            # pads joined by copper the router may not move: the fills of the
            # net's zones, locked tracks (a plane net's: all but this job's),
            # through each other
            links, fixed, on_fill = _fixed_links(board, pads, fixed_tracks.get(code, []),
                                                   zones_by_net.get(code, []))
            for i, j in links:
                parent[find(i)] = find(j)
        if code in movable and not net.route:
            # this job's own pad vias on a plane net: pieces to rip up, each
            # knowing only the pads it touches (the plane joins the pads: no
            # connections to reroute, and no zone to pull every pad in)
            pieces = _movable_pieces(pads, movable[code], {}, layer_of)
        elif options.shove:
            pieces = _movable_pieces(pads, movable.get(code, []), fixed, layer_of)
        if not options.shove:
            index_of = {id(pad): i for i, (pad, _, _, _, _) in enumerate(entries)}
            for i, (pad, _, _, _, _) in enumerate(entries):
                try:
                    linked = connected_items(conn, pad)
                except Exception:
                    linked = []
                for other in linked:
                    j = index_of.get(id(other))
                    if j is None and other.GetClass() == "PAD":
                        # a different wrapper object for the same pad: match by position/footprint
                        for k, (cand, _, _, _, _) in enumerate(entries):
                            if cand.GetPosition() == other.GetPosition() and cand.GetNumber() == other.GetNumber():
                                j = k
                                break
                    if j is not None:
                        parent[find(i)] = find(j)
        groups: Dict[int, Cluster] = {}
        cluster_index: Dict[int, int] = {}
        cluster_pads: Dict[int, list] = {}
        for i, (pad, cells, centre, ref, tight) in enumerate(entries):
            root = find(i)
            if root not in groups:
                cluster_index[root] = len(groups)
                groups[root] = Cluster()
            cl = groups[root]
            cluster_pads.setdefault(cluster_index[root], []).append(pad.GetPosition())
            cl.cells.update(cells)
            pos = pad.GetPosition()
            cl.copper.update(pad_copper.get((code, pos.x, pos.y), ()))
            cl.anchors.append(centre)
            if ref:
                cl.refs.add(ref)
            if tight:
                cl.tight = True
        net.clusters = list(groups.values())
        if not options.shove and not options.pours_only and code not in user_skipped:
            _attach_wired(net, code, entries, find, cluster_index)
            if not net.partner and options.pour_goals:
                _attach_pour(net, code, entries, find, cluster_index)
        if options.shove and not options.pours_only and code not in user_skipped:
            _attach_fixed(net, fixed, find, cluster_index)
        for piece in pieces:
            touched = sorted({cluster_index[find(i)] for i in piece["pads"]})
            rp = RoutedPath(code, piece["width"], piece["segments"], piece["vias"],
                            piece["via_diameter"] or net.rules.via_diameter, piece["via_drill"] or net.rules.via_drill,
                            pid=len(existing) + 1)
            cells: List[int] = []
            for li, x1, y1, x2, y2, w in piece["segments"]:
                cells += grid.segment_cells(li, x1, y1, x2, y2, w // 2)
            for x, y in piece["vias"]:
                for li in range(grid.layers):
                    cells += grid.disc_cells(li, x, y, rp.via_diameter // 2)
            pad_exits = [_pad_exits(code, pads[i].GetPosition()) for i in sorted(piece["pads"])]
            existing.append(ExistingPath(rp, list(zip(touched, touched[1:])), touched[0] if touched else -1,
                                         cells, piece["items"], [e for e in pad_exits if e],
                                         set(piece.get("fixed_contacts", ()))))
        if len(net.clusters) < 2:
            continue

        def dist(ca: Cluster, cb: Cluster) -> int:
            best = None
            for ax, ay in ca.anchors:
                for bx, by in cb.anchors:
                    d = max(abs(ax - bx), abs(ay - by)) + min(abs(ax - bx), abs(ay - by)) // 2
                    if best is None or d < best:
                        best = d
            return best

        if not net.route:
            # A plane net: its pads under the pour get vias; the strays (a
            # connector pin or a capacitor off the island, a pour on another
            # layer the plane never meets) are joined to the nearest pad the
            # pour reaches by a track, the way the designer ran one there.
            zones = pour_zones.get(code) if code not in user_skipped else None
            if not zones:
                continue
            # reached by the net's own fill, not merely inside its outline: a
            # higher-priority pour of another net over the spot leaves the
            # pad's via an island there
            covered = [any(_pour_reaches(zones, pp.x, pp.y, 1_500_000) for pp in cluster_pads.get(i, []))
                       for i in range(len(net.clusters))]
            # ...or joined to a main piece of its fill by copper that stays
            # (shove mode: a pad's stub and via down to the plane)
            for i in on_fill:
                covered[cluster_index[find(i)]] = True
            for i, cl in enumerate(net.clusters):
                # a piece of track or a via with no pad, inside the pour: the
                # pour's to join, like the pads there (a designer's stitching
                # vias in a pour not filled yet are not strays)
                if i not in cluster_pads and any(_zone_covers(z, grid.nm_x(ax), grid.nm_y(ay)) for z in zones
                                                 for ax, ay in cl.anchors):
                    covered[i] = True
            for i in range(len(net.clusters)):
                # a group of only pads the pour no longer joins (see above)
                if cluster_pads.get(i) and all((code, pp.x, pp.y) in forced_strays for pp in cluster_pads[i]):
                    covered[i] = False
            strays = [i for i in range(len(net.clusters)) if not covered[i]]
            if strays and options.pour_goals and not options.shove and not options.pours_only:
                # the net's own fill as a group of its own: a stray under
                # another net's pour runs to the nearest piece of its pour
                # (and drops a via into it) instead of to a far pad
                pour = _pour_cluster(net, zones, strays)
                if pour is not None:
                    net.clusters.append(pour)
                    covered.append(True)
                    pour_joined[code] = len(cluster_index)
            if not any(covered):
                continue
            # the strays grown onto the covered groups nearest first (Prim):
            # a stray next to another stray joins that one, so a group of
            # them (a regulator's output caps) takes one run to the pour
            tree = [j for j in range(len(net.clusters)) if covered[j]]
            best_edge = {i: min(((dist(net.clusters[i], net.clusters[j]), j) for j in tree))
                         for i in range(len(net.clusters)) if not covered[i]}
            while best_edge:
                i = min(best_edge, key=lambda x: best_edge[x])
                d, j = best_edge.pop(i)
                connections.append(Connection(code, i, j, d, 1, net.rules.width, rank=net.rank))
                for m in best_edge:
                    dm = dist(net.clusters[m], net.clusters[i])
                    if dm < best_edge[m][0]:
                        best_edge[m] = (dm, i)
            continue
        # Minimum spanning tree over clusters by nearest anchor distance (Prim).
        k = len(net.clusters)
        in_tree = {0}
        best_edge = {j: (dist(net.clusters[0], net.clusters[j]), 0) for j in range(1, k)}
        while len(in_tree) < k:
            j = min(best_edge, key=lambda x: best_edge[x][0])
            d, i = best_edge.pop(j)
            tight = net.clusters[i].tight or net.clusters[j].tight
            neck = neck_width(board, net.rules) if (tight and options.neck_down and not net.partner) else 0
            connections.append(Connection(code, i, j, d, 0 if tight else 1, net.rules.width,
                                          neck=neck if neck < net.rules.width else 0, rank=net.rank))
            in_tree.add(j)
            for m in list(best_edge):
                dm = dist(net.clusters[j], net.clusters[m])
                if dm < best_edge[m][0]:
                    best_edge[m] = (dm, j)

    _pick_pair_ends(nets, connections)

    # Pair up the two connections of a differential pair that join the same
    # two footprints; the router treats such a pair as one coupled route.
    pair_id = 0
    for conn_a in connections:
        net_a = nets[conn_a.net]
        if not net_a.partner or conn_a.pair:
            continue
        refs_a1 = net_a.clusters[conn_a.a].refs
        refs_a2 = net_a.clusters[conn_a.b].refs
        for conn_b in connections:
            if conn_b.net != net_a.partner or conn_b.pair:
                continue
            net_b = nets[conn_b.net]
            refs_b1 = net_b.clusters[conn_b.a].refs
            refs_b2 = net_b.clusters[conn_b.b].refs
            if (refs_a1 & refs_b1 and refs_a2 & refs_b2) or (refs_a1 & refs_b2 and refs_a2 & refs_b1):
                pair_id += 1
                conn_a.pair = conn_b.pair = pair_id
                conn_a.width = conn_b.width = net_a.rules.width
                conn_a.priority = conn_b.priority = 0          # pairs first, they need the room
                break

    all_connections = len(connections)
    per_net_all = Counter(c.net for c in connections)
    connections = in_scope(board, nets, connections, options)
    per_net = Counter(c.net for c in connections)

    problem = RoutingProblem(grid, layers, owners, via_block, nets, connections, options,
                             hole_to_hole=hole_to_hole, max_via_drill=max_via_drill, safety=safety,
                             pair_clearance=track_pair if rules is not None else None,
                             ring_free=ring_free if rules is not None else None,
                             net_via_blocks=net_via_blocks, fanout=fanout, fanout_alt=fanout_alt, fanout_goals=fanout_goals, fanout_far_goals=fanout_far_goals, fanout_strict=fanout_strict, fanout_array=fanout_array, fanout_array_cells=fanout_array_cells,
                             tied_pad_cells=tied_pad_cells, fanout_tie_only=fanout_tie_only,
                             stitch=stitch, existing=existing, via_guard=via_guard,
                             lane_guard=lane_guard, site_guard=site_guard, board_vias=existing_vias)
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        fans = fanned_out.get(ref)
        rows = dense_by_fp.get(ref)
        if not fans or not rows:
            continue
        m = DENSE_RELIEF_MARGIN_NM
        pts = [p.GetPosition() for p in fp.Pads() if p.GetNumber() in rows]
        box = (grid.cell_x(min(p.x for p in pts) - m), grid.cell_y(min(p.y for p in pts) - m),
               grid.cell_x(max(p.x for p in pts) + m), grid.cell_y(max(p.y for p in pts) + m))
        planes = {lay.plane_net for lay in layers if lay.plane_net}
        for code, net in nets.items():
            if not net.route or net.partner or net.group == "power" or code in planes:
                continue
            boxes = problem.plane_relief.setdefault(code, [])
            if box not in boxes:
                boxes.append(box)
        if _DEBUG:
            print(f"[relief] {ref}: plane layer relief in {box} for {len(problem.plane_relief)} nets", flush=True)
    if options.repair_islands_only:
        problem.connections = []
        problem.fanout = []
        problem.stitch = {}
        problem.island_stitch = island_stitch or []
    # Existing through vias already landing in a main pour can take a short
    # pad tie before another fanout via consumes more room. Only actual fills
    # count; an outline over a foreign island is not an electrical target.
    for code in {c for c, _ in fanout}:
        zones = [z for z in board.Zones() if is_pour(z) and z.GetNetCode() == code]
        fills = [(lid, _main_fill(z, lid)) for z in zones for lid in z.GetLayerSet().CuStack() if lid in layer_of]
        for via in fixed_vias.get(code, ()):
            x, y = via.GetPosition().x, via.GetPosition().y
            if not any(via.IsOnLayer(lid) and fill is not None and
                       any(fill[0].Contains(pcbnew.VECTOR2I(x, y), i) for i in fill[1])
                       for lid, fill in fills):
                continue
            cx, cy = grid.cell_x(x), grid.cell_y(y)
            if grid.inside(cx, cy):
                problem.plane_tie_cells.setdefault(code, set()).update(
                    grid.index(layer_of[lid], cx, cy) for lid in via.GetLayerSet().CuStack() if lid in layer_of)
    problem.escape_sides = problem_escape_sides
    if far_kept:
        say(f"Shove: {far_kept} unlocked tracks and vias more than {options.shove_margin_mm:g} mm from the scope stay put")
    problem.stats = {"groups": dict(Counter(n.group for n in nets.values() if n.route)),
                     "net_groups": {n.name: n.group for n in nets.values() if n.route},
                     "extract_seconds": time.time() - t0, "cells": grid.size,
                     "scoped_grid": windowed, "full_grid_cells": full_grid_cells,
                     "grid_window_nm": list(window) if windowed else None,
                     "nets": len(nets), "connections": len(connections), "movable_paths": len(existing), "shove_far_kept": far_kept,
                     "all_connections": all_connections, "owner_maps": len(owners),
                     "fanout_vias": len(fanout), "stranded_pads": stranded_pads, "plane_nets": len(plane_codes), "stitch_spots": sum(len(v) for v in stitch.values()),
                     "escapes": dict(escape_stats),
                     # routed nets all of whose connections this job had to
                     # make: the board check after the run names any of them
                     # it finds still apart (a route with no copper: #57)
                     "whole_nets": sorted(nets[c].name for c, k in per_net.items()
                                          if k and k == per_net_all[c] and nets[c].route),
                     # nets whose routes may end on their pour: the pipeline
                     # checks those joins against the refilled pour
                     "pour_joins": {nets[c].name: {"groups": g, "all": per_net_all[c], "scoped": per_net[c],
                                                   "route": nets[c].route}
                                    for c, g in pour_joined.items() if per_net[c]}}
    problem.stats["raster_cache"] = {"hits": cache.hits-cache_start[0], "misses": cache.misses-cache_start[1],
                                     "bytes": cache.bytes, "limit_bytes": cache.max_bytes}
    return problem


# ---- shove mode: the board's tracks as movable pieces -------------------------

def _overlap(a, b, layer) -> bool:
    """Do two items' copper shapes overlap on this layer?"""
    try:
        return bool(a.GetEffectiveShape(layer).Collide(b.GetEffectiveShape(layer), 0))
    except Exception:
        return False


def _touches_pad(pad, item) -> bool:
    """Does the track or via's copper overlap this pad (a hand-drawn track
    often ends exactly on the pad's edge, so a point test is not enough)?"""
    if item.GetClass() == "PCB_VIA":
        return any(_overlap(pad, item, l) for l in pad.GetLayerSet().CuStack() if item.IsOnLayer(l))
    return pad.IsOnLayer(item.GetLayer()) and _overlap(pad, item, item.GetLayer())


BUCKET_NM = 2_000_000       # spatial buckets for the shove-mode copper links


def _buckets(boxes) -> Dict[Tuple[int, int], List[int]]:
    """The BUCKET_NM squares each box (x0, y0, x1, y1) covers -> box indices."""
    out: Dict[Tuple[int, int], List[int]] = {}
    for i, (x0, y0, x1, y1) in enumerate(boxes):
        for bx in range(x0 // BUCKET_NM, x1 // BUCKET_NM + 1):
            for by in range(y0 // BUCKET_NM, y1 // BUCKET_NM + 1):
                out.setdefault((bx, by), []).append(i)
    return out


def _near(buckets, box) -> Set[int]:
    x0, y0, x1, y1 = box
    out: Set[int] = set()
    for bx in range(x0 // BUCKET_NM, x1 // BUCKET_NM + 1):
        for by in range(y0 // BUCKET_NM, y1 // BUCKET_NM + 1):
            out.update(buckets.get((bx, by), ()))
    return out


def _bbox(item) -> Tuple[int, int, int, int]:
    b = item.GetBoundingBox()
    return (b.GetX(), b.GetY(), b.GetRight(), b.GetBottom())


def _boxes_meet(a, b) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _link_items(items) -> List[int]:
    """Union-find over tracks and vias of one net by touching geometry; returns
    the root per item."""
    n = len(items)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ends: Dict[Tuple[int, int], List[int]] = {}
    for i, item in enumerate(items):
        pts = [item.GetPosition()] if item.GetClass() == "PCB_VIA" else [item.GetStart(), item.GetEnd()]
        for pt in pts:
            ends.setdefault((pt.x, pt.y), []).append(i)
    for same in ends.values():                      # coincident ends (the common case)
        for i in same[1:]:
            parent[find(i)] = find(same[0])
    # T joints, ends inside a via, overlapping copper: only items whose boxes
    # share a bucket are compared (a plane net brings hundreds of vias)
    boxes = [_bbox(item) for item in items]
    buckets = _buckets(boxes)
    for i, item in enumerate(items):
        for j in sorted(_near(buckets, boxes[i])):
            if j <= i:
                continue
            other = items[j]
            if find(i) == find(j) or not _boxes_meet(boxes[i], boxes[j]):
                continue
            if _items_touch(item, other):
                parent[find(i)] = find(j)
    return [find(i) for i in range(n)]


def _items_touch(item, other) -> bool:
    """Do two tracks or vias of one net share copper?"""
    if item.GetClass() == "PCB_VIA" or other.GetClass() == "PCB_VIA":
        track = other if item.GetClass() == "PCB_VIA" else item
        via = item if item.GetClass() == "PCB_VIA" else other
        if track.GetClass() == "PCB_VIA":
            layer = pcbnew.F_Cu          # two vias: through, same stack
        else:
            layer = track.GetLayer()
        return via.IsOnLayer(layer) and _overlap(track, via, layer)
    return other.GetLayer() == item.GetLayer() and _overlap(item, other, item.GetLayer())


def _fill_islands(zones) -> List[dict]:
    """Each separate piece of the zones' fills, per layer: {"layer", "poly"
    (that piece with its holes), "box", "main" (at least a quarter the size
    of its zone's largest piece on the layer: the plane, not a pocket)}."""
    out: List[dict] = []
    for zone in zones:
        for layer in zone.GetLayerSet().CuStack():
            try:
                filled = zone.GetFilledPolysList(layer)
                count = filled.OutlineCount()
                if not count:
                    continue
                areas = [abs(filled.Outline(k).Area()) for k in range(count)]
                big = max(areas)
                for k in range(count):
                    poly = filled.UnitSet(k) if count > 1 else filled
                    b = poly.BBox()
                    out.append({"layer": layer, "poly": poly, "main": areas[k] * 4 >= big,
                                "box": (b.GetX(), b.GetY(), b.GetRight(), b.GetBottom())})
            except Exception:
                continue
    return out


def _on_island(island, item) -> bool:
    """Does the pad, track or via's copper overlap this piece of fill?"""
    layer = island["layer"]
    if item.GetClass() in ("PCB_TRACK", "PCB_ARC"):
        if item.GetLayer() != layer:
            return False
    elif not item.IsOnLayer(layer):
        return False
    try:
        return bool(island["poly"].Collide(item.GetEffectiveShape(layer), 0))
    except Exception:
        return False


def _fixed_links(board, pads, fixed_items, zones):
    """Pads joined by copper the router may not move: overlapping pads, a
    piece of a zone's fill they sit on, a chain of fixed tracks and vias, and
    any mix of those: a pad's locked stub to a via in an inner-layer pour,
    the pour, another pad's via there (pads on F.Cu that only an In2 plane
    joins were each a group of their own, and got tracks across the board
    to each other). Returns (pad index pairs to join, the fixed copper for
    _movable_pieces: {"anchors": fill pieces and fixed items with their
    group, "pads": group -> pad indices}, the pad indices whose group
    reaches a main piece of fill)."""
    n = len(pads)
    islands = _fill_islands(zones)
    m = len(islands)
    parent = list(range(n + m + len(fixed_items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i, j):
        parent[find(i)] = find(j)

    pad_boxes = [_bbox(p) for p in pads]
    pad_buckets = _buckets(pad_boxes)
    island_buckets = _buckets([isl["box"] for isl in islands])
    for i in range(n):                          # overlapping pads (stacked USB-C pins, ...)
        for j in sorted(_near(pad_buckets, pad_boxes[i])):
            if j <= i or find(i) == find(j) or not _boxes_meet(pad_boxes[i], pad_boxes[j]):
                continue
            shared = [l for l in pads[i].GetLayerSet().CuStack() if pads[j].IsOnLayer(l)]
            for layer in shared:
                try:
                    if pads[i].GetEffectiveShape(layer).Collide(pads[j].GetEffectiveShape(layer), 0):
                        join(i, j)
                        break
                except Exception:
                    continue
    for i, pad in enumerate(pads):              # pads on a piece of fill
        for k in _near(island_buckets, pad_boxes[i]):
            if _boxes_meet(pad_boxes[i], islands[k]["box"]) and _on_island(islands[k], pad):
                join(i, n + k)
    if fixed_items:
        base = n + m
        roots = _link_items(fixed_items)
        for t, (item, root) in enumerate(zip(fixed_items, roots)):
            join(base + t, base + root)
            box = _bbox(item)
            for i in _near(pad_buckets, box):
                if _boxes_meet(box, pad_boxes[i]) and _touches_pad(pads[i], item):
                    join(base + t, i)
            for k in _near(island_buckets, box):
                if _boxes_meet(box, islands[k]["box"]) and _on_island(islands[k], item):
                    join(base + t, n + k)
    groups: Dict[int, List[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    links = [(on[0], k) for on in groups.values() for k in on[1:]]
    on_main: Set[int] = set()
    # the fixed copper a movable piece may meet: each fill piece and fixed
    # item, with its group (the pads that group holds, maybe none)
    anchors: List[dict] = []
    for k, isl in enumerate(islands):
        anchors.append({"box": isl["box"], "island": isl, "group": find(n + k)})
        if isl["main"]:
            on_main.update(groups.get(find(n + k), []))
    for t, item in enumerate(fixed_items):
        anchors.append({"box": _bbox(item), "item": item, "group": find(n + m + t)})
    return links, {"anchors": anchors, "pads": groups}, on_main


def _movable_pieces(pads, items, fixed, layer_of: Dict[int, int]) -> List[dict]:
    """The unlocked tracks and vias of one net as connected pieces, each with
    the pads it touches. A piece that meets fixed copper (a piece of zone
    fill, a locked track: fixed from _fixed_links) counts the pads that
    copper's group holds too; pieces that meet only on fixed copper holding
    no pad (two pads' stubs and vias down to an In2 pour, a locked B.Cu run
    between two unlocked vias) are one piece: that copper joins them, and
    ripping one takes the other's join away with it."""
    if not items:
        return []
    roots = _link_items(items)
    item_boxes = [_bbox(item) for item in items]
    anchors = (fixed or {}).get("anchors", [])
    group_pads = (fixed or {}).get("pads", {})
    anchor_buckets = _buckets([a["box"] for a in anchors])
    reaches: List[List[int]] = []                 # per item: the groups of the fixed copper it meets
    for item, box in zip(items, item_boxes):
        groups = set()
        for k in _near(anchor_buckets, box):
            a = anchors[k]
            if a["group"] in groups or not _boxes_meet(box, a["box"]):
                continue
            if ("island" in a and _on_island(a["island"], item)) or ("item" in a and _items_touch(item, a["item"])):
                groups.add(a["group"])
        reaches.append(sorted(groups))
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_on: Dict[int, int] = {}
    for t, root in enumerate(roots):
        parent[find(t)] = find(root)
        for g in reaches[t]:
            if group_pads.get(g):
                continue
            if g in first_on:
                parent[find(t)] = find(first_on[g])
            else:
                first_on[g] = t
    pieces: Dict[int, dict] = {}
    pad_boxes = [_bbox(p) for p in pads]
    pad_buckets = _buckets(pad_boxes)
    for t, item in enumerate(items):
        piece = pieces.setdefault(find(t), {"segments": [], "vias": [], "pads": set(), "items": [],
                                            "width": 0, "via_diameter": 0, "via_drill": 0,
                                            "fixed_contacts": set()})
        if item.GetClass() == "PCB_VIA":
            pos = item.GetPosition()
            piece["vias"].append((pos.x, pos.y))
            try:
                d = int(item.GetWidth(pcbnew.F_Cu))
            except TypeError:
                d = int(item.GetWidth())
            piece["via_diameter"] = max(piece["via_diameter"], d)
            piece["via_drill"] = max(piece["via_drill"], int(item.GetDrillValue()))
        else:
            li = layer_of.get(item.GetLayer())
            if li is None:
                continue
            a, b = item.GetStart(), item.GetEnd()
            w = int(item.GetWidth())
            piece["segments"].append((li, a.x, a.y, b.x, b.y, w))
            piece["width"] = max(piece["width"], w)
        piece["items"].append(item)
        box = item_boxes[t]
        for k in _near(anchor_buckets, box):
            anchor = anchors[k].get("item")
            if anchor is None:
                continue
            points = [anchor.GetPosition()] if anchor.GetClass() == "PCB_VIA" else [anchor.GetStart(), anchor.GetEnd()]
            for lid in anchor.GetLayerSet().CuStack():
                if lid not in layer_of or not item.IsOnLayer(lid):
                    continue
                shape = item.GetEffectiveShape(lid)
                for point in points:
                    if shape.Collide(point, 0):
                        # An endpoint already joined by other fixed copper or
                        # a pad cannot become dangling when this piece moves.
                        point_box = (point.x, point.y, point.x, point.y)
                        supported = any(pads[i].IsOnLayer(lid) and pads[i].GetEffectiveShape(lid).Collide(point, 0)
                                        for i in _near(pad_buckets, point_box))
                        if not supported:
                            for j in _near(anchor_buckets, point_box):
                                other = anchors[j].get("item")
                                if other is not None and other != anchor and other.IsOnLayer(lid) \
                                        and other.GetEffectiveShape(lid).Collide(point, 0):
                                    supported = True
                                    break
                        if not supported:
                            piece["fixed_contacts"].add((layer_of[lid], point.x, point.y))
        for i in _near(pad_buckets, box):
            if _boxes_meet(box, pad_boxes[i]) and _touches_pad(pads[i], item):
                piece["pads"].add(i)
        for g in reaches[t]:
            piece["pads"].update(group_pads.get(g, ()))
    out = [piece for piece in pieces.values() if piece["segments"] or piece["vias"]]
    for piece in out:
        piece["width"] = piece["width"] or (piece["via_diameter"] // 2)
    return out


def _scoped_codes(board, nets: Dict[int, NetInfo], options: NativeOptions) -> Tuple[Set[int], Set[str]]:
    """(net codes in scope, footprint references in scope) of a scoped job."""
    refs: Set[str] = set(options.scope_refs)
    names: Set[str] = set(options.scope_nets)
    if options.scope == SCOPE_SHEETS:
        wanted = set(options.scope_sheets)
        refs = {fp.GetReference() for fp in board.GetFootprints() if sheet_of(fp) in wanted}
        names = set()
    scoped: Set[int] = {code for code, n in nets.items() if n.name in names}
    if refs:
        for fp in board.GetFootprints():
            if fp.GetReference() in refs:
                scoped.update(p.GetNetCode() for p in fp.Pads() if p.GetNetCode() in nets)
    return scoped, refs


REGION_BUCKET_NM = 1_000_000


def _shove_region(board, nets: Dict[int, NetInfo], options: NativeOptions):
    """Shove mode in a scoped job: which out-of-scope tracks may move.

    Returns (net codes in scope, test(box) -> bool), or None for no limit. The
    in-scope nets' tracks all move; another net's track moves only when it
    comes within ``shove_margin_mm`` of the box of an in-scope net's pads
    (its routes run there) or of a pad of the scope's footprints. Reading every unlocked track of a
    9 000-track board as movable for a 12 x 8 mm job took two minutes and
    gigabytes of claims; the far tracks are never in a scoped route's way."""
    margin = int(round(getattr(options, "shove_margin_mm", 5.0) * 1e6))
    if not options.shove or options.scope == SCOPE_BOARD or options.pours_only or margin <= 0:
        return None
    scoped, refs = _scoped_codes(board, nets, options)
    b = REGION_BUCKET_NM
    cells: Set[Tuple[int, int]] = set()
    spans: Dict[int, List[int]] = {}        # routed in-scope net -> the box of its pads

    def mark(x0, y0, x1, y1):
        for i in range((x0 - margin) // b, (x1 + margin) // b + 1):
            for j in range((y0 - margin) // b, (y1 + margin) // b + 1):
                cells.add((i, j))
    for fp in board.GetFootprints():
        in_fp = fp.GetReference() in refs
        for pad in fp.Pads():
            code = pad.GetNetCode()
            bb = pad.GetBoundingBox()
            box = (bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom())
            if in_fp:
                mark(*box)
            if code in scoped and code in nets and nets[code].route:
                s = spans.get(code)
                spans[code] = list(box) if s is None else \
                    [min(s[0], box[0]), min(s[1], box[1]), max(s[2], box[2]), max(s[3], box[3])]
    for box in spans.values():
        mark(*box)              # the routes run between their pads: a track across that span is in the way

    def near(box) -> bool:
        x0, y0, x1, y1 = box
        return any((i, j) in cells for i in range(x0 // b, x1 // b + 1) for j in range(y0 // b, y1 // b + 1))
    return scoped, near


def _scope_frozen(board, nets: Dict[int, NetInfo], options: NativeOptions) -> Set[int]:
    """In a scoped job, the routed nets outside the scope whose tracks shove
    mode must not move: coupled pairs (both nets out of scope), nets of the
    pair routing group, and length-group nets. A net is in scope when its
    name is, or one of its pads is on a footprint in scope (selected, or on
    a chosen sheet), as in_scope judges connections."""
    if options.scope == SCOPE_BOARD or options.pours_only or not getattr(options, "scope_locks_pairs", True):
        return set()
    scoped, _refs = _scoped_codes(board, nets, options)
    tuned = [pat for g in options.length_groups for pat in g.get("nets", [])]
    from .. import si
    out: Set[int] = set()
    for code, n in nets.items():
        if not n.route or code in scoped or (n.partner and n.partner in scoped):
            continue
        if n.partner or n.group == si.GROUP_PAIRS or \
                any(n.name == pat or fnmatch.fnmatchcase(n.name, pat) for pat in tuned):
            out.add(code)
    return out


def in_scope(board, nets: Dict[int, NetInfo], connections: List[Connection],
             options: NativeOptions) -> List[Connection]:
    """Keep the connections the scope asks for. A connection is in scope when
    either end touches a footprint in scope (selected, or on a chosen sheet),
    or its net is in scope (a selected track, via or zone)."""
    if options.pours_only:
        return []
    if options.scope == SCOPE_BOARD:
        return connections
    refs: Set[str] = set(options.scope_refs)
    net_names: Set[str] = set(options.scope_nets)
    if options.scope == SCOPE_SHEETS:
        wanted = set(options.scope_sheets)
        refs = {fp.GetReference() for fp in board.GetFootprints() if sheet_of(fp) in wanted}
        net_names = set()
    kept = []
    for c in connections:
        net = nets[c.net]
        if net.name in net_names:
            kept.append(c)
            continue
        a, b = net.clusters[c.a], net.clusters[c.b]
        if (a.refs | b.refs) & refs:
            kept.append(c)
    return kept
