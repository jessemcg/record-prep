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


def checkpoint_config(config, groups):
    if any(group['basis'] == 'report_counter' for group in groups.values()):
        return config
    resources = config.get('resources', {})
    if not all(resources.get(name) == current for name, (current, _) in REVISIONS.items()):
        return config
    previous = {name: old for name, (_, old) in REVISIONS.items()}
    return dict(config, resources=resources | previous)
