"""The payee-name check: a port of @x402identity/payee's verifyPayee.

Same steps, reasons and verdict fields as the TypeScript package, so a verdict means the same
thing in both languages. The namespace defaults to ENS's .eth; another ENSv1-shaped root (such as
.asi) passes its own. The reader is any object with the methods of `Reader` below.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union
from urllib.parse import urlsplit

from ens_normalize import ens_normalize

from .reader import NAME_WRAPPER

try:  # Protocol is typing-only; keep 3.9 happy without typing_extensions
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore

EXTENSION_KEY = "payee-name"
ORIGINS_KEY = "org.x402.origins"
PAYTO_KEY = "org.x402.payto"

#: NameWrapper fuse: the parent can no longer replace or rewrite this name.
PARENT_CANNOT_CONTROL = 0x10000
#: CAIP-2 id of Solana mainnet.
SOLANA_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
#: SLIP-44 coin type of Solana (ENSIP-9). Its address record holds the 32-byte public key.
SOLANA_COIN_TYPE = 501
#: ENSIP-19 default EVM coin type: the address for every EVM chain without its own record.
DEFAULT_EVM_COIN_TYPE = 0x80000000

#: Seconds an expired ENSv1 .eth second-level name keeps resolving.
ETH_GRACE_PERIOD = 90 * 24 * 60 * 60


@dataclass(frozen=True)
class Namespace:
    """The naming root a verifier trusts.

    ``tld`` is the top-level label the declared name must end in. ``name_wrapper`` is the root's
    NameWrapper: a subname whose registry owner is this is read as wrapped. ``grace_period`` is how
    long a second-level name keeps resolving after it expires, used when the reader has no
    ``second_level``. The reader must read that root's contracts.
    """

    tld: str
    name_wrapper: str
    grace_period: int


ETH_NAMESPACE = Namespace(tld="eth", name_wrapper=NAME_WRAPPER, grace_period=ETH_GRACE_PERIOD)

Verdict = Dict[str, Any]


class Reader(Protocol):
    """Chain reads the check needs. Return None for an unset record; raise on a failed read."""

    def now(self) -> int: ...
    def text(self, name: str, key: str) -> Optional[str]: ...
    def addr(self, name: str, coin_type: int) -> Optional[str]: ...
    def registry_owner(self, name: str) -> str: ...
    def wrapper_data(self, name: str) -> Mapping[str, int]: ...  # {"owner", "fuses", "expiry"}
    def name_expires(self, label: str) -> int: ...
    def extended_resolver(self, name: str) -> Union[bool, str]: ...
    # Optional, ENSv2-aware: {"expiry", "grace"} of a second-level name. A reader without it
    # falls back to name_expires and the namespace's grace period.
    # def second_level(self, label: str) -> Mapping[str, int]: ...


class ReadFailed(Exception):
    """A chain read that failed, kept apart from an unset record."""


def _read(fn, *args):
    try:
        return fn(*args)
    except Exception as err:  # noqa: BLE001 - every failure becomes "resolution-failed"
        raise ReadFailed(str(err) or type(err).__name__) from err


def _iso(seconds: int) -> str:
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except (OverflowError, OSError, ValueError):
        return str(seconds)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def declared_name(pr: Mapping[str, Any]) -> Optional[str]:
    """The declared name, or None when the challenge does not carry the extension."""
    ext = (pr.get("extensions") or {}).get(EXTENSION_KEY)
    info = ext.get("info") if isinstance(ext, Mapping) else None
    name = info.get("name") if isinstance(info, Mapping) else None
    return name if isinstance(name, str) else None


def to_origin(value: str) -> Optional[str]:
    """RFC 6454 ASCII origin, or None when the string is not an absolute http(s) URL."""
    try:
        u = urlsplit(value)
        if u.scheme.lower() not in ("http", "https") or not u.hostname:
            return None
        scheme = u.scheme.lower()
        host = u.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        port = u.port
        default = 443 if scheme == "https" else 80
        return f"{scheme}://{host}" + (f":{port}" if port is not None and port != default else "")
    except (ValueError, UnicodeError):
        return None


def coin_type_for(network: str) -> Optional[int]:
    """ENS coin type for a CAIP-2 network, or None when the draft defines none (ENSIP-11)."""
    if network == SOLANA_MAINNET:
        return SOLANA_COIN_TYPE
    m = re.fullmatch(r"eip155:(\d+)", network)
    if not m:
        return None
    chain_id = int(m.group(1))
    return 60 if chain_id == 1 else (DEFAULT_EVM_COIN_TYPE | chain_id)


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _base58(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    for x in b:
        if x != 0:
            break
        out = "1" + out
    return out


_HEX = re.compile(r"0x[0-9a-fA-F]*")


def _record_account(network: str, value: str) -> Optional[str]:
    """An address record's value in the form payTo takes on `network`, or None."""
    if network == SOLANA_MAINNET:
        if not _HEX.fullmatch(value) or len(value) % 2:
            return None
        b = bytes.fromhex(value[2:])
        return _base58(b) if len(b) == 32 else None
    return value


