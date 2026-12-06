$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

python -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

if (-not (Test-Path ".git")) {
    git init -b main
}

git add .
git diff --cached --quiet
if ($LASTEXITCODE -ne 0) {
    git commit -m "feat: initial release of antigravity-gdrive-bus"
}

if (Get-Command gh -ErrorAction SilentlyContinue) {
    gh repo create antigravity-gdrive-bus `
        --public `
        --description "Zero-dependency cross-device multi-workspace communication bus for Google Antigravity via pure-cloud Google Drive & Sheets APIs" `
        --source=. `
        --remote=origin `
        --push
    Write-Host "✅ 已在你的个人 GitHub 主账号下创建并推送公开仓库 antigravity-gdrive-bus！"
} else {
    Write-Host "ℹ️ 未检测到 gh CLI。请先在 https://github.com/new 创建同名空仓库 antigravity-gdrive-bus，再运行 git remote add origin ... && git push -u origin main"
}
