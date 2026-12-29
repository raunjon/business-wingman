#!/usr/bin/env bash
# Wingman on a staging server: a preview per pull request at https://<key>.<domain>, and master at
# https://wingman.<domain>. Installed at /var/www/docker/wingman/preview.sh (see deploy/README.md).
#
#   ./preview.sh up <branch> <source-dir> [--pr <n>] [--sha <sha>] [--open-prs "<n> <n>" [--open-prs-as-of <epoch>]]
#   ./preview.sh staging <source-dir> [--sha <sha>]   # (re)deploy master at wingman.<domain>, data kept
#   ./preview.sh down <key|branch> [--pr <n>]          # e.g. bw-23, or the branch (only if it still owns the slot)
#   ./preview.sh list
#   ./preview.sh prune [--max-age-days 7] [--open-prs "<n> <n>" [--open-prs-as-of <epoch>]]
#   ./preview.sh key <branch> [--pr <n>]               # print the preview key for a branch
#   ./preview.sh --dry-run ...                         # print what would run, change nothing
#
# Usually run by the preview and deploy-staging workflows on the wingman runner.
#
# Routing borrows an existing Traefik: a wildcard *.<domain> reaches it, and it routes any container on its network
# that carries traefik.* labels. PREVIEW_DOMAIN, PREVIEW_NETWORK and PREVIEW_TRAEFIK_CONTAINER say which, from the
# environment (the workflows pass the repository variables) or else from .env on the server.
set -euo pipefail

cd "$(dirname "$0")"

ENV_FILE=$PWD/.env                 # DASHBOARD_PASSWORD, SESSION_SECRET, DRAFTER, ... shared by every container
MASTER_ENV_FILE=$PWD/master.env    # if present, read by master only, after .env: the WhatsApp number's secrets
KNOWLEDGE_DIR=$PWD/knowledge       # if present, master uses it instead of the image's eventco example; the
                                   # dashboard editor saves into it, so user 10001 must be able to write it
APP_PORT=8000                      # `wingman serve` default
HEALTH_PATH=/healthz
STAGING_KEY=wingman
MAX_PREVIEWS=5
MAX_AGE_DAYS=7
LABEL=wingman.preview
LOCK_FILE="${TMPDIR:-/tmp}/wingman-deploy.lock"
HEALTH_TRIES=${PREVIEW_HEALTH_TRIES:-40}
HEALTH_SLEEP=${PREVIEW_HEALTH_SLEEP:-3}

usage() {
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//' | sed '1s/^/Usage: /'
  exit "${1:-0}"
}

dry_run=false

# A setting of this script: $1 from the environment, else from .env on this server (empty counts as unset, since a
# workflow passes an unset repository variable as an empty string).
setting() {
  local value=${!1:-}
  if [ -z "$value" ] && [ -f "$ENV_FILE" ]; then
    value=$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | tr -d "\"'[:space:]")
  fi
  printf '%s' "$value"
}

# A preview's fresh volume starts from a copy of master's database (yes), or empty (no): PREVIEW_COPY_STAGING_DATA,
# yes unless it says no. The copy holds staging's real leads, shown behind the dashboard password.
copy_staging_data() {
  case "$(setting PREVIEW_COPY_STAGING_DATA)" in no|false|0) echo no ;; *) echo yes ;; esac
}

# Where previews are served and routed (see the header). Only a deploy needs them; list, down and prune work without.
load_routing() {
  DOMAIN=$(setting PREVIEW_DOMAIN)
  NETWORK=$(setting PREVIEW_NETWORK)
  TRAEFIK_CONTAINER=$(setting PREVIEW_TRAEFIK_CONTAINER)
}

require_routing() {
  local name
  for name in PREVIEW_DOMAIN PREVIEW_NETWORK PREVIEW_TRAEFIK_CONTAINER; do
    [ -n "$(setting "$name")" ] ||
      die "$name is not set: set it in $ENV_FILE (see deploy/preview.env.example) or as a repository variable."
  done
}

# Echoes to stderr so the line still shows when the command's own output is discarded.
run() {
  echo "+ $*" >&2
  $dry_run || "$@"
}

