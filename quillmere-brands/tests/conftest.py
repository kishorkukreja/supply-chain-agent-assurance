"""Generate each seed once for the whole test session."""
import pytest
from seeded_data import SEEDS, generate


@pytest.fixture(scope="session")
def outputs(tmp_path_factory):
    return {seed: generate(tmp_path_factory.mktemp(f"seed{seed}") / "data", seed) for seed in SEEDS}
