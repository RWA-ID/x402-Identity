"""Offline: the ENS reader against a fake JSON-RPC node and fake CCIP-Read gateways.

ABI bytes are checked against fixtures that viem produced (tests/viem_fixtures.json).
"""

import io
import json
import pathlib
import urllib.error

import pytest

from x402identity_payee import ENS_UNIVERSAL_RESOLVER, check_expected_payee
from x402identity_payee import reader as R
from x402identity_payee.reader import (
    LOCAL_BATCH_GATEWAY_URL,
    OFFCHAIN_LOOKUP,
    UNSET_ERRORS,
    EnsReader,
    GatewayError,
    RpcError,
    _bytes_array,
    _bytes_at,
    _encode_bytes_pair,
    _encode_http_error,
    _encode_query_result,
    _resolve_with_gateways_call,
    _sel,
    _text_call,
    _word,
    _dyn,
    _encode_dyn_array,
    dns_encode,
    namehash,
)

FX = json.loads((pathlib.Path(__file__).parent / "viem_fixtures.json").read_text())
h = bytes.fromhex


def x(s):
    return h(s[2:])


# --- ABI bytes match viem ----------------------------------------------------------------------

def test_calldata_matches_viem():
    name = "weather.402api.eth"
    inner = _text_call(namehash(name), "org.x402.origins")
    assert "0x" + inner.hex() == FX["inner"]
    assert "0x" + _resolve_with_gateways_call(name, inner, [LOCAL_BATCH_GATEWAY_URL]).hex() == FX["resolveWithGateways"]


def test_long_label_is_hashed_like_viem():
    assert "0x" + dns_encode("a" * 300 + ".eth").hex() == FX["longLabel"]


def test_batch_query_result_and_errors_match_viem():
    assert "0x" + _encode_query_result([False, True], [h("abcd"), b""]).hex() == FX["queryResult"]
    assert "0x" + _encode_http_error(404, "gateway HTTP 404").hex() == FX["httpError"]
    assert "0x" + _encode_bytes_pair(h("abcdef"), h("5678")).hex() == FX["bytesPair"]


def test_offchain_lookup_decodes():
    data = x(FX["offchainLookup"])
    assert data[:4] == OFFCHAIN_LOOKUP
    args = data[4:]
    assert R._address(args, 0) == ENS_UNIVERSAL_RESOLVER.lower()
    assert [u.decode() for u in _bytes_array(args, 32)] == [LOCAL_BATCH_GATEWAY_URL]
    assert _bytes_at(args, 64) == h("1234") and args[96:100] == h("cafebabe") and _bytes_at(args, 128) == h("5678")


# --- a fake node and fake gateways --------------------------------------------------------------

def rpc_error(data: bytes):
    return {"code": 3, "message": "execution reverted", "data": "0x" + data.hex()}


def offchain_lookup(sender, urls, call_data, callback, extra):
    enc_urls = _encode_dyn_array([u.encode() for u in urls])
    head_size = 32 * 5
    cd, ex = _dyn(call_data), _dyn(extra)
    return (
        OFFCHAIN_LOOKUP
        + _word(int(sender, 16))
        + _word(head_size)
        + _word(head_size + len(enc_urls))
        + callback + b"\0" * 28
        + _word(head_size + len(enc_urls) + len(cd))
        + enc_urls + cd + ex
    )


def batch_query(queries):
    """query((address,string[],bytes)[]) calldata."""
    items = []
    for sender, urls, data in queries:
        enc_urls = _encode_dyn_array([u.encode() for u in urls])
        items.append(_word(int(sender, 16)) + _word(96) + _word(96 + len(enc_urls)) + enc_urls + _dyn(data))
    heads, tails = b"", b""
    for item in items:
        heads += _word(32 * len(items) + len(tails))
        tails += item
    return _sel("query((address,string[],bytes)[])") + _word(0x20) + _word(len(items)) + heads + tails


