"""Live: reads Ethereum mainnet, a CCIP-Read gateway and a live x402 seller. Run with
ETH_RPC_URL=<mainnet RPC> pytest -m live
"""

import base64
import json
import os
import urllib.error
import urllib.request

import pytest

from x402identity_payee import EnsReader, check_expected_payee, verify_payee

pytestmark = pytest.mark.live

RPC = os.environ.get("ETH_RPC_URL", "https://ethereum-rpc.publicnode.com")
# x402 Identity Hub's availability endpoint declares payee-name: x402id.402api.eth.
URL = "https://x402id-availability.dmpay.workers.dev/v1/availability/test"
DEAD = "0x000000000000000000000000000000000000dEaD"


@pytest.fixture(scope="module")
def reader():
    return EnsReader(RPC, timeout=20)


@pytest.fixture(scope="module")
def live_402():
    try:
        urllib.request.urlopen(urllib.request.Request(URL, headers={"user-agent": "x402identity-payee-test"}), timeout=20)
    except urllib.error.HTTPError as err:
        assert err.code == 402
        return json.loads(base64.b64decode(err.headers["PAYMENT-REQUIRED"]))
    pytest.fail("expected a 402")


def test_live_402_as_served_is_bound(live_402, reader):
    assert live_402["extensions"]["payee-name"]["info"]["name"] == "x402id.402api.eth"
    [v] = verify_payee(live_402, URL, reader)
    assert v["verdict"] is True and v["reason"] == "payee-bound", v
    assert v["parent_can_control"] is False


def test_live_402_payto_swapped(live_402, reader):
    pr = {**live_402, "accepts": [{**a, "payTo": DEAD} for a in live_402["accepts"]]}
    [v] = verify_payee(pr, URL, reader)
    assert (v["verdict"], v["reason"]) == (False, "payto-not-listed"), v


def test_live_402_other_origin(live_402, reader):
    [v] = verify_payee(live_402, "https://evil.example/v1/availability/test", reader)
    assert (v["verdict"], v["reason"]) == (False, "origin-not-listed"), v


def test_buyer_configured_payee(live_402, reader):
    pay_to = live_402["accepts"][0]["payTo"]
    assert check_expected_payee("x402id.402api.eth", URL, "base", pay_to, reader)["verdict"] is True
    assert check_expected_payee("x402id.402api.eth", URL, "base", DEAD, reader)["reason"] == "payto-not-listed"


def test_ccip_read_name(reader):
    # jesse.base.eth resolves offchain through Base's CCIP-Read gateway.
    assert reader.text("jesse.base.eth", "com.twitter") == "jessepollak"
    assert reader.addr("jesse.base.eth", 60).lower() == "0x2211d1d0020daea8039e46cf1367962070d77da9"
    assert reader.extended_resolver("jesse.base.eth") is True


def test_unregistered_name(reader):
    v = check_expected_payee("zzzz-never-registered-x7q.eth", URL, "base", DEAD, reader)
    assert (v["verdict"], v["reason"], v["detail"]["got"]) == (False, "name-expired", "not registered"), v
