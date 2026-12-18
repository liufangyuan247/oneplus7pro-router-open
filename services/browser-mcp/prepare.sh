#!/data/data/com.termux/files/usr/bin/bash
# Private ARM64 binaries only. Never install/upgrade the phone's global packages.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root=$PWD
: "${PREFIX:?Termux required}"
[[ $(uname -m) == aarch64 && ! -e runtime ]] || { echo 'Use a fresh ARM64 directory'; exit 1; }
mkdir -p stage/{lists/partial,cache/archives/partial,packages} state
mirror=${TERMUX_APT_MIRROR:-https://mirrors.tuna.tsinghua.edu.cn/termux/apt}
printf 'deb %s/termux-main stable main\ndeb %s/termux-x11 x11 main\n' "$mirror" "$mirror" > stage/sources.list
cat > stage/apt.conf <<EOF
Dir::Etc::sourcelist "$root/stage/sources.list";
Dir::Etc::sourceparts "-";
Dir::State::lists "$root/stage/lists";
Dir::Cache "$root/stage/cache";
Acquire::Retries "2";
Acquire::https::Timeout "30";
#clear APT::Update::Post-Invoke;
#clear APT::Update::Post-Invoke-Success;
EOF
apt-get -c "$root/stage/apt.conf" update
apt-get -c "$root/stage/apt.conf" --no-upgrade --download-only --no-install-recommends -y install chromium
if ! compgen -G 'stage/cache/archives/chromium_*.deb' >/dev/null; then
  (cd stage/cache/archives && apt-get -c "$root/stage/apt.conf" download chromium)
fi
for package in stage/cache/archives/*.deb; do
  nice -n 10 dpkg-deb -x "$package" stage/packages
done
HOME="$root/state" npm ci --ignore-scripts --no-audit --no-fund --cache="$root/stage/npm"
lib="$root/stage/packages$PREFIX/lib"
LD_LIBRARY_PATH="$lib:$PREFIX/lib" "$lib/chromium/headless_shell" --version
mv stage/packages runtime
python -c "import shutil; shutil.rmtree('stage')"
