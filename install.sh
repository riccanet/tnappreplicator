#!/usr/bin/env bash
# truenas-appsync installer for TrueNAS SCALE 24.10+. Run it on the SOURCE NAS as root.
#
#   curl -fsSL https://raw.githubusercontent.com/riccanet/tnappreplicator/main/install.sh | sudo bash
#   sudo ./install.sh                 # from a clone of the repository
#   sudo ./install.sh --uninstall
#
# Nothing is installed into the TrueNAS system itself (TrueNAS locks apt and resets the OS on updates).
# The files live on a data pool, the web UI is started by a TrueNAS Init/Shutdown script, and the sync
# schedule is a TrueNAS Cron Job, so all of it survives TrueNAS updates and shows up in the TrueNAS UI.
# Run it again at any time to update: your settings, SSH key, password, state and logs are kept.

set -euo pipefail

REPO="riccanet/tnappreplicator"
BRANCH="main"
TAG="truenas-appsync"
UNIT="appsync-web"
MNT="${APPSYNC_MNT:-/mnt}"                 # pools are mounted here (overridable for tests only)
CERT="${APPSYNC_CERT:-/etc/certificates/truenas_default.crt}"
KEY="${CERT%.crt}.key"
FILES=(appsync.py appsync_web.py appsync.example.json README.md install.sh
       web/index.html web/app.js web/style.css)

POOL="" DIR="" DEST="" DEST_USER="truenas_admin" PORT="8765" YES=0 START=1 UNINSTALL=0

usage() {
  cat <<EOF
Usage: install.sh [options]
  --pool NAME       pool to install on (default: ask; the only pool if there is one)
  --dir PATH        install directory (default: /mnt/<pool>/scripts/appsync)
  --dest HOST       destination NAS hostname or IP (asked on a fresh install)
  --dest-user USER  SSH user on the destination (default: truenas_admin)
  --port N          web UI port on a fresh install (default: 8765)
  --no-start        install or update the files only; don't register or start the web UI
  -y, --yes         don't ask; use the options and defaults
  --uninstall       stop the web UI and remove its startup entry and the sync schedule
                    (files, data and snapshots are kept)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --pool) POOL="$2"; shift 2 ;;
    --dir) DIR="$2"; shift 2 ;;
    --dest) DEST="$2"; shift 2 ;;
    --dest-user) DEST_USER="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --no-start) START=0; shift ;;
    -y|--yes) YES=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Prompts read from the terminal, so they also work under "curl ... | sudo bash".
TTY=""
if [ "$YES" = 0 ] && { : </dev/tty; } 2>/dev/null; then TTY=/dev/tty; fi
ask() {  # ask "question" default -> answer on stdout
  local q="$1" d="${2:-}" a=""
  if [ -z "$TTY" ]; then printf '%s' "$d"; return; fi
  if [ -n "$d" ]; then printf '%s [%s]: ' "$q" "$d" >/dev/tty; else printf '%s: ' "$q" >/dev/tty; fi
  IFS= read -r a </dev/tty || true
  printf '%s' "${a:-$d}"
}

