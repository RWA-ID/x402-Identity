"""Offline: a fake chain, no network. The same cases as @x402identity/payee's test/verify.test.mjs."""

import asyncio

from x402identity_payee import (
    ETH_GRACE_PERIOD,
    NAME_WRAPPER,
    PARENT_CANNOT_CONTROL,
    Namespace,
    acheck_expected_payee,
    check_expected_payee,
    coin_type_for,
    to_caip2,
    to_origin,
    verify_payee,
)

NOW = 1_800_000_000
YEAR = 365 * 24 * 3600
DAY = 24 * 3600
PAY = "0x209693Bc6afc0C5328bA36FaF03C514EF312287C"
OTHER = "0x1111111111111111111111111111111111111111"
ORIGIN = "https://weather.example.workers.dev"
BASE_COIN = 2147492101
SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SOL_PAY = "5yASLjtNssGXDv6bR9e71WXKxRymDiUzbgkGPqkQNgRn"
SOL_BYTES = "0x49d1f17f96773e0394b5fc9733a877640702059a92e3add52b832835d6c1d5b1"
DEFAULT_EVM = 2147483648
POLYGON_COIN = 2147483785
_DEFAULT_WRAPPED = {"weather.402api.eth": {"owner": OTHER, "fuses": PARENT_CANNOT_CONTROL, "expiry": NOW + 10 * YEAR}}
_UNSET = object()


def challenge(name="weather.402api.eth", accepts=None):
    accepts = [{"network": "eip155:8453", "payTo": PAY}] if accepts is None else accepts
    return {"accepts": accepts, "extensions": {} if name is None else {"payee-name": {"info": {"name": name}}}}


class FakeReader:
    """A fake chain: ``texts``/``addrs`` keyed by record, ``wrapped`` keyed by node."""

    def __init__(self, texts=None, addrs=None, sl_expiry=NOW + 10 * YEAR, wrapped=_UNSET, fail=None, wrapper=NAME_WRAPPER):
        self.texts = {"org.x402.origins": ORIGIN} if texts is None else texts
        self.addrs = {BASE_COIN: PAY} if addrs is None else addrs
        self.sl_expiry = sl_expiry
        self.wrapped = dict(_DEFAULT_WRAPPED) if wrapped is _UNSET else wrapped
        self.fail = fail
        self.wrapper = wrapper

    def _maybe(self, what, value):
        if self.fail == what:
            raise RuntimeError(f"{what} throttled")
        return value

    def now(self):
        return self._maybe("now", NOW)

    def text(self, _name, key):
        return self._maybe(f"text:{key}", self.texts.get(key))

    def addr(self, _name, coin_type):
        return self._maybe("addr", self.addrs.get(coin_type))

    def registry_owner(self, node):
        return self._maybe("registry", self.wrapper if node in self.wrapped else OTHER)

    def wrapper_data(self, node):
        return self._maybe("wrapper", self.wrapped[node])

    def name_expires(self, _label):
        return self._maybe("expires", self.sl_expiry)

    def extended_resolver(self, _name):
        if self.fail == "extended":
            raise RuntimeError("x")
        return False


class V2Reader(FakeReader):
    def __init__(self, sl, **kw):
        super().__init__(**kw)
        self.sl = sl

    def second_level(self, _label):
        if isinstance(self.sl, Exception):
            raise self.sl
        return self.sl


def test_no_extension_is_none():
    assert verify_payee(challenge(None), ORIGIN, FakeReader()) is None


def test_bound_by_addr_record():
    [v] = verify_payee(challenge(), ORIGIN + "/v1/forecast?x=1", FakeReader())
    assert (v["verdict"], v["reason"], v["matched_by"], v["parent_can_control"], v["accepts_index"]) == (
        True, "payee-bound", "addr", False, 0)


def test_bound_by_payto_case_insensitive():
    texts = {"org.x402.origins": ORIGIN, "org.x402.payto": f"eip155:8453:{OTHER} eip155:8453:{PAY.lower()}"}
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(texts=texts, addrs={}))
    assert v["verdict"] is True and v["matched_by"] == "org.x402.payto"


def test_payto_for_another_network_does_not_count():
    texts = {"org.x402.origins": ORIGIN, "org.x402.payto": f"eip155:1:{PAY}"}
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(texts=texts, addrs={}))
    assert v["verdict"] is False and v["reason"] == "payto-not-listed"
    assert v["detail"] == {"field": "network", "expected": "a payee listed for eip155:8453", "got": "none listed"}


