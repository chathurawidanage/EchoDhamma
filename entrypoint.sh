#!/bin/bash
set -e

# Start the bgutil PO token provider server on localhost:4416
node /opt/bgutil-ytdlp-pot-provider/server/build/main.js --port 4416 &

# Wait briefly for the provider to start listening before serving requests
for _ in $(seq 1 30); do
    if curl -s -o /dev/null http://127.0.0.1:4416/; then
        echo "POT provider server ready"
        break
    fi
    sleep 1
done

# Run the server using gunicorn
exec gunicorn --bind 0.0.0.0:8080 --timeout 3600 --access-logfile - --error-logfile - echodhamma.server:app
