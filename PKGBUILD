# Maintainer: Zen Wen <zen.8841@gmail.com>
# Contributor: Moritz Bunkus <moritz@bunkus.org>

pkgname="osslsigncode"
pkgver="2.16"
pkgrel=1
pkgdesc="OpenSSL based Authenticode signing for PE/MSI/Java CAB files"
arch=('i686' 'x86_64')
url="https://github.com/mtrojnar/osslsigncode"
license=('GPL-3.0-or-later')
depends=('curl' 'openssl' 'zlib')
makedepends=('cmake' 'pandoc' 'perl' 'python')
checkdepends=('python-cryptography>=37.0.2')
source=("https://github.com/mtrojnar/${pkgname}/archive/${pkgver}.tar.gz")
sha512sums=('02f1235126b821c1aa6eb933a0ea2a0fc8dc08cfa5c0ee6776a50a0c0c48df8cb8b73a7fae08962b90564bfd94b9bb5d651a878423f63e4dde712de8f95028bc')

build() {
  cd "$srcdir"
  cmake \
    -B build -S "$srcdir/osslsigncode-${pkgver}" \
    -DCMAKE_BUILD_TYPE=None \
    -DCMAKE_INSTALL_PREFIX=/usr
  cmake --build build
}

check() {
  cd "$srcdir/build"
  ctest -C Release --output-on-failure --no-tests=error
}

package() {
  cd "$srcdir"

  DESTDIR="$pkgdir" cmake --install build
  install -Dm644 build/osslsigncode.1 "$pkgdir/usr/share/man/man1/osslsigncode.1"
  install -Dm644 build/osslsigncode.html "$pkgdir/usr/share/doc/osslsigncode/osslsigncode.html"
}