def test_a_listed_payee_excludes_others_on_that_network():
    texts = {"org.x402.origins": ORIGIN, "org.x402.payto": f"eip155:8453:{OTHER}"}
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(texts=texts, addrs={}))
    assert v["reason"] == "payto-not-listed" and v["detail"]["field"] == "payTo"


def test_multi_network_each_accept_has_its_own_verdict():
    ln = "lnbtc:000000000019d6689c085ae165831e93"
    pr = challenge("weather.402api.eth", [{"network": "eip155:8453", "payTo": PAY}, {"network": ln, "payTo": "02" + "ab" * 32}])
    base, lnv = verify_payee(pr, ORIGIN, FakeReader())
    assert base["verdict"] is True
    assert (lnv["verdict"], lnv["reason"], lnv["detail"]["got"], lnv["accepts_index"]) == (False, "payto-not-listed", "none listed", 1)


def test_verdict_is_per_accept():
    pr = challenge("weather.402api.eth", [{"network": "eip155:8453", "payTo": PAY}, {"network": "eip155:8453", "payTo": OTHER}])
    a, b = verify_payee(pr, ORIGIN, FakeReader())
    assert a["verdict"] is True and (b["verdict"], b["reason"], b["accepts_index"]) == (False, "payto-not-listed", 1)


def test_origin_not_listed():
    [v] = verify_payee(challenge(), "https://impostor.example", FakeReader())
    assert (v["verdict"], v["reason"], v["detail"]["expected"]) == (False, "origin-not-listed", "https://impostor.example")


def test_non_normalized_name_is_refused():
    [v] = verify_payee(challenge("Weather.402api.eth"), ORIGIN, FakeReader())
    assert (v["verdict"], v["reason"], v["detail"]["expected"]) == (False, "name-not-normalized", "weather.402api.eth")


def test_non_eth_name_is_unsupported():
    [v] = verify_payee(challenge("weather.example.com"), ORIGIN, FakeReader())
    assert (v["verdict"], v["reason"]) == ("inconclusive", "unsupported-name")


def test_expired_fused_subname_is_expired_though_records_resolve():
    wrapped = {"weather.402api.eth": {"owner": "0x" + "0" * 40, "fuses": 0, "expiry": NOW - 1}}
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(wrapped=wrapped))
    assert (v["verdict"], v["reason"]) == (False, "name-expired")


def test_wrapped_subname_without_fuse_lives_on():
    wrapped = {"weather.402api.eth": {"owner": OTHER, "fuses": 0, "expiry": 0}}
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(wrapped=wrapped))
    assert v["verdict"] is True and v["parent_can_control"] is True


def test_unwrapped_subname_parent_can_control():
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(wrapped={}))
    assert v["verdict"] is True and v["parent_can_control"] is True


def test_grace_then_expired():
    [g] = verify_payee(challenge(), ORIGIN, FakeReader(wrapped={}, sl_expiry=NOW - 1))
    assert (g["verdict"], g["reason"]) == ("inconclusive", "name-in-grace")
    [p] = verify_payee(challenge(), ORIGIN, FakeReader(wrapped={}, sl_expiry=NOW - ETH_GRACE_PERIOD - 1))
    assert p["reason"] == "name-expired"


def test_no_records_is_inconclusive():
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(texts={}, addrs={}))
    assert (v["verdict"], v["reason"]) == ("inconclusive", "no-records")


def test_throttled_read_is_inconclusive_never_a_denial():
    for what in ["text:org.x402.origins", "addr", "expires", "wrapper", "now"]:
        [v] = verify_payee(challenge(), ORIGIN, FakeReader(fail=what))
        assert (v["verdict"], v["reason"]) == ("inconclusive", "resolution-failed"), what


def test_failed_resolver_probe_does_not_sink_the_verdict():
    [v] = verify_payee(challenge(), ORIGIN, FakeReader(fail="extended"))
    assert v["verdict"] is True and v["extended_resolver"] == "unknown"


def test_solana_bound_by_address_record():
    [v] = verify_payee(challenge(accepts=[{"network": SOL, "payTo": SOL_PAY}]), ORIGIN, FakeReader(addrs={501: SOL_BYTES}))
    assert v["verdict"] is True and v["matched_by"] == "addr"


