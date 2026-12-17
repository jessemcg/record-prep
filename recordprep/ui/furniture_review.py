"""Read-only source comparison and source-bound negative overrides."""
from threading import Thread

from gi.repository import Adw, GLib, Gtk

from .. import page_furniture as stage
from .. import page_furniture_contract as contract


def _background(task, finish):
    def worker():
        try:
            result = task()
        except contract.ERRORS:
            result = None
        GLib.idle_add(finish, result)
    Thread(target=worker, daemon=True).start()


def show(parent, root):
    def loaded(payload):
        if not parent.get_mapped() or parent._resolve_case_root() != root or parent._pipeline_running:
            return
        if payload is None:
            parent.show_toast('Review unavailable. Run Identify page furniture.', 'WARN')
        else:
            _present(parent, root, payload)
    _background(lambda: stage.review(root), loaded)


def _present(parent, root, payload):
    rows = [(d, b) for d in payload['documents'] for b in d['breaks']]
    if not rows:
        parent.show_toast('No eligible page breaks.')
        return
    window = Adw.Window(transient_for=parent, modal=True, title='Page furniture review',
                        default_width=900, default_height=560)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    window.set_content(box)
    box.append(Adw.HeaderBar())
    picker = Gtk.DropDown.new_from_strings([
        f"{doc['kind'].title()} · {b['left']}–{b['right']} · {b['status']}" for doc, b in rows])
    box.append(picker)
    columns = Gtk.Box(homogeneous=True, spacing=16, margin_start=16, margin_end=16)
    scroller = Gtk.ScrolledWindow(vexpand=True)
    scroller.set_child(columns)
    box.append(scroller)
    labels = [Gtk.Label(wrap=True, selectable=True, xalign=0, yalign=0) for _ in range(2)]
    for label in labels:
        columns.append(label)
    action = Gtk.Button(halign=Gtk.Align.CENTER)
    action.add_css_class('flat')
    box.append(action)

    def update(*_):
        doc, b = rows[picker.get_selected()]
        action.set_sensitive(b['status'] == 'approved')
        action.set_label('Restore automatic decision' if b['veto'] else 'Disable this join')
        try:
            for label, n in zip(labels, (b['left'], b['right'])):
                page = doc['pages'][n - doc['first']]
                raw = stage.read(root)(f'text_pages/{n:04}.txt')
                contract.require(contract.sha(raw) == page['sha256'])
                text = raw.decode()
                table = contract.lines(n, text)
                edge = table[-8:] if n == b['left'] else table[:8]
                exclusions = {s['line'] for s in page['excluded_spans']
                              if doc['groups'][s['group']]['edge'] == ('bottom' if n == b['left'] else 'top')}
                original = '\n'.join(line['text'] for line in edge)
                proposed = '\n'.join(line['text'] for line in edge if line['id'] in exclusions)
                retained = '\n'.join(line['text'] for line in edge if line['id'] not in exclusions)
                label.set_text(f'Page {n} · Original\n{original}\n\nProposed exclusions\n{proposed or "None"}\n\nRetained\n{retained}')
        except contract.ERRORS:
            action.set_sensitive(False)
            for label in labels:
                label.set_text('Source changed. Reopen review.')

    def toggle(*_):
        _, b = rows[picker.get_selected()]
        if root != parent._resolve_case_root():
            window.close()
            return
        picker.set_sensitive(False)
        action.set_sensitive(False)
        window.set_deletable(False)
        def saved(result):
            window.set_deletable(True)
            if result is None:
                window.close()
                parent.show_toast('Could not save. Reopen review and check sources.', 'WARN')
                return
            b['veto'] = not b['veto']
            picker.set_sensitive(True)
            update()
        _background(lambda: stage.set_veto(root, contract.fingerprint(payload), b['left'], not b['veto']), saved)

    picker.connect('notify::selected', update)
    action.connect('clicked', toggle)
    update()
    window.present()