def ur_return(inner_result: bytes) -> bytes:
    """resolveWithGateways returns (bytes result, address resolver)."""
    return _word(0x40) + _word(0x1234) + _dyn(inner_result)


def text_return(value: str) -> bytes:
    return _word(0x20) + _dyn(value.encode())


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, ctype="application/json"):
        super().__init__(body)
        self.headers = {"content-type": ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """Stands in for both the RPC node and the gateways."""

    def __init__(self, node, gateways=None):
        self.node, self.gateways, self.requests = node, gateways or {}, []

    def open(self, req, timeout=None):
        url = req.full_url
        self.requests.append((req.get_method(), url, req.data))
        if url == "https://rpc.example":
            msg = json.loads(req.data)
            out = self.node(msg["method"], msg["params"])
            body = {"jsonrpc": "2.0", "id": 1, **({"error": out["error"]} if isinstance(out, dict) and "error" in out else {"result": out})}
            return FakeResponse(json.dumps(body).encode())
        handler = self.gateways.get(url.split("?")[0])
        if handler is None:
            raise urllib.error.URLError("unreachable")
        return handler(req)


def make_reader(node, gateways=None, **kw):
    r = EnsReader("https://rpc.example", **kw)
    r._opener = FakeOpener(node, gateways)
    return r


def eth_call_node(fn):
    def node(method, params):
        if method == "eth_call":
            to, data = params[0]["to"], h(params[0]["data"][2:])
            return fn(to.lower(), data)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_800_000_000)}
        raise AssertionError(method)
    return node


# --- the reader -----------------------------------------------------------------------------------

def test_text_onchain():
    r = make_reader(eth_call_node(lambda to, data: "0x" + ur_return(text_return("https://a.example")).hex()))
    assert r.text("weather.402api.eth", "org.x402.origins") == "https://a.example"


def test_unset_errors_are_none_and_throttles_raise():
    for sel in UNSET_ERRORS:
        r = make_reader(eth_call_node(lambda to, data, sel=sel: {"error": rpc_error(sel + _word(0))}))
        assert r.text("a.eth", "k") is None
    r = make_reader(eth_call_node(lambda to, data: {"error": {"code": 429, "message": "too many requests"}}))
    with pytest.raises(RpcError):
        r.text("a.eth", "k")
    r = make_reader(eth_call_node(lambda to, data: {"error": rpc_error(_sel("ResolverError(bytes)") + _word(0x20) + _dyn(b""))}))
    with pytest.raises(RpcError):
        r.text("a.eth", "k")


def test_empty_result_and_zero_address_are_unset():
    r = make_reader(eth_call_node(lambda to, data: "0x" + ur_return(b"").hex()))
    assert r.text("a.eth", "k") is None
    r = make_reader(eth_call_node(lambda to, data: "0x" + ur_return(_word(0x20) + _dyn(b"\0" * 20)).hex()))
    assert r.addr("a.eth", 60) is None


def ccip_scenario(gateway_url, gateway_handler, inner_answer="https://offchain.example"):
    """The UR reverts OffchainLookup into the local batch gateway; one query goes to `gateway_url`."""
    resolver = "0x3333333333333333333333333333333333333333"
    calls = []

    def fn(to, data):
        calls.append(data[:4])
        if data[:4] == _sel("resolveWithGateways(bytes,bytes,string[])"):
            q = batch_query([(resolver, [gateway_url], h("feed"))])
            return {"error": rpc_error(offchain_lookup(ENS_UNIVERSAL_RESOLVER, [LOCAL_BATCH_GATEWAY_URL], q, h("cafebabe"), h("e0")))}
        if data[:4] == h("cafebabe"):
            body = data[4:]
            response, extra = _bytes_at(body, 0), _bytes_at(body, 32)
            assert extra == h("e0")
            off = R._uint(response, 0)
            failures = [R._uint(response, off + 32 + 32 * i) for i in range(R._uint(response, off))]
            answers = _bytes_array(response, 32)
            if failures[0]:
                return {"error": rpc_error(_sel("ResolverError(bytes)") + _word(0x20) + _dyn(answers[0]))}
            assert answers[0] == h("beef")
            return "0x" + ur_return(text_return(inner_answer)).hex()
        raise AssertionError(data[:4].hex())

    return fn, calls, resolver


