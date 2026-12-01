"""Two fixes from the PIO improvement round:

1. the finer second pass keeps the first pass's pitch when its own grid
   would be bigger than grid_cells_cap (the read of it outlasted the job);
2. length tuning's room check obeys the board's custom clearance rules
   (.kicad_dru): a meander must not sit at the net-class clearance next
   to a net a rule keeps further away.

  python3 tests/test_fine_pass_grid_and_tuning_rules.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import pcbnew
except ImportError:
    print("test_fine_pass_grid_and_tuning_rules: skipped (requires KiCad Python)")
    raise SystemExit(0)

from test_shove_scope import outline, add_pad, add_track, MM
from autorouter.engine.native import extract, pipeline, tuning
from autorouter.engine.native.problem import NativeOptions


def board():
    b = pcbnew.BOARD()
    b.SetCopperLayerCount(2)
    outline(b, 40, 30)
    nets = {}
    for name in ("HV", "SIG"):
        n = pcbnew.NETINFO_ITEM(b, name)
        b.Add(n)
        nets[name] = n
    for ref, x, y, net in (("J1", 5, 10, "HV"), ("J2", 35, 10, "HV"), ("R1", 5, 20, "SIG"), ("R2", 35, 20, "SIG")):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        b.Add(fp)
        add_pad(fp, 1, x, y, nets[net])
    return b, nets


def cells(problem):
    g = problem.grid
    return g.w * g.h, g.pitch


def grid_cap():
    b, _ = board()
    base = NativeOptions(pitch_mm=0.1, time_limit_s=0, stitch_vias=False)
    fine = pipeline.fine_options(base, ["HV", "SIG"], b)
    assert abs(fine.pitch_mm - 0.05) < 1e-9 and abs(fine.coarse_pitch_mm - 0.1) < 1e-9, (fine.pitch_mm, fine.coarse_pitch_mm)
    n_fine, p_fine = cells(extract.extract(b, fine))
    assert p_fine == 50_000, p_fine
    print("ok   the second pass reads at half pitch under the cap (%d cells per layer)" % n_fine)
    fine.grid_cells_cap = 2 * n_fine - 1             # two layers: just too big now
    n_c, p_c = cells(extract.extract(b, fine))
    assert p_c == 100_000 and n_c < n_fine, (p_c, n_c, n_fine)
    print("ok   ...and over it keeps the first pass's 0.1 mm grid (%d cells per layer)" % n_c)
    first = NativeOptions(pitch_mm=0.05, time_limit_s=0, stitch_vias=False, grid_cells_cap=1000)
    assert cells(extract.extract(b, first))[1] == 50_000
    print("ok   a pass with no coarser pitch to fall back on keeps its own")


def tuning_rules():
    with tempfile.TemporaryDirectory() as tmp:
        b, nets = board()
        add_track(b, nets["HV"], pcbnew.F_Cu, (5, 10), (35, 10), w=0.3)
        path = str(Path(tmp) / "t.kicad_pcb")
        b.SetFileName(path)
        lid = pcbnew.F_Cu
        sig = nets["SIG"].GetNetCode()
        # a SIG run 0.5 mm edge to edge from the HV track (centre 0.8 mm off, 0.2 mm wide)
        pts = [(int(10 * MM), int(10.8 * MM)), (int(30 * MM), int(10.8 * MM))]
        clr = int(0.2 * MM)
        assert tuning._Room(b).clear(lid, pts, int(0.2 * MM), sig, clr)
        print("ok   without rules 0.5 mm is clear at the 0.2 mm net-class clearance")
        Path(tmp, "t.kicad_dru").write_text(
            '(version 1)\n(rule "HV"\n  (condition "A.NetName == \'HV\' || B.NetName == \'HV\'")\n'
            '  (constraint clearance (min 0.6mm)))\n')
        room = tuning._Room(b)
        assert room.rules is not None, "the .kicad_dru was not read"
        assert not room.clear(lid, pts, int(0.2 * MM), sig, clr)
        print("ok   with a 0.6 mm HV rule the same run is refused")
        far = [(x, y + int(0.3 * MM)) for x, y in pts]        # 0.8 mm off: clear of the rule
        assert room.clear(lid, far, int(0.2 * MM), sig, clr)
        print("ok   ...and 0.8 mm away is clear again")


def main():
    grid_cap()
    tuning_rules()
    print("test_fine_pass_grid_and_tuning_rules: all passed")


if __name__ == "__main__":
    main()
