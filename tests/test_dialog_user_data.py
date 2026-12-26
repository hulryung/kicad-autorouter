"""What the dialog must not lose: the board's tracks when a run cannot start,
the design-intent file, and its own way out. The handlers run on stand-ins,
so no window is opened. Needs KiCad's Python (wx, pcbnew); skips otherwise."""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))

try:
    import pcbnew  # noqa: F401
    import wx
except ImportError:
    print("test_dialog_user_data: skipped (needs KiCad's Python)")
    sys.exit(0)

from autorouter.dialog import AutorouterDialog
from autorouter.engine import si
from autorouter.engine.options import RouteOptions
from autorouter.guide_page import GuidePage
from autorouter.si_page import SiPage


def sheets_without_a_tick():
    """'Remove all tracks' with no sheet ticked: refused before the removal."""
    started, told = [], []
    dialog = SimpleNamespace(
        _collect_options=lambda: RouteOptions(remove_existing_tracks=True),
        scope_choice=SimpleNamespace(GetSelection=lambda: 2), sheet_list=SimpleNamespace(GetCheckedItems=lambda: ()),
        _preflight=lambda: True, _save_settings=lambda: None, _start_native=lambda: started.append(1))
    with patch.object(wx, "MessageBox", side_effect=lambda text, *a: told.append(text)):
        AutorouterDialog._on_route(dialog, None)
        assert not started and "sheet" in told[0], (started, told)
        dialog.sheet_list.GetCheckedItems = lambda: (0,)
        AutorouterDialog._on_route(dialog, None)
        dialog.scope_choice.GetSelection = lambda: 0
        dialog.sheet_list.GetCheckedItems = lambda: ()
        AutorouterDialog._on_route(dialog, None)
    assert len(started) == 2 and len(told) == 1


def guide_box():
    """Valid JSON that is no object: the saved guide is used, no exception mid-run."""
    said = []
    page = SimpleNamespace(current=lambda: {"id": "g", "options": {"via_cost": 7}}, log=said.append,
                           json=SimpleNamespace(GetValue=lambda: "[]"))
    assert GuidePage.guide(page)["options"] == {"via_cost": 7} and said


def intent_file(tmp):
    boardfile, intent = tmp / "b.kicad_pcb", tmp / "b.autorouter.json"
    board = SimpleNamespace(GetFileName=lambda: str(boardfile))
    said = []
    page = SimpleNamespace(board=board, log=said.append)
    # a value the file refuses is reported; raised, it kept the dialog from closing
    page.config = lambda: si.SiConfig(impedance=[si.ImpedanceClass("Z", ["*"], 50, 0, -1, 0)])
    SiPage.save(page)
    assert not intent.exists() and "nonnegative" in said[-1], said
    # a file with a typo reads as the defaults: they must not replace it
    broken = '{"length_groups": [{"name": "mine", "nets": ["A*"]}, ]}'
    intent.write_text(broken)
    page.config = si.SiConfig
    SiPage.save(page)
    assert intent.read_text() == broken
    page.config = lambda: si.SiConfig(fab="JLCPCB 2-layer standard")
    SiPage.save(page)
    assert json.loads(intent.read_text())["fab"] == "JLCPCB 2-layer standard"
    assert [p.read_text() for p in tmp.glob("*.bak")] == [broken]


def file_only_settings():
    """pair_skew_mm and group_patterns have no control on the page: kept."""
    grid = SimpleNamespace(IsCellEditControlShown=lambda: False, GetNumberRows=lambda: 0)
    value = lambda v: SimpleNamespace(GetValue=lambda: v)
    page = SimpleNamespace(stackups=["board"], stackup=SimpleNamespace(GetSelection=lambda: 0), fab_name="",
                           zgrid=grid, lgrid=grid, _order_keys=list(si.DEFAULT_ORDER), tune=value(True),
                           kicad_update=value(True), rounded=value(True), pair_span=value(3.0),
                           pair_uncoupled=value(5.0),
                           _loaded=si.SiConfig(pair_skew_mm=0.0, group_patterns={"clock": ["TICK*"]}))
    cfg = SiPage.config(page)
    assert cfg.pair_skew_mm == 0.0 and cfg.group_patterns == {"clock": ["TICK*"]}


sheets_without_a_tick()
guide_box()
with tempfile.TemporaryDirectory() as folder:
    intent_file(Path(folder))
file_only_settings()
print("test_dialog_user_data: tracks, intent file and guide box survive bad input")
