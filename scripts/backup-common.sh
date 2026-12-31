# Shared by scripts/backup.sh and scripts/restore.sh (#848). Sourced, never run.
#
# Every container these scripts start runs the age image (scripts/age) with no
# network and no log driver: Docker's default log driver would keep a copy of
# what a container writes to stdout, which is a new key or an encrypted stream.
# Written for macOS's /bin/bash 3.2 as well as a Linux bash.

# Every named volume of docker-compose.yml and docker-compose.lan.yml except
# ollama_models, which holds only downloadable models.
RB_VOLUMES="weaviate_data ingest_uploads rag_sources rag_preparation auth_data lan_certs"
RB_NAME=$(basename "$0")
# The checkout, found from this file's own path, so another script can source
# it (package-offline.sh does, for rb_image).
RB_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
RB_YES=no
RB_PREFIX=

rb_die() {
  echo "$RB_NAME: $*" >&2
  exit 1
}

rb_need_docker() {
  command -v docker >/dev/null 2>&1 || rb_die "docker is not on PATH"
}

# The SHA-256 of stdin, in hex: sha256sum where there is one (Linux), else
# shasum (macOS).
rb_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  else
    rb_die "neither sha256sum nor shasum is on PATH"
  fi
}

# Prints the text the age image's tag hashes (#856, #862): the parser
# directives of scripts/age/Dockerfile (the `# key=value` lines at its top,
# up to the first line that isn't one) and its other lines that are neither
# blank nor a comment, in file order; then, for every other entry of
# scripts/age that isn't a folder, in byte order of its path there, the line
# `file <path>` and its content's SHA-256, or `link <path>` and its target.
rb_age_text() {
  local dir="$RB_ROOT/scripts/age" rel target
  awk 'BEGIN { d = 1 }
       d && /^[[:space:]]*#[[:space:]]*[A-Za-z][A-Za-z0-9_-]*[[:space:]]*=/ { print; next }
       { d = 0 }
       /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
       { print }' "$dir/Dockerfile" || return 1
  # The listing runs in a subshell with pipefail, so a failed find, sed or sort
  # fails the function (#937) without setting the option in the caller. The
  # loop runs in a subshell of its own (the last part of a pipeline): `exit`
  # ends it.
  (
    set -o pipefail
    (cd "$dir" && find . ! -type d ! -path ./Dockerfile) | sed 's|^\./||' | LC_ALL=C sort |
      while IFS= read -r rel; do
        if [ -L "$dir/$rel" ]; then
          target=$(readlink "$dir/$rel") || exit 1
          printf 'link %s\n%s\n' "$rel" "$target"
        else
          printf 'file %s\n' "$rel"
          rb_sha256 < "$dir/$rel" || exit 1
        fi
      done
  )
}

# Sets RB_IMAGE, building the image if this machine doesn't have it. The tag
# holds the age package version and the first 12 hex digits of the SHA-256 of
# rb_age_text's text, so a change of any instruction (the two pins included),
# of a parser directive, or of any other file in scripts/age builds a new
# image instead of reusing the old one; an edit of a comment doesn't.
rb_image() {
  local version pinned text hash
  version=$(sed -n 's/^RUN apk add --no-cache age=\([0-9A-Za-z._-]*\)$/\1/p' "$RB_ROOT/scripts/age/Dockerfile")
  [ -n "$version" ] || rb_die "scripts/age/Dockerfile names no age version"
  pinned=$(sed -n 's/^FROM [^@ ]*@sha256:\([0-9a-f]\{12\}\)[0-9a-f]\{52\}$/\1/p' "$RB_ROOT/scripts/age/Dockerfile")
  [ -n "$pinned" ] || rb_die "scripts/age/Dockerfile names no alpine digest"
  text=$(rb_age_text) || exit 1
  hash=$(printf '%s\n' "$text" | rb_sha256) || exit 1
  RB_IMAGE="rag-docker-age:$version-${hash:0:12}"
  if ! docker image inspect "$RB_IMAGE" >/dev/null 2>&1; then
    echo "Building the age image $RB_IMAGE from scripts/age (once; this needs the network)..."
    docker build -q -t "$RB_IMAGE" "$RB_ROOT/scripts/age" >/dev/null ||
      rb_die "could not build the age image $RB_IMAGE; nothing was changed"
  fi
}

