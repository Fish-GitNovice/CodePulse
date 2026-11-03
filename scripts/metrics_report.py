"""Aggregate the project's last seven days of completed turn diagnostics."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from codepulse.metrics import report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', nargs='?', type=Path, default=Path.cwd())
    parser.add_argument('--days', type=float, default=7)
    args = parser.parse_args()
    try:
        result = report(args.project / '.codepulse' / 'metrics' / 'turns', days=args.days)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
