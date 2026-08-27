"""Test fixtures. The research repo is the reference implementation, not a dependency:
tests import it to prove the port matches, and skip if it is not present.
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESEARCH = os.path.expanduser(os.environ.get("WX_RESEARCH_DIR", "~/all_repos/weathertest"))
sys.path.insert(0, ROOT)

HAVE_RESEARCH = os.path.isdir(RESEARCH)

# Modules that cannot run without the frozen research repo: they import its modules
# directly, or they replay against the archive cache that lives inside it.
RESEARCH_ONLY_MODULES = ("test_replay_regression",)


def pytest_collection_modifyitems(config, items):
    """Skip the research-dependent tests when the research repo is not on this machine.

    This has to be a collection hook rather than a check inside the `research` fixture.
    The fixture is session-scoped, so whether it skips depends on which test happens to
    request it first -- which made four tests *fail* on a machine without the repo instead
    of skipping, and `deploy/deploy.sh` gates a deployment on the suite passing. The VPS
    deliberately has no research repo (HANDOFF.md §1: it is the frozen evidence and stays
    put), so "no repo" has to be a clean skip from any collection order.
    """
    if HAVE_RESEARCH:
        return
    skip = pytest.mark.skip(reason=f"research repo not present at {RESEARCH}")
    for item in items:
        module = item.module.__name__.rsplit(".", 1)[-1] if item.module else ""
        if module in RESEARCH_ONLY_MODULES or "research" in getattr(item, "fixturenames", ()):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def cfg():
    from wxbot import config
    return config.load(os.path.join(ROOT, "config.yaml"))


@pytest.fixture(scope="session")
def gap_cfg(cfg):
    """PRECOMMIT's original starting config: the gap-filtered rule at cap 500.

    Superseded as the pilot on 2026-08-27 (PRECOMMIT addendum A8) but still the config
    whose fire set the research record pins, so the regression tests name it explicitly
    instead of inheriting whatever the shipped default happens to be.
    """
    import dataclasses
    return dataclasses.replace(
        cfg,
        signal=dataclasses.replace(cfg.signal, gap_filter_enabled=True),
        risk=dataclasses.replace(cfg.risk, per_fire_contracts=500,
                                 daily_loss_breaker_usd=700.0))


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


@pytest.fixture(scope="session")
def key_pem(tmp_path_factory):
    """A throwaway RSA key, so credential-shaped tests never touch the real one."""
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = tmp_path_factory.mktemp("keys") / "session.pem"
    p.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()))
    return str(p)
