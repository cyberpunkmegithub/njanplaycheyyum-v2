#!/bin/sh
# PO-token provider (bgutil) on localhost:4416, then bot
cd /opt/bgutil/server/node_modules && deno run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts &
cd /app
exec python main.py
