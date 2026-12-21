"""Constants for the Hetzner Cloud integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "hetzner_cloud"
LOGGER = logging.getLogger(__package__)

MANUFACTURER: Final = "Hetzner"

CONF_CLOUD_SCAN_INTERVAL: Final = "cloud_scan_interval"
CONF_STORAGE_SCAN_INTERVAL: Final = "storage_scan_interval"
CONF_SERVER_METRICS: Final = "server_metrics"

# Seconds
DEFAULT_CLOUD_SCAN_INTERVAL: Final = 60
MIN_CLOUD_SCAN_INTERVAL: Final = 30
MAX_CLOUD_SCAN_INTERVAL: Final = 3600

# Minutes
DEFAULT_STORAGE_SCAN_INTERVAL: Final = 15
MIN_STORAGE_SCAN_INTERVAL: Final = 5
MAX_STORAGE_SCAN_INTERVAL: Final = 1440

DEFAULT_SERVER_METRICS: Final = True

# Upper bound for backing off after HTTP 429
MAX_RATE_LIMIT_BACKOFF: Final = timedelta(minutes=15).total_seconds()

# Concurrent metrics requests per update cycle
METRICS_CONCURRENCY: Final = 4
SNAPSHOT_CONCURRENCY: Final = 4

SERVER_STATUSES: Final = [
    "running",
    "initializing",
    "starting",
    "stopping",
    "off",
    "deleting",
    "migrating",
    "rebuilding",
    "unknown",
]
SERVER_STATUS_ON: Final = frozenset({"running", "starting"})
SERVER_STATUS_OFF: Final = frozenset({"off", "stopping"})

STORAGE_BOX_STATUSES: Final = ["active", "initializing", "locked"]

SERVER_DEVICE_PREFIX: Final = "server"
STORAGE_BOX_DEVICE_PREFIX: Final = "storage_box"

SNAPSHOT_DESCRIPTION: Final = "Created by Home Assistant"

# Server sensors that are fed by the metrics endpoint
METRIC_SENSOR_KEYS: Final = frozenset(
    {
        "cpu_usage",
        "network_in",
        "network_out",
        "disk_read",
        "disk_write",
        "disk_read_iops",
        "disk_write_iops",
        "network_in_packets",
        "network_out_packets",
    }
)

# Backup targets (config subentries)
SUBENTRY_TYPE_BACKUP: Final = "backup_target"
CONF_STORAGE_BOX_ID: Final = "storage_box_id"
CONF_METHOD: Final = "method"
CONF_SERVER: Final = "server"
CONF_DIRECTORY: Final = "directory"
CONF_MANAGED: Final = "managed"
CONF_SUBACCOUNT_ID: Final = "subaccount_id"
CONF_MOUNT_NAME: Final = "mount_name"

METHOD_WEBDAV: Final = "webdav"
METHOD_SMB: Final = "smb"
BACKUP_METHODS: Final = ["none", METHOD_WEBDAV, METHOD_SMB]

SUBACCOUNT_LABEL_MANAGED_BY: Final = "managed-by"
SUBACCOUNT_LABEL_MANAGED_BY_VALUE: Final = "ha-hetzner-cloud"
SUBACCOUNT_LABEL_INSTANCE: Final = "ha-instance"
SUBACCOUNT_LABEL_ENTRY: Final = "ha-entry"
SUBACCOUNT_HOME_PREFIX: Final = "homeassistant"
CONF_SHARE: Final = "share"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"

# Requests per hour if the API does not report RateLimit-Limit, and the share
# of it that polling may use (the rest is left for actions and other tools).
DEFAULT_RATE_LIMIT: Final = 3600
RATE_LIMIT_SHARE: Final = 0.5
