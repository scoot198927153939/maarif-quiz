#!/bin/bash
# نشر التطبيق على GoDaddy: نسخة احتياطية من قاعدة البيانات، ترحيل، ملفات ثابتة، إعادة تشغيل.
# يُشغَّل من .cpanel.yml. السجل: ~/logs/elmaaref-deploy.log
set -euo pipefail

APP_HOME=/home/sava1408
APP="$APP_HOME/repositories/maarif-quiz"
LOG="$APP_HOME/logs/elmaaref-deploy.log"
mkdir -p "$APP_HOME/logs"
exec >>"$LOG" 2>&1

cd "$APP"
echo "=== $(date '+%Y-%m-%d %H:%M:%S') deploy $(git rev-parse --short HEAD 2>/dev/null || true)"

# بايثون البيئة الافتراضية التي أنشأها Setup Python App
PY=$(ls -1d "$APP_HOME"/virtualenv/repositories/maarif-quiz/*/bin/python 2>/dev/null | sort -V | tail -1 || true)
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  echo "ERROR: virtualenv python not found under $APP_HOME/virtualenv/repositories/maarif-quiz"
  exit 1
fi
echo "python: $PY"

export DJANGO_SETTINGS_MODULE=config.settings
export DJANGO_DEBUG=0

mkdir -p backups tmp

# نسخة احتياطية قبل الترحيل، نحتفظ بآخر 10 فقط
if [ -f db.sqlite3 ]; then
  cp -p db.sqlite3 "backups/db_before_deploy_$(date +%Y%m%d_%H%M%S).sqlite3"
  ls -1t backups/db_before_deploy_*.sqlite3 | tail -n +11 | xargs -r rm -f
fi

# تثبيت المكتبات فقط إذا تغيّر requirements.txt
REQ_HASH=$(sha256sum requirements.txt | cut -d' ' -f1)
if [ "$(cat tmp/requirements.sha256 2>/dev/null || true)" != "$REQ_HASH" ]; then
  "$PY" -m pip install -q -r requirements.txt
  echo "$REQ_HASH" > tmp/requirements.sha256
fi

"$PY" manage.py migrate --noinput
"$PY" manage.py collectstatic --noinput -v 0

# إعادة تشغيل Passenger (مثل زر REDÉMARRER)
touch tmp/restart.txt
echo "=== done $(date '+%H:%M:%S')"