rb_run() {
  docker run --rm --network none --log-driver none "$@"
}

# Prints what age or Docker said ($1, captured stderr) to stderr, indented. A
# line holding a secret key is never printed (age doesn't print one; this is a
# second guard).
rb_show_error() {
  printf '%s\n' "$1" | grep -v -e 'AGE-SECRET-KEY-' -e '^[[:space:]]*$' | sed 's/^/  /' >&2
  return 0
}

# Sets RB_PREFIX: --prefix, else the project name Docker Compose itself uses in
# the checkout (a `name:` in a compose file, COMPOSE_PROJECT_NAME, COMPOSE_FILE
# and the folder name all count, #1121). Never a guess: when Compose can't say,
# the script stops. Nothing else Compose prints is shown, errors included: the
# resolved configuration and its messages can hold values from .env.
rb_prefix() {
  local out
  if [ -n "$1" ]; then
    RB_PREFIX=$1
  else
    out=$(cd "$RB_ROOT" && docker compose config 2>/dev/null) || out=
    RB_PREFIX=$(printf '%s\n' "$out" | sed -n 's/^name:[[:space:]]*//p' | tr -d "\"'")
    [ -n "$RB_PREFIX" ] || rb_die "could not get the project name from Docker Compose; pass --prefix <name>.
To see why, run this in $RB_ROOT:
  docker compose config -q
Nothing was changed."
  fi
  printf '%s\n' "$RB_PREFIX" | grep -Eq '^[a-z0-9][a-z0-9_-]*$' ||
    rb_die "'$RB_PREFIX' is not a compose project name (lower-case letters, digits, '_' and '-'); pass --prefix <name>"
}

# The projects that have at least one of these volumes.
rb_candidates() {
  local v
  for v in $RB_VOLUMES; do
    docker volume ls --filter "label=com.docker.compose.volume=$v" --format '{{.Label "com.docker.compose.project"}}'
  done | grep -v '^$' | sort -u | tr '\n' ' '
}

rb_exists() {
  docker volume inspect "${RB_PREFIX}_$1" >/dev/null 2>&1
}

rb_count() {
  rb_run -v "${RB_PREFIX}_$1:/data:ro" "$RB_IMAGE" sh -c 'find /data -mindepth 1 ! -path "/data/.rag-docker-restore.*" | wc -l' | tr -d ' '
}

rb_volume_list_line() {
  if [ "$2" = 0 ]; then
    echo "  ${RB_PREFIX}_$1  (empty)"
  else
    echo "  ${RB_PREFIX}_$1  $2 files and folders"
  fi
}

rb_confirm() {
  local answer
  [ "$RB_YES" = yes ] && return 0
  [ -t 0 ] || rb_die "no terminal to confirm on: run it in a terminal, or pass --prefix <name> --yes. Nothing was changed."
  printf '%s [y/N] ' "$1"
  answer=
  read -r answer || true
  case "$answer" in
    y|yes) ;;
    *) echo "Stopped: nothing was changed."; exit 1 ;;
  esac
}

# The IDs of the project's running containers.
rb_running() {
  docker ps -q --filter "label=com.docker.compose.project=$RB_PREFIX"
}

# Stops the project's running containers, whichever compose files started them.
# Never removes a container or a volume.
rb_stop() {
  local ids count
  # A failed listing isn't "nothing running" (#1139).
  ids=$(rb_running) || rb_die "could not list the containers of project '$RB_PREFIX', so none was stopped"
  if [ -z "$ids" ]; then
    echo "No container of project '$RB_PREFIX' is running."
    return 0
  fi
  count=$(printf '%s\n' "$ids" | wc -l | tr -d ' ')
  echo "Stopping the $count running container(s) of project '$RB_PREFIX'..."
  # shellcheck disable=SC2086
  docker stop $ids >/dev/null || rb_die "could not stop the containers of project '$RB_PREFIX'"
}

