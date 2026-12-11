import logging
import re


class SafeFormatter(logging.Formatter):
    def format(self, record):
        message = super().format(record)
        message = re.sub(r"https?://[^\s\)\]\"\']+", "[redacted-url]", message)
        return re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{15,}", "[redacted-token]", message)


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(
        SafeFormatter("%(asctime)s level=%(levelname)s logger=%(name)s %(message)s")
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "aiogram.event", "waitress"):
        logging.getLogger(name).setLevel(logging.WARNING)
