# Maintainer: Matthew Sexton <matthew@asylumtech.com>
# Contributor: lsf <lsf@lsf>
pkgname=wifite-git
_pkgname=${pkgname%-git}
pkgver=r729.dccebcdde
pkgrel=2.1
pkgdesc="A tool to attack multiple WEP and WPA encrypted networks at the same time"
arch=(any)
url="https://github.com/kimocoder/wifite2"
license=('GPL-2.0-only')
depends=('python' 'python-chardet' 'python-requests' 'python-rich' 'python-scapy'
         'aircrack-ng' 'iproute2' 'iw')
optdepends=(
  'wireshark-cli: detecting WPS networks and inspecting handshake capture files'
  'reaver: WPS Pixie-Dust & brute-force attacks'
  'bully: WPS Pixie-Dust & brute-force attacks'
  'cowpatty: detect WPA handshakes'
  'pyrit: detect WPA handshakes'
  'macchanger: change MAC for attacks'
  'hashcat: cracking PMKID hashes'
  'john: cracking PMKID hashes'
  'hcxdumptool: capturing PMKID hashes'
  'hcxtools: converting PMKID packet captures into hashcat format'
)
makedepends=('git' 'python-build' 'python-installer' 'python-poetry-core')
source=(${pkgname}::git+${url}.git)
sha256sums=('SKIP')
provides=("${_pkgname}" "${_pkgname}2")
conflicts=("${_pkgname}" "${_pkgname}2")

pkgver() {
  cd "${pkgname}"
  printf "r%s.%s" "$(git rev-list --count HEAD)" "$(git rev-parse --short HEAD)"
}

build() {
  cd "${pkgname}"
  python -m build --wheel --no-isolation
}

package() {
  cd "${pkgname}"
  python -m installer --destdir="$pkgdir" dist/*.whl
  install -Dm 644 README.md -t "${pkgdir}/usr/share/doc/${pkgname}"
  # Wifite's default dictionary search path for system installs.
  install -Dm 644 wordlists/wordlist-probable.txt -t "${pkgdir}/usr/share/dict/wordlists"
}
