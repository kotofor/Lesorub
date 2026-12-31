#!/usr/bin/env bash
# Only for disposable GitHub runners. Never target a local Compose installation.
set -euo pipefail
umask 077

if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ||
      ! ${COMPOSE_PROJECT_NAME:-} =~ ^lesorub-ci-[0-9]+-[0-9]+-(full|lite)$ ||
      $COMPOSE_PROJECT_NAME != "lesorub-ci-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-$LESORUB_VARIANT" ]]; then
    echo "Expected a dedicated GitHub Actions Compose project" >&2
    exit 1
fi

previous="$RUNNER_TEMP/baseline/Lesorub"
work=$(mktemp -d "$RUNNER_TEMP/upgrade.XXXXXXXX")
old_image="lesorub-baseline:$LESORUB_VARIANT"
candidate="lesorub-ci:$LESORUB_VARIANT"
upgrade="$COMPOSE_PROJECT_NAME-upgrade"
restore="$COMPOSE_PROJECT_NAME-restore"

cat > "$work/isolated.yaml" <<'YAML'
services:
  calllog:
    image: ${CHECK_IMAGE:?}
    network_mode: none
    ports: !reset []
    restart: "no"
YAML

# Read each version's own compose.yaml, while keeping the upgrade project name.
compose() {
    local project=$1 directory=$2 image=$3
    shift 3
    CHECK_IMAGE="$image" docker compose -p "$project" -f "$directory/compose.yaml" \
        -f "$work/isolated.yaml" "$@"
}
old() { compose "$upgrade" "$previous" "$old_image" "$@"; }
new() { compose "$upgrade" "$GITHUB_WORKSPACE" "$candidate" "$@"; }
copy() { compose "$restore" "$previous" "$old_image" "$@"; }

for project in "$upgrade" "$restore"; do
    containers=$(docker ps -aq --filter "label=com.docker.compose.project=$project")
    volumes=$(docker volume ls -q --filter "name=^${project}_data$")
    [[ -z "$containers" && -z "$volumes" ]] || { echo "Project already exists: $project" >&2; exit 1; }
done
cleanup() {
    local status=$?
    copy down --volumes || status=1
    old down --volumes || status=1
    rm -f "$work/data.tar" "$work/isolated.yaml"
    rmdir "$work"
    exit "$status"
}
trap cleanup EXIT

volume() {
    docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$1"
}
start() {
    "$1" up --no-build --pull never --force-recreate --wait --wait-timeout 90 calllog
    local id
    id=$("$1" ps -q calllog)
    [[ -n "$id" && "$(volume "$id")" == "${2}_data" ]]
    [[ "$(docker inspect -f '{{.Image}}' "$id")" == "$(docker image inspect -f '{{.Id}}' "$3")" ]]
    [[ "$("$1" exec -T calllog /app/.venv/bin/python -m calllog --version)" == "Lesorub $4" ]]
}

# Credentials stay in the shell and go to the probe via stdin only.
credentials=$(python3 -I -c 'import secrets; print(secrets.token_urlsafe(32), secrets.token_urlsafe(32))')
probe() {
    printf '%s\n%s\n' "$credentials" "${snapshot:-}" |
        "$1" exec -T calllog /app/.venv/bin/python -B -c "$(cat tools/upgrade_probe.py)" "$2"
}

echo "Testing $BASELINE_TAG → $GITHUB_SHA ($LESORUB_VARIANT)"
old build calllog
start old "$upgrade" "$old_image" "${BASELINE_TAG#v}"
before=$(old ps -q calllog)
created=$(docker volume inspect -f '{{.CreatedAt}}' "${upgrade}_data")
snapshot=$(probe old seed)
[[ -n "$snapshot" ]]
old stop calllog
docker cp "$before":/data/. - > "$work/data.tar"

version=$(python3 -I -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
start new "$upgrade" "$candidate" "$version"
[[ "$(new ps -q calllog)" != "$before" ]]
[[ "$(docker volume inspect -f '{{.CreatedAt}}' "${upgrade}_data")" == "$created" ]]
probe new upgrade

copy run --rm --no-deps -T --entrypoint sh calllog -ec 'tar -xf - -C /data; test -s /data/calls.sqlite3' \
    < "$work/data.tar"
start copy "$restore" "$old_image" "${BASELINE_TAG#v}"
probe copy restore
echo "Verified $BASELINE_TAG → $GITHUB_SHA ($LESORUB_VARIANT) and independent backup restore" >> "$GITHUB_STEP_SUMMARY"
