"""Read-only fallback for accepted whole-document receipts before the safety format hint.

Only tool instructions, error feedback and this lookup changed. Neither the
assessment criteria nor the admissible answers changed. Do not map any older
candidate-based protocol, or write new work using these predecessor hashes.
"""

# Exact reviewed (current, previous) resource pairs. All other settings, source
# evidence and (for safety) analysis decisions remain part of the original key.
FORMAT_HINT = {
    'page_furniture.py': (
        '8f44763aa3e0ca345f99ceadf399b9b7fd2b1178dcaaa2e1cd69d63e732161d6',
        '5a0b2422744942e9d2ffdfa7b74063be21bb3bb8da0c99d01476a31b00bfa0da'),
    'recordprep-page-furniture-tools.ts': (
        '04906e4ef30fe6ba3448e8eb9a69582ba0eb237bfb4564207310765c559e39f2',
        '99fad7589c613a7e60f115ba8f312abe211cd1ea6902d9682d7624c76c5fe5ec'),
}


def prior_format_config(config):
    resources = config.get('resources', {})
    if all(resources.get(name) == current for name, (current, _) in FORMAT_HINT.items()):
        return dict(config, resources=resources | {name: old for name, (_, old) in FORMAT_HINT.items()})
    return None
