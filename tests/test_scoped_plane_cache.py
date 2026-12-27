"""Regression tests for scoped multi-pass RasterCache reuse, mixed signal+plane
scoped_grid_bounds, layer-0 outline reuse, and tried/untried timeout diagnostics."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import pcbnew
except ImportError:
    print("test_scoped_plane_cache: skipped (requires KiCad Python)")
    raise SystemExit(0)

from test_native_grid import add_net, make_problem, wall
from test_plane_foreign_pour import zone
from test_shove_scope import MM, add_pad, add_track, outline
from autorouter.engine.compat import zone_filler
from autorouter.engine.native import extract, pipeline, router, watchdog
from autorouter.engine.native.grid import OffsetCells, SpanCells
from autorouter.engine.native.problem import ExistingPath, NativeOptions, RoutedPath, SCOPE_SELECTION
from autorouter.engine.native.raster_cache import RasterCache


def _add_cutout(board, x0, y0, x1, y1):
    pts = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    for i in range(4):
        a, b = pts[i], pts[(i + 1) % 4]
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(pcbnew.VECTOR2I(int(a[0] * MM), int(a[1] * MM)))
        s.SetEnd(pcbnew.VECTOR2I(int(b[0] * MM), int(b[1] * MM)))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(int(0.1 * MM))
        board.Add(s)


def _make_mixed_board():
    board = pcbnew.BOARD()
    board.SetCopperLayerCount(4)
    outline(board, 200, 110)
    nets = {}
    for name in ("LOCAL", "GND", "+3V3", "LOCAL_GNDA", "FAR"):
        item = pcbnew.NETINFO_ITEM(board, name)
        board.Add(item)
        nets[name] = item

    # Local footprint with a signal pad and a GND pad.
    fp_local = pcbnew.FOOTPRINT(board)
    fp_local.SetReference("U1")
    board.Add(fp_local)
    add_pad(fp_local, 1, 20, 20, nets["LOCAL"])
    add_pad(fp_local, 2, 24, 20, nets["LOCAL"])
    add_pad(fp_local, 3, 20, 23, nets["GND"])
    add_pad(fp_local, 4, 24, 23, nets["+3V3"])

    # Far footprints carrying the same full-board plane nets.
    fp_far = pcbnew.FOOTPRINT(board)
    fp_far.SetReference("U99")
    board.Add(fp_far)
    add_pad(fp_far, 1, 180, 95, nets["GND"])
    add_pad(fp_far, 2, 184, 95, nets["+3V3"])
    add_pad(fp_far, 3, 180, 90, nets["FAR"])
    add_track(board, nets["GND"], pcbnew.F_Cu, (10, 95), (185, 95))
    add_track(board, nets["+3V3"], pcbnew.B_Cu, (10, 90), (185, 90))

    # Separate localized plane net.
    fp_gnda = pcbnew.FOOTPRINT(board)
    fp_gnda.SetReference("J1")
    board.Add(fp_gnda)
    add_pad(fp_gnda, 1, 50, 50, nets["LOCAL_GNDA"])
    add_pad(fp_gnda, 2, 54, 50, nets["LOCAL_GNDA"])

    zone(board, nets["GND"], pcbnew.In1_Cu, ((1, 1), (199, 1), (199, 109), (1, 109)), 0)
    zone(board, nets["+3V3"], pcbnew.In2_Cu, ((1, 1), (199, 1), (199, 109), (1, 109)), 0)
    zone(board, nets["LOCAL_GNDA"], pcbnew.In1_Cu, ((45, 45), (60, 45), (60, 55), (45, 55)), 1)
    zone_filler(board).Fill(board.Zones())
    board.BuildConnectivity()
    return board, nets


def test_mixed_signal_and_plane_bounds():
    board, _ = _make_mixed_board()
    full_opts = NativeOptions(scope=SCOPE_SELECTION, scope_nets=["LOCAL"], scoped_grid=False,
                              fanout_vias=False, stitch_vias=False, pitch_mm=0.2)
    full = extract.extract(board, full_opts)

    mixed_opts = NativeOptions(scope=SCOPE_SELECTION, scope_nets=["LOCAL", "GND", "+3V3"],
                               scoped_grid=True, fanout_vias=True, fanout_first=True,
                               stitch_vias=False, pitch_mm=0.2)
    mixed = extract.extract(board, mixed_opts)
    assert mixed.stats["scoped_grid"]
    assert mixed.grid.size < full.grid.size * 0.1, (mixed.grid.size, full.grid.size)

    ref_opts = NativeOptions(scope=SCOPE_SELECTION, scope_refs=["U1"],
                             scoped_grid=True, fanout_vias=True, fanout_first=True,
                             stitch_vias=False, pitch_mm=0.2)
    ref_prob = extract.extract(board, ref_opts)
    assert ref_prob.stats["scoped_grid"]
    assert ref_prob.grid.size < full.grid.size * 0.1, (ref_prob.grid.size, full.grid.size)
    assert ref_prob.stats["grid_window_nm"] == mixed.stats["grid_window_nm"]

    plane_only_opts = NativeOptions(scope=SCOPE_SELECTION, scope_nets=["LOCAL_GNDA"],
                                    scoped_grid=True, fanout_vias=True, fanout_first=True,
                                    stitch_vias=False, pitch_mm=0.2)
    plane_only = extract.extract(board, plane_only_opts)
    assert plane_only.stats["scoped_grid"]
    assert plane_only.grid.size < full.grid.size * 0.1, (plane_only.grid.size, full.grid.size)
    assert plane_only.grid.inside(plane_only.grid.cell_x(50 * MM), plane_only.grid.cell_y(50 * MM))
    print("ok   mixed signal+plane bounds and plane-only scoped bounds stay compact")


def test_multipass_scoped_raster_cache_hits():
    board, _ = _make_mixed_board()
    opts = NativeOptions(scope=SCOPE_SELECTION, scope_nets=["LOCAL", "GND"],
                         scoped_grid=True, shove=True, fanout_vias=True,
                         fanout_first=True, stitch_vias=False, pitch_mm=0.2,
                         raster_cache_mb=32, time_limit_s=30)
    seen = []

    def spy_extract(b, o, st):
        p = extract.extract(b, o, status=st)
        seen.append((p.stats["grid_window_nm"], (p.grid.ox, p.grid.oy, p.grid.w, p.grid.h),
                     p.stats["raster_cache"]["hits"], o.pours_only, o.fanout_vias))
        return p

    job = pipeline.run_job(board, opts, extract_fn=spy_extract, escalate=False)
    assert len(seen) >= 3, seen
    windows = {row[0] and tuple(row[0]) for row in seen}
    grids = {row[1] for row in seen}
    assert len(windows) == 1, seen
    assert len(grids) == 1, seen
    assert all(row[2] > 0 for row in seen[1:]), seen
    assert job.stats["raster_cache"]["hits"] > 0
    print("ok   multi-pass scoped job keeps identical window and hits RasterCache across early/first/pours")


def test_layer0_outline_offset_equivalence():
    # Pure OffsetCells check on SpanCells and loose list.
    sp = SpanCells()
    sp.add_span(2, 5)
    sp.add_span(10, 12)
    off_sp = OffsetCells(sp, 100)
    assert off_sp.spans == [(102, 105), (110, 112)]
    assert list(off_sp) == [102, 103, 104, 110, 111]
    assert len(off_sp) == len(sp)
    off_loose = OffsetCells([1, 4, 7], 50)
    assert off_loose.spans is None
    assert list(off_loose) == [51, 54, 57]

    for nlayers in (2, 4):
        board = pcbnew.BOARD()
        board.SetCopperLayerCount(nlayers)
        outline(board, 30, 20)
        _add_cutout(board, 12, 8, 16, 12)
        net = pcbnew.NETINFO_ITEM(board, "SIG")
        board.Add(net)
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference("R1")
        board.Add(fp)
        add_pad(fp, 1, 5, 5, net)
        add_pad(fp, 2, 25, 15, net)
        board.BuildConnectivity()

        cache = RasterCache(16 * 1024 * 1024)
        opts = NativeOptions(pitch_mm=0.5, fanout_vias=False, stitch_vias=False, raster_cache_mb=16)
        opts._raster_cache = cache
        prob = extract.extract(board, opts)
        outline_keys = [k for k in cache.entries if len(k) > 2 and k[2] == "outline"]
        assert outline_keys, "expected cached outline entry"
        assert all(k[1] == 0 for k in outline_keys), outline_keys
        # Distinct outline cache keys should be 1 per distinct track/via width, never multiplied by nlayers.
        widths = {k[0] for k in prob.owners}
        assert len(outline_keys) == len(widths), (len(outline_keys), len(widths))

        # Verify every layer's outline blocked cells match direct outside_polygon_cells(li, ...).
        from autorouter.engine.compat import board_outline
        poly = pcbnew.SHAPE_POLY_SET()
        assert board_outline(board, poly, True)
        main_outline, holes = extract._poly_rings(poly)[0]
        edge_clr = max(board.GetDesignSettings().m_CopperEdgeClearance, 0)
        g = prob.grid
        for width in widths:
            base = set(g.outside_polygon_cells(0, main_outline, holes, edge_clr + width // 2))
            for li in range(nlayers):
                direct = set(g.outside_polygon_cells(li, main_outline, holes, edge_clr + width // 2))
                shifted = set(OffsetCells(list(base), li * g.plane))
                assert direct == shifted, (nlayers, li, width)
                # Empty board interior away from the 2 pads must be blocked iff in direct outline set.
                owner = next(v for k, v in prob.owners.items() if k[0] == width)
                for cx in range(g.w):
                    for cy in range(g.h):
                        idx = g.index(li, cx, cy)
                        if idx in direct:
                            assert owner[idx] == -1, (nlayers, li, cx, cy, owner[idx])
        assert all(prob.via_block[idx % g.plane] == 1 for idx in g.outside_polygon_cells(0, main_outline, holes, edge_clr + min(widths) // 2))
    print("ok   layer-0 outline reuse matches direct per-layer rasterization on 2-layer and 4-layer boards")


def test_router_init_stage_and_progress_diagnostics():
    p = make_problem(layers=1, w=60, h=40)
    add_net(p, 1, (5, 10), (50, 10))
    add_net(p, 2, (5, 30), (50, 30))
    p.connections = p.connections[:1]
    existing_rp = RoutedPath(2, p.nets[2].rules.width,
                             [(0, 5 * p.grid.pitch, 30 * p.grid.pitch, 50 * p.grid.pitch, 30 * p.grid.pitch)],
                             [], p.nets[2].rules.via_diameter, p.nets[2].rules.via_drill, pid=1)
    p.existing = [ExistingPath(existing_rp, [(0, 1)], 0,
                               [p.grid.index(0, x, 30) for x in range(5, 51)], [])]
    stages = []
    w = watchdog.start(lambda s: None)
    orig_stage = w.stage

    def rec_stage(name):
        stages.append(name)
        orig_stage(name)

    w.stage = rec_stage
    try:
        r = router.Router(p)
        assert "router_init_seconds" in p.stats and p.stats["router_init_seconds"] >= 0.0
        assert any(s.startswith("claiming 1 movable path") for s in stages), stages
        events = []
        res = r.run(progress=lambda done, total, routed, failed, name: events.append((done, total, name)))
    finally:
        watchdog.stop(w)
    assert res.routed == 1
    assert any(name.startswith("searching ") and done == 0 for done, total, name in events), events
    assert any(done == 1 and total == 1 for done, total, name in events), events

    # _note_untried reports tried count and router_init_seconds when >= 0.5 s.
    p2 = make_problem(layers=1)
    p2.options.time_limit_s = 1e-9
    p2.options.allow_vias = False
    add_net(p2, 1, (5, 20), (50, 20))
    add_net(p2, 2, (5, 30), (50, 30))
    wall(p2, 0, 30, 0, 39)
    p2.stats["extract_seconds"] = 12.0
    out, said = pipeline.JobResult(), []
    res2 = router.run(p2)
    p2.stats["router_init_seconds"] = 62.0
    pipeline._note_untried(out, p2, res2, said.append)
    assert out.stats["not_tried"] == 2 and out.stats["tried"] == 0, out.stats
    assert said and "claiming movable paths took 62 s" in said[0], said
    print("ok   Router.__init__ stage, searching progress, and untried timeout diagnostics verified")


def main():
    test_mixed_signal_and_plane_bounds()
    test_multipass_scoped_raster_cache_hits()
    test_layer0_outline_offset_equivalence()
    test_router_init_stage_and_progress_diagnostics()
    print("test_scoped_plane_cache: all passed")


if __name__ == "__main__":
    main()
