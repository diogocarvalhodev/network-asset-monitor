import asyncio
from ipaddress import ip_address, ip_network

import pytest

from app.checks.policy import CheckKind, TargetPolicy, TargetRejected
from app.checks.result import CheckError

# Well-known public resolvers, used only as text: no test connects to them.
PUBLIC_V4 = "8.8.8.8"
PUBLIC_V6 = "2001:4860:4860::8888"
ORACLE_METADATA_V6 = "fd00:c1::a9fe:a9fe"

ALL_PRIVATE = tuple(
    ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
PRIVATE = ["10.0.0.1", "172.16.0.1", "192.168.0.1", "fd12:3456:789a::1"]
NEVER_ALLOWED = [
    "127.0.0.1",
    "127.8.8.8",
    "::1",
    "0.0.0.0",
    "::",
    "169.254.169.254",
    "169.254.170.2",
    "fe80::1",
    "fe80::1%1",
    "fe80::a9fe:a9fe",
    "168.63.129.16",
    "100.100.100.200",
    "192.0.0.192",
    "fd00:ec2::254",
    "fd20:ce::254",
    "fd00:42::42",
    ORACLE_METADATA_V6,
    "::ffff:127.0.0.1",
    "::ffff:10.0.0.1",
    f"::ffff:{PUBLIC_V4}",
    "::127.0.0.1",
    "64:ff9b::7f00:1",
    "64:ff9b::808:808",
    "64:ff9b:1::1",
    "2002:7f00:1::1",
    "2001:0:7f00:1::1",
    "192.88.99.1",
    "100.64.0.1",
    "192.0.2.1",
    "198.18.0.1",
    "198.51.100.1",
    "203.0.113.1",
    "224.0.0.1",
    "239.1.1.1",
    "240.0.0.1",
    "255.255.255.255",
    "2001:db8::1",
    "3fff::1",
    "fec0::1",
    "ff02::1",
    "ff0e::1",
]


def resolve(policy: TargetPolicy, target: str = "asset.example") -> list[str]:
    async def run() -> list[str]:
        return [str(ip) for ip in await policy.resolve(policy.parse(CheckKind.PING, target))]

    return asyncio.run(run())


def policy_answering(*answers: str, allowed: tuple = ()) -> TargetPolicy:
    async def resolver(host: str) -> list[str]:
        assert host == "asset.example"
        return list(answers)

    return TargetPolicy(allowed, resolver)


def rejection(policy: TargetPolicy, target: str = "asset.example") -> CheckError:
    with pytest.raises(TargetRejected) as caught:
        resolve(policy, target)
    return caught.value.code


@pytest.mark.parametrize("address", PRIVATE + NEVER_ALLOWED)
def test_default_policy_refuses_non_public_answers(address: str) -> None:
    assert rejection(policy_answering(address)) is CheckError.BLOCKED_ADDRESS


@pytest.mark.parametrize("address", NEVER_ALLOWED)
def test_allowed_private_networks_never_release_the_rest(address: str) -> None:
    policy = policy_answering(address, allowed=ALL_PRIVATE)

    assert rejection(policy) is CheckError.BLOCKED_ADDRESS


def test_only_the_allowed_private_network_is_released() -> None:
    allowed = (ip_network("10.20.0.0/24"),)

    assert resolve(policy_answering("10.20.0.5", allowed=allowed)) == ["10.20.0.5"]
    assert rejection(policy_answering("10.20.1.5", allowed=allowed)) is CheckError.BLOCKED_ADDRESS


@pytest.mark.parametrize("address", PRIVATE)
def test_private_literal_follows_the_allowed_networks(address: str) -> None:
    assert rejection(TargetPolicy(), address) is CheckError.BLOCKED_ADDRESS
    assert resolve(TargetPolicy(ALL_PRIVATE), address) == [address]


def test_public_answers_are_returned_once_and_in_order() -> None:
    policy = policy_answering(PUBLIC_V6, PUBLIC_V4, PUBLIC_V6)

    assert resolve(policy) == [PUBLIC_V6, PUBLIC_V4]


@pytest.mark.parametrize("bad", ["10.0.0.1", "169.254.169.254", "::1"])
@pytest.mark.parametrize("position", [0, 1, 2])
def test_one_bad_address_refuses_the_whole_target(bad: str, position: int) -> None:
    answers = [PUBLIC_V4, PUBLIC_V6]
    answers.insert(position, bad)

    assert rejection(policy_answering(*answers)) is CheckError.BLOCKED_ADDRESS


def test_metadata_inside_an_allowed_network_is_refused_as_literal_and_in_mixed_answers() -> None:
    mixed = policy_answering("fd12:3456:789a::1", ORACLE_METADATA_V6, allowed=ALL_PRIVATE)

    assert rejection(mixed) is CheckError.BLOCKED_ADDRESS
    for policy in (TargetPolicy(), TargetPolicy(ALL_PRIVATE)):
        assert rejection(policy, ORACLE_METADATA_V6) is CheckError.BLOCKED_ADDRESS


@pytest.mark.parametrize("answers", [(), ("not-an-address",)])
def test_unusable_dns_answer(answers: tuple[str, ...]) -> None:
    assert rejection(policy_answering(*answers)) is CheckError.DNS_ERROR


def test_dns_failure_does_not_leak_the_name() -> None:
    async def resolver(host: str) -> list[str]:
        raise OSError(f"cannot resolve {host}")

    with pytest.raises(TargetRejected) as caught:
        resolve(TargetPolicy(resolver=resolver))
    assert str(caught.value) == "dns_error"


@pytest.mark.parametrize(
    ("kind", "target", "host", "port"),
    [
        ("http", "http://asset.example", "asset.example", None),
        ("http", "HTTPS://Asset.Example:8443/health?full=1", "asset.example", None),
        ("http", "http://asset.example/@user?at=@#@", "asset.example", None),
        ("http", f"http://[{PUBLIC_V6}]:8080/", ip_address(PUBLIC_V6), None),
        ("tcp", "asset.example:443", "asset.example", 443),
        ("tcp", f"{PUBLIC_V4}:65535", ip_address(PUBLIC_V4), 65535),
        ("tcp", f"[{PUBLIC_V6}]:22", ip_address(PUBLIC_V6), 22),
        ("ping", "fake_service", "fake_service", None),
        ("ping", PUBLIC_V6, ip_address(PUBLIC_V6), None),
    ],
)
def test_valid_targets(kind: str, target: str, host: object, port: int | None) -> None:
    parsed = TargetPolicy().parse(CheckKind(kind), target)

    assert parsed.host == host
    assert parsed.port == port
    assert (parsed.url is not None) == (kind == "http")


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("http", ""),
        ("http", "asset.example"),
        ("http", "//asset.example"),
        ("http", "http://"),
        ("http", "http:///path"),
        ("http", "ftp://asset.example"),
        ("http", "file:///etc/passwd"),
        ("http", "gopher://asset.example"),
        ("http", "http://user@asset.example"),
        ("http", "http://user:secret@asset.example"),
        ("http", "http://:secret@asset.example"),
        ("http", "http://@asset.example"),
        ("http", "http://:@asset.example/health"),
        ("http", "https://@asset.example?full=1"),
        ("http", "http://asset.example:0"),
        ("http", "http://asset.example:65536"),
        ("http", "http://asset.example:port"),
        ("http", "http://asset.example\r\nX-Injected: 1"),
        ("http", "http://asset .example"),
        ("http", "http://2130706433"),
        ("http", "http://0x7f000001"),
        ("http", "http://127.1"),
        ("http", "http://0177.0.0.1"),
        ("tcp", "asset.example"),
        ("tcp", "asset.example:"),
        ("tcp", ":80"),
        ("tcp", "asset.example:0"),
        ("tcp", "asset.example:65536"),
        ("tcp", "asset.example:80:80"),
        ("tcp", "asset.example:٨٠"),
        ("tcp", f"{PUBLIC_V6}:80"),
        ("tcp", f"[{PUBLIC_V4}]:80"),
        ("tcp", "[asset.example]:80"),
        ("tcp", "user@asset.example:80"),
        ("tcp", "http://asset.example:80"),
        ("ping", ""),
        ("ping", "-f"),
        ("ping", "asset.example -f"),
        ("ping", "asset.example\n"),
        ("ping", "asset.example;id"),
        ("ping", "asset..example"),
        ("ping", "a" * 64),
        ("ping", ".".join(["a" * 60] * 5)),
        ("ping", "127.1"),
        ("ping", "fe80::1%eth0"),
        ("ping", f"{PUBLIC_V6}%-f"),
    ],
)
def test_malformed_targets(kind: str, target: str) -> None:
    with pytest.raises(TargetRejected) as caught:
        TargetPolicy().parse(CheckKind(kind), target)
    assert caught.value.code is CheckError.INVALID_TARGET


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("http", "http://127.0.0.1/"),
        ("http", "http://[::ffff:127.0.0.1]/"),
        ("http", "http://169.254.169.254/latest/meta-data"),
        ("tcp", "[::1]:80"),
        ("ping", "10.0.0.1"),
    ],
)
def test_blocked_literals_are_refused_without_dns(kind: str, target: str) -> None:
    with pytest.raises(TargetRejected) as caught:
        TargetPolicy().parse(CheckKind(kind), target)
    assert caught.value.code is CheckError.BLOCKED_ADDRESS


def test_error_codes_fit_the_database_column() -> None:
    assert all(len(code) <= 64 for code in CheckError)
