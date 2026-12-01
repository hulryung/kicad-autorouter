"""What the router works on, independent of pcbnew."""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .grid import Grid


@dataclass
class LayerInfo:
    index: int              # 0..n-1, top to bottom, among the routable layers
    kicad_id: int
    name: str
    horizontal: bool        # preferred direction
    routable: bool = True   # False: copper is modelled (vias must clear it) but no track may go there
    plane_net: int = 0      # an inner layer poured over most of the board by this net: other nets pay to run there


@dataclass(frozen=True)
class NetRules:
    width: int              # nm
    clearance: int          # nm
    via_diameter: int
    via_drill: int

    @property
    def key(self) -> Tuple[int, int]:
        """Owner maps are shared by nets with the same inflation."""
        return (self.width, self.clearance)


@dataclass
class Cluster:
    """Copper of one net that is already connected together."""
    cells: Set[int] = field(default_factory=set)          # grid indices (all layers)
    copper: Set[int] = field(default_factory=set)         # cells inside the pads' copper, on their layers
    anchors: List[Tuple[int, int]] = field(default_factory=list)   # (cx, cy) pad centres, for the heuristic
    refs: Set[str] = field(default_factory=set)           # footprints whose pads are in here
    tight: bool = False                                   # holds a necked-down (fine-pitch) escape


@dataclass
class NetInfo:
    code: int
    name: str
    rules: NetRules
    clusters: List[Cluster] = field(default_factory=list)
    # grid cell -> (exit x, exit y, pad x, pad y) in nm: a route that starts or
    # ends on this cell continues off-grid to the exit point and then along
    # the pad's axis into the pad centre, the way a hand-routed escape does.
    endpoints: Dict[int, Tuple[int, int, int, int, int]] = field(default_factory=dict)   # + stub width
    route: bool = True              # False: pour net, only fanned out to its plane with vias
    partner: int = 0                # the other net of a differential pair, 0 if none
    pair_gap: int = 0               # nm, gap between the pair's tracks
    pair_width: int = 0             # nm, each track of the coupled run (0 = rules.width)
    layer_widths: Dict[int, int] = field(default_factory=dict)   # layer index -> nm (controlled impedance)
    group: str = ""                 # routing group (see engine/si.py)
    rank: int = 0                   # the group's place in the routing order (0 = first)


@dataclass
class Connection:
    net: int
    a: int                  # cluster indices in NetInfo.clusters
    b: int
    estimate: int           # cells, for ordering
    priority: int = 1       # 0 = touches a fine-pitch escape: routed first, like a designer would
    width: int = 0          # nm; 0 = the net's width
    neck: int = 0           # nm; >0: near fine-pitch ends the track is this narrow, then widens
    pair: int = 0           # >0: id shared by the two connections of a differential pair
    rank: int = 0           # the net's routing group's place in the order (0 = routed first)


@dataclass
class RoutedPath:
    net: int
    width: int
    # (layer index, x1, y1, x2, y2) in nm, or with a sixth item: a width that
    # differs from the path's width (necked-down pad escapes)
    segments: List[Tuple]
    vias: List[Tuple[int, int]]                      # (x, y) in nm
    via_diameter: int
    via_drill: int
    pid: int = 0                     # set by the router; rip-up removes paths by id


@dataclass
class ExistingPath:
    """Tracks and vias already on the board that the router may rip up and
    reroute (shove mode): one connected piece of one net, with the clusters
    it joins and the board items behind it."""
    path: RoutedPath
    joins: List[Tuple[int, int]]     # cluster index pairs this piece connects
    cluster: int                     # one cluster it touches (-1: a dangling piece)
    cells: List[int]                 # centreline cells, where a route may end on it
    items: list                      # the pcbnew items, for removal on rip-up
    pad_exits: List[List[int]] = field(default_factory=list)   # per pad it touches: the pad's exit cells
    fixed_contacts: Set[Tuple[int, int, int]] = field(default_factory=set)  # layer, x/y nm: endpoints of fixed copper it meets


SCOPE_BOARD, SCOPE_SELECTION, SCOPE_SHEETS = "board", "selection", "sheets"
SIZE_AUTO, SIZE_NETCLASS, SIZE_CURRENT, SIZE_FIXED = "auto", "netclass", "current", "fixed"
POWER_PATTERNS = ["+*", "V*", "*VCC*", "*VDD*", "*VBUS*", "*VIN*", "*VOUT*", "*3V3*", "*5V*", "*12V*", "*24V*",
                  "*PWR*", "*POWER*", "*VBAT*", "GND*", "*GND"]


