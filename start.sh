#!/bin/sh
# One container, three processes:
#   mock High Court middleware :8025 (the pack's own, failures included)
#   AI service (router + case assistant) :8100, called by the app over REST
#   CCMS web app :$PORT, with the 2-hourly fetch scheduler inside it
set -e
python scripts/bootstrap.py
(cd pack/code && exec python mock_hc_middleware.py) &
uvicorn ai_service.app:app --host 127.0.0.1 --port 8100 --log-level warning &
exec uvicorn ccms.web.app:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"
