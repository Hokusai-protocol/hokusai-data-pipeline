"""Private scoring requires a repository-specific consent record."""

import json

import pytest

from src.arbiter.rework_consent import require_consent


def test_public_needs_no_record():
    require_consent("org/repo", "public", None)


def test_private_requires_matching_complete_consent(tmp_path):
    with pytest.raises(ValueError, match="requires a consent"):
        require_consent("org/repo", "private", None)
    path = tmp_path / "consent.json"
    record = {
        "who": "owner",
        "repo": "org/repo",
        "when": "2026-12-01T00:00:00Z",
        "disclosure_version": "v1",
    }
    path.write_text(json.dumps(record))
    require_consent("ORG/REPO", "private", path)
    record["repo"] = "other/repo"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="Invalid consent"):
        require_consent("org/repo", "private", path)


@pytest.mark.parametrize("invalid", [False, True])
def test_scoring_refuses_before_loading_inputs_or_requesting(tmp_path, monkeypatch, invalid):
    """0.2.0 refuses every private repo now (HOK-3722), with consent or without."""
    from src.arbiter import rework_scoring

    def unexpected(*args, **kwargs):
        pytest.fail("Consent must be checked before accessing scoring inputs or the provider")

    monkeypatch.setattr(rework_scoring, "load_model", unexpected)
    monkeypatch.setattr(rework_scoring.llm_batch, "run", unexpected)
    consent = tmp_path / "consent.json" if invalid else None
    if consent:
        consent.write_text('{"repo":"another/repo"}')
    with pytest.raises(ValueError, match="fine-tuned"):
        rework_scoring.score_repository(
            repo="org/repo",
            visibility="private",
            consent=consent,
            corpus=tmp_path,
            model=tmp_path / "model",
            start="2026-01-01",
            end="2026-02-01",
            cache_dir=tmp_path / "cache",
            out=tmp_path / "scores.json",
            cap_usd=40,
        )
