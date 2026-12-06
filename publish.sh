#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

python3 -m unittest discover -s tests -v

if [ ! -d ".git" ]; then
  git init -b main
fi

git add .
if ! git diff --cached --quiet; then
  git commit -m "feat: initial release of antigravity-gdrive-bus"
fi

if command -v gh >/dev/null 2>&1; then
  gh repo create antigravity-gdrive-bus \
    --public \
    --description "Zero-dependency cross-device multi-workspace communication bus for Google Antigravity via pure-cloud Google Drive & Sheets APIs" \
    --source=. \
    --remote=origin \
    --push
  echo "✅ 已在你的个人 GitHub 主账号下创建并推送公开仓库 antigravity-gdrive-bus！"
else
  echo "ℹ️ 未检测到 gh CLI。请先在 https://github.com/new 创建同名空仓库 antigravity-gdrive-bus，然后执行："
  echo "   git remote add origin https://github.com/<你的用户名>/antigravity-gdrive-bus.git"
  echo "   git push -u origin main"
fi
