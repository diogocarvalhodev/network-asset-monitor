import os
from ipaddress import IPv4Network, IPv6Network, ip_network

type IPNetwork = IPv4Network | IPv6Network

IPV4_PRIVATE = tuple(IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
IPV6_PRIVATE = IPv6Network("fc00::/7")


def database_url() -> str:
    return os.environ["DATABASE_URL"]


def api_key() -> str:
    """The key clients send in X-API-Key. Raises ValueError without echoing it."""
    value = os.environ.get("API_KEY", "")
    if len(value) < 16 or value != value.strip() or not (value.isascii() and value.isprintable()):
        raise ValueError(
            "API_KEY must have at least 16 printable ASCII characters, without surrounding spaces"
        )
    return value


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = 0
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def worker_concurrency() -> int:
    return _bounded_int("WORKER_CONCURRENCY", 8, 1, 32)


def worker_poll_interval_s() -> int:
    return _bounded_int("WORKER_POLL_INTERVAL_S", 1, 1, 60)


def worker_metrics_port() -> int:
    return _bounded_int("WORKER_METRICS_PORT", 9100, 1, 65535)


def webhook_url() -> str:
    return os.environ.get("WEBHOOK_URL", "")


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
