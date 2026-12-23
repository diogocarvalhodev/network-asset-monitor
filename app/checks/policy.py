"""The only place that decides which addresses this application may connect to."""

import asyncio
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

import httpx

from app.checks.result import CheckError
from app.settings import IPNetwork

type IPAddress = IPv4Address | IPv6Address
type Resolver = Callable[[str], Awaitable[list[str]]]

# Refused even when ALLOWED_PRIVATE_NETWORKS covers them.
NEVER_ALLOWED = tuple(
    ip_network(network)
    for network in (
        # Cloud metadata outside the link-local range.
        "168.63.129.16/32",  # Azure
        "fd00:ec2::/32",  # AWS
        "fd20:ce::254/128",  # Google Cloud
        "fd00:c1::a9fe:a9fe/128",  # Oracle Cloud
        "fd00:42::42/128",  # Scaleway
        # IPv6 ranges that can carry an IPv4 address inside.
        "::ffff:0:0/96",  # IPv4-mapped
        "64:ff9b::/96",  # NAT64
        "64:ff9b:1::/48",  # local-use NAT64
        "2002::/16",  # 6to4
        "2001::/32",  # Teredo
        "192.88.99.0/24",  # 6to4 relays
        # Not public, but reported as global by the ipaddress module (at least in some releases).
        "fec0::/10",  # deprecated site-local
        "3fff::/20",  # documentation
    )
)

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*", re.IGNORECASE)
# "127.1", "2130706433" and "0x7f000001" are IPv4 spellings that some resolvers accept.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*", re.IGNORECASE)
_HOST_PORT = re.compile(r"(?:\[(?P<ipv6>[^\[\]]+)\]|(?P<host>[^:\[\]]+)):(?P<port>[0-9]{1,5})")


class CheckKind(StrEnum):
    HTTP = "http"
    TCP = "tcp"
    PING = "ping"


class TargetRejected(Exception):
    def __init__(self, code: CheckError) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class Target:
    host: str | IPAddress
    port: int | None = None
    url: httpx.URL | None = None


async def system_resolver(host: str) -> list[str]:
    # getaddrinfo blocks, so asyncio runs it in a thread and the loop stays free.
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


class TargetPolicy:
    def __init__(
        self, allowed_private: Iterable[IPNetwork] = (), resolver: Resolver = system_resolver
    ) -> None:
        self._allowed_private = tuple(allowed_private)
        self._resolver = resolver

    def permits(self, address: IPAddress) -> bool:
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or any(address in network for network in NEVER_ALLOWED)
        ):
            return False
        if any(address in network for network in self._allowed_private):
            return True
        return address.is_global and not address.is_reserved

    def parse(self, kind: CheckKind, target: str) -> Target:
        """Validate everything that can be decided without DNS."""
        parsed = _parse(kind, target)
        if not isinstance(parsed.host, str) and not self.permits(parsed.host):
            raise TargetRejected(CheckError.BLOCKED_ADDRESS)
        return parsed

    async def resolve(self, target: Target) -> list[IPAddress]:
        """Return the addresses to connect to. One bad address refuses the whole target."""
        if isinstance(target.host, str):
            try:
                answers = await self._resolver(target.host)
                addresses = [ip_address(answer) for answer in dict.fromkeys(answers)]
            except (OSError, ValueError):
                raise TargetRejected(CheckError.DNS_ERROR) from None
            if not addresses:
                raise TargetRejected(CheckError.DNS_ERROR)
        else:
            addresses = [target.host]
        if not all(self.permits(address) for address in addresses):
            raise TargetRejected(CheckError.BLOCKED_ADDRESS)
        return addresses


def _parse(kind: CheckKind, target: str) -> Target:
    if kind is CheckKind.PING:
        return Target(_parse_host(target))

    if kind is CheckKind.TCP:
        match = _HOST_PORT.fullmatch(target)
        if match is None:
            raise TargetRejected(CheckError.INVALID_TARGET)
        host = _parse_host(match["ipv6"] or match["host"])
        if isinstance(host, IPv6Address) != (match["ipv6"] is not None):
            raise TargetRejected(CheckError.INVALID_TARGET)
        return Target(host, port=_parse_port(int(match["port"])))

    try:
        url = httpx.URL(target)
    except httpx.InvalidURL:
        raise TargetRejected(CheckError.INVALID_TARGET) from None
    # httpx drops an empty userinfo ("http://@host"), so look for it in the original text.
    authority = re.split(r"[/?#]", target.partition("//")[2], maxsplit=1)[0]
    if url.scheme not in ("http", "https") or "@" in authority:
        raise TargetRejected(CheckError.INVALID_TARGET)
    if url.port is not None:
        _parse_port(url.port)
    return Target(_parse_host(url.raw_host.decode("ascii")), url=url)


def _parse_host(value: str) -> str | IPAddress:
    try:
        address = ip_address(value)
    except ValueError:
        if (
            len(value) > 253
            or not _HOSTNAME.fullmatch(value)
            or _NUMERIC_LABEL.fullmatch(value.rsplit(".", 1)[-1])
        ):
            raise TargetRejected(CheckError.INVALID_TARGET) from None
        return value
    if isinstance(address, IPv6Address) and address.scope_id is not None:
        raise TargetRejected(CheckError.INVALID_TARGET)
    return address


def _parse_port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise TargetRejected(CheckError.INVALID_TARGET)
    return port
