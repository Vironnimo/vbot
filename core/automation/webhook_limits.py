"""Public HTTP path and size limit shared by webhook ingress and the Cron service."""

WEBHOOK_PATH_PREFIX = "/api/hooks/"
WEBHOOK_BODY_MAX_BYTES = 256 * 1024
