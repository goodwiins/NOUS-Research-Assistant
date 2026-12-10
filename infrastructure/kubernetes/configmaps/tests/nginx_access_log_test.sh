#!/usr/bin/env bash
# Logging contract for the nginx.conf in the legacy `nginx-config` ConfigMap
# (infrastructure/kubernetes/configmaps/configmap.yaml).
#
# Access logs must record the request path only: no query string, no
# Referer, no $remote_user and no credential headers. Proxying must stay
# unchanged: the upstream still receives the full URI and headers, routes
# still reach the same upstream, and /health stays out of the access log.
#
# Static checks run anywhere. The runtime check starts the real nginx image
# against a local stub upstream on a private Docker network and sends ordinary
# requests carrying inert dummy markers; nothing leaves the machine.
#
#   bash infrastructure/kubernetes/configmaps/tests/nginx_access_log_test.sh
#
# CONFIGMAP=<path> points the test at another copy of the manifest (used to
# confirm the test fails against the previous config). Without Docker the
# runtime section prints NOT RUN and the script exits 77.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
CONFIGMAP="${CONFIGMAP:-$ROOT/infrastructure/kubernetes/configmaps/configmap.yaml}"
NGINX_IMAGE="${NGINX_IMAGE:-nginx:1.27-alpine}"

WORK="$(mktemp -d)"
NET="nginx-log-test-$$"
STUB="nginx-log-stub-$$"
PROXY="nginx-log-proxy-$$"
failures=0

cleanup() {
  if command -v docker >/dev/null 2>&1; then
    docker rm -f "$PROXY" "$STUB" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  failures=$((failures + 1))
}

# --- Extract nginx.conf from the ConfigMap block scalar --------------------
awk '
  /^  nginx\.conf: \|$/ { inblock = 1; next }
  inblock && /^(    |$)/ { sub(/^    /, ""); print; next }
  inblock { exit }
' "$CONFIGMAP" >"$WORK/nginx.conf"

if ! grep -q '^http {' "$WORK/nginx.conf"; then
  echo "FAIL: could not extract nginx.conf from $CONFIGMAP" >&2
  exit 1
fi

# --- Static contract --------------------------------------------------------
# Every access_log directive is either off or uses the path_only format.
while IFS= read -r line; do
  case "$line" in
    *"access_log off;"* | *" path_only;"*) ;;
    *) fail "access_log without the path_only format: $line" ;;
  esac
done < <(grep -E '^[[:space:]]*access_log[[:space:]]' "$WORK/nginx.conf" || true)

if ! grep -qE '^[[:space:]]*access_log[[:space:]]+[^[:space:]]+[[:space:]]+path_only;' "$WORK/nginx.conf"; then
  fail "no access_log directive uses the path_only format"
fi

# The path_only format block (up to its terminating semicolon).
awk '/log_format path_only/ { inblock = 1 } inblock { print } inblock && /;[[:space:]]*$/ { exit }' \
  "$WORK/nginx.conf" >"$WORK/log_format.txt"
if [ ! -s "$WORK/log_format.txt" ]; then
  fail "log_format path_only is not defined"
else
  # $request (bare), $request_uri, query/arg variables, Referer, basic-auth
  # user, cookies and credential headers must never be logged.
  forbidden='\$(request([^_a-z]|$)|request_uri|args|arg_|query_string|is_args|http_referer|remote_user|http_authorization|http_cookie|cookie_|http_x_cli_poll_token|http_x_api_key|sent_http_set_cookie)'
  if grep -qE "$forbidden" "$WORK/log_format.txt"; then
    fail "log_format path_only references a sensitive variable: $(grep -oE "$forbidden" "$WORK/log_format.txt" | sort -u | tr '\n' ' ')"
  fi
  for want in '$request_method' '$log_request_path' '$status' '$request_time' '$upstream_status' '$request_id'; do
    grep -qF "$want" "$WORK/log_format.txt" || fail "log_format path_only is missing $want"
  done
fi

echo "static checks: $([ "$failures" -eq 0 ] && echo PASS || echo FAIL)"

# --- Runtime contract -------------------------------------------------------
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "runtime checks: NOT RUN (Docker unavailable)"
  [ "$failures" -eq 0 ] || exit 1
  exit 77
fi

# Stub upstream answering as both `backend:8000` and `frontend:3000`, echoing
# what it received so forwarding can be asserted.
cat >"$WORK/stub.conf" <<'EOF'
events {}
http {
    server {
        listen 8000;
        location / {
            default_type text/plain;
            return 200 "backend uri=$request_uri auth=$http_authorization poll=$http_x_cli_poll_token cookie=$http_cookie\n";
        }
    }
    server {
        listen 3000;
        location / {
            default_type text/plain;
            return 200 "frontend uri=$request_uri\n";
        }
    }
}
EOF

