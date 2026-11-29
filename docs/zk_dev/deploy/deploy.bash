#!/usr/bin/env bash
set -euo pipefail

deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$deploy_dir/../../.." && pwd)"
data_root="/Users/f27/local_data/zk_n_data"
password_file="$data_root/config/postgres-password"
compose=(docker compose --project-name zk-nautilus --file "$deploy_dir/compose.yaml")

usage() {
  printf '用法：%s [up|check|status|down]\n' "${0##*/}"
}

require_local_docker() {
  local endpoint="${DOCKER_HOST:-}"
  if [[ -n "${DOCKER_CONTEXT:-}" || -z "$endpoint" ]]; then
    endpoint="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"
  fi
  if [[ "$endpoint" != unix://* ]]; then
    printf '请选择本机 Docker Desktop context，以便使用此 Mac 上的数据目录。\n' >&2
    return 1
  fi
}

prepare_data() {
  local mount_path
  local -a data_dirs
  data_dirs=("$data_root"/{config,postgres,redis,workspace,catalog,runs})
  for mount_path in "${data_root%/*}" "$data_root" "${data_dirs[@]}" "$password_file"; do
    if [[ -L "$mount_path" ]]; then
      printf '数据路径不能是符号链接：%s\n' "$mount_path" >&2
      return 1
    fi
  done

  umask 077
  mkdir -p "${data_dirs[@]}"

  if [[ ! -e "$password_file" ]]; then
    if [[ -e "$data_root/postgres/18/docker/PG_VERSION" ]]; then
      printf 'PostgreSQL 已有数据，缺少原密码文件：%s\n' "$password_file" >&2
      return 1
    fi

    local password_temp
    password_temp="$(mktemp "$data_root/config/.postgres-password.XXXXXX")"
    if ! openssl rand -hex 24 >"$password_temp"; then
      rm -f "$password_temp"
      return 1
    fi
    if ! ln "$password_temp" "$password_file" 2>/dev/null && [[ ! -s "$password_file" ]]; then
      rm -f "$password_temp"
      printf '无法保存密码文件：%s\n' "$password_file" >&2
      return 1
    fi
    rm -f "$password_temp"
  fi

  if [[ ! -f "$password_file" || ! -s "$password_file" ]]; then
    printf '密码文件为空或不可用：%s\n' "$password_file" >&2
    return 1
  fi
}

initialize_postgres() {
  local schema_file
  local schema_files=(types.sql tables.sql functions.sql partitions.sql)

  # The lock and schema check share one transaction with the initial DDL.
  {
    cat <<'SQL'
SELECT pg_advisory_xact_lock(460039503100);
SELECT to_regclass('public.order_event') IS NULL AS initialize_schema \gset
\if :initialize_schema
SQL
    for schema_file in "${schema_files[@]}"; do
      cat "$repo_root/schema/sql/$schema_file"
      printf '\n'
    done
    cat <<'SQL'
\endif
DO $schema_check$
BEGIN
    IF to_regclass('public.instrument_close') IS NULL OR
       to_regclass('public.account_event') IS NULL OR
       to_regclass('public.order_event') IS NULL THEN
        RAISE EXCEPTION 'NautilusTrader PostgreSQL schema is incomplete';
    END IF;
END;
$schema_check$;
SQL
  } | "${compose[@]}" exec -T postgres sh -ec '
    PGPASSWORD="$(cat /run/secrets/postgres-password)"
    export PGPASSWORD
    exec psql -X -q --no-password -h 127.0.0.1 -U nautilus -d nautilus \
      --set=ON_ERROR_STOP=1 --single-transaction --file=-
  '
}

pull_service_images() {
  local image images
  images="$("${compose[@]}" config --images postgres redis)"
  while IFS= read -r image; do
    if ! docker image inspect "$image" >/dev/null 2>&1; then
      bash "$repo_root/scripts/ci/docker-pull-retry.sh" "$image" 3
    fi
  done <<< "$images"
}

if (( $# > 1 )); then
  usage >&2
  exit 2
fi

case "${1:-up}" in
  help | -h | --help)
    usage
    ;;
  check)
    "${compose[@]}" --profile tools config --quiet
    ;;
  status)
    require_local_docker
    "${compose[@]}" --profile tools ps
    ;;
  down)
    require_local_docker
    "${compose[@]}" --profile tools down
    ;;
  up)
    "${compose[@]}" --profile tools config --quiet
    require_local_docker
    if ! docker info --format '{{.ServerVersion}}' >/dev/null; then
      printf '无法连接 Docker。启动 Docker Desktop，再重试。\n' >&2
      exit 1
    fi

    export ZK_UID ZK_GID
    ZK_UID="$(id -u)"
    ZK_GID="$(id -g)"
    prepare_data

    printf '检查锁定依赖\n'
    (
      cd "$repo_root"
      bash scripts/check-cargo-cooldown.sh --all --cache "$data_root/config/cargo-cooldown.json"
    )

    pull_service_images
    printf '构建当前源码的 NautilusTrader 镜像\n'
    "${compose[@]}" --profile tools build nautilus
    printf '启动 PostgreSQL 和 Redis\n'
    "${compose[@]}" up --detach --wait --wait-timeout 120 --pull never postgres redis
    initialize_postgres
    printf '运行合成行情回测\n'
    "${compose[@]}" run --rm --no-deps --pull never -T nautilus python -I - <"$deploy_dir/smoke.py"
    "${compose[@]}" ps
    printf '验收结果：%s/runs/smoke.json\n' "$data_root"
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
