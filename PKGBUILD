pkgname=mimo-code
pkgver=0.1.18
pkgrel=1
pkgdesc='Xiaomi MiMo coding agent for the terminal (opencode fork)'
arch=('x86_64')
url='https://github.com/XiaomiMiMo/MiMo-Code'
license=('MIT')
depends=(
  'glibc'
  'icu'
  'libgcc'
  'libstdc++'
  'ripgrep'
)
makedepends=('bun')
optdepends=(
  'wl-clipboard: clipboard support on Wayland'
  'xclip: clipboard support on X11'
  'xsel: clipboard support on X11'
)
provides=('mimo-code-bin')
conflicts=('mimo-code-bin')
options=('!debug' '!strip')
source=("${pkgname}-${pkgver}.tar.gz::https://github.com/XiaomiMiMo/MiMo-Code/archive/refs/tags/v${pkgver}.tar.gz")
sha256sums=('25256c3174b71191e33a5bf28f80faa21f16dcc8f0b3d8ba041f83b5f0101a81')

prepare() {
  cd "MiMo-Code-${pkgver}"
  bun install --frozen-lockfile --ignore-scripts

  # build.ts refuses any bun other than the exact packageManager pin; build with Arch's bun.
  sed -i 's/^if (pinned && Bun\.version !== pinned) {$/if (false) {/' packages/cli/script/build.ts
  grep -qx 'if (false) {' packages/cli/script/build.ts
}

build() {
  cd "MiMo-Code-${pkgver}/packages/cli"
  # --single builds only the native linux-x64 (non-baseline, glibc) target, like the
  # official mimocode-linux-x64 release asset.
  MIMOCODE_VERSION="${pkgver}" MIMOCODE_CHANNEL=latest \
    bun run ./script/build.ts --single --skip-install
}

package() {
  cd "MiMo-Code-${pkgver}"
  install -Dm755 packages/cli/dist/mimocode-linux-x64/bin/mimo "${pkgdir}/usr/bin/mimo"
  install -Dm644 -t "${pkgdir}/usr/share/licenses/${pkgname}" LICENSE USE_RESTRICTIONS.md
}
