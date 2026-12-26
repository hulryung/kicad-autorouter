"""A pass whose time is gone before its searches says so (issue #53): the
connections it never tried are counted, apart from those it found no way for."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

try:
    import pcbnew  # noqa: F401
except ImportError:
    print("test_untried_connections: skipped (needs KiCad's Python)")
    sys.exit(0)

from test_native_grid import add_net, make_problem, wall
from autorouter.engine.native import pipeline, router


def job(limit):
    p = make_problem(layers=1)
    p.options.time_limit_s = limit
    p.options.allow_vias = False
    add_net(p, 1, (5, 20), (50, 20))
    add_net(p, 2, (5, 30), (50, 30))
    wall(p, 0, 30, 0, 39)
    p.stats["extract_seconds"] = 100.0
    out, said = pipeline.JobResult(), []
    result = router.run(p)
    pipeline._note_untried(out, p, result, said.append)
    return result, out, said


result, out, said = job(1e-9)
assert result.timed_out and out.stats["not_tried"] == 2, out.stats
assert len(said) == 1 and "2 of 2" in said[0] and "100 s" in said[0], said
result, out, said = job(60)
assert len(result.failed) == 2 and "not_tried" not in out.stats and not said, (out.stats, said)
print("test_untried_connections: untried connections counted and named, searched ones are not")