mid() { midclt call "$@"; }
# Run a short Python snippet over JSON on stdin; extra arguments become sys.argv[1:].
pyj() { local code="$1"; shift; python3 -c "import json,sys
$code" "$@"; }

# ---------------------------------------------------------------- checks
[ "$(id -u)" = 0 ] || die "Run this as root: sudo bash install.sh (or sudo -i first)."
command -v midclt >/dev/null || die "midclt not found. This installer is for TrueNAS SCALE."
command -v python3 >/dev/null || die "python3 not found."
command -v ssh-keygen >/dev/null || die "ssh-keygen not found."
VERSION="$(mid system.version 2>/dev/null | tr -d '"')" || die "Could not reach the TrueNAS middleware (midclt call system.version)."
python3 - "$VERSION" <<'EOF' || die "TrueNAS SCALE 24.10 or later is required (this is $VERSION)."
import re, sys
m = re.search(r'(\d+)\.(\d+)', sys.argv[1])
sys.exit(0 if m and (int(m[1]), int(m[2])) >= (24, 10) else 1)
EOF

find_init_scripts() {  # ids of our Init/Shutdown scripts, one per line
  mid initshutdownscript.query | pyj '
for s in json.load(sys.stdin):
    if (s.get("comment") or "").startswith(sys.argv[1]): print(s["id"])' "$TAG"
}
installed_dir() {  # directory of an existing install, from its startup entry
  mid initshutdownscript.query | pyj '
import re
for s in json.load(sys.stdin):
    if (s.get("comment") or "").startswith(sys.argv[1]):
        m = re.search(r"python3 (\S+)/appsync_web\.py", s.get("command") or "")
        if m: print(m[1]); break' "$TAG"
}
stop_web() {
  systemctl stop "$UNIT" >/dev/null 2>&1 || true
  systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------- uninstall
if [ "$UNINSTALL" = 1 ]; then
  old="$(installed_dir || true)"
  say "Stopping the web UI"
  stop_web
  for id in $(find_init_scripts); do
    mid initshutdownscript.delete "$id" >/dev/null && say "Removed startup entry $id"
  done
  for id in $(mid cronjob.query | pyj '
for j in json.load(sys.stdin):
    if sys.argv[1] in (j.get("description") or "") or "appsync.py" in (j.get("command") or ""): print(j["id"])' "$TAG"); do
    mid cronjob.delete "$id" >/dev/null && say "Removed sync schedule (cron job $id)"
  done
  say "Uninstalled. Nothing on either NAS's pools was touched: replicated datasets, snapshots and apps stay."
  [ -n "$old" ] && echo "    The files are still in $old. To delete them too: rm -r '$old'"
  exit 0
fi

# ---------------------------------------------------------------- where to install
if [ -z "$DIR" ]; then DIR="$(installed_dir || true)"; fi
if [ -n "$DIR" ] && [ -f "$DIR/appsync_web.py" ]; then
  say "Updating the existing install in $DIR"
else
  if [ -z "$DIR" ]; then
    if [ -z "$POOL" ]; then
      mapfile -t pools < <(mid pool.query | pyj 'print("\n".join(p["name"] for p in json.load(sys.stdin)))')
      [ "${#pools[@]}" -gt 0 ] || die "No pools found. Create a pool first."
      if [ "${#pools[@]}" -eq 1 ]; then POOL="${pools[0]}"
      else POOL="$(ask "Install on which pool? (${pools[*]})" "${pools[0]}")"; fi
    fi
    [ -d "$MNT/$POOL" ] || die "Pool $POOL is not mounted at $MNT/$POOL."
    DIR="$MNT/$POOL/scripts/appsync"
  fi
  case "$DIR" in "$MNT"/*/*) ;; *) die "Install inside a pool ($MNT/<pool>/...) so it survives TrueNAS updates." ;; esac
  say "Installing into $DIR"
fi

# ---------------------------------------------------------------- get the files
# From a clone: use its files. Piped from curl, or re-run from the install dir: download the latest.
SRC="" here=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; fi
if [ -n "$here" ] && [ -f "$here/appsync_web.py" ] && [ -f "$here/web/app.js" ] && ! [ "$here" -ef "$DIR" ]; then
  SRC="$here"
  say "Using the files in $SRC"
else
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  url="https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH"
  say "Downloading $REPO ($BRANCH)"
  if ! curl -fsSL "$url" | tar -xz -C "$TMP" --strip-components=1; then
    die "Download failed. If the repository is private, clone it instead and run the installer from the clone:
    git clone https://github.com/$REPO.git && cd ${REPO#*/} && sudo ./install.sh"
  fi
  SRC="$TMP"
fi
for f in "${FILES[@]}"; do [ -f "$SRC/$f" ] || die "Missing $f in $SRC"; done
mkdir -p "$DIR/web"
for f in "${FILES[@]}"; do install -m 0644 "$SRC/$f" "$DIR/$f"; done
chmod 0755 "$DIR/appsync.py" "$DIR/appsync_web.py" "$DIR/install.sh"
rm -f "$DIR/web/theme.js"   # from versions with several looks
chmod 0700 "$DIR"
CFG="$DIR/appsync.json"

# ---------------------------------------------------------------- config
if [ ! -f "$CFG" ]; then
  while [ -z "$DEST" ]; do
    DEST="$(ask "Destination NAS hostname or IP (the standby)" "")"
    [ -n "$DEST" ] || [ -n "$TTY" ] || die "Give the destination with --dest HOST."
  done
  DEST_USER="$(ask "SSH user on the destination" "$DEST_USER")"
  tls=0; [ -f "$CERT" ] && [ -f "$KEY" ] && tls=1
  python3 - "$CFG" "$DEST" "$DEST_USER" "$DIR/id_ed25519" "$PORT" "$tls" "$CERT" "$KEY" <<'EOF'
import json, os, sys
path, host, user, key, port, tls, cert, keyf = sys.argv[1:]
web = {"listen": "0.0.0.0", "port": int(port)}
if tls == "1":
    web.update(tls_cert=cert, tls_key=keyf)
cfg = {"destination": {"host": host, "user": user, "port": 22, "ssh_key": key, "sudo": user != "root"},
       "apps": ["*"], "exclude": [], "dataset_map": {}, "quiesce": "none", "quiesce_per_app": {},
       "keep_snapshots": 3, "raw_send": False, "allow_overwrite": False, "version_fallback": True,
       "value_overrides": {}, "healthcheck_url": None, "web": web}
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
EOF
  say "Wrote $CFG (change everything else in the web UI's Settings tab)"
else
  python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$CFG" || die "$CFG is not valid JSON; fix or move it, then re-run."
  chmod 0600 "$CFG"
  say "Kept your settings in $CFG"
fi

# ---------------------------------------------------------------- SSH key
NEWKEY=0
if [ ! -f "$DIR/id_ed25519" ]; then
  ssh-keygen -q -t ed25519 -N '' -C "$TAG@$(hostname)" -f "$DIR/id_ed25519"
  NEWKEY=1
  say "Created an SSH key for reaching the destination"
fi
chmod 0600 "$DIR/id_ed25519"

# ---------------------------------------------------------------- web UI password
has_pw() { python3 -c "import json,sys; sys.exit(0 if (json.load(open(sys.argv[1])).get('web') or {}).get('password_hash') else 1)" "$CFG"; }
if ! has_pw; then
  if [ -n "$TTY" ]; then
    say "Choose a password for the web UI (at least 10 characters)"
    for _ in 1 2 3; do
      python3 "$DIR/appsync_web.py" -c "$CFG" --set-password </dev/tty && break || true
    done
  fi
  has_pw || { START=0; warn "No web UI password set, so the web UI was not started. Set one, then re-run the installer:
    python3 $DIR/appsync_web.py -c $CFG --set-password"; }
fi

# ---------------------------------------------------------------- startup entry and service
URL=""
if [ "$START" = 1 ]; then
  # RestartSec=10 keeps it retrying until its pool is readable (e.g. an encrypted pool unlocked after boot):
  # systemd only gives up after 5 starts within 10 seconds, which a 10-second wait never reaches.
  CMD="systemd-run --unit=$UNIT -p Restart=always -p RestartSec=10 /usr/bin/python3 $DIR/appsync_web.py -c $CFG"
  payload="$(python3 -c 'import json,sys; print(json.dumps({"type": "COMMAND", "command": sys.argv[1], "when": "POSTINIT", "enabled": True, "timeout": 10, "comment": sys.argv[2]}))' "$CMD" "$TAG web UI")"
  mapfile -t ids < <(find_init_scripts)
  if [ "${#ids[@]}" -gt 0 ]; then
    mid initshutdownscript.update "${ids[0]}" "$payload" >/dev/null
    for id in "${ids[@]:1}"; do mid initshutdownscript.delete "$id" >/dev/null; done
  else
    mid initshutdownscript.create "$payload" >/dev/null
  fi
  say "Registered the web UI under System > Advanced > Init/Shutdown Scripts"

  stop_web
  systemd-run --quiet --unit="$UNIT" -p Restart=always -p RestartSec=10 /usr/bin/python3 "$DIR/appsync_web.py" -c "$CFG"
  read -r scheme port < <(python3 -c "import json,sys; w=json.load(open(sys.argv[1])).get('web') or {}; print('https' if w.get('tls_cert') else 'http', w.get('port', 8765))" "$CFG")
  python3 - "$port" <<'PY' || die "The web UI didn't come up on port $port. See: journalctl -u $UNIT -n 50"
import socket, sys, time
for _ in range(40):
    try:
        socket.create_connection(("127.0.0.1", int(sys.argv[1])), 0.5).close(); sys.exit(0)
    except OSError:
        time.sleep(0.25)
sys.exit(1)
PY
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  URL="$scheme://${ip:-<nas-ip>}:$port/"
fi

# ---------------------------------------------------------------- what's next
host="$(python3 -c "import json,sys; d=json.load(open(sys.argv[1]))['destination']; print(d.get('user','root') + '@' + d['host'])" "$CFG")"
echo
say "Done."
[ -n "$URL" ] && echo "    Web UI: $URL  (keep it on your LAN or VPN; never port-forward it)"
if [ "$NEWKEY" = 1 ]; then
  cat <<EOF

    One step left, on the DESTINATION NAS's web UI:
      1. Credentials > Users > ${host%@*} > Edit. On 25.10 and later, tick "SSH Access", then paste this
         into "Public SSH Key" (on 24.10 and 25.04 the field is "Authorized Keys"):

         $(cat "$DIR/id_ed25519.pub")

EOF
  n=2
  if [ "${host%@*}" != root ]; then
    echo "      2. In the same form, tick \"Allow all sudo commands with no password\" (zfs recv and midclt need root)."
    n=3
  fi
  echo "      $n. System > Services: turn on SSH."
  echo "    Then use \"Test connection\" in the web UI's Settings tab."
fi
echo
if [ "$SRC" = "$here" ] && [ -d "$here/.git" ]; then
  echo "    Update later with: cd $here && git pull && sudo ./install.sh"
else
  echo "    Update later by running this installer again."
fi
echo "    Remove with: sudo $DIR/install.sh --uninstall"
