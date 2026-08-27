"""The signer has never authenticated against Kalshi. This proves what can be proven
offline: that the PSS signature we build verifies over the string Kalshi documents, and
that the dry-run path constructs a complete request without touching a socket.

It does not prove Kalshi accepts it. Only tools/signer_walkthrough.py can do that.
"""
from __future__ import annotations

import base64
import json

import pytest

from wxbot.kalshi import KalshiClient


@pytest.fixture(scope="module")
def key_path(tmp_path_factory):
    crypto = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = tmp_path_factory.mktemp("keys") / "test.pem"
    p.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()))
    return str(p)


@pytest.fixture(scope="module")
def client(key_path):
    return KalshiClient(key_id="test-key-id", private_key_path=key_path)


def test_signature_verifies_over_timestamp_method_path(client, key_path):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    req = client.build_request("POST", "/portfolio/orders", body={"x": 1},
                               reveal_signature=True)
    h = req["headers"]
    assert h["KALSHI-ACCESS-KEY"] == "test-key-id"
    msg = (h["KALSHI-ACCESS-TIMESTAMP"] + "POST" + req["signed_path"]).encode()

    with open(key_path, "rb") as f:
        pub = serialization.load_pem_private_key(f.read(), password=None).public_key()
    pub.verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg,
               padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                           salt_length=padding.PSS.DIGEST_LENGTH),
               hashes.SHA256())


def test_signed_path_includes_the_api_prefix_and_excludes_the_query(client):
    req = client.build_request("GET", "/markets", params={"series_ticker": "KXHIGHNY"})
    assert req["signed_path"] == "/trade-api/v2/markets"
    assert "series_ticker=KXHIGHNY" in req["url"]
    assert "?" not in req["signed_path"]


def test_signature_is_truncated_unless_asked_for(client):
    hidden = client.build_request("GET", "/portfolio/balance")["headers"]
    shown = client.build_request("GET", "/portfolio/balance",
                                 reveal_signature=True)["headers"]
    assert hidden["KALSHI-ACCESS-SIGNATURE"].endswith("chars)")
    assert len(shown["KALSHI-ACCESS-SIGNATURE"]) > 300


def test_dry_run_order_is_complete_and_sends_nothing(client, monkeypatch):
    import urllib.request

    def explode(*_a, **_k):                     # any socket use fails the test
        raise AssertionError("dry run opened a connection")

    monkeypatch.setattr(urllib.request, "urlopen", explode)
    out = client.create_order("KXHIGHNY-26AUG27-T80", "yes", 5, 42, "wx-test-1",
                              dry_run=True)["dry_run"]
    assert out["method"] == "POST"
    assert out["url"].endswith("/portfolio/orders")
    assert out["signed"] is True
    body = out["body"]
    assert body == {"ticker": "KXHIGHNY-26AUG27-T80", "action": "buy", "side": "yes",
                    "count": 5, "type": "limit", "time_in_force": "immediate_or_cancel",
                    "client_order_id": "wx-test-1", "yes_price": 42}
    json.dumps(out)                             # must be loggable as-is


def test_no_side_is_priced_as_no_price(client):
    out = client.create_order("KXHIGHNY-26AUG27-T80", "no", 3, 61, "wx-test-2",
                              dry_run=True)["dry_run"]
    assert out["body"]["no_price"] == 61 and "yes_price" not in out["body"]
