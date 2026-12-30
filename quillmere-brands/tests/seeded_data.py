"""The seeds the generator tests use, and how to make the data for one.

Kept out of conftest.py: agent/tests has a conftest.py too, and when both are loaded `import conftest` may find either.
"""
import subprocess
import sys
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "generate.py"
SEEDS = (42, 7)


def generate(out, seed):
    subprocess.run([sys.executable, str(GENERATOR), "--seed", str(seed), "--out", str(out)],
                   check=True, capture_output=True)
    return out
