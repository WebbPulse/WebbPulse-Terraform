#!/usr/bin/env bash
set -euo pipefail

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

CODEARTIFACT_DOMAIN="${CODEARTIFACT_DOMAIN:-webbpulse}"
CODEARTIFACT_DOMAIN_OWNER="${CODEARTIFACT_DOMAIN_OWNER:-432410731887}"
CODEARTIFACT_REPOSITORY="${CODEARTIFACT_REPOSITORY:-python}"
CODEARTIFACT_PROFILE="${CODEARTIFACT_PROFILE:-WebbPulse-Artifacts/AgentToolkit}"
CODEARTIFACT_REGION="${CODEARTIFACT_REGION:-us-west-2}"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    cat >&2 <<'USAGE'
usage: scripts/compose_domains.sh [docker compose up options]

Builds and starts every domain container with
`docker compose --profile domains up --build`, passing any extra arguments
through (for example -d, or a service name).

The CodeArtifact token the image build needs is fetched here, never by the
caller: from the keyrings.codeartifact keyring backend when `keyring` is
installed, otherwise with the CODEARTIFACT_PROFILE AWS profile (default
WebbPulse-Artifacts/AgentToolkit). It reaches the build only as the BuildKit
secret codeartifact_token and is never printed.
USAGE
    exit 2
fi

CODEARTIFACT_INDEX_URL="https://${CODEARTIFACT_DOMAIN}-${CODEARTIFACT_DOMAIN_OWNER}.d.codeartifact.${CODEARTIFACT_REGION}.amazonaws.com/pypi/${CODEARTIFACT_REPOSITORY}/simple/"
CODEARTIFACT_AUTH_TOKEN=""

if command -v keyring >/dev/null 2>&1; then
    CODEARTIFACT_AUTH_TOKEN="$(keyring get "${CODEARTIFACT_INDEX_URL}" aws 2>/dev/null)" || CODEARTIFACT_AUTH_TOKEN=""
fi

if [[ -z "${CODEARTIFACT_AUTH_TOKEN}" ]]; then
    CODEARTIFACT_AUTH_TOKEN="$(aws codeartifact get-authorization-token \
        --profile "${CODEARTIFACT_PROFILE}" \
        --region "${CODEARTIFACT_REGION}" \
        --domain "${CODEARTIFACT_DOMAIN}" \
        --domain-owner "${CODEARTIFACT_DOMAIN_OWNER}" \
        --query authorizationToken \
        --output text)" || CODEARTIFACT_AUTH_TOKEN=""
fi

if [[ -z "${CODEARTIFACT_AUTH_TOKEN}" ]]; then
    echo "error: could not obtain a CodeArtifact token." >&2
    echo "Sign in to the ${CODEARTIFACT_PROFILE} profile (aws sso login) and try again." >&2
    exit 1
fi

export CODEARTIFACT_AUTH_TOKEN

cd "${BACKEND_DIR}"
exec docker compose --profile domains up --build "$@"
