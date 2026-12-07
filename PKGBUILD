pkgname=hostapd-mana
pkgver=2.6.5.r31.ge167908
pkgrel=1.1
pkgdesc="SensePost's modified hostapd for rogue access point (evilAP) attacks (KARMA, EAP)"
arch=('x86_64')
url="https://github.com/sensepost/hostapd-mana"
license=('BSD-3-Clause')
depends=('glibc' 'libnl' 'openssl')
makedepends=('git')
source=("$pkgname::git+https://github.com/sensepost/hostapd-mana.git")
sha256sums=('SKIP')

pkgver() {
  cd "$srcdir/$pkgname"
  git describe --long --tags | sed 's/\([^-]*-g\)/r\1/;s/-/./g'
}

prepare() {
  cd "$srcdir/$pkgname/hostapd"
  # Upstream's defconfig is the MANA build configuration (nl80211, libnl 3, EAP/WPE modes).
  cp defconfig .config
}

build() {
  cd "$srcdir/$pkgname/hostapd"
  make
}

package() {
  cd "$srcdir/$pkgname/hostapd"
  install -Dm755 hostapd "$pkgdir/usr/bin/hostapd-mana"
  install -Dm755 hostapd_cli "$pkgdir/usr/bin/hostapd-mana_cli"
  install -Dm644 ../Readme.md "$pkgdir/usr/share/doc/$pkgname/Readme.md"
  install -Dm644 hostapd.conf "$pkgdir/usr/share/doc/$pkgname/examples/hostapd-mana.conf"
  install -Dm644 ../COPYING "$pkgdir/usr/share/licenses/$pkgname/COPYING"
}
