"""Regression tests for audited bugs in dru, router, tuning, si, settings, actions, and render."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from autorouter.engine import si
from autorouter.engine.ai import actions, render
from autorouter.engine.native import dru, router
from autorouter.engine.native.problem import ExistingPath, NativeOptions, RoutedPath
from autorouter.settings import Settings
from test_native_grid import PITCH, RULES, add_net, make_problem


class _FakeBoardForDru:
    def __init__(self, path):
        self.path = path

    def GetFileName(self):
        return self.path

    def GetDesignSettings(self):
        class NC:
            def GetClearance(self):
                return 150_000

        class NS:
            def GetNetclasses(self):
                return {}

            def GetDefaultNetclass(self):
                return NC()

        class DS:
            m_NetSettings = NS()
            m_MinClearance = 100_000

        return DS()


def test_dru_unbalanced_and_escapes():
    classes = {"Default": 150_000}
    for bad in (
        '(version 1) ) (rule "x" (constraint clearance (min 1mm)))',
        '(version 1) (rule "x" (constraint clearance (min 1mm))',
    ):
        parsed = dru.ClearanceRules.parse(bad, classes)
        assert not parsed.rules and parsed.skipped, (bad, parsed.rules, parsed.skipped)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "b.kicad_dru").write_text(bad, encoding="utf-8")
            assert dru.for_board(_FakeBoardForDru(str(Path(tmp, "b.kicad_pcb")))) is None
            assert dru.LAST_PROBLEM, bad

    # Escaped backslashes and quotes in condition strings and rule strings.
    text = (
        '(version 1)\n'
        '(rule "bs" (condition "A.NetName == \'\\\\\\\\RESET\'") (constraint clearance (min 1mm)))\n'
        '(rule "qt" (condition "A.NetName == \'a\\\'b\'") (constraint clearance (min 2mm)))\n'
    )
    rules = dru.ClearanceRules.parse(text, classes)
    assert len(rules.rules) == 2, rules.skipped
    assert rules.between(dru.Item(netname="\\RESET"), dru.Item(netname="sig")) == 1_000_000
    assert rules.between(dru.Item(netname="a'b"), dru.Item(netname="sig")) == 2_000_000
    print("ok   dru rejects unbalanced parens cleanly and unescapes quotes/backslashes")


def test_si_options_clamp_and_markers():
    cfg = si.SiConfig(tune_lengths=False, pair_skew_mm=0.0)
    opts = si.apply_to_options(NativeOptions(tune_lengths=True, pair_skew_tolerance_mm=1.0), cfg, None)
    assert opts.tune_lengths is False and opts.pair_skew_tolerance_mm == 0.0

    # write_drc_rules handles reversed END / BEGIN markers without IndexError.
    with tempfile.TemporaryDirectory() as tmp:
        board_path = Path(tmp) / "board.kicad_pcb"
        dru_path = board_path.with_suffix(".kicad_dru")
        dru_path.write_text(f"(version 1)\n{si.END}\n# stray\n{si.BEGIN}\n", encoding="utf-8")
        fake_board = type("B", (), {"GetFileName": lambda self: str(board_path)})()
        si.write_drc_rules(fake_board, f"{si.BEGIN}\n# generated\n{si.END}\n")
        written = dru_path.read_text(encoding="utf-8")
        assert "# generated" in written

    # drc_rules clamps target < tolerance to min 0mm.
    plan = si.SiPlan(None, "none", length_groups=[
        {"name": "short", "nets": ["SIG"], "target": 200_000, "tolerance": 500_000, "pair": False},
    ])
    fake_board2 = type("B", (), {
        "GetEnabledLayers": lambda self: type("LS", (), {"CuStack": lambda self: []})(),
        "GetCopperLayerCount": lambda self: 0,
    })()
    txt = si.drc_rules(fake_board2, si.SiConfig(), plan)
    assert "(min 0mm)" in txt and "(min -" not in txt, txt
    print("ok   si propagates tune/skew flags, clamps negative min, and handles reversed markers")


def test_actions_and_render():
    probs = actions.validate({"actions": [{"type": "set_track_width", "width_mm": 0.2}]})
    assert probs and "net or x_mm/y_mm" in probs[0], probs
    assert not actions.validate({"actions": [{"type": "set_track_width", "width_mm": 0.2, "net": "SIG"}]})
    assert not actions.validate({"actions": [{"type": "set_track_width", "width_mm": 0.2, "x_mm": 1, "y_mm": 2}]})

    # Rollback executes undo callbacks before BuildConnectivity().
    order = []

    class FakeBoard:
        def GetTracks(self):
            return []

        def Remove(self, item):
            order.append("remove")

        def BuildConnectivity(self):
            order.append("build_connectivity")

    calls = {"n": 0}

    def verify():
        calls["n"] += 1
        return {"violations": 0 if calls["n"] == 1 else 2, "unconnected": 0}

    ba = actions.BoardActions(FakeBoard(), {}, lambda spec: {}, lambda: 0, lambda msg: None, verify_fn=verify)

    def fake_one(act):
        ba._undo.append(lambda: order.append("undo"))
        return actions.ActionResult(act, True, "moved")

    ba._one = fake_one
    ba._check_locked = lambda act: None
    res = ba.apply([{"type": "move_footprint", "ref": "R1"}])
    assert not res[0].ok and res[0].data["verify"]["rolled_back"]
    assert order == ["undo", "build_connectivity"], order

    # Zero-sized SVG returns False instead of raising ZeroDivisionError.
    with tempfile.TemporaryDirectory() as tmp:
        svg = Path(tmp) / "empty.svg"
        png = Path(tmp) / "out.png"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0"></svg>', encoding="utf-8")
        try:
            import wx.svg  # noqa: F401
            with patch.object(render.shutil, "which", return_value=None):
                assert render._svg_to_png(svg, png, 100) is False
        except ImportError:
            pass
    print("ok   actions validate set_track_width, undo before BuildConnectivity, render guards 0x0 SVG")


def test_settings_atomic_save():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, KICAD_AUTOROUTER_HOME=tmp):
        s = Settings(ai_provider="claude-cli", ai_model="test-model")
        with patch("autorouter.settings.os.fsync") as fsync_spy:
            s.save()
        assert fsync_spy.called
        loaded = Settings.load()
        assert loaded.ai_provider == "claude-cli" and loaded.ai_model == "test-model"
    print("ok   settings save/load fsyncs and round-trips cleanly")


def test_router_undo_rip_and_claim_invariants():
    # (a) Rolled-back rip-up restores self.rips.
    p = make_problem(layers=1, w=40, h=30)
    add_net(p, 1, (2, 15), (37, 15))
    add_net(p, 2, (20, 2), (20, 27))
    r = router.Router(p)
    path1 = router._Path(1, p.connections[0], RoutedPath(1, RULES.width, [(0, 2 * PITCH, 15 * PITCH, 37 * PITCH, 15 * PITCH)], [], RULES.via_diameter, RULES.via_drill, pid=1), [])
    r.paths[1] = path1
    r._claim(path1)
    before = dict(r.paths)
    before_rips = dict(r.rips)
    marks = (len(r.restore), len(r.ripped_existing), r.shoved)
    r._rip([1], None)
    assert r.rips[(1, 0, 1)] == 1
    r._undo_rip(before, marks, None, None, before_rips=before_rips)
    assert r.rips == before_rips, r.rips

    # (b) Out-of-order re-claim of a lower-PID path overlapping a higher-PID surviving path
    # matches _rebuild_maps() owners and routed identically.
    p2 = make_problem(layers=1, w=40, h=30)
    add_net(p2, 1, (2, 15), (37, 15))
    add_net(p2, 2, (20, 2), (20, 27))
    r2 = router.Router(p2)
    rp_low = RoutedPath(1, RULES.width, [(0, 5 * PITCH, 15 * PITCH, 35 * PITCH, 15 * PITCH)], [], RULES.via_diameter, RULES.via_drill, pid=1)
    rp_high = RoutedPath(2, RULES.width, [(0, 20 * PITCH, 5 * PITCH, 20 * PITCH, 25 * PITCH)], [], RULES.via_diameter, RULES.via_drill, pid=2)
    p_low = router._Path(1, p2.connections[0], rp_low, [])
    p_high = router._Path(2, p2.connections[1], rp_high, [])
    r2.paths = {1: p_low, 2: p_high}
    r2._claim(p_low)
    r2._claim(p_high)
    before2 = dict(r2.paths)
    marks2 = (len(r2.restore), len(r2.ripped_existing), r2.shoved)
    r2._rip([1], None)
    r2._undo_rip(before2, marks2, None, None, before_rips={})
    owners_after = {k: list(v) for k, v in r2.p.owners.items()}
    routed_after = {k: list(v) for k, v in r2.routed.items()}
    r2._rebuild_maps()
    assert owners_after == {k: list(v) for k, v in r2.p.owners.items()}
    assert routed_after == {k: list(v) for k, v in r2.routed.items()}

    # (c) Existing path revived by _undo_rip, later ripped and restored, appears only once in result.paths.
    p3 = make_problem(layers=1, w=60, h=40)
    add_net(p3, 1, (2, 20), (57, 20))
    add_net(p3, 2, (30, 2), (30, 37))
    p3.connections = []
    p3.options.allow_vias = False
    p3.options.rip_rounds = 0
    p3.options.retry_failed = False
    ex_rp = RoutedPath(2, RULES.width, [(0, 30 * PITCH, 2 * PITCH, 30 * PITCH, 37 * PITCH)], [], RULES.via_diameter, RULES.via_drill, pid=1)
    p3.existing = [ExistingPath(ex_rp, [(0, 1)], 0, [p3.grid.index(0, 30, y) for y in range(2, 38)], [])]
    r3 = router.Router(p3)
    ex_path = r3.paths[1]
    r3.revived.append(ex_path)
    r3._rip([1], None)
    res3 = r3.run()
    matches = [rp for rp in res3.paths if rp.pid == 1]
    assert len(matches) == 1, matches
    print("ok   router _undo_rip restores rips, out-of-order _claim matches _rebuild_maps, no duplicate revived/restored path")


def test_kicad_tuning_and_si():
    try:
        import pcbnew
    except ImportError:
        print("test_audit_regressions: pcbnew checks skipped")
        return
    from test_shove_scope import MM, add_track, outline
    from autorouter.engine.native import pipeline, tuning

    # Layered DRU clearance in tuning._Room.clear.
    with tempfile.TemporaryDirectory() as tmp:
        board = pcbnew.BOARD()
        board.SetCopperLayerCount(4)
        outline(board, 40, 30)
        hv = pcbnew.NETINFO_ITEM(board, "HV")
        sig = pcbnew.NETINFO_ITEM(board, "SIG")
        board.Add(hv)
        board.Add(sig)
        add_track(board, hv, pcbnew.F_Cu, (5, 10), (35, 10), w=0.2)
        add_track(board, hv, pcbnew.In1_Cu, (5, 10), (35, 10), w=0.2)
        path = Path(tmp) / "layered.kicad_pcb"
        board.SetFileName(str(path))
        path.with_suffix(".kicad_dru").write_text(
            '(version 1)\n'
            '(rule "outer" (layer outer) (condition "A.NetName == \'HV\' || B.NetName == \'HV\'") (constraint clearance (min 0.6mm)))\n'
            '(rule "inner" (layer inner) (condition "A.NetName == \'HV\' || B.NetName == \'HV\'") (constraint clearance (min 0.15mm)))\n',
            encoding="utf-8",
        )
        room = tuning._Room(board)
        # Centre-to-centre 0.55 mm with two 0.2 mm tracks => 0.35 mm edge-to-edge gap.
        pts = [(int(10 * MM), int(10.55 * MM)), (int(30 * MM), int(10.55 * MM))]
        assert not room.clear(pcbnew.F_Cu, pts, int(0.2 * MM), sig.GetNetCode(), int(0.15 * MM))
        assert room.clear(pcbnew.In1_Cu, pts, int(0.2 * MM), sig.GetNetCode(), int(0.15 * MM))

        # tuning.tune without removed_sink detaches removed items into tuning._REMOVED.
        b2 = pcbnew.BOARD()
        b2.SetCopperLayerCount(2)
        outline(b2, 60, 40)
        b2.SetFileName(str(Path(tmp) / "sink.kicad_pcb"))
        n1 = pcbnew.NETINFO_ITEM(b2, "D0")
        n2 = pcbnew.NETINFO_ITEM(b2, "D1")
        b2.Add(n1)
        b2.Add(n2)
        add_track(b2, n1, pcbnew.F_Cu, (5, 10), (25, 10), w=0.2)
        add_track(b2, n2, pcbnew.F_Cu, (5, 20), (30, 20), w=0.2)
        before_len = len(tuning._REMOVED)
        tuning.tune(b2, [{"name": "bus", "nets": ["D0", "D1"], "tolerance": 200_000, "target": 0}],
                    spacing_nm=600_000, kicad_patterns=False)
        assert len(tuning._REMOVED) > before_len
        assert all(item.thisown == 0 for item in tuning._REMOVED[before_len:])

        # apply_to_options with tune_lengths=False / pair_skew_mm=0 stops pipeline.tune_lengths.
        bp = pcbnew.BOARD()
        bp.SetCopperLayerCount(2)
        outline(bp, 45, 40)
        bp.SetFileName(str(Path(tmp) / "pair.kicad_pcb"))
        dp = pcbnew.NETINFO_ITEM(bp, "DATA+")
        dn = pcbnew.NETINFO_ITEM(bp, "DATA-")
        bp.Add(dp)
        bp.Add(dn)
        add_track(bp, dp, pcbnew.F_Cu, (5, 10), (25, 10), w=0.2)
        add_track(bp, dn, pcbnew.F_Cu, (5, 20), (31, 20), w=0.2)
        for cfg in (si.SiConfig(tune_lengths=False), si.SiConfig(pair_skew_mm=0.0)):
            o = si.apply_to_options(NativeOptions(kicad_tuning_patterns=False), cfg, None)
            assert pipeline.tune_lengths(bp, o) is None
    print("ok   tuning respects layered DRU rules, detaches removed items, and si disables pair skew tuning")


def main():
    test_dru_unbalanced_and_escapes()
    test_si_options_clamp_and_markers()
    test_actions_and_render()
    test_settings_atomic_save()
    test_router_undo_rip_and_claim_invariants()
    test_kicad_tuning_and_si()
    print("test_audit_regressions: all passed")


if __name__ == "__main__":
    main()
