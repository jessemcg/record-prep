"""Read sealed receipts accepted by the two stricter whole-document revisions.

The immediate predecessor rejected even one surplus analysis ID. The earlier
revision also lacked safety format hints. Both required the same assigned votes.
Never use these keys for new work or map candidate-based protocols.
"""

# Exact reviewed resource pairs, newest first. Other resources and settings,
# task evidence and (for safety) analysis remain bound by the original key.
CURRENT = {
    'page_furniture.py': '2c1342b4cebdd997abd31ce6f549908c0081ab70f4c2c3341a93b67f40179cd0',
    'recordprep-page-furniture-tools.ts': '250085d9a77767e4223f86a7694e479343497bfd08b1aabf3ca65e570dfc84ae',
}
PREVIOUS = (
    {
        'page_furniture.py': '8f44763aa3e0ca345f99ceadf399b9b7fd2b1178dcaaa2e1cd69d63e732161d6',
        'recordprep-page-furniture-tools.ts': '04906e4ef30fe6ba3448e8eb9a69582ba0eb237bfb4564207310765c559e39f2',
    },
    {
        'page_furniture.py': '5a0b2422744942e9d2ffdfa7b74063be21bb3bb8da0c99d01476a31b00bfa0da',
        'recordprep-page-furniture-tools.ts': '99fad7589c613a7e60f115ba8f312abe211cd1ea6902d9682d7624c76c5fe5ec',
    },
)


def prior_format_configs(config):
    resources = config.get('resources', {})
    if all(resources.get(name) == digest for name, digest in CURRENT.items()):
        for previous in PREVIOUS:
            yield dict(config, resources=resources | previous)
