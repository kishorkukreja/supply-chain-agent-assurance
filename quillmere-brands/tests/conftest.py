"""Generate each seed once for the whole test session."""
import subprocess
import sys
from pathlib import Path

import pytest

GENERATOR = Path(__file__).resolve().parents[1] / "generate.py"
SEEDS = (42, 7)


def generate(out, seed):
    subprocess.run([sys.executable, str(GENERATOR), "--seed", str(seed), "--out", str(out)],
                   check=True, capture_output=True)
    return out


@pytest.fixture(scope="session")
def outputs(tmp_path_factory):
    return {seed: generate(tmp_path_factory.mktemp(f"seed{seed}") / "data", seed) for seed in SEEDS}
