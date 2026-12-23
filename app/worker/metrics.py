from prometheus_client import CollectorRegistry, Counter, Histogram

from app.checks.policy import CheckKind
from app.checks.result import CheckError


class WorkerMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.checks = Counter(
            "netmon_checks_total", "Completed checks", ["kind", "result"], registry=self.registry
        )
        self.discarded = Counter(
            "netmon_discarded_results_total", "Discarded check results", registry=self.registry
        )
        self.webhooks = Counter(
            "netmon_webhooks_total", "Webhook outcomes", ["result"], registry=self.registry
        )
        self.duration = Histogram(
            "netmon_check_duration_seconds", "Check duration", ["kind"], registry=self.registry
        )
        for kind in CheckKind:
            for result in ("success", "failure"):
                self.checks.labels(kind, result)
            self.duration.labels(kind)
        for result in (
            "success",
            "queue_full",
            "shutdown",
            "unexpected",
            CheckError.BLOCKED_ADDRESS,
            CheckError.DNS_ERROR,
            CheckError.TIMEOUT,
            CheckError.CONNECT_ERROR,
            CheckError.TLS_ERROR,
            CheckError.HTTP_STATUS,
            CheckError.HTTP_PROTOCOL,
        ):
            self.webhooks.labels(result)
