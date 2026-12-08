#!/usr/bin/env bash
set -euo pipefail

# Install dependencies silently into the active Python environment and launch the bot.
python3 -m pip install -r requirements.txt --quiet
exec python3 -m anibot
