"""Identify and independently check administrative edges; never edit record pages."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from . import page_furniture_contract as c, furniture_batches as planner
from .case_name_stage import _read, _model_settings
from .classification_files import final_paths
from .motion_organization import _atomic_write
from .profile_store import _check_directory
from .transcript_layout import read_resolved_layout

SKILL = 'recordprep-identify-page-furniture'
EXTENSION = 'recordprep-page-furniture-tools.ts'
TOOLS = 'inspect_furniture,submit_furniture'
WORK = '.recordprep/page-furniture'
LIMIT = 64 * 1024 * 1024


@contextmanager
def locked(root):
    _check_directory(root)
    directory = root / '.recordprep'
    directory.mkdir(mode=0o700, exist_ok=True)
    _check_directory(directory)
    fd = os.open(directory / 'page-furniture.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        c.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Page furniture is already being updated.') from None
        yield
    finally:
        os.close(fd)


def read(root):
    def bounded(name):
        try:
            return _read(root / name, LIMIT)
        except ValueError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise FileNotFoundError(name) from exc
            raise
    return bounded


def prior(root):
    blob = c.optional(read(root), c.PATH)
    if blob is None:
        return None
    value = c.decode(blob)
    c.require(isinstance(value, dict) and type(value.get('schema_version')) is int and
              value['schema_version'] == 1 and value.get('contract') == c.CONTRACT and
              isinstance(value.get('documents'), list), 'Invalid prior page furniture; output preserved.')
    return value


def inputs(root, standalone=False):
    _check_directory(root)
    _check_directory(root / 'text_pages')
    _check_directory(root / 'artifacts')
    layout = c.optional(read(root), 'artifacts/transcript_layout.json')
    if layout is not None:
        c.decode(layout)
    c.require((layout is None and standalone) or read_resolved_layout(root) is not None,
              'Resolve transcript layout before identifying page furniture.')
    paths = [p.relative_to(root).as_posix() for p in final_paths(root)]
    pages = {int(p.stem) for p in (root / 'text_pages').iterdir() if re.fullmatch(r'[0-9]{4}\.txt', p.name)}
    try:
        docs, numbering, unavailable, conflicts = c.inventory(read(root), pages, paths=paths)
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError('Check saved classifications, boundaries, source map and numbering.') from exc
    if conflicts and not docs:
        raise ValueError('Check overlapping boundaries, source map and final classification before proceeding.')
    return docs, numbering, unavailable, sorted(conflicts), c.sha(layout or b'')


def needs_agent(root, standalone=False):
    return any(d['last'] > d['first'] for d in inputs(root, standalone)[0].values())


def configuration(project):
    from . import pi_runtime
    from .paths import pi_settings_path
    identity = pi_runtime.resolve_stage_model_identity({}, 'synthesize', pi_settings_path(project))
    resources = [Path(__file__), Path(c.__file__), Path(planner.__file__), project / 'SYSTEM.md',
                 project / 'skills' / SKILL / 'SKILL.md', project / 'extensions' / EXTENSION,
                 project / 'scripts/run_recordprep_skill.py']
    inherited, project_settings = _model_settings(project)
    return dict(provider=identity.provider or inherited.get('defaultProvider', ''),
                model=identity.model_id or inherited.get('defaultModel', ''),
                thinking=identity.thinking or inherited.get('defaultThinkingLevel', ''),
                preferences=c.fingerprint([inherited, project_settings]),
                resources={p.name: resource_hash(p) for p in resources})


def resource_hash(path):
    _check_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        c.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= LIMIT)
        return c.sha(stream.read(LIMIT + 1))


def _commit(path, value, guard):
    _check_directory(path.parent)
    if path.name == Path(c.PATH).name:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
    else:
        # Internal phase checkpoints stay compact.
        data = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')) + '\n'
    c.require(len(data.encode('utf-8')) <= LIMIT, 'Page furniture output exceeds the supported size.')
    _atomic_write(path, data, guard)


def submission_diagnostic(data, task):
    """Allow only fixed error codes and IDs from the Python worklist."""
    safe = {'invalid object', 'extra fields', 'invalid reviewed', 'ignored unassigned group'}
    for field in ('groups', 'lines', 'breaks'):
        safe.add('missing ' + field)
        for key in task.get(field, ()):
            safe.update(f'{kind} {field} {key}' for kind in ('missing', 'invalid'))
    parts = data.decode('ascii', 'replace').split('; ')
    if all(p in safe or re.fullmatch(r'extra (groups|lines|breaks) count [0-9]{1,5}', p) for p in parts):
        return '; '.join(parts)
    return 'Invalid submission; details withheld.'


def _validate(phase, answer, groups, lines, breaks, pages):
    def decisions(field, expected, allowed, *, sparse=False):
        values = answer.get(field)
        c.require(isinstance(values, dict), f'Missing or invalid {field} object.')
        missing = set() if sparse else set(expected) - values.keys()
        extra = values.keys() - set(expected)
        invalid = [i for i in expected if i in values and
                   (not isinstance(values[i], str) or values[i] not in allowed)]
        # Never echo untrusted keys or values into Activity.
        c.require(not (missing or extra or invalid),
                  f'{field}: missing {sorted(missing)}, extra count {len(extra)}, invalid {invalid}.')
    c.require(isinstance(answer, dict), 'Expected a decision object.')
    decisions('breaks', breaks, {'ordinary', 'uncertain', 'new_paper'})
    if phase == 'analysis':
        reviewed = answer.get('reviewed')
        c.require(isinstance(reviewed, list) and all(isinstance(i, str) for i in reviewed)
                  and len(reviewed) == len(pages) and set(reviewed) == set(map(str, pages)),
                  'Expected each assigned file page exactly once in reviewed.')
        decisions('groups', groups, c.ROLES | {'uncertain'}, sparse=True)
        for gid, role in answer['groups'].items():
            c.require(role not in ('running_header', 'running_footer') or groups[gid] in
                      ('either', 'top' if role == 'running_header' else 'bottom'), f'Wrong edge for {gid}.')
    else:
        decisions('lines', lines, {'administrative', 'keep'})
    c.require(set(answer) == ({'groups', 'reviewed', 'breaks'} if phase == 'analysis' else {'lines', 'breaks'}),
              'Unexpected fields for this phase.')


def assess(root, doc, tables, hashes, groups, numbered, config, generate, stop,
           budget=planner.Budget(), log=print, stats=None):
    from .furniture_compat import prior_format_configs
    def document_key(settings):
        return c.fingerprint(['document-edges-1', doc, hashes, groups, settings])
    key = document_key(config)
    prior_keys = [document_key(previous) for previous in prior_format_configs(config)]
    work = root / WORK
    work.mkdir(mode=0o700, exist_ok=True)
    _check_directory(work)
    analysis = dict(groups={}, keep=[], breaks={})
    safety = dict(lines={}, breaks={})
    for phase, output in [('analysis', analysis), ('safety', safety)]:
        batches = list(planner.batches(doc, tables, groups, numbered, phase, analysis, budget, stop))
        for index, (evidence, batch) in enumerate(batches, 1):
            stop()
            breaks, local = evidence['breaks'], evidence['groups']
            requested = set(local if phase == 'analysis' else evidence['lines'])
            scope = 'whole document' if evidence['whole_document'] else f'part {index}/{len(batches)}'
            label = f'{phase} {scope}, file pages {min(batch)}–{max(batch)}'
            log(f'{label}: {len(breaks)} breaks, {len(requested)} lines, '
                f'~{planner.estimate(evidence)} task tokens including decisions.')
            dependency = analysis if phase == 'safety' else None
            pin = c.fingerprint([key, evidence, dependency])
            path = work / f'{pin}.json'
            saved = c.optional(read(root), path.relative_to(root).as_posix())
            saved_pin = pin
            for prior_key in prior_keys:
                if saved is not None:
                    break
                saved_pin = c.fingerprint([prior_key, evidence, dependency])
                saved = c.optional(read(root), (work / f'{saved_pin}.json').relative_to(root).as_posix())
            images, inspected = {}, []
            if saved is not None:
                checkpoint = c.decode(saved)
                answer = checkpoint['answer']
                images, inspected = checkpoint['images'], checkpoint['inspected']
                c.require(checkpoint['seal'] == c.fingerprint([saved_pin, answer, images, inspected]))
                c.require(isinstance(inspected, list) and all(type(n) is int and n in batch for n in inspected))
                _validate(phase, answer, local, requested, breaks, batch)
                try:
                    c.check_images(checkpoint, batch, read(root))
                except (ValueError, FileNotFoundError):
                    saved = None
            if saved is not None:
                if stats is not None:
                    stats['reused'] += 1
                origin = ' (prior submission format)' if saved_pin != pin else ''
                log(f'{label}: reused checkpoint{origin}.')
            else:
                # The only correction is in the same tool session. Never pay for
                # a blind retry, or reroll a valid conservative decision.
                stop()
                result = generate(evidence, batch, config)
                answer, images, inspected = result if isinstance(result, tuple) else (result, {}, [])
                c.check_images({'images': images}, batch, read(root))
                c.require(all(type(n) is int and n in batch for n in inspected))
                try:
                    _validate(phase, answer, local, requested, breaks, batch)
                except ValueError as exc:
                    raise ValueError(f'{label}: {exc} Completed work preserved.') from None
                _commit(path, dict(answer=answer, images=images, inspected=inspected,
                                   seal=c.fingerprint([pin, answer, images, inspected])), stop)
            if images:
                output.setdefault('images', {}).update(images)
            if inspected:
                output['inspected'] = sorted(set(output.get('inspected', [])) | set(inspected))
            output['breaks'].update(answer['breaks'])
            if phase == 'analysis':
                # Expand only after complete page acknowledgement. An omission
                # on a shared page is a keep vote, not consent to a prior cut.
                for gid in local:
                    role = answer['groups'].get(gid, 'keep')
                    if output['groups'].get(gid, role) != role:
                        role = 'uncertain'
                    output['groups'][gid] = role
            else:
                for line, decision in answer['lines'].items():
                    if output['lines'].get(line) != 'keep':
                        output['lines'][line] = decision
    return analysis, safety


def capture(root, project, standalone, stop):
    docs, numbering, unavailable, conflicts, layout = inputs(root, standalone)
    old = prior(root)
    prior_bytes = c.optional(read(root), c.PATH)
    c.require((old is None and prior_bytes is None) or (prior_bytes is not None and
              c.fingerprint(old) == c.fingerprint(c.decode(prior_bytes))), 'Prior page furniture changed.')
    config = configuration(project) if any(d['first'] != d['last'] for d in docs.values()) else {}
    hashes = {}
    for d in docs.values():
        for n in range(d['first'], d['last']+1):
            stop()
            hashes[n] = c.sha(_read(root / f'text_pages/{n:04}.txt', 16 * 1024 * 1024))
    info = root.stat()
    pin = c.fingerprint([info.st_dev, info.st_ino, docs, numbering, unavailable, conflicts,
                         layout, c.sha(prior_bytes or b''), config, hashes])
    return pin, docs, numbering, unavailable, conflicts, old, config, hashes


def run_stage(root, project, generate, *, standalone=False, check_stop=lambda: None, log=print,
              task_budget=None):
    with locked(root):
        check_stop()
        pin, docs, numbering, unavailable, conflicts, old, config, hashes = capture(root, project, standalone, check_stop)
        def guarded_generate(*args):
            stats['generated'] += 1
            check_stop()
            c.require(configuration(project) == config, 'Agent settings or resources changed. Resume this step.')
            response = generate(*args)
            check_stop()
            c.require(configuration(project) == config, 'Agent settings or resources changed. Resume this step.')
            return response
        previous = {item['identity']: item for item in (old or {}).get('documents', [])}
        result = []
        stats = c.Counter()
        total = sum(doc['first'] < doc['last'] for doc in docs.values())
        budget = task_budget(config) if total and task_budget else planner.Budget()
        for doc in docs.values():
            if doc['first'] == doc['last']:
                continue
            tables, current, groups = c.materialize(doc, numbering, read(root), check_stop, agent_edges=True)
            c.require(all(hashes[n] == digest for n, digest in current.items()))
            prior_doc = previous.get(doc['identity'], {})
            vetoes = []
            if (prior_doc.get('membership') == doc['membership'] and
                    {p['file_page']: p['sha256'] for p in prior_doc['pages']} == current):
                vetoes = [b['left'] for b in prior_doc['breaks'] if b['veto']]
            log(f"Document {len(result)+1}/{total}: {doc['kind']}, {len(tables)} pages "
                f"(file pages {doc['first']}–{doc['last']}).")
            analysis, safety = assess(root, doc, tables, current, groups, numbering, config,
                                      guarded_generate, check_stop, budget, log, stats)
            result.append(c.assemble(doc, tables, current, groups, analysis, safety, vetoes))
            log(f'Page furniture: {len(result)} documents reviewed.')
        counts = c.Counter(b['status'] for d in result for b in d['breaks'])
        payload = dict(schema_version=1, contract=c.CONTRACT, documents=result,
                       generation=dict(config=config, inventory=len(docs), unavailable=unavailable, agent_edges=True,
                                       method=c.CONTRACT, coverage=c.fingerprint(docs),
                                       checked_zero_kinds=[k for k in c.KINDS if k not in unavailable and
                                                           not any(item['kind'] == k for item in result)],
                                       conflicts=conflicts, checked_zero=not result, counts=dict(counts)))
        def guard():
            check_stop()
            for item in result:
                for phase in ('analysis', 'safety'):
                    c.check_images(item[phase], hashes, read(root))
            c.require(pin == capture(root, project, standalone, check_stop)[0],
                      'Page furniture inputs changed; prior output preserved.')
            check_stop()
        _commit(root / c.PATH, payload, guard)
        log(f"Batches: {stats['reused']} reused, {stats['generated']} newly assessed.")
        for kind in c.KINDS:
            subset = [d for d in result if d['kind'] == kind]
            by_status = c.Counter('veto' if b['veto'] else b['status'] for d in subset for b in d['breaks'])
            log(f"{kind.title()}: {len(subset)} documents, {by_status['approved']} supported, "
                f"{by_status['uncertain']} uncertain, {by_status['blocked']} blocked, {by_status['veto']} vetoed.")
        usable = c.Counter('veto' if b['veto'] else b['status'] for d in result for b in d['breaks'])
        log(f"Reviewed {len(result)} documents: {usable['approved']} supported, {usable['uncertain']} uncertain, "
            f"{usable['blocked']} blocked, {usable['veto']} vetoed. Unavailable: {', '.join(unavailable) or 'none'}.")
        return payload


def review(root):
    payload = prior(root)
    c.require(payload is not None, 'Run Identify page furniture first.')
    docs, numbered, unavailable, conflicts, _ = inputs(root, True)
    c.require(payload['generation']['unavailable'] == unavailable and payload['generation']['conflicts'] == conflicts
              and payload['generation']['coverage'] == c.fingerprint(docs))
    expected = {k for k, d in docs.items() if d['first'] < d['last']}
    for item in payload['documents']:
        c.require(item['identity'] in expected, 'Page furniture is stale. Rerun this step.')
        expected.remove(item['identity'])
        doc = docs[item['identity']]
        data = c.materialize(doc, numbered, read(root),
                             counters=payload['generation'].get('report_counters') is True,
                             wrapped=payload['generation'].get('wrapped_blocks') is True,
                             agent_edges=payload['generation'].get('agent_edges') is True)
        for phase in ('analysis', 'safety'):
            c.check_images(item[phase], data[0], read(root))
        rebuilt = c.assemble(doc, *data, item['analysis'], item['safety'],
                             [b['left'] for b in item['breaks'] if b['veto'] is True])
        c.require(c.fingerprint(rebuilt) == c.fingerprint(item), 'Stale page furniture. Rerun this step.')
    c.require(not expected)
    return payload


def set_veto(root, pin, left, veto):
    with locked(root):
        info = root.stat()
        before = c.sha(read(root)(c.PATH))
        value = review(root)
        c.require(type(veto) is bool and c.fingerprint(value) == pin, 'Review changed. Reopen it.')
        matches = [b for d in value['documents'] for b in d['breaks'] if b['left'] == left]
        c.require(len(matches) == 1 and matches[0]['status'] == 'approved')
        matches[0]['veto'] = veto
        def guard():
            c.require(os.path.samestat(info, root.stat()) and c.sha(read(root)(c.PATH)) == before
                      and c.fingerprint(review(root)) == pin, 'Review changed. Reopen it.')
        _commit(root / c.PATH, value, guard)
        return value
