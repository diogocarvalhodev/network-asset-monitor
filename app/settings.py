import os
from ipaddress import IPv4Network, IPv6Network, ip_network

type IPNetwork = IPv4Network | IPv6Network

IPV4_PRIVATE = tuple(IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
IPV6_PRIVATE = IPv6Network("fc00::/7")


def database_url() -> str:
    return os.environ["DATABASE_URL"]


def allowed_private_networks() -> tuple[IPNetwork, ...]:
    """Private networks the operator lets checks reach. Raises ValueError if misconfigured."""
    value = os.environ.get("ALLOWED_PRIVATE_NETWORKS", "").strip()
    if not value:
        return ()
    return tuple(_private_network(item.strip()) for item in value.split(","))


def _private_network(value: str) -> IPNetwork:
    try:
        network = ip_network(value)
    except ValueError as error:
        raise ValueError(f"ALLOWED_PRIVATE_NETWORKS: {error}") from None
    if isinstance(network, IPv4Network):
        private = any(network.subnet_of(parent) for parent in IPV4_PRIVATE)
    else:
        private = network.subnet_of(IPV6_PRIVATE)
    if not private:
        raise ValueError(f"ALLOWED_PRIVATE_NETWORKS: {value} is not an RFC 1918 or ULA subnet")
    return network