@dataclass
class NativeOptions:
    pitch_mm: float = 0.1
    # What to route: the whole board, only connections touching the given
    # footprints / nets (the editor selection), or footprints from the given
    # schematic sheets.
    scope: str = SCOPE_BOARD
    scope_refs: List[str] = field(default_factory=list)
    scope_nets: List[str] = field(default_factory=list)
    scope_sheets: List[str] = field(default_factory=list)
    # Track width and via size: per net from the net class (KiCad's default),
    # the editor's current track/via selection, or one fixed size (nm).
    neck_down: bool = True          # narrower escape stubs at fine-pitch pads
    pour_goals: bool = True         # a route to pads a filled pour joins may end on the pour (see pipeline's check)
    escape_sides: Dict[Tuple[str, str], Tuple[int, int]] = field(default_factory=dict)
    # (reference, pad number) -> the exit point chosen for that pad by an earlier pass of the same job, so
    # the vias that pass dropped do not flip a later pass's choice of side
    dual_escapes: bool = False      # SMD pads get an exit on both ends (the search picks one); the open-net pass
    neck_length_mm: float = 1.5     # how far from a fine-pitch pin the track stays at the neck width
    fanout_vias: bool = True        # pads of nets with a copper zone get a via to that plane
    plane_fanout_reach_mm: float = 6.0  # expand only when the local 3 mm ring has no own-plane goals
    diff_pairs: bool = True         # route +/- pairs coupled, at the net class pair width and gap
    stitch_vias: bool = True        # via stitching across pour nets that span several layers, beside signal layer changes only
    stitch_pitch_mm: float = 4.0    # grid pitch of the candidate stitching spots (a via lands within 3/4 of it of a layer change)
    power_pours: bool = True        # routed nets with pours on 2+ layers: pad fanout vias and coarser stitching
    plane_nets: bool = True         # nets whose pour covers their pads are planes: vias to the pour, no tracks
    protect_pour_regions: bool = False  # reserve zone polygons for their own net, including mixed-net layers
    power_trunks_first: bool = False  # routed power nets with 4+ clusters precede single-ended signals
    fanout_first: bool = True       # drop the plane nets' pad vias before the signals are routed (decoupling first)
    preserve_plane_fanout: bool = True  # keep early fanout vias/stubs fixed through later signal passes
    fanout_first_every_pad: bool = True   # ...for every plane pad, even one an outer pour joins before the signals
    repair_islands_only: bool = False  # final refill: join isolated copper, no other routing
    pours_only: bool = False          # the pipeline's last pass: fanout/stitch, no signal routing
    shove: bool = False             # existing (unlocked) tracks of routable nets may be ripped up and rerouted
    # UUIDs of tracks and vias an earlier pass of the same job dropped (the plane
    # nets' pad vias): the signal passes may rip them up when one walls in a
    # connection's only corridor; the pour pass places them again where room is left
    movable_uuids: List[str] = field(default_factory=list)
    locked_uuids: List[str] = field(default_factory=list)    # board items shove mode may not move (a coupled pair's lines)
    # a scoped job in shove mode leaves the tracks of coupled pairs and
    # length-group nets outside its scope where they are (a scoped pass for
    # 8 open nets must not lengthen a tuned pair it was never asked about);
    # plain signals outside the scope stay movable, to make room
    scope_locks_pairs: bool = True
    # ...and moves another net's track only within this many mm of the
    # scope's pads (0: anywhere on the board)
    shove_margin_mm: float = 5.0
    scoped_grid: bool = True        # scoped jobs use a pad/copper window plus shove_margin_mm; False uses the whole board
    via_keepouts: List[dict] = field(default_factory=list)  # rect_nm, layers, nets/groups, margin_nm
    layer_keepouts: List[dict] = field(default_factory=list)  # rect_nm and layers; blocks copper on those layers
    keepouts: List[Tuple[int, int, int, int]] = field(default_factory=list)   # nm rects blocked for this run
    # UUIDs of plane-net pads routed as strays of their net even where its
    # pour's outline covers them: the pipeline's pass for pads the job's
    # copper cut off their pour (no via site there; see pipeline.lost_plane_pads)
    stray_pads: List[str] = field(default_factory=list)
    # ...only where the pour on the pad's layer does not reach it, or reaches it on an island with no
    # through-hole pin or via of the net (a designer lets the pour join the pads it covers; the pour
    # pass refills the pours first, so an island the new tracks cut off gets its via)
    fanout_only_unconnected: bool = True
    track_mode: str = SIZE_AUTO
    power_patterns: List[str] = field(default_factory=lambda: list(POWER_PATTERNS))
    track_width: int = 0
    via_mode: str = SIZE_NETCLASS
    via_diameter: int = 0
    via_drill: int = 0
    via_cost: int = 25                 # in straight cells
    plane_layer_cost: int = 8          # per straight cell (10) extra on another net's inner plane layer: a track
                                       # there cuts up the pour, so a designer uses the plane only as a last resort
    allow_vias: bool = True
    via_in_small_pads: bool = False    # vias may be drilled into SMD pads smaller than via_in_pad_min_mm (fab fills them)
    via_in_pad_min_mm: float = 1.5     # SMD pads with both sides at least this big (exposed/thermal pads) may hold vias
    via_in_pad_last_resort: bool = True    # the second pass may drill a small pad when nothing else routes the net (off: never, e.g. no via filling)
    flat_first: bool = True            # a route with vias is tried on one outer layer alone; the flat route wins when nearly direct
    max_expansions: int = 400_000
    # A pass whose grid (all layers) would have more cells than grid_cells_cap is read at
    # coarse_pitch_mm instead (0 = no cap / no fallback). The pipeline sets coarse_pitch_mm to the
    # first pass's pitch for the finer second pass: with the opens spread over a big board the
    # half-pitch read alone outlasted the job (PIO: 530 s of set-up, 0 connections tried).
    grid_cells_cap: int = 12_000_000
    coarse_pitch_mm: float = 0.0
    fine_budget_s: Optional[float] = None   # the finer second pass's own time budget; None = 60 s + 20 s per
                                            # open connection, 0 = none (benchmarks: same input, same result)
    conn_time_s: float = 20.0          # one connection's searches (a rip-up attempt: twice); 0 = no limit
    time_limit_s: float = 600.0        # the whole job (all passes); 0 = no limit. Rip-up on a big board
                                       # can otherwise grind for hours with the counter standing still
    # A wall-clock cap on the whole job on top of time_limit_s, which benchmarks count in search work
    # only: wide isolation rings, board reads and clean-up are not search work and once took a
    # "10-minute" run four hours. None = automatic (3x the time limit, at least limit + 20 min;
    # none without a time limit), 0 = no cap. wall_deadline is the epoch-based, sleep-adjusted time (watchdog.wall_time()) set by
    # the pipeline for every pass.
    wall_limit_s: Optional[float] = None
    wall_deadline: float = 0.0
    # The pass's time limit counted from before its board read (astar.clock() units, set by the
    # pipeline): a whole-board read at 0.1 mm takes minutes, and counted from the search start a
    # "15-minute" pass ran 18. The search still gets min(time_limit_s, 60 s) after a long read.
    pass_deadline: float = 0.0
    retry_failed: bool = True
    rip_up: bool = True                # rip up and reroute paths that block a failed connection
    rip_rounds: int = 8                # how many rip-up rounds over the failed connections
    rip_limit: int = 5                 # how often one connection may be ripped up
    fine_shove: bool = True            # the finer second pass may rip up and reroute the first pass's tracks
    skip_nets: List[str] = field(default_factory=list)       # names or fnmatch patterns
    class_widths: Dict[str, int] = field(default_factory=dict)   # net class -> track width (nm) a routing guide asks for
    class_vias: Dict[str, Tuple[int, int]] = field(default_factory=dict)   # net class -> (via diameter, drill) nm
    net_widths: Dict[str, int] = field(default_factory=dict)     # net name or fnmatch pattern -> track width (nm), beats class_widths
    custom_rules: bool = True       # clearances from the board's .kicad_dru (an HV-to-logic gap, a fine-pitch part's relief)
    ignore_net_classes: List[str] = field(default_factory=list)
    routable_layers: Optional[List[bool]] = None             # over the board's copper stack
    horizontal_layers: Optional[List[bool]] = None
    turn_cost: int = 2
    # Design intent (engine/si.py): the order of the routing groups, extra name
    # patterns per group, per-net controlled-impedance sizes and length groups.
    route_order: List[str] = field(default_factory=list)                 # empty = si.DEFAULT_ORDER
    route_groups: Dict[str, List[str]] = field(default_factory=dict)
    impedance: Dict[str, dict] = field(default_factory=dict)             # net name -> sizes per KiCad layer id
    length_groups: List[dict] = field(default_factory=list)              # tuned after routing
    pair_skew_tolerance_mm: float = 1.0  # automatic pair matching without an explicit group; 0 disables
    tune_lengths: bool = True
    kicad_tuning_patterns: bool = True  # meanders become KiCad tuning patterns (the length tuner can retune them)
    pth_hole_clearance_mm: float = 0.0  # plated pad holes to other copper, when stricter than the hole clearance (fab rules)
    tune_rounded: bool = True          # meander corners are arc fillets (KiCad's round style), else 45-degree chamfers
    cut_acute: bool = True             # no corner sharper than 90 degrees: cut it with a 0/45/90 run
    outward_exits: bool = True         # two-pin parts may also be left straight out of their ends
    direct_links: bool = True          # close pads with a clear line between them: a direct track first
    direct_max_mm: float = 5.0         # ...up to this far apart
    pair_min_span_mm: float = 3.0      # pair ends closer than this: coupling is unnecessary, connect directly
    pair_uncoupled_max_mm: float = 5.0  # a pair connected directly whose nets are no longer than this: skew waived
    pair_direct_via_factor: int = 3    # a pair connected directly (an exception) pays this many times the via cost
    pair_loose_ends: bool = True       # an end the pair cannot enter side by side: finish it single-ended (noted)
    pair_via_swap: bool = True         # pins in opposite order at the two ends: one line crosses under the other through two vias
    protect_groups: bool = True        # rip-up may not move a pair/memory/high-speed route for a later group

    raster_cache_mb: float = 128.0    # shared raw geometry raster cache per job; 0 disables


