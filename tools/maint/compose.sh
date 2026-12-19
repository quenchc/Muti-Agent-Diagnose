#!/usr/bin/env bash
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../deploy" && pwd)
state_file=${CXO_DEPLOYMENT_STATE:-"$deploy_dir/.cxo-runtime"}
data_dir=${CXO_DATA_DIR:-/srv/cxo-diag/data}
backup_dir=${CXO_BACKUP_DIR:-/srv/cxo-diag/backups}
log_dir=${CXO_TECH_LOG_DIR:-/srv/cxo-diag/logs}
database=${CXO_ACTIVE_DB:-cxo_diag}
if [[ -f $state_file && ${CXO_RUNTIME_OVERRIDE:-0} != 1 ]]; then
  mapfile -t layout < "$state_file"
  if (( ${#layout[@]} != 4 )); then
    echo 'Invalid deployment recovery state file.' >&2
    exit 2
  fi
  database=${layout[0]}
  data_dir=${layout[1]}
fi
if [[ ! $database =~ ^[a-z][a-z0-9_]{0,62}$ ]]; then
  echo 'Invalid active PostgreSQL database name.' >&2
  exit 2
fi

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

if [[ $log_dir != /* ]]; then
  echo 'CXO_TECH_LOG_DIR must be an absolute Linux path.' >&2
  exit 2
fi
actual_logs=$(realpath -m -- "$log_dir")
if [[ $actual_logs == / || $actual_logs != "$(realpath -ms -- "$log_dir")" ]]; then
  echo 'CXO_TECH_LOG_DIR must be a dedicated path without symbolic links.' >&2
  exit 2
fi
for protected in "$data_dir" "$backup_dir" "${CXO_RESTORE_DIR:-/srv/cxo-diag/recovery}" \
  "${CXO_MODEL_CACHE:-/srv/cxo-diag/model-cache}"; do
  protected=$(realpath -m -- "$protected")
  if [[ $protected == / || $actual_logs/ == "$protected/"* || $protected/ == "$actual_logs/"* ]]; then
    echo 'CXO_TECH_LOG_DIR must be separate from data, backups, recovery, and model cache.' >&2
    exit 2
  fi
done

export CXO_DATA_DIR=$data_dir
export CXO_BACKUP_DIR=$backup_dir
export CXO_TECH_LOG_DIR=$actual_logs
export CXO_ACTIVE_DB=$database
export CXO_UID=${CXO_UID:-$(id -u)}
export CXO_GID=${CXO_GID:-$(id -g)}

if [[ ${1:-} == --show-active-layout ]]; then
  printf '%s\n' "$database" "$data_dir" "$backup_dir"
  exit
fi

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

case ${CXO_COLLABORATION:-0} in
  1) files+=(-f compose.collaboration.yaml) ;;
  0) ;;
  *) echo 'CXO_COLLABORATION must be 0 or 1.' >&2; exit 2 ;;
esac

exec docker compose "${files[@]}" "$@"