def test_ccip_read_through_the_local_batch_gateway():
    seen = []

    def gw(req):
        seen.append(req.full_url)
        return FakeResponse(json.dumps({"data": "0xbeef"}).encode())

    fn, calls, resolver = ccip_scenario("https://gw.example/{sender}/{data}.json", gw)
    r = make_reader(eth_call_node(fn), {f"https://gw.example/{resolver}/0xfeed.json": gw})
    assert r.text("jesse.base.eth", "org.x402.origins") == "https://offchain.example"
    assert seen == [f"https://gw.example/{resolver}/0xfeed.json"]


def test_gateway_post_and_plain_text_answer():
    def gw(req):
        assert req.get_method() == "POST" and json.loads(req.data)["data"] == "0xfeed"
        return FakeResponse(b"0xbeef", ctype="text/plain")

    fn, _, _ = ccip_scenario("https://gw.example/lookup", gw)
    assert make_reader(eth_call_node(fn), {"https://gw.example/lookup": gw}).text("a.eth", "k") == "https://offchain.example"


def test_gateway_failure_is_a_failed_read_never_unset():
    def gw(_req):
        raise urllib.error.HTTPError("https://gw.example/lookup", 503, "down", {}, None)

    fn, _, _ = ccip_scenario("https://gw.example/lookup", gw)
    with pytest.raises(RpcError):
        make_reader(eth_call_node(fn), {"https://gw.example/lookup": gw}).text("a.eth", "k")


def test_non_http_gateway_urls_are_never_fetched():
    fn, _, _ = ccip_scenario("file:///etc/passwd", None)
    r = make_reader(eth_call_node(fn))
    with pytest.raises(RpcError):
        r.text("a.eth", "k")
    assert all(not u.startswith("file:") for _, u, _ in r._opener.requests)


def test_malformed_gateway_answer_is_refused():
    def gw(_req):
        return FakeResponse(json.dumps({"data": "not hex"}).encode())

    fn, _, _ = ccip_scenario("https://gw.example/lookup", gw)
    with pytest.raises(RpcError):
        make_reader(eth_call_node(fn), {"https://gw.example/lookup": gw}).text("a.eth", "k")


def test_offchain_lookup_from_another_sender_is_refused():
    def fn(to, data):
        return {"error": rpc_error(offchain_lookup("0x" + "44" * 20, ["https://gw.example"], b"", h("cafebabe"), b""))}

    with pytest.raises(RpcError, match="sender"):
        make_reader(eth_call_node(fn)).text("a.eth", "k")


def test_endless_offchain_lookups_stop():
    def fn(to, data):
        return {"error": rpc_error(offchain_lookup(ENS_UNIVERSAL_RESOLVER, ["https://gw.example/l"], b"", h("cafebabe"), b""))}

    gw = lambda _req: FakeResponse(json.dumps({"data": "0x"}).encode())  # noqa: E731
    with pytest.raises(RpcError, match="round trips"):
        make_reader(eth_call_node(fn), {"https://gw.example/l": gw}).text("a.eth", "k")


def test_ccip_read_can_be_turned_off():
    fn, _, _ = ccip_scenario("https://gw.example/lookup", None)
    r = make_reader(eth_call_node(fn), ccip_read=False)
    with pytest.raises(RpcError):
        r.text("a.eth", "k")
    assert len(r._opener.requests) == 1


def test_gateway_error_carries_status():
    e = GatewayError("x", 404)
    assert e.status == 404


def test_unreachable_rpc_is_inconclusive():
    v = check_expected_payee("vitalik.eth", "https://vitalik.ca", "eip155:1", "0x" + "11" * 20, EnsReader("https://127.0.0.1:9/", timeout=2))
    assert (v["verdict"], v["reason"]) == ("inconclusive", "resolution-failed")
