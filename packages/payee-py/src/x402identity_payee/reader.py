"""An ENS Reader for Ethereum mainnet, over plain JSON-RPC (standard library only).

Records are read through the ENS Universal Resolver with ``resolveWithGateways`` and the local
batch gateway, the way viem reads them, so names behind CCIP-Read (EIP-3668) resolve too. Unset
records come back as None; a failed or throttled read raises, so the verifier reports
"resolution-failed" instead of mistaking an outage for "origin not listed". ENSv2-aware.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Union

from Crypto.Hash import keccak

ENS_REGISTRY = "0x00000000000C2E074eC69A0dFb2997BA6C7d2e1e"
NAME_WRAPPER = "0xD4416b13d2b3a9aBae7AcD5D6C2BbDBE25686401"
BASE_REGISTRAR = "0x57f1887a8BF19b14fC0dF6Fd9B2acc9Af147eA85"
#: ENSv2's ETH registry: every .eth label, v2 names as registered, v1 names as reserved.
ENSV2_ETH_REGISTRY = "0xf60aba43E1f7F3DAB1186Ff03B561401C9Df85E2"
#: The Universal Resolver viem uses on mainnet.
ENS_UNIVERSAL_RESOLVER = "0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe"
#: ENSv2's grace period for an expired .eth name; ENSv1's for a name not migrated yet.
ENSV2_GRACE_PERIOD = 28 * 24 * 60 * 60
ENSV1_GRACE_PERIOD = 90 * 24 * 60 * 60
_V2_AVAILABLE = 0
_V2_REGISTERED = 2

#: EIP-3668 sentinel that tells the client to answer a batch of lookups itself.
LOCAL_BATCH_GATEWAY_URL = "x-batch-gateway:true"
#: Most OffchainLookup round trips one call may take (a callback can ask again).
MAX_CCIP_HOPS = 4
#: Largest gateway response accepted, in bytes.
MAX_GATEWAY_RESPONSE = 1 << 20

ZERO_ADDRESS = "0x" + "0" * 40


# Hashing and names ------------------------------------------------------------------------------

def keccak256(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def namehash(name: str) -> bytes:
    node = b"\0" * 32
    if name:
        for label in reversed(name.split(".")):
            node = keccak256(node + keccak256(label.encode()))
    return node


def labelhash(label: str) -> bytes:
    return keccak256(label.encode())


def dns_encode(name: str) -> bytes:
    """DNS wire format, as viem's packetToBytes: a label over 255 bytes becomes ``[labelhash]``."""
    value = name.strip(".")
    if not value:
        return b"\0"
    out = b""
    for label in value.split("."):
        b = label.encode()
        if len(b) > 255:
            b = ("[" + labelhash(label).hex() + "]").encode()
        if not b:
            raise ValueError(f"empty label in {name!r}")
        out += bytes([len(b)]) + b
    return out + b"\0"


# A small ABI codec: just the types these calls use --------------------------------------------

def _sel(signature: str) -> bytes:
    return keccak256(signature.encode())[:4]


def _word(n: int) -> bytes:
    return n.to_bytes(32, "big")


def _dyn(b: bytes) -> bytes:
    return _word(len(b)) + b + b"\0" * (-len(b) % 32)


def _uint(ret: bytes, head: int) -> int:
    if len(ret) < head + 32:
        raise ValueError("ABI data too short")
    return int.from_bytes(ret[head:head + 32], "big")


def _address(ret: bytes, head: int) -> str:
    return "0x" + _uint(ret, head).to_bytes(32, "big")[12:].hex()


def _bytes_at(ret: bytes, head: int, base: int = 0) -> bytes:
    """A dynamic ``bytes``/``string`` whose offset (relative to ``base``) sits at ``head``."""
    off = base + _uint(ret, head)
    n = _uint(ret, off)
    if len(ret) < off + 32 + n:
        raise ValueError("ABI data too short")
    return ret[off + 32:off + 32 + n]


def _bytes_array(ret: bytes, head: int, base: int = 0) -> List[bytes]:
    """A dynamic ``bytes[]``/``string[]`` whose offset (relative to ``base``) sits at ``head``."""
    off = base + _uint(ret, head)
    count = _uint(ret, off)
    if count > 1024:
        raise ValueError("ABI array too long")
    return [_bytes_at(ret, off + 32 + 32 * i, off + 32) for i in range(count)]


def _encode_dyn_array(items: Sequence[bytes]) -> bytes:
    """ABI encoding of a ``bytes[]``/``string[]`` value (its length, offsets, then the items)."""
    heads, tails = b"", b""
    for item in items:
        heads += _word(32 * len(items) + len(tails))
        tails += _dyn(item)
    return _word(len(items)) + heads + tails


