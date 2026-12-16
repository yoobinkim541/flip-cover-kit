#!/usr/bin/env bash
# Morphe(ReVanced 계열) 패치를 적용한 YouTube·YouTube Music과 MicroG-RE를 Flip5에 자동으로 설치·갱신한다.
# 리눅스 서버의 systemd 사용자 타이머(morphe-update.timer)가 하루 한 번 실행한다. 문서: README.md
#
# 1) MorpheApp 공식 GitHub 릴리스에서 CLI·패치·MicroG-RE 최신판을 받는다.
# 2) 패치가 지원하는 앱 버전 중 원본 APK를 구할 수 있는 가장 새 버전을 고른다(archive.org jhc-apks).
# 3) 원본 APK를 Google 공식 apksigner로 검증하고, 고정해 둔 Google 인증서 지문과 맞을 때만 패치한다.
# 4) 항상 같은 키(morphe.keystore)로 서명해 Flip5에 `adb install -r`로 덮어 설치한다(데이터 유지).
# 이미 같은 패치·앱 버전이 설치돼 있으면 아무것도 하지 않는다.
set -euo pipefail

ROOT=${MORPHE_ROOT:-$HOME/morphe-build}
TOOLS=$ROOT/tools
CACHE=$ROOT/cache
OUT=$ROOT/out
STATE=$ROOT/state.json
JAVA=$TOOLS/jre/bin/java
PHONE=${MORPHE_PHONE:-flip5-termux}          # Termux SSH 별칭. Termux adb가 폰 자신에 붙어 있어야 한다.
KEY_BACKUP=$HOME/.config/morphe-build/morphe.keystore
ARCHIVE=https://archive.org/download/jhc-apks/apks

# 앱 이름|원본 패키지|아카이브 아키텍처 접미사|허용하는 Google 서명 인증서 SHA-256(공백 구분)
APPS=(
  "YouTube|com.google.android.youtube|all|3d7a1223019aa39d9ea0e3436ab7c0896bfb4fb679f4de5fe7c23f326c8f994a 5aad2bee6db95d17e05a08d7d1e64c10a1511879154483916b6ae6c7fd9cb0c6"
  "YouTube Music|com.google.android.apps.youtube.music|arm64-v8a|a2a1ad7ba7f41dfca4514e2afeb90691719af6d0fdbed4b09bbf0ed897701ceb 6a2f65ec694a6a632acdcb5080912a565f903d4b8d83f0eb8e44fbdf2660d8e1"
)

# 로그는 표준 오류로(함수 결과를 $(...)로 받는 곳에 섞이지 않게). journald가 모두 모은다.
log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
state_get() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$STATE" "$1" 2>/dev/null || true; }
state_set() {
  python3 - "$STATE" "$1" "$2" <<'PY'
import json, os, sys
path, key, value = sys.argv[1:4]
data = json.load(open(path)) if os.path.exists(path) else {}
data[key] = value
tmp = path + ".tmp"
json.dump(data, open(tmp, "w"), indent=2)
os.replace(tmp, path)
PY
}

# 최신 릴리스에서 이름이 정규식과 맞는 첫 파일: "태그 URL"
latest_asset() {
  curl -fsSL "https://api.github.com/repos/$1/releases/latest" | python3 -c '
import json, re, sys
release = json.load(sys.stdin)
for asset in release["assets"]:
    if re.fullmatch(sys.argv[1], asset["name"]):
        print(release["tag_name"], asset["browser_download_url"]); break
' "$2"
}

fetch_tool() {  # 저장소 정규식 대상파일 → 버전 출력
  local tag url
  read -r tag url < <(latest_asset "$1" "$2")
  [ -n "${url:-}" ] || { log "릴리스를 찾지 못함: $1"; return 1; }
  if [ "$(state_get "tool:$3")" != "$tag" ] || [ ! -s "$TOOLS/$3" ]; then
    curl -fsSL -o "$TOOLS/$3.new" "$url" && mv "$TOOLS/$3.new" "$TOOLS/$3"
    state_set "tool:$3" "$tag"
    log "$1 $tag 받음"
  fi
  echo "$tag"
}

# Google 공식 apksigner로 서명을 실제로 검증하고 허용 지문이 하나라도 나오는지 본다(실패·빈 결과면 거부).
verify_google() {
  local out
  out=$("$JAVA" -jar "$TOOLS/apksigner.jar" verify --print-certs "$1" 2>&1) || { log "서명 검증 실패: $1"; return 1; }
  for digest in $2; do
    grep -q "certificate SHA-256 digest: $digest" <<<"$out" && return 0
  done
  log "Google 인증서가 아님: $1"
  return 1
}

