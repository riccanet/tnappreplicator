# truenas-appsync

Replicates TrueNAS SCALE apps (24.10 "Electric Eel" and later, the Docker-based app system), with their
**settings and data**, from one TrueNAS to another, and keeps the copy current on a schedule. The copy on the
second NAS is a **warm standby**: installed, configured, holding current data, and kept stopped until you fail over.

## Quick install

On the **source** NAS (the one whose apps you want copied), open System > Shell and run:

```sh
curl -fsSL https://raw.githubusercontent.com/riccanet/tnappreplicator/main/install.sh | sudo bash
```

Prefer to read the script first? `curl -fsSLO https://raw.githubusercontent.com/riccanet/tnappreplicator/main/install.sh`,
look it over, then `sudo bash install.sh`. Or clone the repository and run `sudo ./install.sh` from the clone.

It asks which pool to install on, the destination NAS's address and a password for the web UI. Then it:
- puts the tool in `/mnt/<pool>/scripts/appsync` (on a data pool, so TrueNAS updates don't remove it);
- writes `appsync.json` and creates an SSH key for reaching the destination;
- adds a TrueNAS Init/Shutdown script so the web UI starts at boot, and starts it now;
- prints the web UI address and the public key to paste on the destination (see step 1 below).

Nothing is installed into the TrueNAS system itself: TrueNAS locks `apt` and resets the OS on updates, and an app
container can't safely drive the host's ZFS and middleware. Everything the installer sets up shows in the TrueNAS UI.

- **Update:** run the same command again, or `sudo /mnt/<pool>/scripts/appsync/install.sh`. Either downloads the
  latest version; your settings, key, password, state and logs are kept. (From a clone: `git pull && sudo ./install.sh`.)
- **Reboots and TrueNAS upgrades:** nothing to redo. The files are on your pool, and the startup entry and sync
  schedule are part of TrueNAS's own configuration (and its config backups). If the pool is encrypted and unlocked
  by hand after boot, the web UI keeps retrying every 10 seconds and starts once the pool is unlocked. Upgrade
  both NASes to the same version, and open the Lanes tab once after a major upgrade to check everything still works.
- **Uninstall:** `sudo /mnt/<pool>/scripts/appsync/install.sh --uninstall` stops the web UI and removes its startup
  entry and the sync schedule. Replicated data, snapshots and apps on both NASes stay, and so do the files.
- **Unattended:** `install.sh --yes --pool tank --dest nas2.lan` (see `install.sh --help`). Set the password
  afterwards with `appsync_web.py --set-password` and run the installer again to start the web UI.

Then follow the plan below from step 1. Step 2 is already done and the key for step 1 is made; steps 3 to 7
can all be done in the web UI, including the sync schedule (step 5) on its Schedule tab.

## Why a tool is needed

TrueNAS has no built-in way to move or replicate apps *between systems*:

- 25.10 can move apps to another pool on the **same** system (Apps > Configuration > Choose Pool). It only moves
  the hidden `ix-apps` dataset, not host-path data.
- Replicating the hidden `ix-apps` dataset with a normal replication task is unreliable: the GUI doesn't offer it,
  mountpoints come out wrong, and the receiving system's middleware database doesn't know about the apps.
- Data is only half of it. The app also has to exist in the destination's middleware with the same catalog app,
  version and values, and with host paths pointing at the destination's pools.

## What it does on each run (`sync`)

For every selected app:

1. **Reads the app** from the source middleware (`app.query` with its config): catalog app, train, version and
   user values. For custom apps it reads the compose file.
2. **Finds its data**:
   - every **host path** (`/mnt/...`) in the values or compose volumes, resolved to the ZFS dataset holding it;
   - its **ix-volumes** (`<pool>/ix-apps/app_mounts/<app>`).
3. **Snapshots** all of those datasets at once (`zfs snapshot -r`, atomic within a pool). With
   `quiesce: stop`, the app is stopped for the snapshot and started again straight after.
4. **Replicates** each dataset with `zfs send -R | ssh | zfs recv`. It sends incrementally from the newest snapshot
   both sides share (matched by guid) and resumes interrupted transfers (`recv -s`). Dataset names are rewritten
   using `dataset_map`, and ix-volumes go into the destination's own `ix-apps`.
5. **Recreates the app** on the destination through its middleware (`app.create`) with the same catalog app,
   train and version. Host paths are rewritten to the destination datasets and `value_overrides` are applied.
   TrueNAS reuses the ix-volume datasets that were already received, so the app starts with your data. It is then
   **stopped**.
6. On later runs, a changed source config triggers `app.update`, and a newer source version triggers
   `app.upgrade` on the destination. TrueNAS can only upgrade a running app, so the standby is started for the
   upgrade and then stopped again.
7. **Prunes** old `appsync-*` snapshots on the source. The next `-R` receive prunes the destination to match.

### Safety rules

- Never overwrites a destination dataset that has no snapshot in common with the source, unless
  `allow_overwrite: true` is set. This protects pre-existing data on NAS2. If that data is kept in sync
  some other way (Syncthing, a TrueNAS replication task), list the dataset in `skip_data` instead: the app's
  settings are copied and point at it, and appsync leaves its data alone.
- Refuses to sync an app that is **running** on the destination. Someone may be using it, and a receive would
  roll back their changes.
- After `failover`, the destination datasets get the ZFS property `org.appsync:failedover` and the app is marked
  in the state file. Later syncs skip that app and won't overwrite what is now the live copy.
- Takes a lock so cron runs never overlap. One app failing doesn't stop the others, and the run exits non-zero
  so the TrueNAS cron job emails you.

## The plan, step by step

### 0. Prerequisites
- Both systems are on TrueNAS SCALE 24.10 or later, ideally the **same** version so the same app versions are in
  both catalogs. Apps are configured on both (an apps pool is selected).
- On the destination, refresh the catalog (Apps > Discover > Refresh Catalog).
- App data lives in **datasets**, not loose folders on a pool root, e.g. `tank/apps/plex/config`. If a host path
  sits directly on a pool root, `plan` reports it as a problem; move it into its own dataset first.
- Enough free space on the destination pool.

### 1. SSH from source to destination
The installer creates the key and prints the public key. To do it by hand instead, on the **source** shell:
```sh
mkdir -p /mnt/tank/scripts/appsync
ssh-keygen -t ed25519 -N '' -f /mnt/tank/scripts/appsync/id_ed25519
cat /mnt/tank/scripts/appsync/id_ed25519.pub
```
On the **destination**, go to Credentials > Users > `truenas_admin` (or a dedicated user) > Edit:
- on 25.10 and later, tick **SSH Access**, then paste the public key into **Public SSH Key** (on 24.10 and 25.04
  the field is **Authorized Keys**);
- allow all sudo commands with no password (**Allow all sudo commands with no password** on 24.10 and 25.04).
  `zfs recv` and `midclt` need root. If you can't find the option, set it from the destination's shell:
  `sudo midclt call user.update <id> '{"sudo_commands_nopasswd": ["ALL"]}'`, with the user's id from
  `sudo midclt call user.query '[["username","=","truenas_admin"]]' '{"get":true,"select":["id"]}'`.

Then enable the SSH service on the destination (System > Services). Test it from the source, or with
**Test connection** in the web UI's Settings tab:
```sh
ssh -i /mnt/tank/scripts/appsync/id_ed25519 truenas_admin@nas2 sudo -n midclt call system.version
```

### 2. Install the tool
Use the [quick install](#quick-install). To install by hand instead, copy the whole repository (all of it: the
web UI needs `appsync_web.py` and `web/`) to `/mnt/tank/scripts/appsync/` on the source, for example with
`git clone https://github.com/riccanet/tnappreplicator.git /mnt/tank/scripts/appsync`. Copy
`appsync.example.json` to `appsync.json` and edit it (see below). Keep the folder on a data pool so it survives
TrueNAS upgrades.

### 3. Dry run
```sh
python3 /mnt/tank/scripts/appsync/appsync.py plan
```
For each app this lists the datasets it will send, where they land, how paths are rewritten, and notes for things
that are machine-specific: certificate ids, bound IPs and GPUs. Fix those with `value_overrides`.

### 4. Initial seed
```sh
python3 /mnt/tank/scripts/appsync/appsync.py sync          # all apps in config
python3 /mnt/tank/scripts/appsync/appsync.py sync plex     # or just one
```
The first run sends full copies, so it can take hours for big media datasets. Run it in `tmux` or a cron job
rather than a browser shell. If it's interrupted, the next run resumes the transfer.

### 5. Keep it replicated
Add a TrueNAS Cron Job (System > Advanced > Cron Jobs):
- Command: `python3 /mnt/tank/scripts/appsync/appsync.py -c /mnt/tank/scripts/appsync/appsync.json --quiet sync`
- Run As User: `root`
- Schedule: every 15 minutes, or hourly. Runs never overlap.
- Leave "Hide Standard Error" unticked so failures are emailed. With `--quiet` (as the web UI sets it), only
  warnings and errors are printed, so you get an email only when something needs attention.
- Or let the web UI's **Schedule** tab create this job for you.

Optional: set `healthcheck_url` (e.g. a healthchecks.io check). Each run pings `/start`, then the URL on
success or `/fail` on failure.

### 6. Check status
```sh
python3 appsync.py status
```

### 7. Failover
- **Planned** (both NASes up), run on the source:
  ```sh
  python3 appsync.py failover plex
  ```
  This stops plex on the source, does a final incremental sync, marks the replica, and starts it on the destination.
  Or use **Fail over** in the web UI.
- **Disaster** (source is dead): in the destination UI, go to Apps > plex > Start. Its data is as of the last sync.
  If the source comes back, its cron job will refuse to sync plex because it's running on the destination.

### Failing back
1. Stop the app on NAS2.
2. Swap roles: install appsync on NAS2 pointing at NAS1.
3. Run `sync <app>` on NAS2. If NAS1's copy has moved on since then, it has no common snapshot, so set
   `allow_overwrite: true` for this one run.
4. Run `failover <app>` from NAS2. The app now runs on NAS1 again.
5. Restore the original direction. On NAS2, clear the marker on the app's datasets
   and delete the app's entry in NAS1's `appsync-state.json`. `python3 appsync.py release <app>` on NAS1, or
   **Resume sync** in the web UI, does both. NAS1's cron job then resumes syncing to NAS2.

## Web UI

`appsync_web.py` is a small built-in web server for managing everything from a browser. Like the rest of the
tool, it uses only the Python standard library and runs on the source NAS.

- **Looks like a subway map**: each app is a coloured line running from a station on this NAS to a station on
  the standby. Previews are in `docs/`.
- **Lanes**: every app on this NAS drawn as *source → pipe → standby*. The pipe shows the link's health: it
  flows when fresh, is dashed when stale, broken on error and reversed after a failover. Each lane shows its state here and on the destination, the standby copy's version,
  the last sync and any error. You can sync everything, a selection or one app. **Details** shows exactly which
  datasets are copied, how paths are rewritten, and the settings to check on the destination. **Fail over** and
  **Resume sync** ask you to type the app name to confirm.
- **Activity**: every run, whether started from the browser or by the cron job, with its live log.
- **Settings**: destination and SSH, which apps, dataset mapping, snapshot mode (per app), snapshot retention,
  monitoring and value overrides, plus a **Test connection** button.
- **Schedule**: creates or updates the TrueNAS Cron Job for you. The job runs with `--quiet`, so TrueNAS
  emails only when a run reports an error.

### Setting it up
The [quick install](#quick-install) does all of this. By hand:

1. Choose a password (run this on the source NAS):
   ```sh
   python3 /mnt/tank/scripts/appsync/appsync_web.py --set-password
   ```
2. Optional: serve HTTPS with the NAS's own certificate by adding this to `appsync.json` (the installer does this
   when the certificate exists; your browser will warn that it is self-signed):
   ```json
   "web": {"port": 8765, "tls_cert": "/etc/certificates/truenas_default.crt",
           "tls_key": "/etc/certificates/truenas_default.key"}
   ```
   (`--set-password` keeps anything else in the `web` section.)
3. Start it at boot: System > Advanced > Init/Shutdown Scripts > Add, with Type **Command**, When
   **Post Init**, and this command:
   ```sh
   systemd-run --unit=appsync-web -p Restart=always -p RestartSec=10 /usr/bin/python3 /mnt/tank/scripts/appsync/appsync_web.py -c /mnt/tank/scripts/appsync/appsync.json
   ```
   Run the same command once in the shell to start it now. Then open `http(s)://<nas-ip>:8765/`.

### Security
- It runs as root because it drives `zfs` and the middleware. **Keep it on your LAN or VPN only.** Never
  port-forward it to the internet.
- Sign-in is a single password, stored as a PBKDF2 hash. Sessions use an HttpOnly, SameSite=Strict cookie that
  expires after 12 hours. Repeated wrong passwords are throttled.
- Cross-site requests are refused, and the page sends a strict Content-Security-Policy and doesn't allow
  framing. All page content is inserted as text, not HTML.
- Passwords and tokens in app settings are masked in the Details view. The config file is written with mode 600.
- The UI can't change its own password or listener settings. That stays a shell-only action.

## Config reference (`appsync.json`)

| key | default | meaning |
|---|---|---|
| `destination.host/user/port/ssh_key` | – | SSH target. A user other than root needs passwordless sudo (`sudo` defaults to true for them). |
| `destination.interface` | none | Network interface on this NAS that reaches the destination, e.g. `enp3s0`, for NASes with more than one network. Every connection (status checks and data) is bound to it with `SO_BINDTODEVICE`, whatever the routing table prefers, and fails within 8 seconds with a clear error if the destination isn't reachable there. Set **Host** to the destination's address on that network. Chosen in Settings from a list of this NAS's interfaces. |
| `apps` / `exclude` | `["*"]` / `[]` | App name globs. |
| `dataset_map` | `{}` | Source→destination dataset prefixes, longest match wins. `{"tank": "backup/tank"}` sends `tank/apps/x` to `backup/tank/apps/x` and rewrites `/mnt/tank/apps/x` to `/mnt/backup/tank/apps/x`. With no mapping, names are kept, so the destination needs a pool with the same name. |
| `quiesce` / `quiesce_per_app` | `none` | `stop` = stop the app while snapshotting. Use it for databases that aren't crash-safe; it costs a few seconds of downtime per run. |
| `keep_snapshots` | 3 | `appsync-*` snapshots kept on the source. |
| `raw_send` | false | Raw (`-w`) sends keep encrypted datasets encrypted on the destination, and the key must be loaded there to use them. |
| `skip_data` | `[]` | Datasets (names or patterns, datasets below them included) whose data appsync does not copy, because something else keeps them in sync, such as Syncthing. The app's settings are still copied and point at the same place (after `dataset_map`); the dataset must already exist on the destination. |
| `allow_overwrite` | false | Allow a full receive over an existing destination dataset with no common snapshot. |
| `version_fallback` | true | Install `latest` if the exact version isn't in the destination catalog. |
| `value_overrides` | `{}` | `{"app": {"dotted.path": value}}` applied to the destination values, e.g. certificate ids, host IPs, GPU selection. List items by index: `storage.additional_storage.0.host_path_config.path`. |
| `healthcheck_url` | null | Ping URL for monitoring. |
| `log_dir` / `keep_logs` | `<config dir>/logs` / 100 | Run history shown in the web UI. |
| `web` | port 8765 | Web UI listener (`listen`, `port`, `tls_cert`, `tls_key`, `session_hours`) and `password_hash` (set with `--set-password`). |

## Limits and notes

- **App values travel as `midclt` arguments over SSH**, so secrets in them (passwords, tokens) are briefly visible
  in the destination's process list. Both ends are your own NASes. Use a dedicated SSH key.
- **Crash consistency.** Without `quiesce: stop`, snapshots are point-in-time but taken while the app is running,
  like pulling the plug. Most apps (Postgres, SQLite with WAL) recover fine. Use `stop` for anything that doesn't.
- **What's outside the app config isn't copied:** certificates, TrueNAS users and groups referenced by UID (create
  the same UIDs on both systems), SMB/NFS shares, and Docker registry credentials. If your apps use
  non-default registries, set the registry credentials on the destination.
- **Shared datasets.** A host path inside a big shared dataset (e.g. `/mnt/tank/media/movies`) replicates the
  whole dataset (`tank/media`), and every app using it shares that replica. Data in a dataset's **child
  datasets** comes along too (recursive send).
- **Deleting an app on the source** does not delete it on the destination.
- Only apps from the new Docker system (24.10+) are supported. Kubernetes-era apps (23.10/24.04) must be migrated
  first.

## Development

`python3 -m unittest -v test_appsync test_web` runs the tests, and `shellcheck install.sh` checks the installer. `test_web` drives the web UI's HTTP API
(sign-in, cross-site protection, config validation, runs, schedule, logs). `test_appsync` runs the engine against two simulated TrueNAS systems (fake `zfs` and
middleware). They cover path and dataset mapping, full then incremental sends, config updates, upgrades, version
fallback, the overwrite and running-app guards, failover, quiesce, custom compose apps and value overrides.
