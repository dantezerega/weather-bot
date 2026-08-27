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
