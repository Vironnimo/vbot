# vBot for Android

Open `android/` as a Gradle project. The Android app loads the WebUI served by
the selected vBot server. Build the WebUI there when changing its sources.
Android builds need neither Python nor Node.js.

## Local development

Use JDK 21, the checked-in Gradle wrapper, and an Android SDK with Platform
37.0, Build Tools 36.0.0 and Platform Tools. Android Studio's SDK Manager can
install these packages. For command-line development, point `ANDROID_HOME`
at the SDK directory and use a current Android command-line tools installation.

```sh
sdkmanager "platforms;android-37.0" "build-tools;36.0.0" "platform-tools"
cd android
./gradlew testDebugUnitTest lintDebug assembleDebug
```

In PowerShell use `.\gradlew.bat` in place of `./gradlew`. To run on a
development phone or emulator, select the `app` debug configuration in Android
Studio or run `./gradlew installDebug` with that device connected. Debug builds
use `dev.vbot.android.debug`, so they can coexist with a Play installation.
Each has its own server sign-in, permissions and settings.

## Private Handy-Use test

Run `./gradlew testHandyUnitTest lintHandy assembleHandy` to build
`app/build/outputs/apk/handy/app-handy.apk`. This variant uses the local debug
signing key and installs as **vBot Handy** (`dev.vbot.android.handy`).
Use `./gradlew installHandy` on an isolated emulator. The debug and Play
release builds compile the inactive implementation in `src/standard`. Only
`src/handy` declares the accessibility service, app discovery and Stop receiver.
Keep the private APK separate from Play delivery.

Follow [Handy-Use setup](../USAGE.md#android-app) on a test server. Use a
different phone name if the standard app is paired too. Start with one allowed
test Agent and a supported app such as Clock. Verify inspection, launch, a tap,
scrolling and typing into a test field. Check that an old reference fails after
a change, that switching apps exposes no other app's controls and that Stop
withdraws access even with Android Accessibility still enabled.

## Testing a private server

For installed servers see [Android app](../USAGE.md#android-app). For an isolated
development checkout, build the WebUI first. An Android emulator reaches the
host's loopback at `10.0.2.2`. Use the checkout's assigned port and data directory.
For example, with port 22334 and an unused certificate directory outside the
repository, run these from the root of the checkout.

```sh
python -m cli.application.certificate https://10.0.2.2:22334 ../android-test-tls
python -m server.main --host 127.0.0.1 --port 22334 --access authenticated --public-url https://10.0.2.2:22334 --tls-cert ../android-test-tls/cert.pem --tls-key ../android-test-tls/key.pem
```

Keep the key private. Copy the Android setup code from Add device in a signed-in
window on that test server. Approve only the code on the test phone. Verify
that a new pairing has no grants, then share an empty local folder and grant
one test Agent access. Check creating, editing and reading a file, withdrawing
access during a Session, reopening from a notification and revoking the Device.
Re-pairing should reuse the Computer and require fresh grants.

Check battery status, supply a simulated location fix and verify location
withdrawal when leaving vBot. With **Background connection** on, request a
timer and a map search. Check the local review, expiry and revocation before
confirmation. Use synthetic labels and locations. The receiving apps may
send searches to their own services.

With background access off, have a test proxy answer a native WebSocket
upgrade with HTTP 503 and `Retry-After: 30`. Put the app in the background
for a few seconds and return before the deadline. The link should reconnect
automatically once the wait expires. If the app stays hidden instead, it
should reconnect only when reopened.

Check these timing cases with a test proxy and an isolated VPN profile.
Count requests by path without logging their bodies or credentials.

- For a new connection, let the server receive `/api/auth/pair/start` and
  drop its response. Even with automatic VPN enabled, only an explicit
  retry should issue another start.
- Make the initial status check fail. Start a VPN manually, restore the
  route and tap **Try again** before the delayed VPN retry. Verify that
  only one pairing starts and the approval code stays the same.
- In a lifecycle simulation, enable background access and stop the
  Activity before Android delivers `LinkService.onStartCommand`. Fire the
  one-second pause timer, then deliver the service start. The service
  should restore the connection without reopening the app.
- Keep the profile's background VPN option enabled, turn off **Background
  connection** and drop the socket just after the app stops. The VPN
  should stay off.

## Google Play

The application ID is `dev.vbot.android`. Before each new Play upload, increase
`versionCode` in `app/build.gradle.kts` and set `versionName` to the version
shown to users. Use [Play App Signing](https://developer.android.com/studio/publish/app-signing)
with a dedicated upload key. Keep the keystore and its backup outside the checkout.

Run `./gradlew --no-daemon bundleRelease` to produce
`app/build/outputs/bundle/release/app-release.aab`. The bundle is unsigned by
default so anyone can verify the release build. To sign locally, populate the
following environment variables from a secret store for the duration of this
command.

| Variable | Value |
|---|---|
| `VBOT_ANDROID_KEYSTORE` | Absolute path to the upload keystore |
| `VBOT_ANDROID_STORE_PASSWORD` | Keystore password |
| `VBOT_ANDROID_KEY_ALIAS` | Upload key alias |
| `VBOT_ANDROID_KEY_PASSWORD` | Upload key password |

The [Android workflow](../.github/workflows/android.yml) checks Android changes
on pull requests and pushes to main. It runs JVM tests, lint, the debug build and
the optimized release build without any signing credentials.

To generate a signed bundle in Actions, configure the three password and alias
variables above as Actions secrets, plus `VBOT_ANDROID_KEYSTORE_BASE64` holding
the base64-encoded keystore. Run the workflow manually on `main` with
`sign_upload` enabled. The artifact includes the signed app bundle and the
matching R8 mapping for crash reports. No workflow uploads to Play.

Prepare the Play declarations for [contacts](https://support.google.com/googleplay/android-developer/answer/16935362)
and [foreground service use](https://support.google.com/googleplay/android-developer/answer/13392821).
The current app requests read access for Agent name lookups without an interactive
contact selection per request. Acceptance of that use by Google is unverified.
Include the optional calendar and contact lookups, shared folder, approximate
foreground location, battery readings, clock and maps handoffs, server destination
and possible onward processing by a Model Provider in the privacy review. Record
how the operator starts and stops the private background connection.

In Play Console start with the [internal test track](https://support.google.com/googleplay/android-developer/answer/9845334).
Install and update through the tester opt-in link. Verify pairing, permission
revocation, background operation and VPN handoff on a real device before
promoting the tested bundle.
