import numpy as np

from scripts.arbiter import rework_expand_bundle as expand


def test_expansion_keeps_old_validation_and_adds_only_new_training_rows_to_train():
    class Legacy:
        manifest = {
            "runs": [
                {"name": f"pooled-s{seed}", "seed": seed, "stage": "pooled"} for seed in range(3)
            ]
        }

        def part(self, run, name):
            seed = run["seed"]
            return np.array({"train": [10 + seed], "validate": [20 + seed], "score": [30]}[name])

    runs, indices = expand.merged_indices(Legacy(), np.array([31, 32]), np.array([33]))
    for seed, run in enumerate(runs):
        assert set(indices[slice(*run["train"])]) == {10 + seed, 31, 32}
        assert indices[slice(*run["validate"])].tolist() == [20 + seed]
        assert indices[slice(*run["score"])].tolist() == [30, 33]
