#!/bin/sh
# 容器入口：启动前如库为空可载入样例，随后用 gunicorn 起服务。
# 并行度 K 由 DATUM_PARALLELISM 控制（1=串行），与页面上的补单/换报/查表共用。
set -e

if [ "${LOAD_SAMPLE_ON_EMPTY:-0}" = "1" ]; then
  python -m app.bootstrap
fi

exec gunicorn --bind 0.0.0.0:8000 \
  --workers "${GUNICORN_WORKERS:-2}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-120}" \
  "app.webapp:create_app()"
