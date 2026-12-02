#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if command -v py >/dev/null 2>&1 && py -3 --version >/dev/null 2>&1; then
  BOOK_PYTHON=(py -3)
elif command -v python3 >/dev/null 2>&1 && python3 --version >/dev/null 2>&1; then
  BOOK_PYTHON=(python3)
elif command -v python >/dev/null 2>&1 && python --version >/dev/null 2>&1; then
  BOOK_PYTHON=(python)
else
  echo 'Python 3 is required. Install Python 3, reopen the terminal and retry.' >&2
  exit 1
fi
PORT="${1:-8000}"
if [[ ! "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1024 || PORT > 65535 )); then
  echo 'Choose a port between 1024 and 65535.' >&2; exit 1
fi
"${BOOK_PYTHON[@]}" "$PROJECT_DIR/scripts/validate-book.py" --docs "$PROJECT_DIR/docs"
echo "Open http://127.0.0.1:$PORT in your browser."
echo 'Review the changed questions and their solutions. Press Ctrl+C here to stop.'
"${BOOK_PYTHON[@]}" -m http.server "$PORT" --bind 127.0.0.1 --directory "$PROJECT_DIR/docs"
