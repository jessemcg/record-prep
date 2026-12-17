"""Bound model-visible evidence, not the source or the resulting search spans."""
import json

from .page_furniture_contract import ROLES

# Conservative task budgets even for a large or undiscovered context window.
# Separate room for a follow-up page inspection and a corrected submission.
TARGET = 3600
INSPECTION = 4096


def encoded_size(task):
    return len(json.dumps(task, ensure_ascii=False, separators=(',', ':')).encode())


def estimate(task):
    # JSON identifiers/punctuation are denser than English. Charge extra for
    # each decision and for nontrivial layout interpretation, in both phases.
    tokens = (encoded_size(task) + 2) // 3
    tokens += 14 * len(task['breaks']) + 18 * len(task.get('lines', ()))
    for group in task['groups'].values():
        tokens += 20 if group['basis'] == 'official' else 55 + 12 * len(group['instances'])
    return tokens


def _context(table, selected, width):
    # Preserve line separators and mark skipped material. Short bodies appear
    # just once, even on two-line OCR.
    body = [line for line in table if line['id'] not in selected]
    if not body:
        return ''
    def excerpt(lines, reverse):
        parts = []
        remaining = width
        for line in lines:
            if remaining <= 0:
                break
            text = line['text'].strip()
            parts.append(text[-remaining:] if reverse else text[:remaining])
            remaining -= len(text) + 1
        return '\n'.join(reversed(parts) if reverse else parts)
    if sum(len(line['text']) + 1 for line in body) <= 2 * width:
        return '\n'.join(line['text'] for line in body)
    return excerpt(body, False) + ' … ' + excerpt(reversed(body), True)


def _page(table, selected, counter, width):
    page = {'counter': counter, 'body_edges': _context(table, selected, width)}
    total = removed = 0
    for i, line in enumerate(table):
        weight = len(''.join(line['text'].split()))
        total += weight
        if line['id'] not in selected:
            continue
        removed += weight
        # Exact lines only. Neighbors of multi-line blocks are already present;
        # show intervening retained lines explicitly if candidates are disjoint.
        page.setdefault('candidates', {})[line['id']] = line['text']
        for j in (i-1, i+1):
            if not 0 <= j < len(table) or table[j]['id'] in selected:
                continue
            neighbor = table[j]['text'].strip()
            sample = neighbor[:width] if j > i else neighbor[-width:]
            if sample not in page['body_edges']:
                page.setdefault('neighbors', {})[table[j]['id']] = sample
    if removed * 5 > total * 2:
        page['full_inspection_needed_for_all_cuts'] = True
    return page


def batches(doc, tables, groups, numbered, phase, analysis, budget, stop):
    """Greedy contiguous partitions. The shared page never owns a break twice."""
    first, last = doc['first'], doc['last']
    safety = phase == 'safety'
    exceptions = set(analysis['keep']) if safety else set()
    by_page = {}
    for gid, group in groups.items():
        if safety and analysis['groups'][gid] not in ROLES:
            continue
        for line in group['instances']:
            if line not in exceptions:
                n = int(line[1:].split('l')[0])
                by_page.setdefault(n, {})[line] = gid
    cache = {}

    def build(start, end):
        selected = {i: gid for n in range(start, end+1) for i, gid in by_page.get(n, {}).items()}
        local = {}
        for line, gid in selected.items():
            group = groups[gid]
            if gid not in local:
                local[gid] = dict(group, instances=[], count=len(group['instances']))
            local[gid]['instances'].append(line)
        counters_only = bool(local) and all(g['basis'] == 'official' for g in local.values())
        task = dict(phase=phase, kind=doc['kind'], breaks=[str(n) for n in range(start, end)],
                    groups=local, pages={})
        if any(g['basis'] == 'wrapped' for g in local.values()):
            task['wrapped_rule'] = (
                'A wrapped group repeats identical words and punctuation across page_count consecutive '
                'pages with varying line breaks. Read each page’s component IDs together in source order. '
                'Repetition is not permission to remove body text, table entries, dates or restrictions. '
                + ('Check every component ID independently. Keep ambiguous components.' if safety else
                   'Only running_header (top), running_footer (bottom), keep or uncertain are allowed. '
                   'List all exceptional component IDs in keep.'))
        if any(g['basis'] == 'report_counter' for g in local.values()):
            task['report_counter_rule'] = (
                'A report_counter is a possible internal page number below a repeated footer, '
                'not the official transcript counter. Check the linked footer group, surrounding '
                'body and sequence. Never infer from progression alone. Retain quantities, table '
                'values and ambiguous numbers. ' + ('Use administrative only if both the footer '
                'and number are clearly administrative; otherwise keep.' if safety else
                'Use pagination only if the linked group is a genuine running_footer; '
                'otherwise use keep or uncertain.'))
        if safety:
            task['lines'] = list(selected)
        for n in range(start, end+1):
            if (n, counters_only) not in cache:
                cache[n, counters_only] = _page(tables[n], selected, numbered[n].get('transcript_page_number'),
                                                72 if counters_only else 104)
            task['pages'][n] = cache[n, counters_only]
        examples = {n: _context(tables[n], (), 60) for n in (first, last) if not start <= n <= end}
        if examples:
            task['examples'] = examples
        return task
    start = first
    while start < last:
        end = start + 1
        task = build(start, end)
        while end < last:
            stop()
            larger = build(start, end+1)
            if estimate(larger) > budget:
                break
            task = larger
            end += 1
        yield task, {n: tables[n] for n in range(start, end+1)}
        start = end
