#!/usr/bin/env bash
#
# Build a fully self-contained OFFLINE bundle of this project.
#
#   bash package-offline.sh [--telemetry] [output.tar]
#
# Unlike package.sh (source only, ~1.3 MB, needs the internet on first run),
# this bundle contains everything required to run with NO network access:
#
#   * the source tree: the files git tracks in the current commit (HEAD),
#     built with `git archive`, exactly as package.sh does. Untracked and
#     ignored files and uncommitted changes are left out (#384).
#   * all five Docker images, pre-built (docker save), and the age image that
#     scripts/backup.sh and scripts/restore.sh run in (#852), so backups work
#     on the target with no network
#   * the Ollama model weights (by default llama3.1:8b + nomic-embed-text; a
#     different build or answer LLM too, #671), the whole model volume: a model
#     left in it, such as phi3.5 from before 1.2.1, is carried too
#
# About 7.7 GB (2.5 GB images + 5.2 GB model weights) with both models present,
# estimated from the parts (4.6 GB was measured when the LLM was the 2.2 GB
# phi3.5). Build it on a machine where the stack already works,
# then move the file to the target Mac and run install-offline.sh there.

set -euo pipefail
cd "$(dirname "$0")"

# git archive works on the repository, so this directory must be the top level
# of a git checkout. Checked first, before any image or volume is touched.
TOP="$(git rev-parse --show-toplevel 2>/dev/null)" || TOP=""
if [ -z "$TOP" ] || [ "$(cd "$TOP" && pwd -P)" != "$(pwd -P)" ]; then
  echo "ERROR: $(pwd) is not the top level of a git checkout. package-offline.sh archives the tracked files of the current commit with git archive; run it in a clone of the repository." >&2
  exit 1
fi

TELEMETRY=0
if [ "${1:-}" = --telemetry ]; then TELEMETRY=1; shift; fi
[ "$#" -le 1 ] || { echo "Usage: bash package-offline.sh [--telemetry] [output.tar]" >&2; exit 2; }
OUT="${1:-rag-docker-offline.tar}"
OUT="$(cd "$(dirname "$OUT")" && pwd)/$(basename "$OUT")"   # absolute

if [ "$TELEMETRY" = 1 ]; then
  command -v python3 >/dev/null 2>&1 \
    || { echo "ERROR: --telemetry requires Python 3.11 or newer to prepare the bundled Collector." >&2; exit 1; }
  python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
    || { echo "ERROR: --telemetry requires Python 3.11 or newer to prepare the bundled Collector." >&2; exit 1; }
fi

# The MCP server is parked (see docker-compose.yml). Its image is deliberately
# NOT bundled: nothing in the stack uses it, and requiring it here would make
# packaging fail on a machine that has never built it. Re-add
# rag-docker-mcp:latest when the MCP server is brought back.
IMAGES=(
  rag-docker-api:latest
  rag-docker-ui:latest
  semitechnologies/weaviate:1.40.2
  ollama/ollama:0.3.14
  nginx:1.29-alpine
)

echo "==> Checking prerequisites"
for img in "${IMAGES[@]}"; do
  docker image inspect "$img" >/dev/null 2>&1 \
    || { echo "ERROR: image '$img' not found locally. Run 'docker compose build' and 'docker compose up -d' first." >&2; exit 1; }
done

