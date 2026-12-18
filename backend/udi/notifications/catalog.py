"""Notification event catalogue. Only events that something in the system actually emits are listed."""
EVENTS: dict[str, dict] = {
    "execution.started": {"label": "Execution started", "failure": False,
                          "help": "A worker began running an execution."},
    "execution.completed": {"label": "Execution completed", "failure": False,
                            "help": "All targets succeeded."},
    "execution.failed": {"label": "Execution failed", "failure": True,
                         "help": "Every target failed."},
    "execution.partial": {"label": "Partial success", "failure": True,
                          "help": "Some targets succeeded and some failed."},
    "connector.failure": {"label": "Connector failure", "failure": True,
                          "help": "A target failed because a connector could not reach or use its system, or a connection test failed."},
    "worker.failure": {"label": "Worker failure", "failure": True,
                       "help": "A worker stopped reporting while it was processing an execution."},
    "agent.offline": {"label": "Secure Agent offline", "failure": True,
                      "help": "A Secure Agent stopped sending heartbeats."},
    "approval.requested": {"label": "Approval requested", "failure": False,
                           "help": "Someone asked for approval to deploy a version to an environment, or to publish a draft."},
    "approval.decided": {"label": "Approval decided", "failure": False,
                         "help": "A deployment request was approved, rejected, cancelled or expired."},
    "schedule.failure": {"label": "Schedule failure", "failure": True,
                         "help": "A schedule missed its run, could not start it, or its flow is not deployed."},
}
FAILURE_EVENTS = {k for k, v in EVENTS.items() if v["failure"]}
KINDS = ("email", "teams", "webhook")
BACKOFF_SECONDS = [60, 300, 1800, 7200, 21600]  # after attempts 1..5; a 6th failed attempt abandons
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