docker network create "$NET" >/dev/null
docker run -d --name "$STUB" --network "$NET" \
  --network-alias backend --network-alias frontend \
  -v "$WORK/stub.conf:/etc/nginx/nginx.conf:ro" "$NGINX_IMAGE" >/dev/null

if ! docker run --rm --network "$NET" -v "$WORK/nginx.conf:/etc/nginx/nginx.conf:ro" \
  "$NGINX_IMAGE" nginx -t >"$WORK/nginx-t.log" 2>&1; then
  cat "$WORK/nginx-t.log" >&2
  fail "nginx -t rejected the config"
  exit 1
fi
echo "nginx -t: PASS"

docker run -d --name "$PROXY" --network "$NET" \
  -v "$WORK/nginx.conf:/etc/nginx/nginx.conf:ro" "$NGINX_IMAGE" >/dev/null

client() {
  docker run --rm --network "$NET" "$NGINX_IMAGE" curl -sS --retry 10 --retry-connrefused --retry-delay 1 "$@"
}

req_api() {
  client \
    -H 'Authorization: Bearer dummy-auth-marker' \
    -H 'Cookie: s=dummy-cookie-marker' \
    -H 'X-CLI-Poll-Token: dummy-header-marker' \
    -H 'Referer: https://example.test/page?ref=dummy-referer-marker' \
    -H 'User-Agent: nous-log-fixture/1.0' \
    -H 'X-Forwarded-For: 203.0.113.7' \
    "http://$PROXY/api/v1/example/items?q=dummy-query-marker&page=2"
}

expect_body() {
  local name="$1" body="$2" want="$3"
  case "$body" in
    *"$want"*) ;;
    *) fail "$name: upstream did not receive '$want' (got: $body)" ;;
  esac
}

body="$(req_api)"
expect_body "api" "$body" "backend uri=/api/v1/example/items?q=dummy-query-marker&page=2"
expect_body "api" "$body" "auth=Bearer dummy-auth-marker"
expect_body "api" "$body" "poll=dummy-header-marker"
expect_body "api" "$body" "cookie=s=dummy-cookie-marker"

body="$(client "http://$PROXY/api/v1/example/plain")"
expect_body "api-no-query" "$body" "backend uri=/api/v1/example/plain"

body="$(client "http://$PROXY/api/v1/files/upload?resumable=dummy-upload-marker")"
expect_body "upload" "$body" "backend uri=/api/v1/files/upload?resumable=dummy-upload-marker"

body="$(client "http://$PROXY/?view=dummy-frontend-marker")"
expect_body "frontend" "$body" "frontend uri=/?view=dummy-frontend-marker"

body="$(client "http://$PROXY/health?probe=dummy-health-marker")"
expect_body "health" "$body" "backend uri=/health?probe=dummy-health-marker"

# Access log goes to stdout in the official image; error log to stderr.
sleep 1
docker logs "$PROXY" >"$WORK/access.log" 2>"$WORK/error.log"
grep -E '"(GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH) ' "$WORK/access.log" >"$WORK/requests.log" || true

if grep -q 'dummy-' "$WORK/access.log" "$WORK/error.log"; then
  fail "a dummy marker reached the proxy logs:"
  grep -h 'dummy-' "$WORK/access.log" "$WORK/error.log" >&2
fi

for want in \
  '"GET /api/v1/example/items HTTP/1.1" 200 ' \
  '"GET /api/v1/example/plain HTTP/1.1" 200 ' \
  '"GET /api/v1/files/upload HTTP/1.1" 200 ' \
  '"GET / HTTP/1.1" 200 ' \
  'ua="nous-log-fixture/1.0"' \
  'xff="203.0.113.7"'; do
  grep -qF -- "$want" "$WORK/requests.log" || fail "access log is missing: $want"
done
grep -qE 'upstream=[0-9.]+:8000 ust=200 ' "$WORK/requests.log" || fail "access log is missing upstream address/status"
grep -qE 'req_id=[0-9a-f]{32}$' "$WORK/requests.log" || fail "access log is missing request id"
if grep -q '/health' "$WORK/requests.log"; then
  fail "/health was written to the access log"
fi

echo "--- access log lines ---"
cat "$WORK/requests.log"
echo "------------------------"

if [ "$failures" -ne 0 ]; then
  echo "nginx access log contract: FAIL ($failures)" >&2
  exit 1
fi
echo "nginx access log contract: PASS"
