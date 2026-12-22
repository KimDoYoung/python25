#!/bin/bash
# main_sftp_upload.py → sftp-upload.exe 빌드 후 /c/kindscrap 에 복사
# (make.sh와 달리 dist/ 와 /c/kindscrap/ 을 지우지 않는다)
set -e
cd "$(dirname "$0")"

EXE_NAME="sftp-upload.exe"
TARGET_DIR="/c/kindscrap"

# 1. 실행 파일 생성
pyinstaller --onefile --noconfirm --name="$EXE_NAME" main_sftp_upload.py

# 2. 실행 파일과 설정 복사
mkdir -p "$TARGET_DIR"
cp "dist/$EXE_NAME" "$TARGET_DIR/"
cp ".env.real" "$TARGET_DIR/.env.real"

echo "✅ 빌드 완료: dist/$EXE_NAME"
echo "✅ copy 완료: $TARGET_DIR/$EXE_NAME"
echo "✅ copy 완료: $TARGET_DIR/.env.real"
