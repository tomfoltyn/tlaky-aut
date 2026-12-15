#!/bin/sh
# Instalace TPMS Zero na M5Stack Cardputer Zero. Stejný příkaz i aktualizuje.
#   curl -fsSL https://raw.githubusercontent.com/tomfoltyn/tlaky-aut/main/install.sh | sudo sh
set -eu

main() {
    [ "$(id -u)" = 0 ] || { echo "Spusť to přes sudo." >&2; exit 1; }
    for tool in curl tar dpkg-deb apt-get; do
        command -v "$tool" >/dev/null || { echo "Chybí program $tool." >&2; exit 1; }
    done
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    chmod 755 "$work"
    here=$(dirname "$0")
    if [ "$(basename "$0")" = install.sh ] && [ -f "$here/packaging/build_deb.sh" ]; then
        # Spuštěno ze staženého repozitáře: nic se nestahuje.
        cp -r "$here/LICENSE" "$here/README.md" "$here/packaging" "$here/tpms_zero" "$work/"
    else
        echo "Stahuji TPMS Zero…"
        curl -fsSL "${TPMS_ZERO_URL:-https://github.com/tomfoltyn/tlaky-aut/archive/refs/heads/main.tar.gz}" -o "$work/src.tar.gz"
        tar -xzf "$work/src.tar.gz" -C "$work" --strip-components=1
    fi
    sh "$work/packaging/build_deb.sh" >/dev/null
    apt-get update || echo "Seznam balíků se nepodařilo obnovit, zkouším to bez něj."
    apt-get install -y --reinstall "$work"/dist/tpms-zero_*_all.deb
    echo "Hotovo. Po první instalaci Zero restartuj: sudo reboot"
}

main
