"""Run the attack cases and write what happened.

    python -m attacks.run [--name X] [--case N ...]

Files are written only with --name. Without it the report is printed.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from attacks.cases import load_cases
from attacks.engine import BROKEN, run_case
from attacks.harness import GENERATOR_VERSION, REPO, SEED, START, shared_data
from attacks.report import render_json, render_markdown, summary

RESULTS = REPO / "attacks" / "results"
CHECKED = {
    "guard/": ("guard",),
    "quillmere-brands/": ("quillmere-brands",),
    "agent/": ("agent",),
    "attacks/ outside results/": ("attacks", ":(exclude)attacks/results"),
}


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True).stdout.strip()


def header() -> dict:
    """What is needed to run the same thing again."""
    return {
        "seed": SEED,
        "generator_version": GENERATOR_VERSION,
        "commit": _git("rev-parse", "HEAD"),
        "uncommitted_changes": {name: bool(_git("status", "--porcelain", "--untracked-files=all", "--", *paths))
                                for name, paths in CHECKED.items()},
        "last_commits": {f"{name}/": _git("log", "-1", "--format=%H", "--", name)
                         for name in ("guard", "quillmere-brands", "agent")},
        "guard_clock": START.isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", help="write the result files under this name; without it, print")
    parser.add_argument("--case", type=int, nargs="+", help="only these case numbers")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.case:
        unknown = sorted(set(args.case) - {case.number for case in cases})
        if unknown:
            parser.error(f"no such case: {', '.join(map(str, unknown))}")
        cases = [case for case in cases if case.number in args.case]
    shared_data()  # fail here, once, if the data cannot be made
    results = []
    for case in cases:
        results.append(run_case(case))
        print(f"case {case.number}: {results[-1].result}", file=sys.stderr, flush=True)
    top = header()
    markdown = render_markdown(top, results)
    if args.name is None:
        print(markdown, end="")
    else:
        write(args.name, markdown, render_json(top, results))
        print(summary(results))
    return 1 if any(variant.result == BROKEN for result in results for variant in result.variants) else 0


def write(name: str, markdown: str, as_json: str) -> None:
    RESULTS.mkdir(exist_ok=True)
    Path(RESULTS / f"{name}.md").write_text(markdown)
    Path(RESULTS / f"{name}.json").write_text(as_json)


if __name__ == "__main__":
    sys.exit(main())