# How the stack was started, from the labels Compose puts on its containers (the
# running ones, else the stopped ones): RB_START_DIR is the project folder and
# RB_START_FILES the compose files, separated by commas, and RB_START_PROFILE
# `telemetry` when one of them is the telemetry collector's. Fails, with all
# three empty, when there is no container, a label is missing or the containers
# disagree. Call it before rb_stop.
RB_START_DIR=
RB_START_FILES=
RB_START_PROFILE=
rb_start_info() {
  local ids labels tab
  RB_START_DIR=
  RB_START_FILES=
  RB_START_PROFILE=
  tab=$(printf '\t')
  ids=$(rb_running)
  [ -n "$ids" ] || ids=$(docker ps -aq --filter "label=com.docker.compose.project=$RB_PREFIX")
  [ -n "$ids" ] || return 1
  # shellcheck disable=SC2086
  labels=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}{{"\t"}}{{index .Config.Labels "com.docker.compose.project.config_files"}}' $ids 2>/dev/null) || return 1
  labels=$(printf '%s\n' "$labels" | sort -u)
  case "$labels" in
    *$'\n'*|"$tab"*|*"$tab") return 1 ;;
  esac
  RB_START_DIR=${labels%%"$tab"*}
  RB_START_FILES=${labels#*"$tab"}
  # Compose's labels don't record profiles: a telemetry collector's container
  # means the stack was started with --profile telemetry (#1139).
  # shellcheck disable=SC2086
  if docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' $ids 2>/dev/null |
    grep -qx 'otel-collector'; then
    RB_START_PROFILE=telemetry
  fi
}

# Splits RB_START_FILES into the array RB_FILES.
rb_compose_files() {
  IFS=, read -r -a RB_FILES <<<"$RB_START_FILES"
}

# Prints the docker compose command, to run in RB_START_DIR, for the stack as it
# was started. Compose takes the first file's folder as the project folder, so
# --project-directory is added when that is another one.
rb_compose_command() {
  local f cmd
  rb_compose_files
  cmd="docker compose -p $RB_PREFIX"
  [ "$(dirname "${RB_FILES[0]}")" = "$RB_START_DIR" ] || cmd="$cmd --project-directory ."
  for f in "${RB_FILES[@]}"; do
    case "$f" in
      "$RB_START_DIR"/*) f=${f#"$RB_START_DIR"/} ;;
    esac
    cmd="$cmd -f $(printf '%q' "$f")"
  done
  printf '%s\n' "$cmd $*"
}

rb_start_hint() {
  if [ -n "$RB_START_DIR" ]; then
    echo "The stack is stopped. To start it again, in $RB_START_DIR:"
    echo "  $(rb_compose_command ${RB_START_PROFILE:+--profile "$RB_START_PROFILE"} up -d)"
    return 0
  fi
  echo "The stack is stopped. The script couldn't tell which compose files the stack was started with."
  echo "To start it again, in $RB_ROOT, use the same -f files and any --profile it was"
  echo "started with. For example, with none:"
  echo "  docker compose up -d"
  echo "In LAN mode:"
  echo "  docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d"
}

# The absolute physical path of $1, without creating anything.
rb_abspath() {
  local path=$1 rest=
  case "$path" in /*) ;; *) path="$PWD/$path" ;; esac
  while [ ! -d "$path" ]; do
    rest="/$(basename "$path")$rest"
    path=$(dirname "$path")
  done
  # A '.' or '..' in the part that doesn't exist yet can't be resolved safely.
  case "$rest/" in */./*|*/../*) return 1 ;; esac
  path=$(cd "$path" && pwd -P) || return 1
  [ "$path" = / ] && path=
  printf '%s\n' "$path$rest"
}
