#!/bin/bash
# Start Nacos standalone and initialize the built-in admin password from NACOS_PASSWORD once.
# Nacos 3.3 has no default admin password: initialization is only accepted while no global
# administrator exists, so repeating it on an existing data volume is a harmless no-op.
set -euo pipefail

export BASE_DIR="${BASE_DIR:-/home/nacos}"
cd "${BASE_DIR}"

bash "${BASE_DIR}/bin/docker-startup.sh" &
nacos_pid=$!
init_pid=""

shutdown() {
  if [[ -n "${init_pid}" ]]; then
    kill "${init_pid}" 2>/dev/null || true
  fi
  kill -TERM "${nacos_pid}" 2>/dev/null || true
  wait "${nacos_pid}" 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

if [[ -n "${NACOS_PASSWORD:-}" ]]; then
  (
    for _ in $(seq 1 120); do
      if ! kill -0 "${nacos_pid}" 2>/dev/null; then
        exit 0
      fi
      if curl -fsS --max-time 2 \
        "http://127.0.0.1:8848/nacos/v3/admin/core/state/readiness" >/dev/null 2>&1; then
        curl -fsS --max-time 5 -X POST \
          "http://127.0.0.1:8848/nacos/v3/auth/user/admin" \
          --data-urlencode "password=${NACOS_PASSWORD}" >/dev/null 2>&1 || true
        exit 0
      fi
      sleep 1
    done
  ) &
  init_pid=$!
fi

status=0
wait "${nacos_pid}" || status=$?
exit "${status}"
