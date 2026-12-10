#!/bin/sh
# Pull the newest code (and reinstall requirements if they changed), then start the bot.
# A failed update is reported and the bot starts with the code it already has.
cd /app
python scripts/self_update.py /app
status=$?
if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then
    echo "Self-update did not finish; starting the current code."
fi
exec python -m anibot