_EVM = re.compile(r"0x[0-9a-fA-F]{40}")


def _same_account(network: str, a: str, b: str) -> bool:
    if network.startswith("eip155:"):
        return bool(_EVM.fullmatch(a) and _EVM.fullmatch(b)) and a.lower() == b.lower()
    return a == b


def _split_list(value: Optional[str]) -> List[str]:
    return value.split() if value else []


def verify_payee(
    pr: Mapping[str, Any],
    origin: str,
    reader: Reader,
    *,
    namespace: Namespace = ETH_NAMESPACE,
) -> Optional[List[Verdict]]:
    """Verify a 402 challenge's `payee-name` declaration.

    :param pr: the decoded PaymentRequired (``accepts`` with ``network`` and ``payTo``, ``extensions``)
    :param origin: the origin the client actually contacted, from its own request.
        Never ``resource.url``: the server writes that.
    :returns: one verdict per entry in ``accepts``, or None when the challenge does not declare
        ``payee-name``.
    """
    declared = declared_name(pr)
    if declared is None:
        return None
    accepts: Sequence[Mapping[str, Any]] = pr.get("accepts") or []
    checked_at = _now_iso()

    def every(v: Verdict) -> List[Verdict]:
        return [{**v, "accepts_index": i, "checked_at": checked_at} for i in range(len(accepts))]

    # 1. Name. A lookalike is the main impersonation vector, so a declared name that
    # normalization would change is refused, never quietly normalized.
    try:
        normalized: Optional[str] = ens_normalize(declared)
    except Exception:  # noqa: BLE001 - DisallowedSequence and friends
        normalized = None
    if normalized != declared:
        return every({
            "verdict": False,
            "reason": "name-not-normalized",
            "name": declared,
            "detail": {"field": "info.name", "expected": normalized or "(not normalizable)", "got": declared},
        })
    name = declared
    labels = name.split(".")
    if len(labels) < 2 or labels[-1] != namespace.tld:
        return every({"verdict": "inconclusive", "reason": "unsupported-name", "name": name})

    contacted = to_origin(origin)
    if not contacted:
        raise TypeError(f"origin must be an absolute http(s) URL or origin, got {origin}")

    networks = list(dict.fromkeys(str(a.get("network")) for a in accepts))
    try:
        r = _resolve_all(reader, name, labels, networks, namespace)
    except ReadFailed as err:
        return every({
            "verdict": "inconclusive",
            "reason": "resolution-failed",
            "name": name,
            "detail": {"field": "resolution", "expected": "answer", "got": str(err)},
        })

    common = {
        "name": name,
        "expires_at": _iso(r["at"]),
        "parent_can_control": r["parent_can_control"],
        "extended_resolver": r["extended_resolver"],
    }

    # 3. Expiry. An expired name still resolves and still passes the record checks below,
    # so it is judged first, on chain time.
    if r["now"] >= r["at"] + r["grace"]:
        v: Verdict = {"verdict": False, "reason": "name-expired", **common}
        if not r["registered"]:
            v["detail"] = {"field": r["second_level"], "expected": "registered", "got": "not registered"}
        return every(v)
    if r["now"] >= r["at"]:
        return every({"verdict": "inconclusive", "reason": "name-in-grace", **common})

    if not r["origins"] and not r["payto"] and not any(r["addrs"].values()):
        return every({"verdict": "inconclusive", "reason": "no-records", **common})

    # 4. Origin. Without this anyone could declare a well-known name.
    listed = [o for o in (to_origin(x) for x in r["origins"]) if o]
    if contacted not in listed:
        return every({
            "verdict": False,
            "reason": "origin-not-listed",
            **common,
            "detail": {"field": ORIGINS_KEY, "expected": contacted, "got": " ".join(listed) or "(empty)"},
        })

    # 5. Payee, per accept.
    out: List[Verdict] = []
    for i, accept in enumerate(accepts):
        network, pay_to = str(accept.get("network")), str(accept.get("payTo"))
        record = r["addrs"].get(network)
        primary = _record_account(network, record) if record else None
        base = {"accepts_index": i, **common, "checked_at": checked_at}
        if primary and _same_account(network, primary, pay_to):
            out.append({"verdict": True, "reason": "payee-bound", "matched_by": "addr", **base})
            continue

        def entries_for(net: str):
            for entry in r["payto"]:
                cut = entry.rfind(":")
                if cut > 0 and entry[:cut] == net:
                    yield entry[cut + 1:]

        if any(_same_account(network, acct, pay_to) for acct in entries_for(network)):
            out.append({"verdict": True, "reason": "payee-bound", "matched_by": PAYTO_KEY, **base})
            continue
        # A name that lists no payee at all for this network has said nothing about it.
        lists_network = bool(record) or any(True for _ in entries_for(network))
        out.append({
            "verdict": False,
            "reason": "payto-not-listed",
            **base,
            "detail": {"field": "payTo", "expected": f"listed for {network}", "got": pay_to}
            if lists_network
            else {"field": "network", "expected": f"a payee listed for {network}", "got": "none listed"},
        })
    return out


