#!/bin/bash
# Double-click this file to start FF TCG Price Tracker on a Mac.
cd "$(dirname "$0")"
if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' 2>/dev/null; then
  python3 app.py
else
  echo "Python 3 is needed to run this app."
  echo "Opening the Python download page. Install it, then double-click this file again."
  open "https://www.python.org/downloads/macos/"
  read -n 1 -s -r -p "Press any key to close this window."
fi