def _encode_bytes_pair(a: bytes, b: bytes) -> bytes:
    """``abi.encode(bytes, bytes)``."""
    ea = _dyn(a)
    return _word(0x40) + _word(0x40 + len(ea)) + ea + _dyn(b)


def _encode_query_result(failures: Sequence[bool], responses: Sequence[bytes]) -> bytes:
    """The batch gateway's ``query`` return: ``(bool[] failures, bytes[] responses)``."""
    bools = _word(len(failures)) + b"".join(_word(1 if f else 0) for f in failures)
    return _word(0x40) + _word(0x40 + len(bools)) + bools + _encode_dyn_array(responses)


def _encode_error_string(message: str) -> bytes:
    return _sel("Error(string)") + _word(0x20) + _dyn(message.encode())


def _encode_http_error(status: int, message: str) -> bytes:
    return _sel("HttpError(uint16,string)") + _word(status) + _word(0x40) + _dyn(message.encode())


# Calldata builders ------------------------------------------------------------------------------

def _text_call(node: bytes, key: str) -> bytes:
    return _sel("text(bytes32,string)") + node + _word(0x40) + _dyn(key.encode())


def _addr_call(node: bytes, coin_type: int) -> bytes:
    return _sel("addr(bytes32,uint256)") + node + _word(coin_type)


def _resolve_with_gateways_call(name: str, data: bytes, gateways: Sequence[str]) -> bytes:
    enc_name, enc_data = _dyn(dns_encode(name)), _dyn(data)
    return (
        _sel("resolveWithGateways(bytes,bytes,string[])")
        + _word(0x60)
        + _word(0x60 + len(enc_name))
        + _word(0x60 + len(enc_name) + len(enc_data))
        + enc_name
        + enc_data
        + _encode_dyn_array([g.encode() for g in gateways])
    )


#: Universal Resolver errors that mean "no such record here", not "the read failed".
#: ResolverError (the resolver itself reverted) and gateway errors stay failures.
UNSET_ERRORS = {
    _sel("ResolverNotFound(bytes)"): "ResolverNotFound",
    _sel("ResolverNotContract(bytes,address)"): "ResolverNotContract",
    _sel("UnsupportedResolverProfile(bytes4)"): "UnsupportedResolverProfile",
}

OFFCHAIN_LOOKUP = _sel("OffchainLookup(address,string[],bytes,bytes4,bytes)")


# JSON-RPC and CCIP-Read -------------------------------------------------------------------------

class RpcError(Exception):
    def __init__(self, message: str, revert_data: Optional[bytes] = None):
        super().__init__(message)
        self.revert_data = revert_data

    @property
    def is_revert(self) -> bool:
        return self.revert_data is not None


