#!/usr/bin/env bash
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../deploy" && pwd)
data_dir=${CXO_DATA_DIR:-/srv/cxo-diag/data}
backup_dir=${CXO_BACKUP_DIR:-/srv/cxo-diag/backups}

if [[ $data_dir != /* || $backup_dir != /* ]]; then
  echo 'CXO_DATA_DIR and CXO_BACKUP_DIR must be absolute Linux paths.' >&2
  exit 2
fi

data_dir=$(realpath -m -- "$data_dir")
backup_dir=$(realpath -m -- "$backup_dir")
if [[ $data_dir == / || $backup_dir == / || $data_dir/ == "$backup_dir/"* || $backup_dir/ == "$data_dir/"* ]]; then
  echo 'CXO_DATA_DIR and CXO_BACKUP_DIR must be separate, non-nested directories.' >&2
  exit 2
fi

export CXO_DATA_DIR=$data_dir
export CXO_UID=${CXO_UID:-$(id -u)}
export CXO_GID=${CXO_GID:-$(id -g)}

cd -- "$deploy_dir"
files=(-f compose.yaml)
case ${CXO_GPU:-1} in
  1) files+=(-f compose.gpu.yaml) ;;
  0) ;;
  *) echo 'CXO_GPU must be 0 or 1.' >&2; exit 2 ;;
esac
case ${CXO_MODELS:-0} in
  1) files+=(-f compose.models.yaml) ;;
  0) ;;
  *) echo 'CXO_MODELS must be 0 or 1.' >&2; exit 2 ;;
esac

exec docker compose "${files[@]}" "$@"
