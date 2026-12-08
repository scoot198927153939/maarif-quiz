#!/bin/bash
# مهمة Cron في cPanel كل 5 دقائق: إذا تغيّر الكود على الخادم (بعد سحب GitHub) يشغّل النشر مرة واحدة.
# تكتب الالتزام المنشور في tmp/deployed_sha، والفاشل في tmp/failed_sha (لا يعاد إلا مع التزام جديد).
APP=/home/sava1408/repositories/maarif-quiz
cd "$APP" || exit 1
mkdir -p tmp

GIT=$(command -v git || echo /usr/local/cpanel/3rdparty/bin/git)
HEAD=$("$GIT" rev-parse HEAD 2>/dev/null) || exit 1

[ "$(cat tmp/deployed_sha 2>/dev/null)" = "$HEAD" ] && exit 0
[ "$(cat tmp/failed_sha 2>/dev/null)" = "$HEAD" ] && exit 0

# قفل حتى لا يعمل نشران معا
mkdir tmp/deploy.lock 2>/dev/null || exit 0
trap 'rmdir tmp/deploy.lock' EXIT

if /bin/bash "$APP/deploy/cpanel_deploy.sh"; then
  echo "$HEAD" > tmp/deployed_sha
  rm -f tmp/failed_sha
else
  echo "$HEAD" > tmp/failed_sha
fi
