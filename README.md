# Hetzner Cloud for Home Assistant

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open this repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=michis0806&repository=ha_hetzner_cloud&category=integration)
[![Open your Home Assistant instance and start setting up this integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=hetzner_cloud)
<!-- ha-marketplace:exclude-end -->

A Home Assistant custom integration that reads and controls Hetzner Cloud servers and Hetzner Storage Boxes through the official Hetzner APIs. One API token covers both the Cloud API and the Storage Box API.

This project is not affiliated with, endorsed by, or sponsored by Hetzner Online GmbH. "Hetzner" is a trademark of its owner.

## Warning: the switch and buttons act on real servers

The power switch and the buttons send commands to your actual Hetzner servers and Storage Boxes. Turning the switch off shuts the server down, "Reboot" restarts it, "Hard reset" and "Force power off" cut power without shutting down the operating system, and "Create snapshot" creates a snapshot that Hetzner bills. Anything that can press these entities (dashboards, automations, voice assistants, other users) can do this. Use a read-only token if you only want sensors.

## Requirements

- Home Assistant 2026.6.0 or newer (see `hacs.json`).
- A Hetzner API token (see below).

## Creating a Hetzner API token

Hetzner Cloud tokens belong to a project in the Hetzner Console.

1. Open the Hetzner Console and select the project that contains your servers and Storage Boxes.
2. Go to Security, then API tokens, and create a new token.
3. Choose the permission:
   - Read: enough for all sensors and binary sensors.
   - Read & Write: required for the power switch and for all buttons.
4. Copy the token when it is shown. It cannot be displayed again.

If a write action is attempted with a read-only token, the API rejects it and Home Assistant shows an error.

<!-- ha-marketplace:exclude-start -->
## Installation

The first button at the top of this page opens this repository in HACS or the Marketplace of your Home Assistant. After installing and restarting, the second button starts the setup of the integration.

### Marketplace (Home Assistant 2026.11 and newer)

HACS is built into Home Assistant as the Marketplace starting with 2026.11.

1. Open Settings, then Marketplace.
2. Use "Add from link" and enter `michis0806/ha_hetzner_cloud`. A connected GitHub account is required for custom repositories.
3. Install "Hetzner Cloud" and restart Home Assistant.

### HACS (Home Assistant 2026.10 and older)

1. In HACS, open the menu and choose Custom repositories.
2. Add `https://github.com/michis0806/ha_hetzner_cloud` with the type Integration.
3. Install "Hetzner Cloud" and restart Home Assistant.

### Manual

1. Download this repository from `https://github.com/michis0806/ha_hetzner_cloud` (Code, then Download ZIP), or a release from the releases page once one exists.
2. Copy the `custom_components/hetzner_cloud` directory into the `custom_components` directory of your Home Assistant configuration.
3. Restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Configuration

1. Go to Settings, Devices & services, Add integration, and search for "Hetzner Cloud".
2. Enter a name and your API token.
3. All servers of the project and all Storage Boxes reachable with the token are added as devices.

Add the integration once per Hetzner project. A second token of the same project is rejected when one of its servers or Storage Boxes already belongs to an existing entry. A project without any servers or Storage Boxes cannot be recognised this way, so do not add such a project twice.

If the token cannot read Storage Boxes, the integration is set up with servers only and no Storage Box devices are created.

If the token is revoked, Home Assistant starts a re-authentication flow in which you enter a new token. To change the token for another reason (for example to switch from a read-only to a read & write token) or to rename the entry, open the integration and choose Reconfigure.

## Entities

### Server device

Sensors:

- Status
- Incoming traffic
- Outgoing traffic
- Outgoing traffic as percentage of the included traffic
- CPU usage (%)
- Network in rate, network out rate
- Disk read rate, disk write rate

Sensors disabled by default:

- Disk read IOPS, disk write IOPS
- Network packets in, network packets out

Diagnostic sensors:

- IPv4 address
- IPv6 network
- Server type
- Location
- Created

Binary sensors:

- Rescue mode
- Locked
- Backups enabled
- Delete protection

Switch:

- Power: on powers the server on, off sends a graceful shutdown (ACPI). After switching, the switch keeps showing the requested state for about a minute and refreshes a few times until Hetzner reports the new status. If the operating system ignores the shutdown request, the switch returns to on.

Buttons:

- Reboot

Buttons disabled by default:

- Hard reset
- Force power off
- Create snapshot (server snapshots are billed by Hetzner)

Server metrics are provided by the hypervisor. They do not include RAM or filesystem usage, and the integration does not offer these values.

### Storage Box device

Sensors:

- Used space (total)
- Used by data
- Used by snapshots
- Capacity
- Free space
- Usage (%)
- Status
- Snapshot count
- Last snapshot

Diagnostic sensors:

- Subaccounts (number of subaccounts; the `subaccounts` attribute lists user name, name, description, home directory, enabled access methods, creation time and whether this integration manages the subaccount)
- Location
- Server hostname
- Backup location (not used, WebDAV or SMB; see below)

Binary sensors:

- Snapshot plan enabled

Diagnostic binary sensors:

- External reachability
- SSH
- Samba
- WebDAV

Button:

- Create snapshot

## Options

Open the integration in Settings, Devices & services, and choose Configure.

- Update interval for servers and server metrics: default 60 seconds.
- Update interval for Storage Boxes: default 15 minutes.
- Server metrics can be switched off. The metrics-based sensors (CPU, network and disk rates, IOPS, packets) are then removed, and one API request per running server and update is saved.

## API usage

Hetzner limits the API to 3600 requests per hour per project. Each server update costs one request per 50 servers plus, with metrics on, one request per running server; Storage Boxes are polled at their own, slower interval. The integration keeps server polling within half of the limit reported by the API: with many servers it lengthens the update interval automatically and logs a warning once. If other tools use the same project, increase the interval or switch metrics off. When the limit is reached anyway, the integration pauses polling until the limit resets, and the affected entities are unavailable meanwhile.

## Storage Box as backup location

A Storage Box can be added as a location for Home Assistant backups. Open the integration, choose "Add backup location", pick a Storage Box and a method. Each Storage Box can be used once.

Methods:

- WebDAV: works on every installation type. The integration itself provides the backup location; backups appear in Settings, System, Backups under the name of the Storage Box. Each backup is stored as a `.tar` file with a `.metadata.json` file next to it (the same layout as the core WebDAV integration). The metadata is written last and deleted first, so an interrupted upload or delete never shows up as a backup; an upload whose size does not match the backup fails instead of being stored. An existing backup with the same file name is never overwritten. The location keeps working while the Hetzner API is unavailable or the token has expired (WebDAV does not use the API); it disappears only when the integration entry is disabled or deleted. The server address must use HTTPS.
- SMB: only offered when Home Assistant runs with a Supervisor (Home Assistant OS or Supervised). The integration adds the Storage Box as network storage with the usage "backup"; Home Assistant then lists it as a backup location by itself. SMB connections to a Storage Box may not be encrypted, so keep the encryption of Home Assistant backups turned on. Hetzner documents that files of 4 GB and more can cause problems over SMB; for large backups WebDAV is the safer choice.

Credentials:

- Automatic (needs a read & write token): the integration creates a subaccount on the Storage Box with its own folder `homeassistant/<instance id>` (with a suffix such as `-2` if that folder belongs to another subaccount), a generated password, external reachability, and only WebDAV or only Samba enabled. The subaccount carries the labels `managed-by=ha-hetzner-cloud`, `ha-instance=<instance id>` and `ha-entry=<config entry id>`. A subaccount with exactly these labels that no backup location (of any entry) uses is reused, for example after an interrupted setup, and gets a new password; anything else is left alone and a new subaccount is created. If the connection test of a new subaccount fails, submitting the form again repeats only the test.
- Manual: enter the server, user name and password of an account you created yourself (or of the main account). WebDAV or Samba and external reachability must be enabled for it. For SMB, the share defaults to the user name (the share of a subaccount); the share of the main account is called `backup`. If that share is already mounted in Home Assistant as network storage, adding it here creates a second backup location for the same folder. With a read-only token, the automatic setup falls back to this form.

Changing or removing: choose Reconfigure on the backup location to set a new password through the API (automatic setup only), enter new credentials, or remove it. This also works while the integration entry is not loaded, as long as the token is valid. A new password is stored as soon as Hetzner accepted it, even if the connection test afterwards fails. Removing never deletes backups. By default the subaccount and the network storage stay as they are; the remove dialog offers to delete the subaccount, which is done only if it carries this entry's labels, has the stored user name and no other backup location uses it, and to remove the network storage. Deleting the backup location in the list of entries keeps everything as well.

If the Storage Box rejects the stored credentials during a backup, a repair issue asks you to reconfigure the backup location. It disappears once access works again or the backup location is removed.

### Backup location status

The backup location feature is new and has not yet been used with a real Storage Box. Verified so far:

- Uploads, downloads, listing and deleting through WebDAV, against a local test server, including interrupted transfers, a full disk (HTTP 507), servers without MOVE, and a streamed 300 MB upload with constant memory use.
- The subaccount, password and Supervisor mount steps, against simulated Hetzner and Supervisor APIs only.
- Reading Storage Boxes and subaccounts from the real Hetzner API (read requests only).

Not verified yet: creating a subaccount or changing its password on a real Storage Box, a WebDAV or SMB connection to a real Storage Box, mounting through a real Supervisor, and restoring a backup from it.

## Troubleshooting

- Authentication fails: check that the token was created in the project that contains your resources, and that it was copied completely.
- Switch or buttons report that the token is read-only: create a Read & Write token and enter it with Reconfigure (re-authentication is only offered when a token is rejected altogether).
- Metrics sensors are unavailable: Hetzner only provides metrics for running servers, and a freshly created server may have none yet. If the metric sensors are missing entirely, metrics are switched off in the options.
- No Storage Box devices: the token cannot read Storage Boxes. Check its project; a repair issue tells you if access was lost after setup.
- Entities are unavailable: check the Home Assistant log for rate limit (HTTP 429) or connection errors, and increase the update intervals.
- Some entities are missing: sensors for IOPS, packets and the hard reset, force power off and snapshot buttons are disabled by default. Enable them in the entity settings.
- To report a problem, open an issue at `https://github.com/michis0806/ha_hetzner_cloud/issues` and attach diagnostics and debug logs (`custom_components.hetzner_cloud: debug` under `logger`). Remove your token from anything you post.

## Development

```
pip install -r requirements_test.txt
ruff check .
pytest
```

## License

MIT. See `LICENSE`.