die() { echo "$*" >&2; exit 1; }

# BW-23-dockerfile -> bw-23 (the first BW-<n> that starts a word; leading zeros dropped). A branch without a ticket
# number falls back to its PR: pr-<n>.
key_for() {
  local branch=$1 pr=${2:-} match
  match=$(printf '%s' "$branch" | grep -oiE '(^|[^a-z0-9])bw-[0-9]+' | head -n 1 | grep -oiE 'bw-[0-9]+' || true)
  if [ -n "$match" ]; then
    echo "bw-$((10#${match#*-}))"
  elif [ -n "$pr" ]; then
    echo "pr-$pr"
  else
    die "Branch '$branch' has no BW-<number> in its name and no PR was given; previews are keyed by ticket or PR."
  fi
}

container_for() { echo "wingman-$1"; }
image_for() { echo "wingman/app:$1"; }
volume_for() { echo "wingman-$1-data"; }
url_for() { if [ -n "$DOMAIN" ]; then echo "https://$1.$DOMAIN"; else echo "$1"; fi; }

# One line per existing preview container (not staging): key|branch|pr|built-at.
previews() {
  docker ps -a --filter "label=$LABEL.key" --format \
    "{{.Label \"$LABEL.key\"}}|{{.Label \"$LABEL.branch\"}}|{{.Label \"$LABEL.pr\"}}|{{.Label \"$LABEL.built-at\"}}"
}

cmd_list() {
  local now key branch pr built
  now=$(date +%s)
  printf '%-10s %-45s %-5s %-6s %s\n' KEY BRANCH PR AGE URL
  previews | while IFS='|' read -r key branch pr built; do
    [ -n "$key" ] || continue
    printf '%-10s %-45s %-5s %-6s %s\n' "$key" "$branch" "${pr:--}" "$(( (now - ${built:-$now}) / 3600 ))h" "$(url_for "$key")"
  done
  if docker ps -a --format '{{.Names}}' | grep -qx "$(container_for "$STAGING_KEY")"; then
    printf '%-10s %-45s %-5s %-6s %s\n' "$STAGING_KEY" master - - "$(url_for "$STAGING_KEY")"
  fi
}

slot() { previews | awk -F'|' -v k="$1" '$1 == k' | head -n 1; }

# One build or removal at a time.
take_lock() {
  $dry_run && return 0
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "==> Another wingman deploy or preview is running; waiting for it to finish"
    flock 9
  fi
}

remove_preview() {
  echo "==> Removing $1 ($(url_for "$1"))"
  run docker rm -f "$(container_for "$1")" >/dev/null
  run docker volume rm "$(volume_for "$1")" >/dev/null 2>&1 || true
  run docker image rm "$(image_for "$1")" >/dev/null 2>&1 || true
}

# Remove previews older than $1 days and, when $2 is "yes", PR previews whose PR isn't in the open list $3. $4 is
# when that list was taken (epoch, or empty): a preview built after it may belong to a PR the list missed.
prune_previews() {
  local max_days=$1 check_prs=$2 open_prs=$3 as_of=${4:-} now key branch pr built reason
  now=$(date +%s)
  previews | while IFS='|' read -r key branch pr built; do
    [ -n "$key" ] || continue
    reason=""
    if [ "$check_prs" = yes ] && [ -n "$pr" ] && { [ -z "$as_of" ] || [ "${built:-0}" -le "$as_of" ]; }; then
      case " $open_prs " in *" $pr "*) ;; *) reason="PR #$pr is closed" ;; esac
    fi
    if [ -z "$reason" ] && [ $(( now - ${built:-$now} )) -gt $(( max_days * 86400 )) ]; then
      reason="not rebuilt in $max_days days"
    fi
    if [ -n "$reason" ]; then
      echo "    $key ($branch): $reason"
      remove_preview "$key"
    fi
  done
}

