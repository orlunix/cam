#!/bin/sh
# Focused JVM compatibility test. No Android SDK, SSH or network is used.
set -eu
if [ "$#" -ne 3 ]; then
  printf '%s\n' 'usage: run-artifact.sh STATIC_CAMC CAMC_JSON ORG_JSON_JAR' >&2
  exit 2
fi
task_binary=$1
task_sidecar=$2
task_json=$3
task_here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
task_source=$task_here/../../app/src/main/java/com/cam/app
task_jsch=$task_here/../../libs/jsch.jar
task_work=$(mktemp -d "${TMPDIR:-/tmp}/camc-mobile-artifact.XXXXXXXX")
trap 'rm -rf -- "$task_work"' EXIT HUP INT TERM
set --
for task_stub in android/util/Base64 android/os/Process android/content/Context android/content/res/AssetManager com/cam/app/MobileCredentialStore; do
  set -- "$@" "$task_here/stubs/$task_stub.java"
done
for task_class in MobileEmbeddedHub MobileSshAuth MobileSshPool MobileSshExec MobileHubLog MobileAgentOutputSessions CamcArtifact; do
  set -- "$@" "$task_source/$task_class.java"
done
"${JAVAC:-javac}" -J-XX:ActiveProcessorCount=2 --release 17 -cp "$task_jsch:$task_json" \
  -d "$task_work/classes" "$@" "$task_here/tests/TestCamcArtifact.java"
"${JAVA:-java}" -XX:ActiveProcessorCount=2 -Xmx256m -cp "$task_work/classes:$task_jsch:$task_json" \
  com.cam.app.TestCamcArtifact "$task_binary" "$task_sidecar" "$task_work/fixture"
