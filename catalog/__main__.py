"""Print the coverage table: `python -m catalog`."""

import sys

from catalog import load_catalog, render_coverage


def main() -> int:
    print(render_coverage(load_catalog()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