# Fills preview $1's fresh volume $2 with a copy of master's database, using the preview's image $3 (its `wingman
# copy-db` opens master's file read-only and makes a consistent snapshot). Any reason not to copy (no master data
# yet, master's schema newer than the branch, an image from before copy-db) leaves the preview to start empty.
seed_from_staging() {
  local key=$1 volume=$2 image=$3 staging_volume status=0
  staging_volume=$(volume_for "$STAGING_KEY")
  if ! $dry_run && ! docker volume inspect "$staging_volume" >/dev/null 2>&1; then
    echo "    $STAGING_KEY has no data volume yet; $key starts empty"
    return 0
  fi
  echo "==> Copying $STAGING_KEY's database into $key"
  run docker run --rm --network none \
    -v "$staging_volume:/from" \
    -v "$volume:/data" \
    "$image" wingman copy-db /from/wingman.db /data/wingman.db || status=$?
  case "$status" in
    0) ;;
    3) echo "    $key starts empty" ;;
    *) echo "    The copy failed (exit $status); $key starts empty" ;;
  esac
}

# Waits until Traefik answers $HEALTH_PATH for Host $1, which proves the container is up and routed.
wait_healthy() {
  local host=$1 try
  # 127.0.0.1, not localhost: busybox wget may pick ::1.
  for try in $(seq 1 "$HEALTH_TRIES"); do
    if docker exec "$TRAEFIK_CONTAINER" wget -qO- --header "Host: $host" "http://127.0.0.1$HEALTH_PATH" >/dev/null 2>&1; then
      return 0
    fi
    [ "$try" -lt "$HEALTH_TRIES" ] && sleep "$HEALTH_SLEEP"
  done
  return 1
}

# Build $source_dir as $key and (re)start its container; $3 = yes also empties its data volume; $4 is a knowledge
# folder on this server to mount over the image's, or empty. Extra `docker run` labels come after the arguments.
# Nothing running is touched until the new image has built and passed `wingman check` on that knowledge, so a
# failed build or broken knowledge leaves the current container (and its data) as it was.
build_and_run() {
  local key=$1 source_dir=$2 reset_data=$3 knowledge_dir=$4
  shift 4
  local labels=("$@")
  local container image host volume
  local knowledge_mount=() check_mount=()
  local env_files=(--env-file "$ENV_FILE")
  container=$(container_for "$key")
  image=$(image_for "$key")
  volume=$(volume_for "$key")
  [ -f "$ENV_FILE" ] || die "Missing $ENV_FILE (copy deploy/preview.env.example there and fill it in)."
  require_routing
  host="$key.$DOMAIN"

  [ -f "$source_dir/Dockerfile" ] || die "$source_dir has no Dockerfile; nothing to deploy."
  # Previews never get master's secrets: a PR's code must not hold the number's token.
  if [ "$key" = "$STAGING_KEY" ] && [ -f "$MASTER_ENV_FILE" ]; then
    env_files+=(--env-file "$MASTER_ENV_FILE")
  fi

  echo "==> Building $image from $source_dir"
  run docker build "${labels[@]}" -t "$image" "$source_dir"

  if [ -n "$knowledge_dir" ]; then
    # Writable for the app: the dashboard's knowledge editor saves and restores into it (BW-58/59).
    knowledge_mount=(-v "$knowledge_dir:/app/knowledge")
    check_mount=(-v "$knowledge_dir:/app/knowledge:ro")
    echo "==> Checking $knowledge_dir"
    # With the .env, so a knowledge folder whose offerings come from an API can send OFFERINGS_API_TOKEN.
    run docker run --rm "${env_files[@]}" "${check_mount[@]}" "$image" wingman check /app/knowledge ||
      die "wingman check failed on $knowledge_dir; $container was left as it was."
  fi

  # A volume that's new (first deploy) or about to be emptied starts from master's data, if wanted.
  local fresh=no
  if [ "$reset_data" = yes ] || ! docker volume inspect "$volume" >/dev/null 2>&1; then fresh=yes; fi

  echo "==> Starting $container"
  run docker rm -f "$container" >/dev/null 2>&1 || true
  if [ "$reset_data" = yes ]; then
    run docker volume rm "$volume" >/dev/null 2>&1 || true
  fi
  if [ "$key" != "$STAGING_KEY" ] && [ "$fresh" = yes ] && [ "$(copy_staging_data)" = yes ]; then
    seed_from_staging "$key" "$volume" "$image"
  fi
  run docker run -d --name "$container" --network "$NETWORK" --restart unless-stopped \
    "${env_files[@]}" \
    -e "DATABASE_URL=sqlite:////data/wingman.db" \
    -e "PUBLIC_BASE_URL=https://$host" \
    -v "$volume:/data" \
    "${knowledge_mount[@]}" \
    "${labels[@]}" \
    --label "traefik.enable=true" \
    --label "traefik.http.routers.wingman-$key.rule=Host(\`$host\`)" \
    --label "traefik.http.routers.wingman-$key.entrypoints=web" \
    --label "traefik.http.services.wingman-$key.loadbalancer.server.port=$APP_PORT" \
    "$image" >/dev/null

  if ! $dry_run; then
    echo "==> Waiting for $HEALTH_PATH through Traefik"
    if ! wait_healthy "$host"; then
      echo "    $key is not healthy. Logs: docker logs --tail=50 $container" >&2
      exit 1
    fi
  fi
  echo "==> Ready"
  url_for "$key"
}

