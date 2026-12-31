"""Plus bought in a store: Apple and Google (docs/plus_api.md, section 6).

products.py       product id -> plan
settings.py       the stores' keys and names (environment variables)
state.py          what a store says about a subscription, in the same words for every store
apple.py          the App Store: its server API and its notifications
google.py         Google Play: the same
purchases.py      saves a purchase, ties it to an account, keeps plan_grants in step
checks.py         the hourly look for notifications that were missed; deletes old records
plan_info.py      what the apps show about a user's plan
health.py         failures in a row, for the server's alerts
"""

import logging


class _HidePurchases(logging.Filter):
    """httpx logs the address of every request, and Google's and Apple's hold the purchase
    token or transaction id: only the host is kept."""

    HOSTS = ("androidpublisher.googleapis.com", "storekit.apple.com", "storekit-sandbox.apple.com")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > 1:
            host = next((h for h in self.HOSTS if h in str(args[1])), None)
            if host:
                record.args = (args[0], f"https://{host}/…", *args[2:])
        return True


logging.getLogger("httpx").addFilter(_HidePurchases())