phone_install() {  # 로컬 APK → 폰에 덮어 설치
  local name; name=$(basename "$1")
  ssh -o BatchMode=yes "$PHONE" 'mkdir -p ~/morphe'
  scp -q "$1" "$PHONE:morphe/$name"
  ssh -o BatchMode=yes "$PHONE" "~/.termux/bin/mobile-adb-self-connect.sh && adb -s \$(cat ~/.termux/adb-serial) install -r ~/morphe/$name; status=\$?; rm -f ~/morphe/$name; exit \$status"
}

main() {
  mkdir -p "$TOOLS" "$CACHE" "$OUT" "$TOOLS/morphe-data"
  # 서명 키가 바뀌면 업데이트 설치가 막히므로 백업에서 되살린다
  [ -s "$TOOLS/morphe-data/morphe.keystore" ] || cp "$KEY_BACKUP" "$TOOLS/morphe-data/morphe.keystore"
  [ -x "$JAVA" ] && [ -s "$TOOLS/apksigner.jar" ] || { log "JRE 21 또는 apksigner.jar 없음(문서의 처음 설치 참고)"; exit 1; }

  fetch_tool MorpheApp/morphe-cli 'morphe-desktop-.*-all\.jar' morphe-cli.jar >/dev/null
  local patches; patches=$(fetch_tool MorpheApp/morphe-patches 'patches-.*\.mpp' patches.mpp)
  local microg; microg=$(fetch_tool MorpheApp/MicroG-RE 'microg-[0-9.]+\.apk' microg.apk)

  if [ "$(state_get installed:microg)" != "$microg" ]; then
    phone_install "$TOOLS/microg.apk" && state_set installed:microg "$microg" && log "MicroG-RE $microg 설치"
  fi

  local listing; listing=$(curl -fsSL https://archive.org/metadata/jhc-apks | python3 -c '
import json, sys
print("\n".join(f["name"] for f in json.load(sys.stdin)["files"]))')
  local failed=0 entry
  for entry in "${APPS[@]}"; do
    IFS='|' read -r name pkg arch digests <<<"$entry"
    # 패치가 지원하는 버전(많이 쓰이는 순)에서 아카이브에 있는 첫 버전
    local version="" candidate
    for candidate in $("$JAVA" -jar "$TOOLS/morphe-cli.jar" list-versions --patches="$TOOLS/patches.mpp" -f "$pkg" 2>/dev/null \
                        | sed -nE 's/^\s+([0-9.]+) \(.*/\1/p' | sort -t. -k1,1nr -k2,2nr -k3,3nr); do
      if grep -qx "apks/$pkg/$pkg-$candidate-$arch.apk" <<<"$listing"; then version=$candidate; break; fi
    done
    [ -n "$version" ] || { log "$name: 받을 수 있는 지원 버전이 없음"; failed=1; continue; }
    local want="$patches/$version"
    if [ "$(state_get "installed:$pkg")" = "$want" ]; then log "$name: 최신($want)"; continue; fi

    local base="$CACHE/$pkg-$version.apk" patched="$OUT/$pkg-$version-morphe-$patches.apk"
    if [ ! -s "$base" ]; then
      if ! curl -fsSL -o "$base.part" "$ARCHIVE/$pkg/$pkg-$version-$arch.apk"; then
        log "$name: 원본 $version 다운로드 실패"; rm -f "$base.part"; failed=1; continue
      fi
      mv -f "$base.part" "$base"
    fi
    if ! verify_google "$base" "$digests"; then rm -f "$base"; failed=1; continue; fi
    if ! "$JAVA" -jar "$TOOLS/morphe-cli.jar" patch --patches="$TOOLS/patches.mpp" -o "$patched" "$base" >"$OUT/$pkg.log" 2>&1; then
      log "$name: 패치 실패($OUT/$pkg.log)"; failed=1; continue
    fi
    if phone_install "$patched"; then
      state_set "installed:$pkg" "$want"
      log "$name: $want 설치"
      find "$CACHE" -name "$pkg-*.apk" ! -name "$(basename "$base")" -delete    # 지난 원본 정리
      rm -f "$patched"
    else
      log "$name: 폰 설치 실패"; failed=1
    fi
  done
  exit $failed
}

main "$@"