cmd_up() {
  local branch="" source_dir="" pr="" sha="" open_prs="" check_prs=no as_of=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --pr) [ $# -ge 2 ] || usage 1; pr=$2; shift 2 ;;
      --sha) [ $# -ge 2 ] || usage 1; sha=$2; shift 2 ;;
      --open-prs) [ $# -ge 2 ] || usage 1; open_prs=$2; check_prs=yes; shift 2 ;;
      --open-prs-as-of) [ $# -ge 2 ] || usage 1; as_of=$2; shift 2 ;;
      -*) echo "Unknown option: $1" >&2; usage 1 ;;
      *) if [ -z "$branch" ]; then branch=$1; elif [ -z "$source_dir" ]; then source_dir=$1; else usage 1; fi; shift ;;
    esac
  done
  [ -n "$branch" ] && [ -n "$source_dir" ] || usage 1
  # Labels are read back as key|branch|pr|built-at, so a "|" (legal in git) would break every preview's listing.
  [[ "$branch" =~ ^[A-Za-z0-9._/-]+$ ]] ||
    die "Branch '$branch' has characters previews don't support; use letters, digits, '.', '_', '-' and '/'."
  [ -z "$pr" ] || [[ "$pr" =~ ^[0-9]+$ ]] || die "--pr must be a number."

  local key current others
  key=$(key_for "$branch" "$pr")
  [ "$key" != "$STAGING_KEY" ] || die "'$STAGING_KEY' is reserved for master."

  take_lock

  echo "==> Pruning old previews"
  prune_previews "$MAX_AGE_DAYS" "$check_prs" "$open_prs" "$as_of"

  others=$(previews | awk -F'|' -v k="$key" '$1 != "" && $1 != k { print $1 " (" $2 ")" }')
  if [ -n "$others" ] && [ "$(printf '%s\n' "$others" | wc -l)" -ge "$MAX_PREVIEWS" ]; then
    echo "Already $MAX_PREVIEWS previews running; remove one first (./preview.sh down <key>):" >&2
    printf '%s\n' "$others" | sed 's/^/    /' >&2
    exit 1
  fi

  local reset_data=no
  current=$(slot "$key" | cut -d'|' -f2)
  if [ -n "$current" ] && [ "$current" != "$branch" ]; then
    echo "==> $key is in use: replacing $current with $branch once it builds (its data is reset)"
    reset_data=yes
  fi

  build_and_run "$key" "$source_dir" "$reset_data" "" \
    --label "$LABEL.key=$key" \
    --label "$LABEL.branch=$branch" \
    --label "$LABEL.sha=$sha" \
    --label "$LABEL.pr=$pr" \
    --label "$LABEL.built-at=$(date +%s)"
}

