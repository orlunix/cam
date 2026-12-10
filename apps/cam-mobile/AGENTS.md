# Android shell

Read the root workflow and `web/AGENTS.md`. The app uses Android WebView plus
native SSH/terminal bridges. `build.sh` uses Android SDK command-line tools;
see its prerequisites. Version comes from `VERSION`. Build output is under
`build/` and is never source-controlled.

Provide your own signing keystore and `CAM_MOBILE_KEYSTORE_PASSWORD`. Do not
commit keys/passwords or upload signing material in plaintext. Keep a private
recoverable backup. Package freshly generated CAMC and Server resources;
never restore an old bundled artifact to make a build pass.

Keep native-host and container paths distinct. Test first-screen buffering,
actual viewport sizes, keyboard/history/copy, clean detach vs network loss,
and lifecycle handling. Record JVM/source tests and real-device tests
separately. Native bridge changes may require an APK release; optional tools
should continue to use extensions.
