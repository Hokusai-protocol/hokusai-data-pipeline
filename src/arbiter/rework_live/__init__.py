"""Live Rework Risk scoring for one open public PR (HOK-3643).

The batch scorer (``src.arbiter.rework_scoring``) reads a corpus that the SDK
built for merged PRs. This package computes the same ``rr-merge-features``
columns and the same reader state for one PR at its current head, from GitHub
and a cached clone, so one revision can be scored on request.
"""
