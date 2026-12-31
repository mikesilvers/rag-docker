#!/usr/bin/env bash
# Encrypted backup of this stack's data volumes (#848).
#
# Each volume is streamed through tar and age in a container and written as
# <volume>-<timestamp>.tgz.age, encrypted to a new age X25519 key pair of its
# own; the secret key goes in <volume>-<timestamp>.key beside it (mode 0600).
# Nothing unencrypted is written. The stack's running containers are stopped
# first (never removed: no `down`, no `-v`), and stay stopped unless --restart
# is given. See README "Backing up and restoring".
#
# Usage: scripts/backup.sh [--prefix <name>] [--dir <folder>] [--yes] [--restart]
set -u
umask 077
. "$(dirname "$0")/backup-common.sh"

usage() {
  cat <<USAGE
Usage: scripts/backup.sh [--prefix <name>] [--dir <folder>] [--yes] [--restart]

  --prefix <name>  the compose project whose volumes to back up (the part of the
                   volume names before '_'); detected when not given
  --dir <folder>   where to create the backup folder (default ~/rag-docker-backups)
  --yes            don't ask for confirmation (needs --prefix)
  --restart        start the services it stopped again afterwards, also when the
                   backup fails (without it the stack stays stopped)
USAGE
}

given_prefix=
dir=
restart=no
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) [ $# -ge 2 ] || { usage >&2; exit 2; }; given_prefix=$2; shift 2 ;;
    --dir) [ $# -ge 2 ] || { usage >&2; exit 2; }; dir=$2; shift 2 ;;
    --yes) RB_YES=yes; shift ;;
    --restart) restart=yes; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done
[ "$RB_YES" = yes ] && [ -z "$given_prefix" ] && rb_die "--yes needs --prefix <name>, so a detected prefix is never used unconfirmed"

# Runs docker compose on the stack as it was started (RB_START_DIR and
# RB_START_FILES). Its output is hidden: its errors can quote values from .env.
compose_run() {
  local f
  local files=()
  rb_compose_files
  for f in "${RB_FILES[@]}"; do
    files+=(-f "$f")
  done
  docker compose -p "$RB_PREFIX" --project-directory "$RB_START_DIR" "${files[@]}" "$@" </dev/null >/dev/null 2>&1
}

# For --restart: sets `services` to the services to start again, the running
# ones, and stops the script when it could not start them again. One-off
# containers (docker compose run) are not started again.
services=
restart_check() {
  local ids
  services=
  ids=$(rb_running) || rb_die "could not list the containers of project '$RB_PREFIX'. Nothing was changed."
  [ -n "$ids" ] || return 0
  rb_start_info || rb_die "--restart can't tell how to start the stack again: the running containers of project '$RB_PREFIX' don't all name the same compose files. This happens after a switch of modes (another set of -f files), which leaves some containers as they were. Start the stack once with its -f files and 'up -d --force-recreate --remove-orphans', or run the backup without --restart. Nothing was changed."
  compose_run config -q || rb_die "--restart can't start the stack again: Docker Compose can't read the files it was started with.
To see why, run this in $RB_START_DIR:
  $(rb_compose_command config -q)
Nothing was changed."
  # shellcheck disable=SC2086
  services=$(docker inspect --format '{{if ne (index .Config.Labels "com.docker.compose.oneoff") "True"}}{{index .Config.Labels "com.docker.compose.service"}}{{end}}' $ids) ||
    rb_die "could not read the containers of project '$RB_PREFIX'. Nothing was changed."
  services=$(printf '%s\n' "$services" | grep -v '^$' | sort -u | tr '\n' ' ')
  services=${services% }
}

# The EXIT trap while the stack is stopped, so it is started again whether the
# backup worked, failed or was interrupted. Keeps the script's exit status.
stopping=
start_again() {
  local status=$? ids
  trap - EXIT
  # A signal can arrive while a step's output is redirected into an archive.
  exec >&3 2>&4
  # Ctrl-C now ends only a start that hangs, and the message below still comes.
  trap : INT TERM HUP
  if [ -n "$stopping" ]; then
    # Interrupted while stopping: Docker may still be stopping containers, and a
    # start now would be undone. Wait for it.
    ids=$(rb_running)
    # shellcheck disable=SC2086
    [ -z "$ids" ] || docker stop $ids >/dev/null 2>&1
  fi
  # shellcheck disable=SC2086
  if compose_run start $services; then
    echo "Started again: $services"
  else
    {
      echo "$RB_NAME: the stack could NOT be started again."
      rb_start_hint
    } >&2
    [ "$status" != 0 ] || status=1
  fi
  exit "$status"
}

rb_need_docker
rb_image
rb_prefix "$given_prefix"

found=
for v in $RB_VOLUMES; do
  if rb_exists "$v"; then
    found="$found $v"
  else
    echo "$v: no volume ${RB_PREFIX}_$v, skipped"
  fi
