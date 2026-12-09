# Maintainer: rsteube <rsteube@users.noreply.github.com>

pkgname=carapace-spec
pkgver=1.10.2
pkgrel=1
_upstream_version="${pkgver//_/-}"
pkgdesc='A multi-shell completion spec'
arch=('x86_64')
url='https://github.com/carapace-sh/carapace-spec'
license=('MIT')
makedepends=('go' 'git')
provides=('carapace-spec-bin')
conflicts=('carapace-spec-bin')
source=("$pkgname::git+$url.git#tag=v$_upstream_version")
sha256sums=('da565cc520350158395a2a7285c561518476c672ded5fa7e13da6960dfe740c9')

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
    go generate ./...
    go build -trimpath -ldflags="-X main.version=$_upstream_version" -o "$pkgname" "./cmd/$pkgname"
}

package() {
    cd "$srcdir/$pkgname"
    install -Dm755 "$pkgname" "$pkgdir/usr/bin/$pkgname"
    install -Dm644 LICENSE "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
}
