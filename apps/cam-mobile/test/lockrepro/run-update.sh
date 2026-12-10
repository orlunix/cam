#!/bin/sh
set -eu
task_here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
task_source=$task_here/../../app/src/main/java/com/cam/app
task_json=$1
task_jsch=$task_here/../../libs/jsch.jar
task_work=$(mktemp -d "${TMPDIR:-/tmp}/camc-mobile-update.XXXXXXXX")
trap 'rm -rf -- "$task_work"' EXIT HUP INT TERM
set --
for task_stub in android/util/Base64 android/os/Process android/content/Context android/content/res/AssetManager com/cam/app/MobileCredentialStore; do
    set -- "$@" "$task_here/stubs/$task_stub.java"
done
for task_class in MobileEmbeddedHub MobileSshAuth MobileSshPool MobileSshExec MobileHubLog MobileAgentOutputSessions CamcArtifact; do
    set -- "$@" "$task_source/$task_class.java"
done
"${JAVAC:-javac}" -J-XX:ActiveProcessorCount=2 --release 17 -cp "$task_jsch:$task_json" -d "$task_work/classes" "$@" "$task_here/tests/TestCamcUpdate.java"
"${JAVA:-java}" -XX:ActiveProcessorCount=2 -Xmx256m -cp "$task_work/classes:$task_jsch:$task_json" com.cam.app.TestCamcUpdate \
    "$task_here/../../../cam-desktop/electron/camc-update.sh" "$task_work/fixture"