# Resolve the compose project so we read the right volume.
PROJECT="$(docker compose config --format json | tr -d ' \n' | sed -n 's/^{"name":"\([^"]*\)".*/\1/p')"
[ -n "$PROJECT" ] || PROJECT="$(basename "$PWD" | tr '[:upper:]' '[:lower:]')"
MODELVOL="${PROJECT}_ollama_models"
docker volume inspect "$MODELVOL" >/dev/null 2>&1 \
  || { echo "ERROR: volume '$MODELVOL' not found. Start the stack once so the models download." >&2; exit 1; }

# The volume must hold every model ollama/entrypoint.sh pulls, or the offline
# target would try to download the missing one (#647: an install from before
# llama3.1:8b became the default holds only phi3.5). The names are the ones the
# entrypoint resolves from the LLM settings compose gives the ollama service
# (#671), read as the CI model cache reads them. A name is read from the right,
# as Ollama does (#772, #824): the tag is what follows the last ":" of the last
# path segment, else "latest", so a port in a host is not a tag. A model with one
# segment is under registry.ollama.ai/library/<name>, one with two (`user/model`,
# and `hf.co/model`, whatever its first segment) under registry.ollama.ai/<user>/
# <model>, and one with three or more, the first a host with its port if it has
# one (`hf.co/user/model`), under that host's own manifest directory.
MODELS="$(bash ollama/compose-models.sh)" \
  || { echo "ERROR: could not read the model names (ollama/compose-models.sh)." >&2; exit 1; }
MODELS="$(echo $MODELS)"   # one line, space-separated
# shellcheck disable=SC2086  # one argument per model name
MISSING="$(docker run --rm --network none --entrypoint sh \
  -v "$MODELVOL":/models:ro \
  ollama/ollama:0.3.14 \
  -c 'for m in "$@"; do
        n=$m; t=latest
        case "${m##*/}" in *:*) n=${m%:*}; t=${m##*:} ;; esac
        case "$n" in
          */*/*) p=$n ;;
          */*) p=registry.ollama.ai/$n ;;
          *) p=registry.ollama.ai/library/$n ;;
        esac
        [ -f "/models/models/manifests/$p/$t" ] || echo "$m"
      done' sh $MODELS)" \
  || { echo "ERROR: could not read the models in volume '$MODELVOL'." >&2; exit 1; }
if [ -n "$MISSING" ]; then
  echo "ERROR: volume '$MODELVOL' doesn't hold $(echo $MISSING). Start the stack once (docker compose up -d) and wait until ollama is healthy, so the models download, then run package-offline.sh again." >&2
  exit 1
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/rag-docker/offline"

echo "==> Copying source (tracked files of the current commit)"
# ingest-inbox/.gitkeep and exports/.gitkeep are tracked, so both mount targets
# exist on the target machine; without them Docker creates the directories as
# root and the user cannot drop files into ./ingest-inbox.
git archive --format=tar HEAD | ( cd "$STAGE/rag-docker" && tar xf - )

# The age image, tagged from the bundle's own scripts/age/Dockerfile (the copy
# just archived), so the backup scripts on the target find it and never build.
# It is built here if this machine doesn't have it (this needs the network).
echo "==> Checking the age image for scripts/backup.sh and scripts/restore.sh"
. "$STAGE/rag-docker/scripts/backup-common.sh"
rb_image

echo "==> Saving images (this is the slow part)"
docker save "${IMAGES[@]}" "$RB_IMAGE" | gzip > "$STAGE/rag-docker/offline/images.tar.gz"

if [ "$TELEMETRY" = 1 ]; then
  echo "==> Saving optional pinned collector (Python 3.11+ required)"
  python3 scripts/collector_offline.py package "$STAGE/rag-docker/offline"
fi

echo "==> Exporting model weights from volume '$MODELVOL'"
# Uses the ollama image itself as the tar helper: it ships /usr/bin/tar and is
# already part of the bundle, so no extra image is needed here or on the target.
docker run --rm --entrypoint sh \
  -v "$MODELVOL":/models:ro \
  -v "$STAGE/rag-docker/offline":/out \
  ollama/ollama:0.3.14 \
  -c 'tar czf /out/ollama_models.tar.gz -C /models .'

echo "==> Assembling bundle"
rm -f "$OUT"
tar cf "$OUT" -C "$STAGE" rag-docker

echo
echo "Created $OUT ($(du -h "$OUT" | cut -f1))"
echo "  images:       $(du -h "$STAGE/rag-docker/offline/images.tar.gz" | cut -f1)"
echo "  model weights:$(du -h "$STAGE/rag-docker/offline/ollama_models.tar.gz" | cut -f1)"
echo
echo "On the target Mac (no internet required):"
echo "  tar xf $(basename "$OUT") && cd rag-docker"
if [ "$TELEMETRY" = 1 ]; then
  echo "  bash install-offline.sh --telemetry"
else
  echo "  bash install-offline.sh"
fi
