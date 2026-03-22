#!/bin/zsh
set -e

cd "$(dirname "$0")"

PY="./.venv312/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "Missing .venv312 launcher environment."
  echo
  echo "Create it with:"
  echo "  /opt/homebrew/bin/python3.12 -m venv .venv312"
  echo "  ./.venv312/bin/python -m pip install customtkinter packaging Pillow opencv-python-headless numpy"
  echo
  echo "Then run this launcher again."
  read -k 1 "?Press any key to close..."
  echo
  exit 1
fi

exec "$PY" android_pro_suite_final.py
