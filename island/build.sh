#!/usr/bin/env bash
# Flip5 아일랜드 APK를 Gradle 없이 Android SDK 도구로 만든다(Windows Git Bash 기준).
# 결과: android-island/out/flip5-island.apk (디버그 키로 서명, 개인 기기용)
set -euo pipefail
cd "$(dirname "$0")"
SDK="${ANDROID_SDK:-$LOCALAPPDATA/Android/Sdk}"
BT="$SDK/build-tools/36.0.0"
JAR="$SDK/platforms/android-34/android.jar"
PY="${PYTHON:-/c/Users/asus/.venvs/agent-docs/Scripts/python.exe}"
rm -rf out && mkdir -p out/classes out/dex
javac --release 17 -encoding UTF-8 -nowarn -cp "$JAR" -d out/classes $(find src -name '*.java')
"$BT/d8.bat" --release --min-api 33 --lib "$JAR" --output out/dex $(find out/classes -name '*.class')
"$BT/aapt2.exe" link --manifest AndroidManifest.xml -I "$JAR" -o out/unsigned.apk
"$PY" -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1], 'a').write(sys.argv[2], 'classes.dex')" out/unsigned.apk out/dex/classes.dex
"$BT/zipalign.exe" -p -f 4 out/unsigned.apk out/aligned.apk
"$BT/apksigner.bat" sign --ks "${ANDROID_KEYSTORE:-$USERPROFILE/.android/debug.keystore}" --ks-pass pass:android --out out/flip5-island.apk out/aligned.apk
echo "built out/flip5-island.apk"
