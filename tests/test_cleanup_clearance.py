"""Clean-up and tuning geometry keeps its clearance: snapped joins, meander arcs."""
import math
import sys
from pathlib import Path

try:
    import pcbnew
except ImportError:
    print("test_cleanup_clearance: skipped (KiCad Python required)")
    raise SystemExit(0)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))
from autorouter.engine.native import apply, tuning

MM = 1_000_000
WIDTH = CLEARANCE = 200_000


def new_board():
    board = pcbnew.BOARD()
    board.GetDesignSettings().m_NetSettings.GetDefaultNetclass().SetClearance(CLEARANCE)
    nets = []
    for name in ("A", "B"):
        net = pcbnew.NETINFO_ITEM(board, name)
        board.Add(net)
        nets.append(net)
    return board, nets


def track(board, net, x1, y1, x2, y2):
    item = pcbnew.PCB_TRACK(board)
    item.SetNet(net)
    item.SetLayer(pcbnew.F_Cu)
    item.SetWidth(WIDTH)
    item.SetStart(pcbnew.VECTOR2I(round(x1 * MM), round(y1 * MM)))
    item.SetEnd(pcbnew.VECTOR2I(round(x2 * MM), round(y2 * MM)))
    board.Add(item)
    return item


def ends(item):
    s, e = item.GetStart(), item.GetEnd()
    return s.x, s.y, e.x, e.y


# a tiny odd-angle piece between two straight ones: snapping squares the corner
for neighbour in (False, True):
    board, (a, b) = new_board()
    own = [track(board, a, 0, 0, 1.0, 0), track(board, a, 1.0, 0, 1.05, 0.02), track(board, a, 1.05, 0.02, 1.05, 1.0)]
    if neighbour:
        other = track(board, b, 0.8029, -0.8029, 1.8029, 0.1971)        # clear of the piece, not of a square corner
    fixed = apply.snap_tiny_joins(board, own)
    if not neighbour:
        assert fixed == 1, "a free corner is snapped"
        continue
    gap = min(tuning._seg_dist(ends(t), ends(other)) for t in board.GetTracks() if t.GetNetCode() == a.GetNetCode())
    assert gap >= WIDTH + CLEARANCE - 500, f"snapping pinched the neighbour: {gap / 1000 - 400:.1f} um"

# a coupled pair's partner may run closer than the class clearance: a join
# that brings the pair no closer is still snapped
board, (a, b) = new_board()
own = [track(board, a, 0, 0, 5, 0), track(board, a, 5, 0, 5.03, 0.005), track(board, a, 5.03, 0.005, 8, 2.975)]
track(board, b, 0, -0.35, 5, -0.35)
assert apply.snap_tiny_joins(board, own) == 1, "a pair at a narrow gap is snapped"

# every bump that is said to fit clears a neighbour with its arcs as drawn
board, (a, b) = new_board()
run = track(board, a, 0, 0, 10, 0)
points = []
for k in range(40):
    x, y = 0.6 + k * 0.23, 0.75 + (k % 7) * 0.03
    via = pcbnew.PCB_VIA(board)
    via.SetNet(b)
    via.SetPosition(pcbnew.VECTOR2I(round(x * MM), round(y * MM)))
    via.SetWidth(300_000)
    via.SetDrill(150_000)
    board.Add(via)
    points.append((x * MM, y * MM))
pitch = 600_000
slots = tuning._slots(tuning._Room(board), tuning._Run([run], (0, 0), (10 * MM, 0)), pitch, 200_000, 1_000_000, CLEARANCE, 0)
assert slots
checked = 0
for slot in slots:
    c = tuning._extra(slot.amax, pitch)[1]
    if not tuning._rounded(c):
        continue
    q = tuning._bump(0, 0, 1, 0, 0, slot.side, slot.x0, pitch, slot.amax, c)
    for i in range(0, len(q), 3):
        # the quarter circle through start, middle, end: its centre lies
        # opposite the middle, one radius (c) away from all three
        (sx, sy), (px, py), (ex, ey) = q[i:i + 3]
        mx, my = (sx + ex) / 2, (sy + ey) / 2
        d = math.hypot(px - mx, py - my)
        cx, cy = px - (px - mx) / d * c, py - (py - my) / d * c
        a0 = math.atan2(sy - cy, sx - cx)
        sweep = (math.atan2(ey - cy, ex - cx) - a0 + math.pi) % (2 * math.pi) - math.pi
        for n in range(17):
            x, y = cx + c * math.cos(a0 + sweep * n / 16), cy + c * math.sin(a0 + sweep * n / 16)
            gap = min(math.hypot(x - vx, y - vy) for vx, vy in points) - WIDTH / 2 - 150_000
            assert gap >= CLEARANCE - 500, f"a meander arc comes {(CLEARANCE - gap) / 1000:.1f} um too close"
            checked += 1
assert checked

# a neighbour at exactly the clearance (a pair's partner) does not stop bumps on the free side
board, (a, b) = new_board()
run = track(board, a, 0, 0, 10, 0)
track(board, b, 0, (WIDTH + CLEARANCE) / MM, 10, (WIDTH + CLEARANCE) / MM)
slots = tuning._slots(tuning._Room(board), tuning._Run([run], (0, 0), (10 * MM, 0)), pitch, 200_000, 1_000_000, CLEARANCE, 0)
assert slots and len({slot.side for slot in slots}) == 1, "a run beside its partner takes meanders on the free side"
# at 45 degrees rounding to whole nanometres costs no slot either
counts = []
for gap in (CLEARANCE, 2 * CLEARANCE):
    board, (a, b) = new_board()
    n, off = 12 / math.sqrt(2), (WIDTH + gap) / math.sqrt(2) / MM
    run = track(board, a, 0, 0, n, n)
    track(board, b, off, -off, n + off, n - off)
    end = run.GetEnd()
    slots = tuning._slots(tuning._Room(board), tuning._Run([run], (0, 0), (end.x, end.y)), pitch, 200_000, 1_000_000, CLEARANCE, 0)
    counts.append(len([slot for slot in slots if slot.side == 1]))
assert counts[0] == counts[1] > 0, f"slots beside a partner at the clearance, and further off: {counts}"
print("test_cleanup_clearance: snapped joins and meander arcs keep their clearance")
