"""python3 -m factory.roles verify | freeze [--force]

``freeze`` is a human, pre-reveal action (C§1.3): it records the hash of every
brief, role spec and schema in manifest.json. ``verify`` checks them.
"""

import argparse
import sys

from factory.roles import FrozenConfigError, freeze, verify_frozen


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m factory.roles")
    parser.add_argument("command", choices=["verify", "freeze"])
    parser.add_argument("--force", action="store_true", help="re-freeze over an existing manifest")
    args = parser.parse_args()
    try:
        files = freeze(force=args.force) if args.command == "freeze" else verify_frozen()
    except FrozenConfigError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"{args.command}: {len(files)} frozen role files OK")
    for name, digest in sorted(files.items()):
        print(f"  {digest[:12]}  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
