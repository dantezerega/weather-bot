"""Test fixtures. The research repo is the reference implementation, not a dependency:
tests import it to prove the port matches, and skip if it is not present.
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESEARCH = os.path.expanduser("~/all_repos/weathertest")
sys.path.insert(0, ROOT)


@pytest.fixture(scope="session")
def cfg():
    from wxbot import config
    return config.load(os.path.join(ROOT, "config.yaml"))


@pytest.fixture(scope="session")
def research():
    if not os.path.isdir(RESEARCH):
        pytest.skip(f"research repo not found at {RESEARCH}")
    if RESEARCH not in sys.path:
        sys.path.insert(0, RESEARCH)
    cwd = os.getcwd()
    os.chdir(RESEARCH)          # research scripts resolve their json fixtures relatively
    try:
        yield RESEARCH
    finally:
        os.chdir(cwd)


def fixture_json(name: str):
    import json
    path = os.path.join(RESEARCH, name)
    if not os.path.exists(path):
        pytest.skip(f"missing research fixture {name}")
    with open(path) as f:
        return json.load(f)