cmd_staging() {
  local source_dir="" sha=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --sha) [ $# -ge 2 ] || usage 1; sha=$2; shift 2 ;;
      -*) echo "Unknown option: $1" >&2; usage 1 ;;
      *) [ -z "$source_dir" ] || usage 1; source_dir=$1; shift ;;
    esac
  done
  [ -n "$source_dir" ] || usage 1

  local knowledge_dir=""
  [ -d "$KNOWLEDGE_DIR" ] && knowledge_dir=$KNOWLEDGE_DIR

  take_lock
  # Not labelled $LABEL.key, so prune and list-as-preview never touch it; its data volume survives redeploys.
  # Previews always use the image's example knowledge; only master reads the server's knowledge folder.
  build_and_run "$STAGING_KEY" "$source_dir" no "$knowledge_dir" \
    --label "wingman.staging=true" \
    --label "wingman.staging.sha=$sha" \
    --label "wingman.staging.built-at=$(date +%s)"
  # Each deploy retags wingman/app:wingman and leaves the previous image dangling; drop those. (Without -a, prune
  # only removes dangling images, so the running one stays.)
  run docker image prune -f --filter "label=wingman.staging=true" >/dev/null
}

cmd_down() {
  local target="" pr="" key branch="" current
  while [ $# -gt 0 ]; do
    case "$1" in
      --pr) [ $# -ge 2 ] || usage 1; pr=$2; shift 2 ;;
      -*) echo "Unknown option: $1" >&2; usage 1 ;;
      *) [ -z "$target" ] || usage 1; target=$1; shift ;;
    esac
  done
  [ -n "$target" ] || usage 1
  # A bare key (by hand) removes whatever holds the slot. With --pr (the workflow) the target is always a branch,
  # even one named like a key ("bw-23"), so closing a PR never removes a preview another branch has taken over.
  if [ -z "$pr" ] && [[ "$target" =~ ^(bw|pr)-[0-9]+$ ]]; then
    key=$target
  else
    branch=$target
    key=$(key_for "$branch" "$pr")
  fi

  take_lock

  current=$(slot "$key")
  if [ -z "$current" ]; then
    echo "==> No preview for $key; nothing to remove"
    return 0
  fi
  current=$(printf '%s' "$current" | cut -d'|' -f2)
  if [ -n "$branch" ] && [ "$current" != "$branch" ]; then
    echo "==> $key is now owned by $current, not $branch; leaving it running"
    return 0
  fi
  remove_preview "$key"
}

cmd_prune() {
  local max_days=$MAX_AGE_DAYS open_prs="" check_prs=no as_of=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --max-age-days) [ $# -ge 2 ] || usage 1; max_days=$2; shift 2 ;;
      --open-prs) [ $# -ge 2 ] || usage 1; open_prs=$2; check_prs=yes; shift 2 ;;
      --open-prs-as-of) [ $# -ge 2 ] || usage 1; as_of=$2; shift 2 ;;
      *) echo "Unknown option: $1" >&2; usage 1 ;;
    esac
  done

  take_lock

  echo "==> Pruning previews (older than $max_days days$([ "$check_prs" = yes ] && echo ", or PR closed"))"
  prune_previews "$max_days" "$check_prs" "$open_prs" "$as_of"
  echo "==> Removing unused wingman images"
  run docker image prune -f --filter "label=$LABEL.key" >/dev/null
  run docker image prune -f --filter "label=wingman.staging=true" >/dev/null
}

[ $# -eq 0 ] && usage 1
if [ "$1" = "--dry-run" ]; then dry_run=true; shift; fi
[ $# -eq 0 ] && usage 1

load_routing

command=$1
shift
case "$command" in
  -h|--help) usage ;;
  key)
    [ $# -eq 1 ] || [ $# -eq 3 ] || usage 1
    if [ $# -eq 3 ]; then [ "$2" = --pr ] || usage 1; key_for "$1" "$3"; else key_for "$1" ""; fi ;;
  list) cmd_list ;;
  up) cmd_up "$@" ;;
  staging) cmd_staging "$@" ;;
  down) cmd_down "$@" ;;
  prune) cmd_prune "$@" ;;
  *) echo "Unknown command: $command" >&2; echo >&2; usage 1 ;;
esac
