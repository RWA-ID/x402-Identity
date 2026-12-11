# x402identity-payee (Python)

Check an x402 payee against its ENS name before paying. The name's records on Ethereum mainnet
list the origins the payee serves from (`org.x402.origins`) and where it gets paid (its address
records, or `org.x402.payto`). A payment goes ahead only if both match.

This is the Python twin of [`@x402identity/payee`](https://www.npmjs.com/package/@x402identity/payee),
the reference verifier for the x402 [`payee-name` extension](https://github.com/RWA-ID/x402-Identity/blob/main/specs/extensions/payee-name.md).
Its verdicts are identical: same steps, reason codes and fields, checked field by field against
the TypeScript package on live mainnet.

- Names ending in `.eth`, including subnames and ENSv2 names. Names that resolve offchain
  (CCIP-Read, EIP-3668, such as `*.base.eth`) are followed through their gateways, the way viem
  does.
- Depends on `pycryptodome` (keccak) and `ens-normalize` (ENSIP-15). Chain reads use plain
  JSON-RPC from the standard library.
- Read-only `eth_call`s to Ethereum mainnet. No keys and no account.
- Python 3.9+.

```bash
pip install x402identity-payee
```

## Two ways to use it

**The buyer names the payee** (works with x402 v1 and v2). The seller declares nothing; the
buyer's config says who it means to pay, and the name's records decide whether this `payTo` is
that payee:

```python
from x402identity_payee import check_expected_payee

v = check_expected_payee(
    "acme.eth",                          # the payee, from the buyer's own config
    "https://api.acme.com/v1/data",      # the URL the client is calling (never resource.url)
    "base",                              # v1 network name or CAIP-2 ("eip155:8453")
    requirement["payTo"],                # the payTo about to be signed
    "https://ethereum-rpc.publicnode.com",
)
if v["verdict"] is not True:
    raise PermissionError(f"refusing to pay: {v['reason']}")
```

When the payee rotates its wallet, it updates its own record. Buyers' configs don't change.

**The seller declares its name** in the 402's `payee-name` extension (x402 v2, proposed in
[x402-foundation/x402#3755](https://github.com/x402-foundation/x402/issues/3755)):

```python
from x402identity_payee import verify_payee

verdicts = verify_payee(payment_required, request_url, rpc_url)
# None: the 402 declares no name. Otherwise one verdict per entry in `accepts`.
```

`acheck_expected_payee` and `averify_payee` are the async versions.

## Verdicts

`verdict` is `True`, `False` or `"inconclusive"`. Pay only on `True`.

| `reason` | `verdict` | Meaning |
|---|---|---|
| `payee-bound` | `True` | Origin listed and `payTo` matched (`matched_by`: `addr` or `org.x402.payto`) |
| `origin-not-listed` | `False` | The name doesn't list the origin you called |
| `payto-not-listed` | `False` | The name doesn't list this `payTo` for this network |
| `name-not-normalized` | `False` | Not in ENSIP-15 normal form (lookalikes are refused, never normalized) |
| `name-expired` | `False` | Expired past its grace period, or never registered (`detail` says which) |
| `name-in-grace` | `"inconclusive"` | Expired, still in its grace period |
| `no-records` | `"inconclusive"` | The name lists no origins and no payees |
| `resolution-failed` | `"inconclusive"` | A read failed (RPC or gateway). Never counted as a denial |
| `unsupported-name` | `"inconclusive"` | Not a name in this namespace |

Every verdict also carries `name`, `expires_at`, `parent_can_control` (whether a parent name's
owner can still rewrite these records), `extended_resolver` and `checked_at`.

## What the name holds

| Record | Example |
|---|---|
| `org.x402.origins` (text) | `https://api.acme.com https://acme.example` |
| address record for the network | `addr(60)` for Ethereum, ENSIP-11 coin types for other EVM chains, ENSIP-19's default EVM address for any EVM chain without its own |
| `org.x402.payto` (text, optional) | `eip155:8453:0xabc… eip155:1:0xdef…` |

## Gateways and network access

Only names whose resolver uses CCIP-Read cause HTTP requests beyond the RPC: to the gateway URLs
the resolver names, as EIP-3668 requires. Only `http` and `https` URLs are fetched, responses are
capped at 1 MB, and a lookup may take at most 4 round trips. To refuse offchain names entirely:

```python
from x402identity_payee import EnsReader, check_expected_payee

reader = EnsReader("https://ethereum-rpc.publicnode.com", ccip_read=False)
v = check_expected_payee("acme.eth", url, "base", pay_to, reader)
```

A gateway that fails gives `resolution-failed`, never `origin-not-listed`.

## Other namespaces

The verifier works for any ENSv1-shaped root. Pass a `Namespace` and a reader for that root's
contracts. For `.asi` names, use [`asi-names-payee`](https://pypi.org/project/asi-names-payee/),
which does exactly that.

## Tests

```bash
pip install -e ".[test]"
pytest              # offline: the TypeScript test cases, plus ABI bytes checked against viem
pytest -m live      # reads Ethereum mainnet, a CCIP-Read gateway and a live seller
```

## License

MIT
