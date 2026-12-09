# Maintainer: rsteube <rsteube@users.noreply.github.com>

pkgname=carapace-bridge
pkgver=1.8.2
pkgrel=1
_upstream_version="${pkgver//_/-}"
pkgdesc='A multi-shell completion bridge'
arch=('x86_64')
url='https://github.com/carapace-sh/carapace-bridge'
license=('MIT')
makedepends=('go' 'git')
provides=('carapace-bridge-bin')
conflicts=('carapace-bridge-bin')
source=("$pkgname::git+$url.git#tag=v$_upstream_version")
sha256sums=('6d8ef9649b06f1bfb661bffdfe9578b4a52a2e7c4797ebabb34c3a2d37815073')

prepare() {
    cd "$srcdir/$pkgname"
    export GOPATH="$srcdir"
    go mod download -modcacherw
}

build() {
    cd "$srcdir/$pkgname"
    export GOPATH="$srcdir"
    export GOFLAGS='-buildmode=pie -mod=readonly -modcacherw'
    export CGO_ENABLED=0
    go build -trimpath -ldflags="-X main.version=$_upstream_version" -o "$pkgname" "./cmd/$pkgname"
}

package() {
    cd "$srcdir/$pkgname"
    install -Dm755 "$pkgname" "$pkgdir/usr/bin/$pkgname"
    install -Dm644 LICENSE "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
}