def test_solana_leading_zero_bytes():
    pr = challenge(accepts=[{"network": SOL, "payTo": "112QftUJC9yYkE7xr4ikuFmaHKhLCxkpK5RL1J2QqC2"}])
    [v] = verify_payee(pr, ORIGIN, FakeReader(addrs={501: "0x0000" + "07" * 30}))
    assert v["verdict"] is True


def test_solana_record_of_wrong_length_never_matches():
    [v] = verify_payee(challenge(accepts=[{"network": SOL, "payTo": SOL_PAY}]), ORIGIN, FakeReader(addrs={501: SOL_BYTES[:-2]}))
    assert (v["verdict"], v["reason"]) == (False, "payto-not-listed")


def test_solana_in_payto_list():
    texts = {"org.x402.origins": ORIGIN, "org.x402.payto": f"{SOL}:{SOL_PAY}"}
    [v] = verify_payee(challenge(accepts=[{"network": SOL, "payTo": SOL_PAY}]), ORIGIN, FakeReader(texts=texts, addrs={}))
    assert v["verdict"] is True and v["matched_by"] == "org.x402.payto"


def test_default_evm_address_binds_chains_without_a_record():
    pr = challenge(accepts=[{"network": n, "payTo": PAY} for n in ("eip155:137", "eip155:4663", "eip155:1")])
    vs = verify_payee(pr, ORIGIN, FakeReader(addrs={DEFAULT_EVM: PAY.lower()}))
    assert [(v["verdict"], v["matched_by"]) for v in vs] == [(True, "addr")] * 3


def test_a_chains_own_record_overrides_the_default():
    pr = challenge(accepts=[{"network": "eip155:137", "payTo": PAY}])
    [v] = verify_payee(pr, ORIGIN, FakeReader(addrs={DEFAULT_EVM: PAY, POLYGON_COIN: OTHER}))
    assert (v["verdict"], v["reason"]) == (False, "payto-not-listed")


def test_default_evm_never_binds_non_evm():
    [v] = verify_payee(challenge(accepts=[{"network": SOL, "payTo": SOL_PAY}]), ORIGIN, FakeReader(addrs={DEFAULT_EVM: PAY}))
    assert v["verdict"] is False and v["detail"]["got"] == "none listed"


def test_no_evm_accept_means_default_record_not_read():
    seen = []

    class R(FakeReader):
        def addr(self, name, ct):
            seen.append(ct)
            return super().addr(name, ct)

    verify_payee(challenge(accepts=[{"network": SOL, "payTo": SOL_PAY}]), ORIGIN, R(addrs={501: SOL_BYTES}))
    assert seen == [501]


def test_failed_default_record_read_is_inconclusive():
    class R(FakeReader):
        def addr(self, _name, ct):
            if ct == DEFAULT_EVM:
                raise RuntimeError("throttled")
            return PAY

    [v] = verify_payee(challenge(), ORIGIN, R())
    assert (v["verdict"], v["reason"]) == ("inconclusive", "resolution-failed")


# ENSv2-aware expiry, via the optional second_level() reader method.

def test_ensv2_name_has_its_own_expiry_and_28_day_grace():
    [ok] = verify_payee(challenge("airep.eth"), ORIGIN, V2Reader({"expiry": NOW + YEAR, "grace": 28 * DAY}, sl_expiry=NOW - YEAR))
    assert ok["reason"] == "payee-bound"
    [g] = verify_payee(challenge("airep.eth"), ORIGIN, V2Reader({"expiry": NOW - 10 * DAY, "grace": 28 * DAY}))
    assert (g["verdict"], g["reason"]) == ("inconclusive", "name-in-grace")
    [gone] = verify_payee(challenge("airep.eth"), ORIGIN, V2Reader({"expiry": NOW - 30 * DAY, "grace": 28 * DAY}))
    assert (gone["verdict"], gone["reason"]) == (False, "name-expired")


def test_released_v1_name_is_expired_at_once():
    [v] = verify_payee(challenge("kafd.eth"), ORIGIN, V2Reader({"expiry": NOW - 74 * DAY, "grace": 0}))
    assert (v["verdict"], v["reason"]) == (False, "name-expired")


