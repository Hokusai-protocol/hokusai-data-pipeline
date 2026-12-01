"""Checks for the weighted development threshold."""

import numpy as np
import pytest

from src.arbiter.rework_threshold import weighted_quantile


def test_weighted_quantile_counts_population_not_sample_rows():
    assert weighted_quantile(np.array([0.1, 0.3, 0.8]), np.array([80, 15, 5]), 0.9) == 0.3
    assert weighted_quantile(np.array([0.8, 0.1, 0.3]), np.array([5, 80, 15]), 0.9) == 0.3


@pytest.mark.parametrize("weights", [[0, 0], [-1, 2], [float("nan"), 1]])
def test_weighted_quantile_rejects_invalid_weights(weights):
    with pytest.raises(ValueError):
        weighted_quantile(np.array([0.1, 0.2]), np.array(weights), 0.9)