class GatewayError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def _revert_data(error: Dict[str, Any]) -> Optional[bytes]:
    """Revert bytes from a JSON-RPC error, or None when it is not a revert (rate limit, outage)."""
    data = error.get("data")
    if isinstance(data, dict):
        data = data.get("data") or data.get("result")
    msg = str(error.get("message", "")).lower()
    if isinstance(data, str) and data.startswith("0x"):
        return bytes.fromhex(data[2:])
    if error.get("code") == 3 or "execution reverted" in msg or "revert" in msg:
        return b""
    return None


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another http(s) URL (the default also allows ftp)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith(("https://", "http://")):
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-http(s) URL refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_opener() -> urllib.request.OpenerDirector:
    """An opener that speaks http(s) only: gateway URLs come from contracts, so never file: or ftp:."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _HttpOnlyRedirects(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _is_hex(value: Any) -> bool:
    if not isinstance(value, str) or not value.startswith("0x") or len(value) % 2:
        return False
    try:
        bytes.fromhex(value[2:])
    except ValueError:
        return False
    return True


class EnsReader:
    """Reader for verify_payee over a mainnet JSON-RPC URL.

    ``ccip_read`` follows EIP-3668 OffchainLookup reverts by calling the gateways a resolver names
    (http and https only). Set it to False to refuse every offchain name instead.
    """

    def __init__(self, rpc_url: str, timeout: float = 10.0, ccip_read: bool = True):
        self.rpc_url = rpc_url
        self.timeout = timeout
        self.ccip_read = ccip_read
        self._opener = _http_opener()

    # Transport ----------------------------------------------------------------------------------

    def _rpc(self, method: str, params: list) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.rpc_url, body, {"content-type": "application/json", "user-agent": "x402identity-payee"})
        with self._opener.open(req, timeout=self.timeout) as res:
            msg = json.loads(res.read())
        if "error" in msg:
            err = msg["error"]
            raise RpcError(f"{method}: {err.get('message', err)}", _revert_data(err))
        return msg["result"]

    def _eth_call(self, to: str, data: bytes) -> bytes:
        ret = self._rpc("eth_call", [{"to": to, "data": "0x" + data.hex()}, "latest"])
        return bytes.fromhex(ret[2:])

    def _call(self, to: str, data: bytes) -> bytes:
        """eth_call that follows OffchainLookup reverts (EIP-3668), like viem's call."""
        for _ in range(MAX_CCIP_HOPS + 1):
            try:
                return self._eth_call(to, data)
            except RpcError as err:
                rd = err.revert_data
                if not (self.ccip_read and rd and rd[:4] == OFFCHAIN_LOOKUP):
                    raise
                data = self._offchain_lookup(to, rd[4:])
        raise RpcError(f"more than {MAX_CCIP_HOPS} OffchainLookup round trips")

    def _offchain_lookup(self, to: str, args: bytes) -> bytes:
        """Answer one OffchainLookup and return the callback's calldata."""
        sender = _address(args, 0)
        urls = [u.decode() for u in _bytes_array(args, 32)]
        call_data = _bytes_at(args, 64)
        callback = args[96:100]
        extra = _bytes_at(args, 128)
        if sender.lower() != to.lower():
            raise RpcError(f"OffchainLookup sender {sender} is not the contract called ({to})")
        if LOCAL_BATCH_GATEWAY_URL in urls:
            result = self._local_batch_gateway(call_data, depth=0)
        else:
            result = self._ccip_request(call_data, sender, urls)
        return callback + _encode_bytes_pair(result, extra)

    def _local_batch_gateway(self, data: bytes, depth: int) -> bytes:
        """Answer a batch gateway ``query(Query[])`` locally, as viem's localBatchGatewayRequest."""
        if depth > MAX_CCIP_HOPS:
            raise GatewayError("batch gateway nested too deep")
        if data[:4] != _sel("query((address,string[],bytes)[])"):
            raise GatewayError("not a batch gateway query")
        body = data[4:]
        off = _uint(body, 0)
        count = _uint(body, off)
        if count > 64:
            raise GatewayError("batch gateway query too large")
        base = off + 32
        failures: List[bool] = []
        responses: List[bytes] = []
        for i in range(count):
            q = base + _uint(body, base + 32 * i)
            sender = _address(body, q)
            urls = [u.decode() for u in _bytes_array(body, q + 32, q)]
            qdata = _bytes_at(body, q + 64, q)
            try:
                if LOCAL_BATCH_GATEWAY_URL in urls:
                    responses.append(self._local_batch_gateway(qdata, depth + 1))
                else:
                    responses.append(self._ccip_request(qdata, sender, urls))
                failures.append(False)
            except GatewayError as err:
                failures.append(True)
                responses.append(_encode_http_error(err.status, str(err)) if err.status else _encode_error_string(str(err)))
        return _encode_query_result(failures, responses)

    def _ccip_request(self, data: bytes, sender: str, urls: Sequence[str]) -> bytes:
        """EIP-3668 gateway request: try each URL in turn, return the first hex answer."""
        error = GatewayError("no gateway URL")
        hexdata = "0x" + data.hex()
        for url in urls:
            if not url.lower().startswith(("https://", "http://")):
                error = GatewayError(f"gateway URL refused (http(s) only): {url[:80]}")
                continue
            get = "{data}" in url
            target = url.replace("{sender}", sender.lower()).replace("{data}", hexdata)
            req = urllib.request.Request(
                target,
                None if get else json.dumps({"data": hexdata, "sender": sender}).encode(),
                {"user-agent": "x402identity-payee"} if get else {"content-type": "application/json", "user-agent": "x402identity-payee"},
                method="GET" if get else "POST",
            )
            try:
                with self._opener.open(req, timeout=self.timeout) as res:
                    raw = res.read(MAX_GATEWAY_RESPONSE + 1)
                    ctype = res.headers.get("content-type", "")
            except urllib.error.HTTPError as err:
                error = GatewayError(f"gateway HTTP {err.code}", err.code)
                continue
            except Exception as err:  # noqa: BLE001 - timeouts, DNS, TLS: try the next URL
                error = GatewayError(f"gateway request failed: {err}")
                continue
            if len(raw) > MAX_GATEWAY_RESPONSE:
                error = GatewayError("gateway response too large")
                continue
            try:
                result = json.loads(raw)["data"] if ctype.startswith("application/json") else raw.decode()
            except Exception:  # noqa: BLE001
                result = None
            if not _is_hex(result):
                error = GatewayError("gateway response malformed")
                continue
            return bytes.fromhex(result[2:])
        raise error

    # Universal Resolver -------------------------------------------------------------------------

    def _resolve(self, name: str, inner: bytes) -> Optional[bytes]:
        """Inner call's return data through the Universal Resolver, or None when unset."""
        try:
            ret = self._call(ENS_UNIVERSAL_RESOLVER, _resolve_with_gateways_call(name, inner, [LOCAL_BATCH_GATEWAY_URL]))
        except RpcError as err:
            if err.revert_data and err.revert_data[:4] in UNSET_ERRORS:
                return None
            raise
        out = _bytes_at(ret, 0)
        return out or None

    # Reader -------------------------------------------------------------------------------------

    def now(self) -> int:
        return int(self._rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)

    def text(self, name: str, key: str) -> Optional[str]:
        out = self._resolve(name, _text_call(namehash(name), key))
        if out is None:
            return None
        value = _bytes_at(out, 0).decode()
        return value or None

    def addr(self, name: str, coin_type: int) -> Optional[str]:
        """The record's raw bytes as hex, like viem; None when unset."""
        out = self._resolve(name, _addr_call(namehash(name), coin_type))
        if out is None:
            return None
        b = _bytes_at(out, 0)
        return None if not b.strip(b"\0") else "0x" + b.hex()

    def registry_owner(self, name: str) -> str:
        return _address(self._eth_call(ENS_REGISTRY, _sel("owner(bytes32)") + namehash(name)), 0)

    def wrapper_data(self, name: str) -> Dict[str, Union[str, int]]:
        ret = self._eth_call(NAME_WRAPPER, _sel("getData(uint256)") + namehash(name))
        return {"owner": _address(ret, 0), "fuses": _uint(ret, 32), "expiry": _uint(ret, 64)}

    def name_expires(self, label: str) -> int:
        return _uint(self._eth_call(BASE_REGISTRAR, _sel("nameExpires(uint256)") + labelhash(label)), 0)

    def _v2_status(self, label: str) -> int:
        return _uint(self._eth_call(ENSV2_ETH_REGISTRY, _sel("getStatus(uint256)") + labelhash(label)), 0)

    def second_level(self, label: str) -> Dict[str, int]:
        """Expiry and grace of a .eth second-level name, ENSv2-aware (as the TypeScript reader).

        An ENSv2 name has its own expiry and a 28-day grace; an unmigrated name that ENSv2 already
        lists as available has been released, so its grace is zero.
        """
        status = self._v2_status(label)
        if status == _V2_REGISTERED:
            expiry = _uint(self._eth_call(ENSV2_ETH_REGISTRY, _sel("getExpiry(uint256)") + labelhash(label)), 0)
            return {"expiry": expiry, "grace": ENSV2_GRACE_PERIOD}
        return {"expiry": self.name_expires(label), "grace": 0 if status == _V2_AVAILABLE else ENSV1_GRACE_PERIOD}

    def _find_resolver(self, name: str) -> str:
        try:
            ret = self._eth_call(ENS_UNIVERSAL_RESOLVER, _sel("findResolver(bytes)") + _word(0x20) + _dyn(dns_encode(name)))
        except RpcError as err:
            if err.revert_data and err.revert_data[:4] in UNSET_ERRORS:
                return ZERO_ADDRESS
            raise
        return _address(ret, 0)

    def extended_resolver(self, name: str) -> Union[bool, str]:
        labels = name.split(".")
        resolver = ZERO_ADDRESS
        # An ENSv2 name's resolver is the one the ETH registry holds for it.
        if len(labels) == 2 and labels[1] == "eth" and self._v2_status(labels[0]) == _V2_REGISTERED:
            ret = self._eth_call(ENSV2_ETH_REGISTRY, _sel("getResolver(string)") + _word(0x20) + _dyn(labels[0].encode()))
            resolver = _address(ret, 0)
        # Since ENSv2 the Universal Resolver reports the ENSV1Resolver wrapper for every v1 name.
        # For a v1 name, take the resolver ENSIP-10 would use: the nearest one set in the registry
        # on the name or an ancestor, up to the second-level name.
        i = 0
        while int(resolver, 16) == 0 and i < len(labels) - 1:
            resolver = _address(self._eth_call(ENS_REGISTRY, _sel("resolver(bytes32)") + namehash(".".join(labels[i:]))), 0)
            i += 1
        # Not in the v1 registry at all: an ENSv2 name, whose resolver the Universal Resolver finds.
        if int(resolver, 16) == 0:
            resolver = self._find_resolver(name)
        if int(resolver, 16) == 0:
            return False
        try:
            ret = self._eth_call(resolver, _sel("supportsInterface(bytes4)") + bytes.fromhex("9061b923") + bytes(28))
        except RpcError as err:
            if err.is_revert:  # a resolver without ERC-165 reverts: that is a "no", not a failed read
                return False
            raise
        return len(ret) >= 32 and _uint(ret, 0) == 1

