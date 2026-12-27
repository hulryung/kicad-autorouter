"""A renamed copper layer must not end up in the tuning patterns' temporary board."""
import sys
from pathlib import Path

try:
    import pcbnew
except ImportError:
    print("test_tuning_layer_names: skipped (KiCad Python required)")
    raise SystemExit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from autorouter.engine.native import kicad_tuning

MM = 1_000_000
board = pcbnew.BOARD()
assert board.SetLayerName(pcbnew.F_Cu, "top_copper")
net = pcbnew.NETINFO_ITEM(board, "SIG")
board.Add(net)
track = pcbnew.PCB_TRACK(board)
track.SetNet(net)
track.SetLayer(pcbnew.F_Cu)
track.SetWidth(200_000)
track.SetStart(pcbnew.VECTOR2I(0, 0))
track.SetEnd(pcbnew.VECTOR2I(10 * MM, 0))
board.Add(track)

spec = {"net": "SIG", "base": (pcbnew.F_Cu, 0, 0, 10 * MM, 0, 200_000),
        "members": [str(track.m_Uuid.AsString())], "target": 12 * MM, "tolerance": 100_000,
        "spacing": 600_000, "amin": 200_000, "amax": 1_000_000, "length": 10 * MM}
assert "top_copper" not in kicad_tuning.pattern_sexpr(board, spec, "u") + kicad_tuning.placeholder_sexpr(board, spec, "u")
assert kicad_tuning.attach(board, [spec]) == 1
assert track.GetParentGroup() is not None
print("test_tuning_layer_names: pattern attached on a renamed layer")
