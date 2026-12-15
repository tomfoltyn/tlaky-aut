#!/bin/sh
# Sestaví balíček. Je to čistý Python, takže stačí dpkg-deb na libovolném PC.
set -e
cd "$(dirname "$0")/.."
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' tpms_zero/__init__.py)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
chmod 755 "$stage"
base="$stage/usr/share/APPLaunch"
mkdir -p "$base/apps/tpms-zero/tpms_zero/fonts" "$base/applications" "$base/share/images" \
    "$stage/usr/bin" "$stage/usr/lib/udev/rules.d" "$stage/usr/share/doc/tpms-zero" "$stage/DEBIAN" dist
install -m 644 tpms_zero/*.py "$base/apps/tpms-zero/tpms_zero/"
install -m 644 tpms_zero/fonts/* "$base/apps/tpms-zero/tpms_zero/fonts/"
install -m 644 packaging/icon.png "$base/share/images/tpms-zero.png"
install -m 644 packaging/60-tpms-zero.rules "$stage/usr/lib/udev/rules.d/"
install -m 644 LICENSE "$stage/usr/share/doc/tpms-zero/copyright"
install -m 644 README.md "$stage/usr/share/doc/tpms-zero/"
cat > "$stage/usr/bin/tpms-zero" <<'W'
#!/bin/sh
export PYTHONPATH=/usr/share/APPLaunch/apps/tpms-zero PYTHONDONTWRITEBYTECODE=1
exec python3 -m tpms_zero "$@"
W
chmod 755 "$stage/usr/bin/tpms-zero"
cat > "$base/applications/tpms-zero.desktop" <<'D'
[Desktop Entry]
Name=TPMS Zero
Exec=/usr/bin/tpms-zero
Terminal=false
Icon=share/images/tpms-zero.png
Type=Application
D
cat > "$stage/DEBIAN/control" <<C
Package: tpms-zero
Version: $version
Architecture: all
Maintainer: tomfoltyn <92469232+tomfoltyn@users.noreply.github.com>
Section: APPLaunch
Priority: optional
Depends: python3 (>= 3.11), python3-pil, python3-numpy, python3-evdev, python3-spidev
Recommends: alsa-utils
Description: Tlak v pneumatikách ze senzorů TPMS
 Čte senzory TPMS přes modul CC1101 na Cardputeru Zero. Jen příjem.
C
install -m 755 packaging/postinst "$stage/DEBIAN/postinst"
dpkg-deb --root-owner-group -Zxz --build "$stage" "dist/tpms-zero_${version}_all.deb"
