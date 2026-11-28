"""Seed the local synthetic property-management store."""

from __future__ import annotations

import argparse
import json

from .fixtures import build_seed_store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", default="horizon-v1")
    args = parser.parse_args()
    store = build_seed_store(args.seed)
    print(json.dumps({"seed": args.seed, "snapshot": store.snapshot()}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

