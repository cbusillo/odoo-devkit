#!/usr/bin/env bash
set -euo pipefail

case "$MODE:$GITHUB_EVENT_NAME:$GITHUB_REF" in
    candidate:push:refs/heads/launchplane/train/*)
        if [[ -z "${GHCR_READ_TOKEN//[[:space:]]/}" ]]; then
            echo 'Candidate Build requires registry read access.' >&2
            exit 1
        fi
        ;;
    publish:pull_request:*|publish:push:"refs/heads/$DEFAULT_BRANCH")
        if [[ -z "${GHCR_TOKEN//[[:space:]]/}" ]]; then
            echo 'Publishing Build requires registry publishing access.' >&2
            exit 1
        fi
        ;;
    *)
        echo 'This Build mode is not permitted for the source event.' >&2
        exit 1
        ;;
esac
if [[ -z "${SOURCE_GITHUB_TOKEN//[[:space:]]/}" ]]; then
    echo 'Trusted Build requires private source input.' >&2
    exit 1
fi
if [ "$(git rev-parse HEAD)" != "$SOURCE_COMMIT" ]; then
    echo 'The tenant checkout does not match the Build source commit.' >&2
    exit 1
fi

CONTEXT_NAME=$(uv run --no-project --python 3.13 python -c 'import tomllib; print(tomllib.load(open("workspace.toml", "rb"))["runtime"]["context"])')
export CONTEXT_NAME
DOCKER_CONFIG="$(mktemp -d "$RUNNER_TEMP/build-docker.XXXXXX")"
export DOCKER_CONFIG
trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
ODOO_DEVKIT_RUNTIME_ENVIRONMENT_JSON="$(uv run --no-project --python 3.13 python -c '
import json, os
environment = {key: os.environ[key] for key in ("GHCR_USERNAME", "GHCR_READ_TOKEN", "GHCR_TOKEN") if os.environ[key]}
environment["GITHUB_TOKEN"] = os.environ["SOURCE_GITHUB_TOKEN"]
print(json.dumps({"context": os.environ["CONTEXT_NAME"], "instance": "artifact", "environment": environment}))
')"
export ODOO_DEVKIT_RUNTIME_ENVIRONMENT_JSON

runtime=(uv --directory ../odoo-devkit run --locked platform runtime)
options=(--manifest "$PWD/workspace.toml" --instance artifact --platform linux/amd64)
if [ "$MODE" = candidate ]; then
    devkit_commit=$(uv run --no-project --python 3.13 python -c 'import tomllib; print(tomllib.load(open("workspace.toml", "rb"))["repos"]["devkit"]["ref"])')
    "${runtime[@]}" check-artifact "${options[@]}" --devkit-commit "$devkit_commit" \
        --output-file "$RUNNER_TEMP/candidate-build-check.json"
    exit 0
fi

image_tag="$CONTEXT_NAME-main-$SOURCE_COMMIT"
if [ -n "$PR_NUMBER" ]; then
    image_tag="$CONTEXT_NAME-pr-$PR_NUMBER-$SOURCE_COMMIT"
fi
if [ -n "$EXAMINED_PLAN_ARTIFACT_ID" ]; then
    options+=(--examined-input-plan "$RUNNER_TEMP/examined-input-plan/examined-input-plan.json")
fi
manifest_file="$RUNNER_TEMP/artifact-manifest.json"
"${runtime[@]}" publish "${options[@]}" --image-repository "ghcr.io/$GITHUB_REPOSITORY" --image-tag "$image_tag" --output-file "$manifest_file"
printf 'manifest_file=%s\n' "$manifest_file" >>"$GITHUB_OUTPUT"
