"""Issue #57: a string of 1206 resistors in series, 0.8 mm between the
pads of neighbours, all in a 1.5 mm clearance class. The first link (its
resistor's other pad on the hot net) got no track at all while the job
said failed=[]: the search ran from one pad's exit to the other's, each
exit lying on the other pad, and the trim to the pads cut the route to
the cell it started on. Every link must get copper, and a connection the
finished board still has apart must be in job.failed.
Builds the board in memory. Needs KiCad's Python; skips otherwise.

  <KiCad python3> tests/test_facing_pads.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

try:
    import pcbnew
except ImportError:
    print("test_facing_pads: skipped (needs KiCad's Python)")
    sys.exit(0)

from autorouter.engine.native import pipeline, router
from autorouter.engine.native.problem import NativeOptions

MM = 1_000_000
ROW = 6                       # resistors in the string
SPAN = 2.925                  # pad 1 to pad 2 of one 1206
GAPS = [1.95] + [1.7875] * (ROW - 2)   # pad centre to pad centre between neighbours, as on the reporting board


def pt(x, y):
    return pcbnew.VECTOR2I(int(round(x * MM)), int(round(y * MM)))


def add_pad(fp, number, x, y, net, w, h):
    p = pcbnew.PAD(fp)
    p.SetNumber(str(number))
    p.SetShape(pcbnew.PAD_SHAPE_RECT)
    p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    p.SetLayerSet(p.SMDMask())
    p.SetSize(pcbnew.VECTOR2I(int(w * MM), int(h * MM)))
    p.SetPosition(pt(x, y))
    p.SetNet(net)
    fp.Add(p)


def make_board():
    board = pcbnew.BOARD()
    names = ["HOT"] + [f"D{i}" for i in range(1, ROW)] + ["END"]
    nets = {}
    for name in names:
        nets[name] = pcbnew.NETINFO_ITEM(board, name)
        board.Add(nets[name])
    ns = board.GetDesignSettings().m_NetSettings
    hv = pcbnew.NETCLASS("HV")
    hv.SetClearance(int(1.5 * MM))
    hv.SetTrackWidth(int(0.3 * MM))
    ns.SetNetclass("HV", hv)
    for name in names:
        ns.SetNetclassPatternAssignment(name, "HV")
    w, h = 60, 30
    for (x1, y1), (x2, y2) in (((0, 0), (w, 0)), ((w, 0), (w, h)), ((w, h), (0, h)), ((0, h), (0, 0))):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetStart(pt(x1, y1))
        s.SetEnd(pt(x2, y2))
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(int(0.1 * MM))
        board.Add(s)
    x = 10.0
    for i in range(ROW):
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference(f"R{i + 1}")
        board.Add(fp)
        if i:
            x += SPAN + GAPS[i - 1]
        add_pad(fp, 1, x, 15, nets[names[i]], 1.125, 1.75)
        add_pad(fp, 2, x + SPAN, 15, nets[names[i + 1]], 1.125, 1.75)
    # the hot net and the string's end go on to connectors elsewhere
    for ref, net, x, y in (("J1", "HOT", 5, 5), ("J2", "END", 50, 25)):
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference(ref)
        board.Add(fp)
        add_pad(fp, 1, x, y, nets[net], 1.5, 1.5)
    return board, nets


def tracks_of(board, net):
    return [t for t in board.GetTracks() if t.GetNetCode() == net.GetNetCode()]


def check(name, cond, detail=""):
    if not cond:
        print(f"FAIL {name} {detail}")
        sys.exit(1)
    print(f"ok   {name}")


def routed_string(opts, what):
    board, nets = make_board()
    job = pipeline.run_job(board, NativeOptions(**opts))
    board.BuildConnectivity()
    bare = [n for n in [f"D{i}" for i in range(1, ROW)] if not tracks_of(board, nets[n])]
    check(f"{what}: every link of the string has a track", not bare, f"no copper on {bare}, failed {job.failed}")
    left = board.GetConnectivity().GetUnconnectedCount(True)
    check(f"{what}: the board is fully connected", left == 0, f"{left} unconnected, failed {job.failed}")


def main():
    opts = dict(pitch_mm=0.1, fanout_vias=False, stitch_vias=False, wall_limit_s=0)
    routed_string(opts, "short links")
    # every link through the search: its exits lie on the facing pads, and
    # the trim to the pads must keep the bridge over the gap
    routed_string(dict(opts, direct_max_mm=0), "searched links")

    # A route that ends without copper (the old trim, forced on D1) must
    # be reported, not counted as made.
    trim = router.Router._trim_to_pads

    def empty(self, conn, cells):
        if self.p.nets[conn.net].name == "D1":
            return cells[:1]
        return trim(self, conn, cells)

    router.Router._trim_to_pads = empty
    try:
        board, nets = make_board()
        job = pipeline.run_job(board, NativeOptions(**dict(opts, direct_max_mm=0)))
    finally:
        router.Router._trim_to_pads = trim
    check("a link left without copper is in job.failed", "D1" in job.failed, str(job.failed))
    check("...with the pad that was left apart",
          any(d.get("net") == "D1" and d.get("pads") for d in job.failed_detail), str(job.failed_detail))
    print("test_facing_pads: all passed")


if __name__ == "__main__":
    main()
