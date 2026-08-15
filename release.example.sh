#!/usr/bin/env bash

set -euo pipefail

: "${SERVER_HOST:?Set SERVER_HOST}"
: "${SERVER_USER:?Set SERVER_USER}"
: "${SERVER_PATH:?Set SERVER_PATH}"

IMAGE_NAME="${IMAGE_NAME:-netflix-checker}"
SERVER_PORT="${SERVER_PORT:-22}"
TAG="${1:?Usage: ./release.example.sh <tag>}"
FULL_IMAGE="${IMAGE_NAME}:${TAG}"
TAR_FILE="${IMAGE_NAME}_${TAG}.tar"

docker build --platform linux/amd64 -t "${FULL_IMAGE}" .
docker save "${FULL_IMAGE}" -o "${TAR_FILE}"
scp -P "${SERVER_PORT}" "${TAR_FILE}" "${SERVER_USER}@${SERVER_HOST}:${SERVER_PATH}/"
rm -f "${TAR_FILE}"

printf 'Uploaded %s/%s\n' "${SERVER_PATH}" "${TAR_FILE}"

