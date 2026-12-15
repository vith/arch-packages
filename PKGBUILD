pkgname=sesh
pkgver=2.37.0
pkgrel=1
pkgdesc='Smart terminal session manager'
arch=('x86_64')
url='https://github.com/joshmedeski/sesh'
license=('MIT')
depends=('glibc' 'tmux' 'zoxide')
makedepends=('go')
provides=('sesh-bin')
conflicts=('sesh-bin')
source=("sesh-${pkgver}.tar.gz::https://github.com/joshmedeski/sesh/archive/refs/tags/v${pkgver}.tar.gz")
sha256sums=('367b08aafabd4aee469f10c2d5bec7691736380ec5d665400c8f8fb05d721f54')

build() {
  cd "sesh-${pkgver}"
  export CGO_CPPFLAGS="${CPPFLAGS}"
  export CGO_CFLAGS="${CFLAGS}"
  export CGO_CXXFLAGS="${CXXFLAGS}"
  export CGO_LDFLAGS="${LDFLAGS}"
  export GOFLAGS="-buildmode=pie -trimpath -mod=readonly -modcacherw"
  go build -ldflags "-linkmode=external -X main.version=${pkgver}" -o sesh .

  ./sesh man > sesh.1
  for shell in bash fish zsh; do
    ./sesh completion "$shell" > "completion.$shell"
  done
}

package() {
  cd "sesh-${pkgver}"
  install -Dm755 sesh -t "${pkgdir}/usr/bin"
  install -Dm644 sesh.1 -t "${pkgdir}/usr/share/man/man1"
  install -Dm644 completion.bash "${pkgdir}/usr/share/bash-completion/completions/sesh"
  install -Dm644 completion.fish "${pkgdir}/usr/share/fish/vendor_completions.d/sesh.fish"
  install -Dm644 completion.zsh "${pkgdir}/usr/share/zsh/site-functions/_sesh"
  install -Dm644 LICENSE -t "${pkgdir}/usr/share/licenses/${pkgname}"
}
