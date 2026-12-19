"""Bound model-visible evidence, not the source or the resulting search spans."""
from dataclasses import dataclass
import json

from .page_furniture_contract import ROLES

INSPECTION = 4096


@dataclass(frozen=True)
class Budget:
    # Net of fixed instructions, context safety margin and inspection reserve.
    context: int | None = None
    output: int | None = None

    def fits(self, task):
        return ((self.output is None or output_estimate(task) <= self.output) and
                (self.context is None or estimate(task) <= self.context))


def encoded_size(task):
    return len(json.dumps(task, ensure_ascii=False, separators=(',', ':')).encode())


def output_estimate(task):
    # Reserve room even if every selectable line needs an explicit decision.
    return (32 + 14 * len(task['breaks']) + 5 * len(task['pages'])
            + 18 * (len(task['groups']) + len(task.get('lines', ()))))


def estimate(task):
    return (encoded_size(task) + 2) // 3 + output_estimate(task)


def _page(table, counter, groups):
    # Preserve source order even for overlapping margins. Long OCR lines are
    # retained context; their excerpts have no selectable ID.
    page = dict(counter=counter, line_count=len(table), edges={})
    total = sum(len(''.join(row['text'].split())) for row in table)
    page['nonwhite'] = total
    weights = []
    for i, row in enumerate(table):
        if i >= 7 and len(table) - i > 7:
            continue
        text = row['text']
        if row['id'] in groups:
            page['edges'][row['id']] = text
            weights.append(len(''.join(text.split())))
        else:
            page['edges'][f'context{i}'] = text if len(text) <= 144 else text[:72] + ' … ' + text[-72:]
    if sum(weights) * 5 > total * 2:
        page['check_cut_weight'] = True
    return page


def batches(doc, tables, groups, numbered, phase, analysis, budget, stop):
    """Prefer the whole physical document. Split only on a capacity limit."""
    first, last = doc['first'], doc['last']
    safety = phase == 'safety'
    proposed = {i for i, role in analysis['groups'].items() if role in ROLES} - set(analysis['keep'])
    cache = {}

    def build(start, end):
        pages = {}
        for n in range(start, end+1):
            if n not in cache:
                stop()
                cache[n] = _page(tables[n], numbered[n].get('transcript_page_number'), groups)
            pages[n] = cache[n]
        ids = [i for page in pages.values() for i in page['edges'] if i in groups]
        task = dict(phase=phase, kind=doc['kind'], breaks=[str(n) for n in range(start, end)],
                    groups={}, pages=pages, document_range=[first, last],
                    whole_document=start == first and end == last)
        if safety:
            task['lines'] = [i for i in ids if i in proposed]
        else:
            task['groups'] = {i: groups[i]['edge'] for i in ids}
        examples = {n: [row['text'][:80] for row in tables[n][:2]] +
                       [row['text'][-80:] for row in tables[n][-2:]]
                    for n in sorted({first + (last-first)*i//4 for i in range(5)}) if not start <= n <= end}
        if examples:
            task['examples'] = examples
        return task

    whole = build(first, last)
    if budget.fits(whole):
        yield whole, tables
        return
    del whole
    start = first
    while start < last:
        end = start + 1
        task = build(start, end)
        # Always hand an indivisible break to the runner's preflight. It must
        # reject oversize work before launching Pi, not silently skip pages.
        step = 1
        while end < last and step:
            stop()
            candidate = min(last, end + step)
            larger = build(start, candidate)
            if budget.fits(larger):
                end, task = candidate, larger
                step *= 2
            else:
                step //= 2
        yield task, {n: tables[n] for n in range(start, end+1)}
        start = end
