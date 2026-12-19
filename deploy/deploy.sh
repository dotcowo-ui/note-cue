#!/usr/bin/env bash
# 在服务器上切换到指定版本的 note-cue 镜像并重启服务；由 GitHub Actions 经 SSH 调用。
#
# 用法：deploy.sh <镜像标签>
# 前提：镜像 note-cue:<标签> 与 linyuchen/llbot:9.0.13 已经 docker load 到本机；
#       部署目录下已有 .env（只在服务器上手工创建，不进 Git）。
# 失败时退出码非 0，GitHub Actions 的部署任务随之失败。
set -euo pipefail

readonly DEPLOY_DIR="${DEPLOY_DIR:-$HOME/note-cue}"
readonly APP_IMAGE_REPO="note-cue"
readonly APP_UID="1000"
readonly HEALTH_URL="http://127.0.0.1:8000/login"
readonly HEALTH_TIMEOUT_SECONDS=90
readonly HEALTH_POLL_SECONDS=3
readonly KEEP_APP_IMAGES=3
readonly TAG_PATTERN='^[0-9a-f]{7,40}$'

tag="${1:-}"
if [[ ! "$tag" =~ $TAG_PATTERN ]]; then
  echo "deploy: 镜像标签必须是 git 提交哈希，收到：'$tag'" >&2
  exit 2
fi

cd "$DEPLOY_DIR"
if [[ ! -f .env ]]; then
  echo "deploy: $DEPLOY_DIR/.env 不存在，请先在服务器上创建（见 README「服务器部署」）" >&2
  exit 1
fi
docker image inspect "$APP_IMAGE_REPO:$tag" >/dev/null
docker image inspect linyuchen/llbot:9.0.13 >/dev/null

# 应用容器以 uid 1000 运行，数据目录要归它所有；config 缺文件时由程序用默认值并打印提示
mkdir -p data/llbot config
if [[ "$(stat -c %u data)" != "$APP_UID" ]]; then
  sudo chown "$APP_UID:$APP_UID" data
fi

docker tag "$APP_IMAGE_REPO:$tag" "$APP_IMAGE_REPO:latest"
compose=(docker compose -f compose.yaml -f deploy/compose.deploy.yaml --profile llbot)
NOTE_CUE_TAG="$tag" "${compose[@]}" up -d --no-build --remove-orphans

deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
until [[ "$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || true)" == "200" ]]; do
  if ((SECONDS >= deadline)); then
    echo "deploy: ${HEALTH_TIMEOUT_SECONDS}s 内看板没有就绪，最近日志：" >&2
    "${compose[@]}" logs --tail 50 app >&2
    exit 1
  fi
  sleep "$HEALTH_POLL_SECONDS"
done
echo "deploy: note-cue:$tag 已就绪"

# 只保留最近几个版本的应用镜像，正在使用的镜像 docker 不会删
docker image ls "$APP_IMAGE_REPO" --format '{{.CreatedAt}}\t{{.Tag}}' \
  | sort -r | cut -f2 | grep -Ev '^(latest|<none>)$' | tail -n +$((KEEP_APP_IMAGES + 1)) \
  | while read -r old_tag; do
      docker image rm "$APP_IMAGE_REPO:$old_tag" >/dev/null \
        || echo "deploy: 旧镜像 $APP_IMAGE_REPO:$old_tag 删除失败，留待下次清理" >&2
    done
