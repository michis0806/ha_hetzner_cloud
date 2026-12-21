"""Invented constants shared by the tests (documentation IPs, made-up IDs)."""

from __future__ import annotations

CLOUD = "https://api.hetzner.cloud/v1"
HETZNER = "https://api.hetzner.com/v1"

TOKEN = "tok-example-0123456789"
OTHER_TOKEN = "tok-example-other-9876543210"
ENTRY_TITLE = "Example project"

SERVER_ID = 1001
SERVER_OFF_ID = 1002
SERVER_SPARSE_ID = 1003
BOX_ID = 3001
BOX_SPARSE_ID = 3002
SUBACCOUNT_ID = 4001
SUBACCOUNT_USER = "u900001-sub1"
SUBACCOUNT_HOST = "u900001-sub1.your-storagebox.de"
INSTANCE_ID = "abcdef12-3456-7890-abcd-ef1234567890"
INSTANCE_TAG = "abcdef12"

# Values that must never show up in diagnostics
SECRETS = (
    TOKEN,
    ENTRY_TITLE,
    "203.0.113.10",
    "203.0.113.20",
    "2001:db8:1::",
    "2001:db8:2::",
    "web-01",
    "db-01",
    "backup-box",
    "u900001",
    "your-storagebox.de",
    "FSN1-BX999",
    "Zx-secret-Pass.1",
    "private-folder",
)
