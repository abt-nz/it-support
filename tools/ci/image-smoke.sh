#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Start the relay image, wait for GET /healthz to answer 200 over a loopback-only random host port, remove the
# container again (always). The image is the caller's to remove.
#
# Usage: tools/ci/image-smoke.sh <image> <container-name> [timeout-seconds]   (default 90)
set -euo pipefail

IMAGE="${1:?usage: image-smoke.sh <image> <container-name> [timeout-seconds]}"
CONTAINER="${2:?usage: image-smoke.sh <image> <container-name> [timeout-seconds]}"
TIMEOUT="${3:-90}"

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# 127.0.0.1 with no host port: docker picks a free one, so two runs never fight over a port.
docker run -d --name "$CONTAINER" -p 127.0.0.1::8130 "$IMAGE" >/dev/null
PORT="$(docker port "$CONTAINER" 8130/tcp | head -n 1 | sed 's/.*://')"
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "!! no host port for $CONTAINER" >&2; exit 1; }
echo ">> $CONTAINER listens on 127.0.0.1:$PORT"

deadline=$((SECONDS + TIMEOUT))
until curl -fsS --max-time 3 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; do
	if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || echo false)" != true ]]; then
		echo "!! the container exited before /healthz answered" >&2
		docker logs "$CONTAINER" >&2 || true
		exit 1
	fi
	if ((SECONDS >= deadline)); then
		echo "!! /healthz did not answer 200 within ${TIMEOUT}s" >&2
		docker logs "$CONTAINER" >&2 || true
		exit 1
	fi
	sleep 1
done
echo ">> /healthz:"
curl -fsS --max-time 3 "http://127.0.0.1:$PORT/healthz"
echo
