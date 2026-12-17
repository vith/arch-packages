pkgname=cline
pkgver=3.0.77
pkgrel=1
pkgdesc='Autonomous coding agent CLI - capable of creating/editing files, running commands, using the browser, and more'
arch=('x86_64')
url='https://github.com/cline/cline'
license=('Apache-2.0')
depends=('glibc' 'nodejs')
makedepends=('bun')
provides=('cline-cli')
conflicts=('cline-cli')
options=('!debug' '!strip')
source=("cline-${pkgver}.tar.gz::https://github.com/cline/cline/archive/refs/tags/cli-v${pkgver}.tar.gz")
sha256sums=('f5c84e542e6113a66aff5ece3705da0c69f2200602b8e85dc4a3250712999cfd')

_srcroot="cline-cli-v${pkgver}"

prepare() {
  cd "$_srcroot"
  # The third-party notices step refuses any Bun other than the one its vendored
  # Bun runtime notices were generated for (upstream's pinned 1.4.2); refreshing
  # them needs an authenticated GitHub CLI. Build with Arch's bun and keep the
  # vendored notices.
  sed -i 's/^\(\s*\)if (Bun\.version !== vendored\.bunVersion) {$/\1if (false) {/' \
    scripts/third-party-notices/bun-runtime.ts
  grep -q '^\s*if (false) {$' scripts/third-party-notices/bun-runtime.ts
}

build() {
  cd "$_srcroot"
  # Install scripts only serve the VS Code extension (better-sqlite3, grpc-tools)
  # and the repository's husky Git hooks; the CLI build needs none of them.
  bun install --frozen-lockfile --ignore-scripts

  # Builds the SDK packages, the CLI bundle and the Cline Hub dashboard, then
  # compiles the standalone host-platform executable (Bun runtime embedded) and
  # runs upstream's smoke test against it. This is what npm ships as
  # @cline/cli-linux-x64.
  cd apps/cli
  bun script/build.ts --single
}

package() {
  cd "$_srcroot/apps/cli"

  # Same layout as `npm install -g cline` after its postinstall: the Node
  # launcher in bin/ execs the compiled binary cached at bin/.cline. Installed
  # outside node_modules so the CLI does not take itself for an npm install and
  # run `npm update -g cline` on exit.
  local _dest="$pkgdir/usr/lib/$pkgname"
  install -Dm755 bin/cline "$_dest/bin/cline"
  install -Dm644 bin/ca-certs.cjs "$_dest/bin/ca-certs.cjs"
  install -Dm755 dist/cli-linux-x64/bin/cline "$_dest/bin/.cline"

  install -d "$pkgdir/usr/bin"
  ln -s "/usr/lib/$pkgname/bin/cline" "$pkgdir/usr/bin/cline"

  install -Dm644 ../../LICENSE "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
  install -Dm644 dist/THIRD_PARTY_NOTICES.txt \
    "$pkgdir/usr/share/licenses/$pkgname/THIRD_PARTY_NOTICES.txt"
}