def _resolve_all(reader: Reader, name: str, labels: List[str], networks: List[str], ns: Namespace):
    # Ancestors from the name itself up to the second-level name.
    path = [".".join(labels[i:]) for i in range(len(labels) - 1)]
    second_level = path[-1]
    subnames = path[:-1]
    any_evm = any(n.startswith("eip155:") for n in networks)

    def addr_for(network: str):
        ct = coin_type_for(network)
        return network, (None if ct is None else _read(reader.addr, name, ct))

    def subname(node: str):
        owner = _read(reader.registry_owner, node)
        wrapped = owner.lower() == ns.name_wrapper.lower()
        return {"wrapped": wrapped, "data": _read(reader.wrapper_data, node) if wrapped else None}

    def extended():
        try:  # informational only: a failed probe must not sink the verdict
            return reader.extended_resolver(name)
        except Exception:  # noqa: BLE001
            return "unknown"

    with ThreadPoolExecutor(max_workers=8) as pool:
        f_now = pool.submit(_read, reader.now)
        f_origins = pool.submit(_read, reader.text, name, ORIGINS_KEY)
        f_payto = pool.submit(_read, reader.text, name, PAYTO_KEY)
        f_addrs = [pool.submit(addr_for, n) for n in networks]
        f_default = pool.submit(_read, reader.addr, name, DEFAULT_EVM_COIN_TYPE) if any_evm else None
        second = getattr(reader, "second_level", None)
        f_expiry = (
            pool.submit(_read, second, labels[-2])
            if second
            else pool.submit(lambda: {"expiry": _read(reader.name_expires, labels[-2]), "grace": ns.grace_period})
        )
        f_subs = [pool.submit(subname, s) for s in subnames]
        f_ext = pool.submit(extended)
        now = int(f_now.result())
        origins_raw, payto_raw = f_origins.result(), f_payto.result()
        addr_entries = [f.result() for f in f_addrs]
        default_evm = f_default.result() if f_default else None
        sl = f_expiry.result()
        sl_expiry, sl_grace = int(sl["expiry"]), int(sl["grace"])
        sub_data = [f.result() for f in f_subs]
        extended_resolver = f_ext.result()

    # Effective expiry: the earliest along the path. A wrapped subname's own expiry only
    # ends it when PARENT_CANNOT_CONTROL was burned; NameWrapper then zeroes the owner once
    # it passes. getData zeroes fuses after expiry, so a passed expiry shows as a zero owner.
    at, grace = sl_expiry, sl_grace
    for s in sub_data:
        d = s["data"]
        if not d:
            continue
        if int(d["expiry"]) > now:
            ends = (int(d["fuses"]) & PARENT_CANNOT_CONTROL) != 0
        else:
            ends = int(str(d["owner"]), 16) == 0
        if ends and int(d["expiry"]) < at + grace:
            at, grace = int(d["expiry"]), 0

    # Each subname level is safe from its parent only when wrapped with PARENT_CANNOT_CONTROL
    # burned; every level must hold.
    parent_can_control = any(not s["data"] or (int(s["data"]["fuses"]) & PARENT_CANNOT_CONTROL) == 0 for s in sub_data)

    return {
        "now": now,
        "origins": _split_list(origins_raw),
        "payto": _split_list(payto_raw),
        # ENSIP-19: an EVM chain with no address of its own takes the default address.
        "addrs": {n: (v if v is not None else (default_evm if n.startswith("eip155:") else None)) for n, v in addr_entries},
        "at": at,
        "grace": grace,
        "second_level": second_level,
        "registered": sl_expiry != 0,
        "parent_can_control": parent_can_control,
        "extended_resolver": extended_resolver,
    }
