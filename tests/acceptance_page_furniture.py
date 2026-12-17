"""Run only from disposable source/HOME. Real VTE, offline synthetic child."""
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

from furniture_fixture import bundle
from test_main_workspace_ui import WorkspaceTests, drain, Gtk, ui
from recordprep import page_furniture as stage
from recordprep.record_quote_search import RecordQuoteSearch


def wait(predicate):
    deadline = time.monotonic() + 20
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError('Timed out waiting for synthetic furniture stage')
        drain()
    drain()


def run():
    WorkspaceTests.setUpClass()
    fixture = WorkspaceTests()
    fixture.setUp()
    win = fixture.window
    try:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / 'case_bundle'
            root.mkdir()
            bundle(root)
            fake = base / 'offline-agent'
            fake.write_text(f'''#!{sys.executable}
from pathlib import Path
import os, sys, json, time
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from furniture_fixture import agent
if '--version' in sys.argv:
    print('0.90.0')
    sys.exit()
if 'RECORDPREP_FURNITURE_SPEC' not in os.environ:
    sys.exit(1)
spec = json.loads(Path(os.environ['RECORDPREP_FURNITURE_SPEC']).read_text())
task = spec['task']
marker = Path(__file__).parent / task['phase']
with marker.open('a') as handle:
    handle.write('x')
if task['phase'] == 'safety' and marker.read_text() == 'x':
    time.sleep(60)
Path(spec['candidate']).write_text(json.dumps(dict(answer=agent(task,None,None),images={{}},inspected=[])))
''')
            fake.chmod(0o700)
            win._resolve_case_root = lambda: root
            win.present()
            win._open_phase_for_step('identify_page_furniture')
            drain()
            row = win.step_furniture_row
            assert row.get_mapped()
            def launch():
                win.on_agent_refinement_step_clicked('identify_page_furniture', row)
            with patch.object(ui, 'load_pi_agent_command_setting', return_value=str(fake)):
                launch()
                wait(lambda: (base / 'safety').exists())
                win.on_stop_clicked(win.stop_button)
                wait(lambda: not win._pipeline_running and not win._pi_terminal_active)
                assert stage.prior(root) is None
                launch()
                wait(lambda: not win._pipeline_running)
                assert (base / 'analysis').read_text() == 'x'
                assert (base / 'safety').read_text() == 'xx'
            def matches():
                return RecordQuoteSearch(root / 'text_pages').matches('will return for a review', 1)
            assert matches()
            win._show_furniture_review(win._step_menu_buttons[row].get_popover())
            wait(lambda: any(w.get_title() == 'Page furniture review' for w in Gtk.Window.list_toplevels()))
            review = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Page furniture review')
            action = review.get_content().get_last_child()
            action.emit('clicked')
            wait(action.get_sensitive)
            assert not matches() and action.get_label() == 'Restore automatic decision'
            action.emit('clicked')
            wait(action.get_sensitive)
            assert matches()
            review.close()
            root = base / 'single'
            root.mkdir()
            bundle(root, count=1)
            with patch.object(ui, 'load_pi_agent_command_setting', side_effect=AssertionError):
                launch()
                wait(lambda: not win._pipeline_running)
                assert stage.review(root)['generation']['checked_zero']
            print('PASS: standalone VTE, Stop, resume, review, veto, restore, checked zero')
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    run()