@dataclass
class RoutingProblem:
    grid: Grid
    layers: List[LayerInfo]
    owners: Dict[Tuple[int, int], "array"]        # rules.key -> owner map
    via_block: bytearray                          # per 2-D cell: 1 = no via here
    nets: Dict[int, NetInfo]
    connections: List[Connection]
    options: NativeOptions
    stats: Dict[str, float] = field(default_factory=dict)
    # (key clearance, net code) -> the clearance between a net of that owner map and that net's tracks,
    # under the board's custom rules; None = the larger of the two net clearances
    pair_clearance: Optional[object] = None
    # (key clearance, ring radius, box nm, net code) -> None or a filter taking an isolation ring's
    # cells and dropping the corridors to the map's pads that already sit closer; None = no custom rules
    ring_free: Optional[object] = None
    net_via_blocks: Dict[int, bytearray] = field(default_factory=dict)
    fanout: List[Tuple[int, int]] = field(default_factory=list)   # (net, exit cell) wanting a via to a plane
    fanout_alt: Dict[int, List[int]] = field(default_factory=dict)   # exit cell -> the pad's other exits to try
    fanout_far_goals: Dict[int, Set[int]] = field(default_factory=dict)  # coarse outer-ring fallback after local search fails
    fanout_goals: Dict[int, Set[int]] = field(default_factory=dict)  # exit cell -> cells on the net's pour, within reach
    # exit cells of pads whose via is stranded in a pour island: the new via
    # must land on the goals (the filled plane), not next to the pad
    fanout_strict: Set[int] = field(default_factory=set)
    # exit cell of a large plane pad (a QFN's exposed pad) -> grid spots
    # (cx, cy) inside the pad for an array of vias, the way a designer ties a
    # thermal pad down (the single via is the fallback)
    fanout_array: Dict[int, List[Tuple[int, int]]] = field(default_factory=dict)
    fanout_array_cells: Dict[int, Set[int]] = field(default_factory=dict)   # ...and that pad's copper cells
    tied_pad_cells: Dict[int, Set[int]] = field(default_factory=dict)       # net -> copper of big pads a via already ties
    plane_tie_cells: Dict[int, Set[int]] = field(default_factory=dict)      # existing via centres on a main filled plane
    # exit cells of fine-pitch plane pins whose part has an exposed pad of the
    # same net: they join that pad with a short track instead of a via
    fanout_tie_only: Set[int] = field(default_factory=set)
    stitch: Dict[int, List[Tuple[int, int]]] = field(default_factory=dict)   # net -> candidate (cx, cy) via spots
    island_stitch: List[Tuple[int, List[Tuple[int, int]]]] = field(default_factory=list)
    board_vias: Dict[int, List[Tuple[int, int]]] = field(default_factory=dict)   # net -> via centres (nm) on the board already
    # net -> cell boxes (x0, y0, x1, y1) round a dense-row connector whose
    # pairs fan outward: there that net (a signal, not power or a pair) pays
    # less to run on a plane layer
    plane_relief: Dict[int, List[Tuple[int, int, int, int]]] = field(default_factory=dict)
    escape_sides: Dict[Tuple[str, str], Tuple[int, int]] = field(default_factory=dict)   # see NativeOptions
    hole_to_hole: int = 0                         # nm, board's hole-to-hole minimum
    max_via_drill: int = 0                        # nm, the largest via drill any net uses
    safety: int = 0                               # nm added to every obstacle radius
    existing: List[ExistingPath] = field(default_factory=list)   # shove mode: movable board copper
    via_guard: Optional["array"] = None           # per 2-D cell: net whose pad outlet a via here would block (-1: several)
    lane_guard: Optional["array"] = None          # per cell: net whose pad outlet this is; other centrelines keep out
    site_guard: Optional["array"] = None          # per cell: net whose pin via site this is (no other centreline; -1: several)
