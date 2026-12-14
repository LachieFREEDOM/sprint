"""Test notifier: records alerts in memory."""
SENT = []


def deliver(subject, body, lines=None, slug=None):
    SENT.append((subject, slug))
    return "ok"
