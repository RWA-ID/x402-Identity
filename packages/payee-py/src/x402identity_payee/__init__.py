"""Verify x402 payees by their ENS name: the Python twin of ``@x402identity/payee``.

Two ways in:

* ``verify_payee(payment_required, origin, source)``: the seller's 402 declares its name in the
  ``payee-name`` extension (x402 v2). Same verdicts as ``@x402identity/payee`` in TypeScript.
* ``check_expected_payee(name, url, network, pay_to, source)``: the buyer's own config names the
  payee, so it works with x402 v1 too. The seller declares nothing; the name's records decide.

``source`` is an Ethereum mainnet JSON-RPC URL or a Reader. Only read-only calls are made, plus
CCIP-Read gateway requests for names that resolve offchain. Names end in ``.eth`` by default;
pass ``namespace=`` for another ENSv1-shaped root.
"""

from __future__ import annotations

import asyncio
from typing import Any, List, Mapping, Optional, Union

from .reader import (
    BASE_REGISTRAR,
    ENS_REGISTRY,
    ENS_UNIVERSAL_RESOLVER,
    ENSV2_ETH_REGISTRY,
    NAME_WRAPPER,
    EnsReader,
)
from .verify import (
    DEFAULT_EVM_COIN_TYPE,
    ETH_GRACE_PERIOD,
    ETH_NAMESPACE,
    EXTENSION_KEY,
    ORIGINS_KEY,
    PARENT_CANNOT_CONTROL,
    PAYTO_KEY,
    SOLANA_MAINNET,
    Namespace,
    Reader,
    Verdict,
    coin_type_for,
    declared_name,
    to_origin,
)
from .verify import verify_payee as _verify_payee

__version__ = "0.1.0"

Source = Union[str, Reader]

#: x402 v1 network names -> CAIP-2 (v2 already uses CAIP-2 and passes through unchanged).
V1_NETWORKS = {
    "ethereum": "eip155:1",
    "sepolia": "eip155:11155111",
    "base": "eip155:8453",
    "base-sepolia": "eip155:84532",
    "optimism": "eip155:10",
    "arbitrum": "eip155:42161",
    "polygon": "eip155:137",
    "polygon-amoy": "eip155:80002",
    "avalanche": "eip155:43114",
    "avalanche-fuji": "eip155:43113",
    "sei": "eip155:1329",
    "sei-testnet": "eip155:1328",
    "iotex": "eip155:4689",
    "solana": SOLANA_MAINNET,
}


def to_caip2(network: str) -> str:
    """A v1 network name ("base") as its CAIP-2 id ("eip155:8453"); CAIP-2 ids pass through."""
    return V1_NETWORKS.get(network, network)


def _reader(source: Source) -> Reader:
    return EnsReader(source) if isinstance(source, str) else source


def verify_payee(
    payment_required: Mapping[str, Any],
    origin: str,
    source: Source,
    *,
    namespace: Namespace = ETH_NAMESPACE,
) -> Optional[List[Verdict]]:
    """Verify a 402 challenge's ``payee-name`` declaration.

    :param payment_required: the decoded 402 (``accepts`` with ``network``/``payTo``, ``extensions``).
        v1 network names ("base") are read as their CAIP-2 ids.
    :param origin: the origin the client actually contacted, from its own request URL.
        Never ``resource.url``: the server writes that.
    :param source: a mainnet JSON-RPC URL, or a Reader.
    :returns: one verdict per entry in ``accepts``, or None when the 402 declares no name.
        ``verdict`` is True, False or "inconclusive"; pay only on True.
    """
    pr = dict(payment_required)
    pr["accepts"] = [{**a, "network": to_caip2(str(a.get("network")))} for a in pr.get("accepts") or []]
    return _verify_payee(pr, origin, _reader(source), namespace=namespace)


def check_expected_payee(
    name: str,
    url: str,
    network: str,
    pay_to: str,
    source: Source,
    *,
    namespace: Namespace = ETH_NAMESPACE,
) -> Verdict:
    """Check one payment against a payee name the buyer configured.

    Pays only if ``name``'s records list the origin of ``url`` (``org.x402.origins``) and
    ``pay_to`` for ``network`` (its address record, or ``org.x402.payto``). ``verdict`` is True,
    False or "inconclusive"; anything but True means do not pay.
    """
    pr = {
        "accepts": [{"network": to_caip2(network), "payTo": pay_to}],
        "extensions": {EXTENSION_KEY: {"info": {"name": name}}},
    }
    return _verify_payee(pr, url, _reader(source), namespace=namespace)[0]


async def averify_payee(
    payment_required: Mapping[str, Any], origin: str, source: Source, *, namespace: Namespace = ETH_NAMESPACE
) -> Optional[List[Verdict]]:
    """``verify_payee`` for async callers (runs the blocking reads in a thread)."""
    return await asyncio.to_thread(verify_payee, payment_required, origin, source, namespace=namespace)


async def acheck_expected_payee(
    name: str, url: str, network: str, pay_to: str, source: Source, *, namespace: Namespace = ETH_NAMESPACE
) -> Verdict:
    """``check_expected_payee`` for async callers."""
    return await asyncio.to_thread(check_expected_payee, name, url, network, pay_to, source, namespace=namespace)


__all__ = [
    "EnsReader",
    "Reader",
    "Verdict",
    "Namespace",
    "ETH_NAMESPACE",
    "verify_payee",
    "averify_payee",
    "check_expected_payee",
    "acheck_expected_payee",
    "to_caip2",
    "to_origin",
    "coin_type_for",
    "declared_name",
    "V1_NETWORKS",
    "EXTENSION_KEY",
    "ORIGINS_KEY",
    "PAYTO_KEY",
    "PARENT_CANNOT_CONTROL",
    "DEFAULT_EVM_COIN_TYPE",
    "SOLANA_MAINNET",
    "ETH_GRACE_PERIOD",
    "ENS_REGISTRY",
    "NAME_WRAPPER",
    "BASE_REGISTRAR",
    "ENSV2_ETH_REGISTRY",
    "ENS_UNIVERSAL_RESOLVER",
]
