# Maintainer: vith
# COSMIC Terminal built from the upstream release with cosmic-terminal-vith.patch:
# a line height setting, an optional setting to draw box-drawing and block
# characters in the terminal, and row heights in whole screen pixels.
# Build and install steps follow Arch's cosmic-terminal recipe.
pkgname=cosmic-terminal-vith
pkgver=1.12.0
pkgrel=1
pkgdesc='COSMIC Terminal with a line height setting and optional built-in box drawing'
arch=('x86_64')
url='https://github.com/pop-os/cosmic-term'
# Apache-2.0 covers the box-drawing code adapted from Alacritty.
license=('GPL-3.0-only' 'Apache-2.0')
depends=(
  'libgcc'
  'glibc'
  'libxkbcommon'
  'wayland'
  'cosmic-icon-theme'
)
makedepends=(
  'cargo'
  'git'
  'just'
  'lld'
)
provides=("cosmic-terminal=1:${pkgver}")
conflicts=('cosmic-terminal')
source=(
  "cosmic-term::git+https://github.com/pop-os/cosmic-term.git#tag=epoch-${pkgver}"
  'cosmic-terminal-vith.patch'
)
sha256sums=(
  '28ae4e764f56b7f55aa7768493a62e155a8215ea72204ff8bf9fe114e90e1b35'
  '8cebd1f4672cef97f70506441336f5034e989525d2f9744f68f85f124be093a7'
)
options=('!lto')

prepare() {
  cd cosmic-term
  patch -Np1 -i ../cosmic-terminal-vith.patch
  cargo fetch --locked --target x86_64-unknown-linux-gnu
}

build() {
  cd cosmic-term
  export CARGO_TARGET_DIR=target
  RUSTFLAGS+=" -C link-arg=-fuse-ld=lld"
  just build-release --frozen
}

check() {
  cd cosmic-term
  export CARGO_TARGET_DIR=target
  RUSTFLAGS+=" -C link-arg=-fuse-ld=lld"
  cargo test --frozen --release
}

package() {
  cd cosmic-term
  just rootdir="${pkgdir}" install
  install -Dm644 /dev/stdin "${pkgdir}/usr/share/licenses/${pkgname}/NOTICE" <<'NOTICE'
src/box_drawing.rs is adapted from Alacritty
(https://github.com/alacritty/alacritty), licensed under the Apache License 2.0
(/usr/share/licenses/spdx/Apache-2.0.txt).
NOTICE
}