def test_never_registered_name_says_so():
    [v] = verify_payee(challenge("weathr.402api.eth"), ORIGIN, V2Reader({"expiry": 0, "grace": 0}, wrapped={}))
    assert (v["verdict"], v["reason"]) == (False, "name-expired")
    assert v["detail"] == {"field": "402api.eth", "expected": "registered", "got": "not registered"}
    [lapsed] = verify_payee(challenge("kafd.eth"), ORIGIN, V2Reader({"expiry": NOW - 74 * DAY, "grace": 0}))
    assert "detail" not in lapsed


def test_reader_without_second_level_keeps_v1_grace():
    [v] = verify_payee(challenge("weather.eth"), ORIGIN, FakeReader(sl_expiry=NOW - 30 * DAY, wrapped={}))
    assert v["reason"] == "name-in-grace"


def test_failed_second_level_read_is_inconclusive():
    [v] = verify_payee(challenge("airep.eth"), ORIGIN, V2Reader(RuntimeError("throttled")))
    assert (v["verdict"], v["reason"]) == ("inconclusive", "resolution-failed")


# Namespace option (another ENSv1-shaped root, e.g. .asi).

ASI_WRAPPER = "0xDbD333d657a56fA884Df3661B14460C8d9165b5E"
ASI = Namespace(tld="asi", name_wrapper=ASI_WRAPPER, grace_period=90 * DAY)


def asi_reader(**kw):
    kw.setdefault("wrapped", {"weather.agent.asi": {"owner": OTHER, "fuses": PARENT_CANNOT_CONTROL, "expiry": NOW + 10 * YEAR}})
    kw.setdefault("wrapper", ASI_WRAPPER)
    return FakeReader(**kw)


def test_namespace_eth_name_unsupported_under_asi():
    [v] = verify_payee(challenge(), ORIGIN, asi_reader(), namespace=ASI)
    assert (v["verdict"], v["reason"]) == ("inconclusive", "unsupported-name")


def test_namespace_default_is_eth():
    [v] = verify_payee(challenge("weather.agent.asi"), ORIGIN, asi_reader())
    assert v["reason"] == "unsupported-name"


def test_namespace_asi_subname_bound():
    [v] = verify_payee(challenge("weather.agent.asi"), ORIGIN, asi_reader(), namespace=ASI)
    assert v["verdict"] is True and v["parent_can_control"] is False


def test_namespace_ens_wrapper_is_not_wrapped_under_asi():
    [v] = verify_payee(challenge("weather.agent.asi"), ORIGIN, asi_reader(wrapper=NAME_WRAPPER), namespace=ASI)
    assert v["parent_can_control"] is True


def test_namespace_grace_period():
    short = Namespace(tld="asi", name_wrapper=ASI_WRAPPER, grace_period=10)
    [v] = verify_payee(challenge("agent.asi"), ORIGIN, asi_reader(sl_expiry=NOW - 20), namespace=short)
    assert v["reason"] == "name-expired"
    [g] = verify_payee(challenge("agent.asi"), ORIGIN, asi_reader(sl_expiry=NOW - 5), namespace=short)
    assert g["reason"] == "name-in-grace"


# Python-side helpers.

def test_buyer_configured_payee_and_v1_network():
    assert check_expected_payee("weather.402api.eth", ORIGIN + "/x", "base", PAY, FakeReader())["verdict"] is True
    assert check_expected_payee("weather.402api.eth", ORIGIN, "base", OTHER, FakeReader())["reason"] == "payto-not-listed"


def test_v1_network_in_a_challenge_is_mapped():
    [v] = verify_payee(challenge(accepts=[{"network": "base", "payTo": PAY}]), ORIGIN, FakeReader())
    assert v["verdict"] is True


def test_async_wrapper():
    v = asyncio.run(acheck_expected_payee("weather.402api.eth", ORIGIN, "eip155:8453", PAY, FakeReader()))
    assert v["verdict"] is True


def test_helpers():
    assert to_caip2("base-sepolia") == "eip155:84532" and to_caip2("eip155:10") == "eip155:10"
    assert coin_type_for("eip155:1") == 60 and coin_type_for("eip155:8453") == BASE_COIN
    assert coin_type_for("eip155:84532") == 0x80000000 | 84532 and coin_type_for("bitcoin") is None
    assert to_origin("https://Example.COM:443/a?b") == "https://example.com"
    assert to_origin("http://x.example:8080/") == "http://x.example:8080"
    assert to_origin("ftp://x.example") is None and to_origin("not a url") is None
