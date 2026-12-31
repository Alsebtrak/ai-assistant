#!/bin/bash
# Не начинать сборку, если на диске меньше 2 ГБ свободно.
set -euo pipefail

AVAIL=$(df --output=avail / | tail -1 | tr -d ' ')
if [ "$AVAIL" -lt 2000000 ]; then
    echo "Not enough disk: $AVAIL KB free, need at least 2000000" >&2
    exit 1
fi
echo "disk ok: $((AVAIL / 1024)) MB free"
