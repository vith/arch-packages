# Maintainer: vith
# Independently maintained source build; upstream's installer, get.sh and the
# prebuilt isle-bin release programs are not used.
pkgname=isle
pkgver=1.9.2
pkgrel=1
pkgdesc='Notch-style island for the GNOME Shell top bar: music with synced lyrics, calls, a focus timer, a calendar, a file shelf and a voice assistant'
arch=('x86_64')
url='https://github.com/zickrian/isle'
license=('GPL-3.0-or-later' 'OFL-1.1')
depends=(
  'gnome-shell>=1:46'
  'dconf'
  'gtk4'
  'glib2'
  'pango'
  'gdk-pixbuf2'
  'gcc-libs'
  'glibc'
  'bash'
)
makedepends=(
  'rust'
  'git'
  'cmake'
  'clang'
  'pkgconf'
  'shaderc'
  'vulkan-headers'
  'vulkan-icd-loader'
)
optdepends=('vulkan-icd-loader: speech recognition on the graphics card, else on the processor')
install=isle.install
source=("isle::git+https://github.com/zickrian/isle.git#tag=v${pkgver}")
sha256sums=('55d96f8580aae7c1e809b5ed8dd6284756da61472c55d691f057852b6f164e8e')
options=('!lto')

# whisper-rs-sys bundles whisper.cpp and ggml. Its ggml includes rte.glsl twice
# in the set_rows Vulkan shaders, which SPIRV-Tools 1.4.370 rejects, so a copy
# outside the shared Cargo cache with an include guard replaces the registry
# crate. Upstream ggml has since removed rte.glsl (llama.cpp 1f30ac0cea).
_whisper_sys=whisper-rs-sys-0.15.0

prepare() {
  cd isle
  export RUSTUP_TOOLCHAIN=stable
  cargo fetch --locked --target x86_64-unknown-linux-gnu

  rm -rf "$srcdir/$_whisper_sys"
  cp -r "${CARGO_HOME:-$HOME/.cargo}"/registry/src/*/"$_whisper_sys" "$srcdir/"
  sed -i -e '1i #ifndef RTE_GLSL\n#define RTE_GLSL' -e '$a #endif' \
    "$srcdir/$_whisper_sys/whisper.cpp/ggml/src/ggml-vulkan/vulkan-shaders/rte.glsl"
}

build() {
  cd isle
  export RUSTUP_TOOLCHAIN=stable
  export CARGO_TARGET_DIR=target
  # isle-whisper builds whisper.cpp with CMake and its Vulkan backend; the
  # program loads libvulkan.so.1 only when present and otherwise uses the CPU.
  cargo build --frozen --release --config "paths = ['$srcdir/$_whisper_sys']" \
    -p isle-daemon -p isle-shelf -p isle-whisper
}

check() {
  cd isle
  export RUSTUP_TOOLCHAIN=stable
  export CARGO_TARGET_DIR=target
  cargo test --frozen -p isle-core -p isle-assistant -p isle-daemon
}

package() {
  cd isle
  local uuid=isle@zickrian.github.io

  install -Dm755 -t "$pkgdir/usr/bin" \
    target/release/isled target/release/isle-shelf target/release/isle-whisper \
    scripts/isle-charge-limit
  install -Dm755 scripts/setup-voice.sh "$pkgdir/usr/bin/isle-setup-voice"

  # System extension only: nothing enables it or starts the service.
  local ext="$pkgdir/usr/share/gnome-shell/extensions/$uuid"
  install -d "$ext"
  cp -r --no-preserve=ownership gnome-extension/. "$ext/"
  # The settings schema goes where pacman's GLib hook compiles it.
  install -Dm644 -t "$pkgdir/usr/share/glib-2.0/schemas" "$ext"/schemas/*.gschema.xml
  rm -r "$ext/schemas"
  chmod -R u=rwX,go=rX "$ext"

  local service
  for service in io.github.zickrian.isle.Daemon.service io.github.zickrian.isle.ShelfWindow.service isled.service; do
    sed -e 's|@BINDIR@|/usr/bin|' -e 's|file://%h/.local/share/doc/isle|file:///usr/share/doc/isle|' \
      "data/$service" > "$srcdir/$service"
  done
  install -Dm644 -t "$pkgdir/usr/share/dbus-1/services" \
    "$srcdir/io.github.zickrian.isle.Daemon.service" "$srcdir/io.github.zickrian.isle.ShelfWindow.service"
  install -Dm644 -t "$pkgdir/usr/lib/systemd/user" "$srcdir/isled.service"

  # The extension and the shelf ask for the "Inter Variable" family by name.
  install -Dm644 -t "$pkgdir/usr/share/fonts/isle" data/fonts/InterVariable.ttf
  install -Dm644 -t "$pkgdir/usr/share/licenses/$pkgname" LICENSE data/fonts/Inter-LICENSE.txt
  install -Dm644 -t "$pkgdir/usr/share/doc/isle" README.md CHANGELOG.md
}
