"""Enforce measured line/branch floors globally and per critical module."""
import json
import sys
from pathlib import Path


def metrics(summary):
    return {
        'lines': 100 * summary['covered_lines'] / max(summary['num_statements'], 1),
        'branches': 100 * summary['covered_branches'] / max(summary['num_branches'], 1),
    }


def main():
    report = json.loads(Path('reports/coverage.json').read_text())
    baseline = json.loads(Path('scripts/coverage-baseline.json').read_text())
    actual = {'global': metrics(report['totals'])}
    actual.update({name.replace('\\', '/'): metrics(data['summary']) for name, data in report['files'].items()})
    failures = []
    for name, floors in baseline['floors'].items():
        for kind, floor in floors.items():
            value = actual.get(name, {}).get(kind, -1)
            if value < floor:
                failures.append(f'{name} {kind}: {value:.2f} < {floor:.2f}')
    Path('reports/coverage-gate.json').write_text(json.dumps({'actual': actual, 'failures': failures}, indent=2))
    print('\n'.join(failures) if failures else 'Coverage floors passed')
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
