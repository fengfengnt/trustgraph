#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

state="${ONTOLOGY_TEST_STATE_DIR:-$HOME/yunhezhiyuan-ontology/test}"
install -d -m 0700 "$state"
state="$(realpath "$state")"
if [[ $(stat -c %a "$state") != 700 ]]; then
  echo "本地运行目录必须使用 0700 权限" >&2
  exit 2
fi
exec 9>"$state/.dependencies.lock"
flock 9

# 同一个本机持久卷与初始化凭据一起复用。
if [[ ! -f "$state/compose.env" ]]; then
  pending=$(mktemp -d "$state/.prepare.XXXXXXXX")
  trap 'rm -f -- "$pending/compose.env" "$pending/trustgraph-admin-token" "$pending/garage.toml"; rmdir -- "$pending" 2>/dev/null || true' EXIT
  random() { openssl rand -hex "$1"; }
  admin_token="tg_$(random 32)"
  garage_access="GK$(random 12)"
  garage_secret="$(random 32)"
  {
    printf 'ONTOLOGY_TEST_STATE_DIR=%s\n' "$state"
    printf 'ONTOLOGY_POSTGRES_PASSWORD=%s\n' "$(random 24)"
    printf 'ONTOLOGY_MANUAL_DB_PASSWORD=%s\n' "$(random 24)"
    printf 'ONTOLOGY_AUTO_DB_PASSWORD=%s\n' "$(random 24)"
    printf 'ONTOLOGY_RABBITMQ_PASSWORD=%s\n' "$(random 24)"
    printf 'ONTOLOGY_TG_ADMIN_TOKEN=%s\n' "$admin_token"
    printf 'ONTOLOGY_GARAGE_ACCESS_KEY=%s\n' "$garage_access"
    printf 'ONTOLOGY_GARAGE_SECRET_KEY=%s\n' "$garage_secret"
  } > "$pending/compose.env"
  printf '%s\n' "$admin_token" > "$pending/trustgraph-admin-token"
  cat > "$pending/garage.toml" <<EOF
metadata_dir = "/var/lib/garage/meta"
data_dir = "/var/lib/garage/data"
db_engine = "lmdb"
replication_factor = 1
rpc_bind_addr = "[::]:3901"
rpc_public_addr = "garage:3901"
rpc_secret = "$(random 32)"
[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
EOF
  mv -- "$pending/trustgraph-admin-token" "$pending/garage.toml" "$pending/compose.env" "$state/"
fi
for input in compose.env trustgraph-admin-token garage.toml; do
  if [[ ! -f "$state/$input" || $(stat -c %a "$state/$input") != 600 ]]; then
    echo "缺少本地运行文件 $input 或其权限不是 0600" >&2
    exit 2
  fi
done
# 使用部署选定的 2.11.7 gateway 兼容层。
install -m 0600 ../../trustgraph-flow/trustgraph/gateway/endpoint/manager.py "$state/gateway-manager.py"

compose=(docker compose --env-file "$state/compose.env" -p yunhezhiyuan-ontology -f compose.yaml -f trustgraph.compose.yaml)
"${compose[@]}" config --quiet
if [[ "${1:-}" != "--start" ]]; then
  exit 0
fi

"${compose[@]}" up -d --pull never --wait --wait-timeout 240 postgres rabbitmq cassandra qdrant garage
garage() { "${compose[@]}" exec -T garage /garage -c /etc/garage.toml "$@"; }
configure_garage() {
  if ! garage "$@" >/dev/null 2>&1; then
    echo "Garage 初始化失败 ($1 $2)" >&2
    exit 2
  fi
}
status=$(garage status 2>/dev/null)
if [[ "$status" == *"NO ROLE ASSIGNED"* ]]; then
  node=$(awk '$0 ~ /NO ROLE ASSIGNED/ {print $1; exit}' <<<"$status")
  configure_garage layout assign -z local -c 1G "$node"
  configure_garage layout apply --version 1
fi
garage_access=$(sed -n 's/^ONTOLOGY_GARAGE_ACCESS_KEY=//p' "$state/compose.env")
garage_secret=$(sed -n 's/^ONTOLOGY_GARAGE_SECRET_KEY=//p' "$state/compose.env")
if ! garage key info "$garage_access" >/dev/null 2>&1; then
  configure_garage key import --yes -n ontology-library "$garage_access" "$garage_secret"
fi
configure_garage key allow --create-bucket "$garage_access"
"${compose[@]}" up -d --pull never --wait --wait-timeout 240 tg-control tg-storage tg-gateway docling-jobs tg-workbench
