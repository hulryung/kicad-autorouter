"""Teardrops are zones of their track's net, not pours: the net is still routed."""
import sys
import tempfile
from pathlib import Path

try:
    import pcbnew
except ImportError:
    print("test_teardrop_nets: skipped (KiCad Python required)")
    raise SystemExit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from test_shove_scope import add_pad, outline
from autorouter.engine.compat import is_pour
from autorouter.engine.native import extract, router
from autorouter.engine.native.problem import NativeOptions

MM = 1_000_000


def make_board(teardrops):
    board = pcbnew.BOARD()
    outline(board, 40, 20)
    net = pcbnew.NETINFO_ITEM(board, "SIG")
    board.Add(net)
    part = pcbnew.FOOTPRINT(board)
    part.SetReference("J1")
    board.Add(part)
    for number, x in ((1, 5), (2, 35)):
        add_pad(part, number, x, 10, net)
        zone = pcbnew.ZONE(board)
        zone.SetLayer(pcbnew.F_Cu)
        zone.SetNet(net)
        zone.AddPolygon(pcbnew.VECTOR_VECTOR2I([pcbnew.VECTOR2I(int((x + dx) * MM), int((10 + dy) * MM))
                                               for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]))
        board.Add(zone)
    if teardrops:
        # the Python API cannot mark a zone as a teardrop: the file format can
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "teardrops.kicad_pcb"
            pcbnew.SaveBoard(str(path), board, True)
            text = path.read_text(encoding="utf-8")
            assert text.count("(hatch ") == 2, "fixture: the file format changed"
            path.write_text(text.replace("(hatch ", "(attr (teardrop (type padvia))) (hatch "), encoding="utf-8")
            board = pcbnew.LoadBoard(str(path))
        net = board.FindNet("SIG")
    board.BuildConnectivity()
    return board, net.GetNetCode()


options = NativeOptions(fanout_vias=False, stitch_vias=False, diff_pairs=False, pitch_mm=0.2)

board, code = make_board(teardrops=True)
if not all(z.IsTeardropArea() for z in board.Zones()):
    raise AssertionError("fixture: the zones are not teardrop areas")
assert not any(is_pour(z) for z in board.Zones())
problem = extract.extract(board, options)
assert problem.nets[code].route, "a net with teardrops was taken for a plane net"
result = router.run(problem)
assert result.routed == 1 and not result.failed, result.failed_detail

# ordinary pours over the same pads still make a plane net
board, code = make_board(teardrops=False)
assert all(is_pour(z) for z in board.Zones())
assert code in extract._plane_nets(board, {pcbnew.F_Cu: 0})
print("test_teardrop_nets: teardrops leave their net a signal, pours do not")
