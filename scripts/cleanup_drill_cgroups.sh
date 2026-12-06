#!/usr/bin/env bash
# 清理 cgroup-doctor 演练冻结遗留的 /cgdoctor-drill 父组与两个子组。
# 只动这个服务自己创建的路径；需 root + cgroup v2。
# 会先把组内进程 SIGCONT 并移回根组，再按深度优先删除目录。
set -euo pipefail

CG_ROOT="${CGROUP_ROOT:-/sys/fs/cgroup}"
DRILL_PARENT="${DRILL_PARENT_PATH:-/cgdoctor-drill}"
PARENT_DIR="${CG_ROOT}${DRILL_PARENT}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请以 root 运行：sudo bash $0" >&2
  exit 1
fi

if [[ ! -d "$PARENT_DIR" ]]; then
  echo "没有发现演练组 $PARENT_DIR。"
  exit 0
fi

# 先解除冻结并把所有组内进程移到根组，避免误杀或残留冻结。
for dir in "$PARENT_DIR"/* "$PARENT_DIR"; do
  [[ -d "$dir" ]] || continue
  echo "== $dir"
  if [[ -f "$dir/cgroup.freeze" ]]; then
    echo 0 > "$dir/cgroup.freeze" 2>/dev/null || true
  fi
  if [[ -f "$dir/cgroup.procs" ]]; then
    while read -r pid; do
      [[ -z "$pid" ]] && continue
      kill -CONT "$pid" 2>/dev/null || true
      echo "$pid" > "${CG_ROOT}/cgroup.procs" 2>/dev/null || true
    done < "$dir/cgroup.procs"
  fi
done

sleep 0.5

for dir in "$PARENT_DIR"/* "$PARENT_DIR"; do
  [[ -d "$dir" ]] || continue
  rmdir "$dir" 2>/dev/null && echo "rmdir $dir" || echo "跳过(仍有进程?): $dir"
done
echo "清理完成。"
