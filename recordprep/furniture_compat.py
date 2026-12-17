"""Reviewed checkpoint equivalence, not an exemption from evidence validation.

These revisions add report-only candidates and telemetry. Outside those new
assignments the actual phase inputs and decision requirements are unchanged.
Only map these exact revisions; unknown edits automatically invalidate reuse.
The published generation and publication guard still use the real resources.
"""

# (current, compatible predecessor); never take these hashes from a bundle.
REVISIONS = {
    'page_furniture.py': (
        'e9b7ab908dabb0d3a5c578a2e7f510e88b8df00858f0643fcb30bd8306d5eb30',
        '0717553d67828b7aedf8d6101e42190efe2a9b01a67e89d25af939ab5cf8c80f'),
    'page_furniture_contract.py': (
        '0fce7b67127ab7def1034b937a3c3927c4453c2921bb2307b0a9b08b80fdf3ad',
        '26edfc749d113a667eae50d64264b01371d66c1cacbf238ea71125ec310e43e1'),
    'furniture_batches.py': (
        '3387d9aaaa7d7549f704f84a0f022e5dc76f37644a3c165ff96495edb258d7b8',
        '3aae232854883d35f7a06684d24dfc8bf3a918ccc367250e2e7b5ccb6495a9dd'),
    'recordprep-page-furniture-tools.ts': (
        'aa022762fbd8d6137f92f1a942c1e27692c3f41ea15c72561aca87e151823d94',
        '4492bd26611d76d483778e5503ed03a887f730b589ee0a3f59335b3b53132c7d'),
    'run_recordprep_skill.py': (
        '67391e4ebed7f4e07efe12ec5f4f4ca1e48ae4b4403f7e6fb4c1bfe0ecee1cda',
        '151dc2869f8e3307b87ef274ad1c06b2144dc3cbbd7ab7637f927b3a573479dc'),
}


# The wrapped-block revision leaves existing non-wrapped assignments intact,
# including the previous revision's report_counter protocol.
WRAPPED = {
    'page_furniture.py': '1e8f1101aba141a590db4e189453b3812e6f2697df6321e2d4d6ff69fe77e493',
    'page_furniture_contract.py': 'b104fa420ab2b79ec3d8a6b6fec5fc4a2915bfeef6d20b8699f81ad2f203a408',
    'furniture_batches.py': '2323e07cf2efb0ee5341eedebfbe9b167da6e1a21596d72dee1fdba69ab6db3b',
    'recordprep-page-furniture-tools.ts': 'd1ecb33e7da10e9d97a4e1d41a45b3a8b88903202f2f76adca18cea56aa24409',
}


def checkpoint_config(config, groups):
    resources = config.get('resources', {})
    # Only the final sidecar's JSON formatting and byte-size check changed.
    if resources.get('page_furniture.py') == '8a59c15155225d289472388933f0cf23c65123e9ea37973e0dbea92fb5fbc755':
        resources = resources | {'page_furniture.py': WRAPPED['page_furniture.py']}
        config = dict(config, resources=resources)
    if any(group['basis'] == 'wrapped' for group in groups.values()):
        return config
    if all(resources.get(name) == WRAPPED.get(name, current) for name, (current, _) in REVISIONS.items()):
        resources = resources | {name: current for name, (current, _) in REVISIONS.items()}
        config = dict(config, resources=resources)
    if any(group['basis'] == 'report_counter' for group in groups.values()):
        return config
    if not all(resources.get(name) == current for name, (current, _) in REVISIONS.items()):
        return config
    previous = {name: old for name, (_, old) in REVISIONS.items()}
    return dict(config, resources=resources | previous)