done
if [ -z "$found" ]; then
  candidates=$(rb_candidates)
  echo "$RB_NAME: no volume of project '$RB_PREFIX'. Nothing was changed." >&2
  echo "Projects with rag-docker volumes: ${candidates:-none}" >&2
  echo "Pass the right one with --prefix <name>." >&2
  exit 1
fi

parent=${dir:-$HOME/rag-docker-backups}
abs=$(rb_abspath "$parent") || rb_die "can't use '$parent' (a '.' or '..' in a folder that doesn't exist yet)"
case "$abs" in *:*) rb_die "the backup folder's path can't contain ':' (docker's mount separator): $abs" ;; esac
inside="$abs is inside the git checkout; write backups outside it (the default is ~/rag-docker-backups) or under its ignored backups/ folder"
allowed=
case "$abs/" in
  "$RB_ROOT/backups/"*) allowed=yes ;;
  "$RB_ROOT/"*) rb_die "$inside" ;;
esac
# The same check through the filesystem, so a path that names the checkout in
# another case (macOS's default filesystem ignores case) is refused too: each
# existing folder of the path, deepest first, is compared with backups/ and
# with the checkout as the same file (device and inode).
p=$abs
while [ -z "$allowed" ]; do
  if [ -d "$p" ]; then
    [ "$p" -ef "$RB_ROOT/backups" ] && break
    [ "$p" -ef "$RB_ROOT" ] && rb_die "$inside"
  fi
  case "$p" in /|'') break ;; esac
  p=$(dirname "$p")
done
[ ! -e "$abs" ] || [ -d "$abs" ] || rb_die "$abs exists and is not a folder"
ts=$(date -u +%Y%m%dT%H%M%SZ)
run="$abs/${RB_PREFIX}-$ts"
[ ! -e "$run" ] || rb_die "$run already exists"

echo "Back up project '$RB_PREFIX' into $run:"
for v in $found; do
  n=$(rb_count "$v") || rb_die "could not read volume ${RB_PREFIX}_$v"
  rb_volume_list_line "$v" "$n"
done
[ "$restart" = no ] || restart_check
if [ -n "$services" ]; then
  echo "The stack's running containers will be stopped (not removed), and started again after the backup."
else
  echo "The stack's running containers will be stopped (not removed)."
  [ "$restart" = no ] || echo "No service of project '$RB_PREFIX' is running, so there is nothing to start again."
fi
rb_confirm "Go on?"
# Again: the prompt may have waited a long time.
[ "$restart" = no ] || restart_check

mkdir -p "$abs" && mkdir "$run" || rb_die "could not create $run"
if [ -n "$services" ]; then
  stopping=yes
  exec 3>&1 4>&2
  trap start_again EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
else
  rb_start_info || true
fi
rb_stop
stopping=

failed=
for v in $found; do
  key="$run/$v-$ts.key"
  arc="$run/$v-$ts.tgz.age"
  tmp="$arc.tmp"
  # A new key pair for this volume only: the secret key goes straight into its
  # file, and only the recipient (the public key) is passed to the next step.
  # age-keygen's stderr (the public key, or Docker's error) is kept to show it
  # if the step fails; the later steps' stderr goes straight through.
  keyerr=
  if keyerr=$( (set -o noclobber; rb_run "$RB_IMAGE" age-keygen 2>&1 >"$key") ) && keyerr= &&
    recipient=$(rb_run -i "$RB_IMAGE" age-keygen -y <"$key") &&
    case "$recipient" in age1*) true ;; *) false ;; esac &&
    rb_run -v "${RB_PREFIX}_$v:/data:ro" "$RB_IMAGE" \
      sh -c 'set -o pipefail; tar czf - -C /data --exclude "./.rag-docker-restore.*" . | age -r "$1"' sh "$recipient" >"$tmp" &&
    n=$(rb_run -i -v "$key:/run/age.key:ro" "$RB_IMAGE" \
      sh -c 'set -o pipefail; age -d -i /run/age.key | tar tzf - | wc -l' <"$tmp") &&
    mv "$tmp" "$arc"; then
    echo "$v: $(echo "$n" | tr -d ' ') entries -> $arc, key $key"
  else
    echo "$v: backup FAILED"
    rb_show_error "$keyerr"
    rm -f "$tmp" "$key"
    failed="$failed $v"
  fi
done

cat <<DONE

Backup folder: $run

KEEP THE KEYS APART. Each archive (.tgz.age) opens only with its own key file
(.key). Anyone who has both can read everything in that volume, password hashes
and sessions included. Move the .key files somewhere other than the archives:
another disk, or a password manager. Without its key an archive can't be
restored.

Delete backups you no longer need, keys included, for example:
  rm -r "$run"

To restore, give each archive with its key:
  scripts/restore.sh --prefix $RB_PREFIX <volume>-$ts.tgz.age <volume>-$ts.key ...

DONE
[ -n "$services" ] || rb_start_hint
if [ -n "$failed" ]; then
  echo "$RB_NAME: backup FAILED for:$failed" >&2
  exit 1
fi
