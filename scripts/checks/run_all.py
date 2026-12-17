"""Run every gate under scripts/checks/ as one suite.

A single local runner lets a developer execute the same gates CI runs without
enumerating them by hand: dropping a script into scripts/checks/ is a one-file
change, and run_all.py picks it up automatically. CI invokes each gate
individually (see .github/workflows/), so this file is a convenience entry
point, not a CI dependency.

Usage:
    python scripts/checks/run_all.py              # run every gate
    python scripts/checks/run_all.py --list       # print gate names, exit 0
    python scripts/checks/run_all.py doc_paths    # run a subset by name
"""

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKS_DIR = REPO_ROOT / "scripts" / "checks"
PER_GATE_TIMEOUT_S = 300


def _gate_files() -> list[Path]:
    """Every gate script in scripts/checks/ (excluding __init__.py and this file)."""
    return sorted(
        p
        for p in CHECKS_DIR.glob("*.py")
        if p.name not in {"__init__.py", "run_all.py"}
    )


def _run_gate(path: Path) -> bool:
    """Run one gate; return True on exit 0."""
    result = subprocess.run(
        [sys.executable, str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=PER_GATE_TIMEOUT_S,
    )
    if result.returncode == 0:
        print(f"PASS {path.stem}")
        return True
    print(f"FAIL {path.stem} (exit {result.returncode})")
    if result.stdout:
        print(result.stdout, file=sys.stderr)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gates", nargs="*", help="optional gate names to run")
    parser.add_argument("--list", action="store_true", help="print gate names and exit")
    args = parser.parse_args(argv)

    gates = _gate_files()
    if args.list:
        for gate in gates:
            print(gate.stem)
        return 0

    if args.gates:
        by_name = {gate.stem: gate for gate in gates}
        unknown = sorted(set(args.gates) - set(by_name))
        if unknown:
            print(f"unknown gates: {', '.join(unknown)}", file=sys.stderr)
            return 2
        gates = [by_name[name] for name in args.gates]

    failed = [gate for gate in gates if not _run_gate(gate)]
    if failed:
        print(f"run_all: {len(failed)} gate(s) failed", file=sys.stderr)
        return 1
    print(f"run_all: all {len(gates)} gate(s) passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
