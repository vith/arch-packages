#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} != --inside ]]; then
  [[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux && ${RUNNER_ENVIRONMENT:-} == github-hosted && $(uname -m) == x86_64 ]] || { echo 'smoke requires disposable GitHub Linux x86_64 runner' >&2; exit 1; }
  [[ $# == 3 || $# == 4 ]] || { echo 'usage: tools/smoke.sh expected.json enrollment.json output-dir [snapshot-id]' >&2; exit 2; }
  root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
  image=$(<"$root/build-image.txt")
  [[ $image =~ ^ghcr.io/archlinux/archlinux@sha256:[0-9a-f]{64}$ ]] || exit 1
  snapshot=${4:-}
  [[ -z $snapshot || $snapshot =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo 'invalid snapshot' >&2; exit 1; }
  mkdir -p -- "$3"
  output=$(realpath -- "$3")
  shopt -s nullglob dotglob
  existing=("$output"/*)
  ((${#existing[@]} == 0)) || { echo 'smoke evidence directory must be empty' >&2; exit 1; }
  shopt -u nullglob dotglob
  container=$(docker create --platform linux/amd64 --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER --cap-add SETUID --cap-add SETGID --cap-add SETPCAP --cap-add SETFCAP --cap-add SYS_CHROOT --cap-add SYS_ADMIN --cap-add NET_ADMIN --cap-add MKNOD --security-opt no-new-privileges --security-opt apparmor=unconfined "$image" /bin/bash /smoke.sh --inside "$snapshot")
  trap 'docker rm -f "$container" >/dev/null' EXIT
  docker cp "$root/tools/smoke.sh" "$container:/smoke.sh"
  docker cp "$root/tools/apexshot-smoke.sh" "$container:/apexshot-smoke.sh"
  docker cp "$root/tools/public-smoke.sh" "$container:/public-smoke.sh"
  docker cp "$root/tools/public-x11.py" "$container:/public-x11.py"
  docker cp "$root/tools/public-http.py" "$container:/public-http.py"
  docker cp "$root/tools/consumer_fixtures.py" "$container:/consumer_fixtures.py"
  docker cp "$root/tools/consumer-fixtures.json" "$container:/consumer-fixtures.json"
  docker cp "$root/tools/dependency_repo.py" "$container:/dependency_repo.py"
  tar -C "$root" -cf - tools/github_api.py tools/pacman_download.py | docker cp - "$container:/"
  docker cp "$root/keys/chaotic-aur.asc" "$container:/chaotic-aur.asc"
  docker cp "$root/keys/arch-packages.asc" "$container:/key.asc"
  docker cp "$root/keys/fingerprint" "$container:/fingerprint.txt"
  docker cp "$1" "$container:/expected.json"
  docker cp "$2" "$container:/enrollment.json"
  status=0
  docker start -a "$container" || status=$?
  docker cp "$container:/evidence/." "$output" || { [[ $status != 0 ]] || exit 1; }
  exit "$status"
fi
snapshot=${2:-}
mkdir -p /evidence /fresh/db /fresh/cache /fresh/gnupg /fresh/root
chmod 700 /fresh/gnupg
# A separate PTY namespace permits the actual TUI without exposing host devices.
mkdir -p /fresh/root/dev /fresh/root/proc
mount -t tmpfs -o mode=755,nosuid tmpfs /fresh/root/dev
mkdir /fresh/root/dev/pts
mount -t devpts -o newinstance,ptmxmode=0666,mode=0620 devpts /fresh/root/dev/pts
ln -s pts/ptmx /fresh/root/dev/ptmx
for spec in 'fd /proc/self/fd' 'stdin /proc/self/fd/0' \
            'stdout /proc/self/fd/1' 'stderr /proc/self/fd/2'; do
  read -r name target <<<"$spec"
  ln -s "$target" "/fresh/root/dev/$name"
done
for spec in 'null 1 3' 'zero 1 5' 'random 1 8' 'urandom 1 9' 'tty 5 0'; do
  read -r name major minor <<<"$spec"
  mknod -m 666 "/fresh/root/dev/$name" c "$major" "$minor"
done
mount -t proc -o nosuid,nodev,noexec proc /fresh/root/proc
exec > >(tee /evidence/smoke.log) 2>&1
# Official tooling setup precedes the deliberately empty proof database/cache.
pacman -Syu --noconfirm --needed -- python tmux desktop-file-utils binutils
pacman-key --gpgdir /fresh/gnupg --init
pacman-key --gpgdir /fresh/gnupg --populate archlinux
expected=$(tr -d '[:space:]' </fingerprint.txt)
actual=$(gpg --batch --homedir /fresh/gnupg --with-colons --import-options show-only --import /key.asc | python -c 'import sys; f=[x.split(":")[9] for x in sys.stdin if x.startswith("fpr:")]; print(f[0] if f else "")')
[[ $expected =~ ^[A-Fa-f0-9]{40}$ && ${actual^^} == ${expected^^} ]] || { echo 'repository public key fingerprint mismatch' >&2; exit 1; }
pacman-key --gpgdir /fresh/gnupg --add /key.asc
pacman-key --gpgdir /fresh/gnupg --lsign-key "$expected"
server=https://github.com/vith/arch-packages/releases/latest/download
[[ -z $snapshot ]] || server="https://github.com/vith/arch-packages/releases/download/$snapshot"
repository=$(python - <<'PY'
import json
name=json.load(open('/expected.json'))['pacman_repository']
if name not in ('vith-github','vith-gh','arch-packages'):
    raise SystemExit('unsupported snapshot repository name')
print(name)
PY
)
cat >/fresh/pacman.conf <<EOF
[options]
RootDir = /fresh/root
Architecture = auto
DBPath = /fresh/db
CacheDir = /fresh/cache
GPGDir = /fresh/gnupg
SigLevel = Required DatabaseOptional
LocalFileSigLevel = Required
[core]
Server = https://geo.mirror.pkgbuild.com/\$repo/os/\$arch
[extra]
Server = https://geo.mirror.pkgbuild.com/\$repo/os/\$arch
[$repository]
SigLevel = Required
Server = $server
EOF
# Only helper targets need Spotify; signed Chaotic-AUR packages follow the fixed GH snapshot.
dependency_targets=()
if python - <<'PY'
import json,sys
names={i['name'] for p in json.load(open('/expected.json'))['packages'] for i in p['files']}
sys.exit(0 if names & {'spotify-adblock','spotify-remove-ad-banner'} else 1)
PY
then
  mkdir -p /fresh/chaotic-aur /tools /keys
  cp /dependency_repo.py /tools/
  cp /chaotic-aur.asc /keys/chaotic-aur.asc
  PYTHONPATH=/ python - <<'PY'
import subprocess
from tools.dependency_repo import configure_chaotic
def run(command, *, stream=False):
    return subprocess.run(command, check=True, text=True, stdout=None if stream else subprocess.PIPE).stdout
configure_chaotic('/fresh/chaotic-aur', run=run, config='/fresh/pacman.conf', gpgdir='/fresh/gnupg')
PY
  dependency_targets=(chaotic-aur/spotify)
fi
cp /fresh/pacman.conf /evidence/pacman.conf
pacman --config /fresh/pacman.conf -Syy --noconfirm
pacman --config /fresh/pacman.conf -Fyy --noconfirm
python - <<'PY' > /evidence/targets.txt
import json,re
enrollment=json.load(open('/enrollment.json'))
expected=json.load(open('/expected.json'))
names=[item['name'] for package in enrollment['packages'] for item in package['outputs']]
observed=[item['name'] for package in expected['packages'] for item in package['files']]
if not names or len(names)!=len(set(names)) or len(observed)!=len(set(observed)) or set(observed)!=set(names):
    raise SystemExit('smoke evidence must cover exactly all enrolled package outputs')
for name in sorted(names):
    if not re.fullmatch(r'[a-z0-9][a-z0-9@+_.-]*',name):
        raise SystemExit('unsafe enrolled package name')
    print(expected['pacman_repository']+'/'+name)
PY
mapfile -t targets < /evidence/targets.txt
# Kernel and headers belong only to this disposable proof root, not the runner.
install_targets=(base core/linux core/linux-headers python util-linux tmux desktop-file-utils binutils ca-certificates man-db zip unzip xorg-server-xvfb python-xlib "${dependency_targets[@]}" "${targets[@]}")
PYTHONPATH=/ python -m tools.pacman_download /evidence/pacman-download -- \
  pacman --config /fresh/pacman.conf --sync --downloadonly --noconfirm -- "${install_targets[@]}"
# Normal package install scripts and ALPM hooks restore file caps and build DKMS once.
pacman --config /fresh/pacman.conf -S --noconfirm -- "${install_targets[@]}"
package_files() {
  # Keep the explicit setup database, but report paths as seen inside the chroot.
  pacman --config /fresh/pacman.conf --root / -Ql "$@"
}
# Resolver configuration is the only host configuration copied into the disposable root.
mkdir -p /fresh/root/etc /fresh/root/fresh/home /fresh/root/fresh/config /fresh/root/fresh/data /fresh/root/fresh/runtime
cp /etc/resolv.conf /fresh/root/etc/resolv.conf
chmod 700 /fresh/root/fresh/runtime
pacman --config /fresh/pacman.conf -Q > /evidence/installed.txt
python - <<'PY'
import json,subprocess
expected=json.load(open('/expected.json'))
packages=expected['packages']
names=set()
for package in packages:
    for item in package['files']:
        name=item['name']; names.add(name)
        actual=subprocess.check_output(['pacman','--config','/fresh/pacman.conf','-Q',name],text=True).strip()
        if actual != name+' '+item['version']: raise SystemExit('installed version differs: '+actual)
enrolled={item['name'] for package in json.load(open('/enrollment.json'))['packages'] for item in package['outputs']}
if names != enrolled: raise SystemExit('smoke requires every enrolled output')
PY
# Verify setup effects before dropping every capability for actual consumers.
python - <<'PY'
import json,pathlib,re,subprocess
root=pathlib.Path('/fresh/root')
evidence=pathlib.Path('/evidence')
pacman=['pacman','--config','/fresh/pacman.conf']
def owned(name):
    return subprocess.check_output(pacman+['--root','/','-Qlq',name],text=True).splitlines()
def version(name):
    return subprocess.check_output(pacman+['-Q',name],text=True).strip().split()[1]
names={i['name'] for p in json.load(open('/expected.json'))['packages'] for i in p['files']}
installed_names={line.split()[0] for line in (evidence/'installed.txt').read_text().splitlines()}
if 'gstreamer' in installed_names:
    # The installed official package's static install data is the authority.
    package_version=version('gstreamer')
    install=pathlib.Path('/fresh/db/local')/('gstreamer-'+package_version)/'install'
    script=install.read_text()
    (evidence/'gstreamer.install').write_text(script)
    helper='usr/lib/gstreamer-1.0/gst-ptp-helper'
    if '/'+helper not in owned('gstreamer') or not (root/helper).is_file():
        raise SystemExit('official GStreamer helper missing from installed package')
    intended=re.findall(r'^\s*setcap\s+([a-z_,+]+)\s+'+re.escape(helper)+r'\s*$',script,re.M)
    if len(intended)!=1:
        raise SystemExit('official GStreamer intended file capabilities absent/ambiguous')
    match=re.fullmatch(r'(cap_[a-z_,]+)\+([eip]+)',intended[0])
    if not match:
        raise SystemExit('unsupported official GStreamer capability declaration')
    expected_caps={cap:''.join(sorted(match[2])) for cap in match[1].split(',')}
    actual=subprocess.check_output(['chroot',str(root),'getcap','/'+helper],text=True).strip()
    (evidence/'gstreamer-capabilities.txt').write_text(actual+'\n')
    observed={}
    for group in actual.removeprefix('/'+helper).split():
        declaration=re.fullmatch(r'(cap_[a-z_,]+)=([eip]+)',group)
        if not declaration:
            raise SystemExit('unexpected installed GStreamer capability output: '+actual)
        observed.update({cap:''.join(sorted(declaration[2])) for cap in declaration[1].split(',')})
    result={'package':'gstreamer','version':package_version,'path':'/'+helper,
            'intended':intended[0],'expected':expected_caps,'actual':observed,
            'matches':observed==expected_caps}
    (evidence/'gstreamer-capabilities.json').write_text(json.dumps(result,sort_keys=True)+'\n')
    if not result['matches']:
        raise SystemExit('installed GStreamer capabilities differ from official package install data')
if 'looking-glass-module-dkms' in names:
    kernel_version=version('linux')
    headers_version=version('linux-headers')
    kernel_files=owned('linux')
    headers_files=set(owned('linux-headers'))
    kernels={m[1] for path in kernel_files
             if (m:=re.fullmatch(r'/usr/lib/modules/([^/]+)/vmlinuz',path))}
    if kernel_version!=headers_version or len(kernels)!=1:
        raise SystemExit('official linux/kernel headers version mismatch or ambiguous kernel')
    kernel=kernels.pop()
    module_root=root/'usr/lib/modules'/kernel
    uts='/usr/lib/modules/'+kernel+'/build/include/generated/utsrelease.h'
    if (not (module_root/'kernel').is_dir() or not (module_root/'build/include').is_dir()
            or uts not in headers_files
            or re.findall(r'^#define UTS_RELEASE "([^"]+)"$',(root/uts.lstrip('/')).read_text(),re.M)!=[kernel]):
        raise SystemExit('installed official kernel modules and headers do not match')
    configs=[path for path in owned('looking-glass-module-dkms')
             if re.fullmatch(r'/usr/src/([^/]+)-([^/]+)/dkms\.conf',path)]
    if len(configs)!=1 or not (root/configs[0].lstrip('/')).is_file():
        raise SystemExit('enrolled DKMS package owned configuration absent/ambiguous')
    # Match the official DKMS hook's module/version derivation from owned paths.
    identity=re.fullmatch(r'/usr/src/([^/]+)-([^/]+)/dkms\.conf',configs[0])
    module,module_version=identity.groups()
    command=['chroot',str(root),'dkms','status','-m',module,'-v',module_version,'-k',kernel]
    status=subprocess.run(command,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    (evidence/'looking-glass-dkms-status.txt').write_text(status.stdout)
    installed=f'{module}/{module_version}, {kernel}, x86_64: installed'
    result={'package':'looking-glass-module-dkms','version':version('looking-glass-module-dkms'),
            'linux_version':kernel_version,'linux_headers_version':headers_version,
            'kernel':kernel,'config':configs[0],'module':module,'module_version':module_version,
            'command':command,'returncode':status.returncode,'status':status.stdout,
            'installed':status.returncode==0 and status.stdout.strip()==installed}
    # Preserve the hook's compiler output as well as exact installed status.
    log=root/'var/lib/dkms'/module/module_version/kernel/'x86_64/log/make.log'
    result['build_log']=str(log.relative_to(root))
    result['build_log_present']=log.is_file() and log.stat().st_size>0
    if result['build_log_present']:
        (evidence/'looking-glass-dkms-build.log').write_bytes(log.read_bytes())
    (evidence/'looking-glass-dkms.json').write_text(json.dumps(result,sort_keys=True)+'\n')
    if not result['installed'] or not result['build_log_present']:
        raise SystemExit('enrolled DKMS module lacks exact-kernel installed status/build log')
PY
chroot /fresh/root useradd --uid 1000 --home-dir /fresh/home --shell /bin/bash smoke
chown -R 1000:1000 /fresh/root/fresh/home /fresh/root/fresh/config /fresh/root/fresh/data /fresh/root/fresh/runtime
# Arch's X server otherwise falls back to /tmp for compiled keyboard maps.
install -d -m 700 -o 1000 -g 1000 /fresh/root/var/lib/xkb
# Consumers receive no ambient CI environment and no privileges.
consumer_namespace=()
consumer() { "${consumer_namespace[@]}" chroot /fresh/root /usr/bin/setpriv --reuid=1000 --regid=1000 --clear-groups --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs -- env -i PATH=/usr/bin HOME=/fresh/home XDG_CONFIG_HOME=/fresh/config XDG_DATA_HOME=/fresh/data XDG_RUNTIME_DIR=/fresh/runtime LANG=C.UTF-8 TERM=xterm-256color "$@"; }
offline_consumer() { local -a consumer_namespace=(unshare --net); consumer "$@"; }
# Only the trusted launcher enables loopback; package processes still lose every cap.
loopback_consumer() {
  local -a consumer_namespace=(unshare --net -- /bin/bash -ceu
    'chroot /fresh/root /usr/bin/ip link set dev lo up; exec "$@"' --)
  consumer "$@"
}
# Exercise the actual privilege boundary before any package can use local fixtures.
loopback_consumer python - <<'PY' > /evidence/loopback-isolation.txt
import errno, pathlib, socket
status = dict(line.split(':', 1) for line in pathlib.Path('/proc/self/status').read_text().splitlines())
for field in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb'):
    assert int(status[field].strip(), 16) == 0, (field, status[field])
assert status['NoNewPrivs'].strip() == '1'
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    with socket.create_connection(listener.getsockname(), timeout=2) as client:
        with listener.accept()[0] as peer:
            client.sendall(b'isolated-loopback')
            assert peer.recv(64) == b'isolated-loopback'
with socket.socket() as remote:
    remote.settimeout(2)
    try:
        remote.connect(('198.51.100.1', 9))
    except OSError as error:
        assert error.errno == errno.ENETUNREACH, error
    else:
        raise AssertionError('fixture namespace unexpectedly has an external route')
print('Loopback connects; external routing unavailable; all capability sets empty; no-new-privileges active.')
PY
enrolled() {
  python - "$@" <<'PY'
import json, sys
names = {i['name'] for p in json.load(open('/expected.json'))['packages'] for i in p['files']}
sys.exit(0 if names.intersection(sys.argv[1:]) else 1)
PY
}
if enrolled oh-my-pi-vith-git; then
offline_consumer omp --version > /evidence/omp-version.txt
python - <<'PY'
import json,pathlib,re
versions={item['version'] for package in json.load(open('/expected.json'))['packages']
          for item in package['files'] if item['name']=='oh-my-pi-vith-git'}
if len(versions)!=1: raise SystemExit('signed OMP package version absent/ambiguous')
version=versions.pop()
match=re.fullmatch(r'(.+)\.vith\.r([0-9]+)\.g([0-9a-f]{12})-[0-9]+(?:\.[0-9]+)*',version)
if not match: raise SystemExit('unsupported signed OMP fork version: '+version)
release,count,commit=match.groups()
expected=f'omp/{release}+vith-fork.{count}.{commit}'
actual=pathlib.Path('/evidence/omp-version.txt').read_text().strip()
if actual!=expected: raise SystemExit(f'installed OMP runtime mismatch: {actual!r} != {expected!r}')
PY
fi
if enrolled archive-mounter; then
desktop=/fresh/root/usr/share/applications/mount-archive.desktop
desktop-file-validate "$desktop"
cp "$desktop" /evidence/mount-archive.desktop
python - <<'PY'
import configparser
p=configparser.ConfigParser(interpolation=None); p.optionxform=str
p.read('/fresh/root/usr/share/applications/mount-archive.desktop')
d=p['Desktop Entry']
if d['Exec'] != '/usr/lib/gvfsd-archive file=%u': raise SystemExit('archive-mounter Exec mismatch')
expected={'application/x-cd-image','application/x-bzip-compressed-tar','application/x-compressed-tar','application/x-tar','application/x-cpio','application/zip','application/x-gzip','application/x-bzip'}
actual=set(filter(None,d['MimeType'].split(';')))
if actual != expected: raise SystemExit('archive-mounter exact MIME mismatch: '+repr(actual))
PY
fi
if enrolled apexshot; then
# Share installed ApexShot checks with the credential-free candidate proof.
cp /apexshot-smoke.sh /fresh/root/apexshot-smoke.sh
package_files apexshot > /fresh/root/apexshot-files.txt
apexshot_version=$(python - <<'PY'
import json
package=next(x for x in json.load(open('/expected.json'))['packages'] if x['pkgbase']=='apexshot')
print(package['source_lock']['version'])
PY
)
apexshot_status=0
consumer bash /apexshot-smoke.sh "$apexshot_version" /fresh/data/apexshot /apexshot-files.txt || apexshot_status=$?
cp -a /fresh/root/fresh/data/apexshot/. /evidence/
[[ $apexshot_status == 0 ]] || exit "$apexshot_status"
fi
if enrolled carapace; then
consumer carapace --list --names > /evidence/carapace-list.txt
consumer carapace git export git checko > /evidence/carapace-completion.json
python - <<'PY'
import json
if 'git' not in open('/evidence/carapace-list.txt').read().split(): raise SystemExit('carapace git missing')
value=json.load(open('/evidence/carapace-completion.json'))
# Carapace export preserves completion metadata beside its values array.
if not isinstance(value,dict) or not isinstance(value.get('values'),list): raise SystemExit('unexpected carapace export format')
values={x['value'] for x in value['values']}
if not {'checkout','checkout-index'} <= values: raise SystemExit('missing real git checkout completions')
PY
fi
if enrolled nasctui nasc-tui-bin; then
PUBLIC_RELEASE_URL="$server" python - <<'PY'
import hashlib,json,os,pathlib,subprocess,urllib.request
# Historical snapshots retain the old binary package; current snapshots use nasctui.
expected=json.load(open('/expected.json'))
package=next(x for x in expected['packages'] if x['pkgbase'] in {'nasctui','nasc-tui-bin'})
name=package['pkgbase']
sources=[s for s in package['source_lock']['sources'] if s['source'].startswith('nascTUI-') and '::' in s['source']]
if len(sources)!=1: raise SystemExit('nasc corresponding-source lock absent/ambiguous')
source=sources[0]; filename=source['source'].split('::',1)[0]
assets=[asset for asset,identity in expected['source_assets'].items() if identity['sha256']==source['checksums']['sha256']]
if len(assets)!=1: raise SystemExit('public nasc corresponding-source asset absent/ambiguous')
archive=pathlib.Path('/evidence')/assets[0]
with urllib.request.urlopen(os.environ['PUBLIC_RELEASE_URL']+'/'+assets[0],timeout=60) as response:
    archive.write_bytes(response.read())
digest=hashlib.sha256(archive.read_bytes()).hexdigest()
if digest!=source['checksums']['sha256']: raise SystemExit('public nasc corresponding-source hash mismatch')
members=subprocess.check_output(['bsdtar','-tf',str(archive)],text=True).splitlines()
licenses=[m for m in members if m.count('/')==1 and m.endswith('/LICENSE')]
if len(licenses)!=1: raise SystemExit('corresponding source LICENSE absent/ambiguous')
license_bytes=subprocess.check_output(['bsdtar','-xOf',str(archive),licenses[0]])
if license_bytes!=(pathlib.Path('/fresh/root/usr/share/licenses')/name/'LICENSE').read_bytes(): raise SystemExit('installed nasc license differs from corresponding source')
with open('/evidence/nasc-source.json','w') as file:
    print(json.dumps({'filename':filename,'sha256':digest,'source':source},sort_keys=True),file=file)
PY
consumer tmux -S /fresh/runtime/nasc.sock -f /dev/null new-session -d -x 100 -y 30 -s nasc nasc
trap 'consumer tmux -S /fresh/runtime/nasc.sock kill-server || true' EXIT
sleep 1
consumer tmux -S /fresh/runtime/nasc.sock capture-pane -p -t nasc > /evidence/nasc-initial.txt
consumer tmux -S /fresh/runtime/nasc.sock send-keys -t nasc -l '2+2'
sleep 1
consumer tmux -S /fresh/runtime/nasc.sock capture-pane -p -t nasc > /evidence/nasc-first.txt
consumer tmux -S /fresh/runtime/nasc.sock send-keys -t nasc Enter
sleep 1
consumer tmux -S /fresh/runtime/nasc.sock capture-pane -p -t nasc > /evidence/nasc-next-line.txt
consumer tmux -S /fresh/runtime/nasc.sock send-keys -t nasc -l 'ans*3'
sleep 1
consumer tmux -S /fresh/runtime/nasc.sock capture-pane -p -t nasc > /evidence/nasc-second.txt
python - <<'PY'
import re
for file,expression,answer in [('nasc-first.txt','2+2','4'),('nasc-second.txt','ans*3','12')]:
    text=open('/evidence/'+file).read()
    if not any(expression in line.replace(' ','') and re.search(r'(?<![0-9])'+answer+r'(?![0-9])',line) for line in text.splitlines()): raise SystemExit('nasc expression/result absent: '+file)
PY
consumer tmux -S /fresh/runtime/nasc.sock send-keys -t nasc Escape
sleep 1
if consumer tmux -S /fresh/runtime/nasc.sock has-session -t nasc; then
  echo 'nasc did not exit cleanly after Escape' >&2
  exit 1
fi
trap - EXIT
fi
if enrolled cloudflare-speed-cli; then
consumer cloudflare-speed-cli --text --idle-latency-duration 1s --download-duration 1s --upload-duration 1s --download-bytes-per-req 4096 --upload-bytes-per-req 4096 --concurrency 1 --export-json /fresh/data/speed.json > /evidence/cloudflare-speed.txt 2>&1
cp /fresh/root/fresh/data/speed.json /evidence/cloudflare-speed.json
python - <<'PY'
import json,math
result=json.load(open('/evidence/cloudflare-speed.json'))
for phase in ('download','upload'):
    n=result[phase]['mbps']
    if not math.isfinite(n) or n <= 0: raise SystemExit('real public network throughput missing: '+phase)
latency=result['idle_latency']['median_ms']
if latency is None or not math.isfinite(latency) or latency <= 0: raise SystemExit('real public network idle latency missing')
text=open('/evidence/cloudflare-speed.txt').read()
for phase in ('IdleLatency','Download','Upload'):
    if '== '+phase+' ==' not in text: raise SystemExit('missing speed phase '+phase)
PY
fi
if enrolled python-google-genai; then
consumer python - > /evidence/google-genai.json <<'PY'
import http.server
import importlib.metadata
import json
import threading
from google import genai

requests = []
class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 65536:
            self.send_error(400, 'bounded JSON request required')
            return
        body = json.loads(self.rfile.read(length))
        requests.append({'method': self.command, 'path': self.path, 'body': body})
        response = json.dumps({
            'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'Fixture response decoded by the installed SDK.'}]}, 'finishReason': 'STOP'}],
            'usageMetadata': {'promptTokenCount': 3, 'candidatesTokenCount': 4, 'totalTokenCount': 7},
            'modelVersion': 'fixture-model',
        }).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)

server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
client = genai.Client(api_key='nonsecret-fixture', http_options={
    'base_url': f'http://127.0.0.1:{server.server_port}', 'api_version': 'v1',
})
try:
    response = client.models.generate_content(model='fixture-model', contents='Serialize this fixture prompt.')
    if len(requests) != 1:
        raise SystemExit('Google GenAI SDK did not issue exactly one fixture request')
    request = requests[0]
    if request['method'] != 'POST' or request['path'] != '/v1/models/fixture-model:generateContent':
        raise SystemExit('Google GenAI SDK request endpoint mismatch')
    contents = request['body']['contents']
    if contents != [{'role': 'user', 'parts': [{'text': 'Serialize this fixture prompt.'}]}]:
        raise SystemExit('Google GenAI SDK content serialization mismatch')
    if response.text != 'Fixture response decoded by the installed SDK.' or response.usage_metadata.total_token_count != 7:
        raise SystemExit('Google GenAI SDK generated response decoding mismatch')
    print(json.dumps({'sdk_version': importlib.metadata.version('google-genai'), 'request': request,
                      'response_text': response.text, 'total_tokens': response.usage_metadata.total_token_count}, sort_keys=True))
finally:
    client.close()
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()
PY
fi
# Actual signed output membership gates new proofs; dependencies never enroll a case.
cp /public-smoke.sh /fresh/root/public-smoke.sh
cp /public-x11.py /fresh/root/public-x11.py
cp /public-http.py /fresh/root/public-http.py
cp /expected.json /fresh/root/expected.json
python - <<'PY' > /evidence/public-targets.txt
import json
names={i['name'] for p in json.load(open('/expected.json'))['packages'] for i in p['files']}
groups={
    'carapace-bridge': {'carapace-bridge'}, 'carapace-spec-man': {'carapace-spec-man'},
    'regclient-regctl': {'regclient-regctl'}, 'regclient-regsync': {'regclient-regsync'},
    'regclient-regbot': {'regclient-regbot'},
    'looking-glass': {'looking-glass','looking-glass-module-dkms','obs-plugin-looking-glass'},
    'sentencepiece': {'sentencepiece','python-sentencepiece'}, 'surge-cli': {'surge'},
    'bcompare4': {'bcompare4','bcompare4-cinnamon','bcompare4-kde4','bcompare4-kde5','bcompare4-mate',
                  'bcompare4-nautilus','bcompare4-thunar'},
}
single=('pi','podcheck','spotify-adblock','spotify-remove-ad-banner','ttf-ioskeley-mono',
        'ttf-ioskeley-mono-unhinted','vet','airgorah','asleap',
        'computer-use-linux','i915ovmf','mdevctl','microsandbox',
        'captiveportalautologin-vith-git','carapace-spec','crush','fresh-editor','prek','swag','zig0.15',
        'arping-th','batdoc','ccze','crunch','fish-tide','nwipe',
        'opentracker-cli','terminus-font-ttf','python-ftfy',
        'blazetest-rs','caffeinate','cupp-git','gau',
        'journalctl-desktop-notification','lcdtest','screentest-git','osslsigncode')
groups.update({n:{n} for n in single})
for proof,outputs in sorted(groups.items()):
    if names & outputs:
        if not outputs <= names:
            raise SystemExit('incomplete split output proof enrollment: '+proof)
        print(proof)
PY
# Reviewed fixtures are prerequisites, not package payload or synthetic source-lock entries.
python /consumer_fixtures.py /expected.json /consumer-fixtures.json \
  /fresh/microsandbox-runtime.tar.gz \
  /fresh/root/fresh/data/public-proofs/microsandbox/home \
  /evidence/microsandbox-prerequisite.json
chown -R 1000:1000 /fresh/root/fresh/data
mapfile -t public_targets < /evidence/public-targets.txt
# Some public proofs read the exact installed file lists of their outputs.
public_proof_files() {
  local -a outputs
  case "$1" in
    terminus-font-ttf) outputs=(terminus-font-ttf) ;;
    bcompare4) outputs=(bcompare4 bcompare4-cinnamon bcompare4-kde4 bcompare4-kde5 bcompare4-mate bcompare4-nautilus bcompare4-thunar) ;;
    *) return 0 ;;
  esac
  package_files "${outputs[@]}" > "/fresh/root/$1-files.txt" 2> "/evidence/$1-consumer.txt"
}
failed_targets=()
for name in "${public_targets[@]}"; do
  runner=offline_consumer
  case "$name" in
    blazetest-rs|gau|caffeinate|lcdtest|screentest-git) runner=loopback_consumer ;;
  esac
  if public_proof_files "$name" &&
     "$runner" bash /public-smoke.sh "$name" > "/evidence/$name-consumer.txt" 2>&1; then
    continue
  else
    status=$?
    failed_targets+=("$name")
    printf 'Public consumer proof failed: %s (exit %s); see %s-consumer.txt\n' "$name" "$status" "$name" >&2
  fi
done
if [[ -d /fresh/root/fresh/data/public-proofs ]]; then
  cp -a /fresh/root/fresh/data/public-proofs /evidence/
fi
if ((${#failed_targets[@]})); then
  printf '%s\n' "${failed_targets[@]}" > /evidence/failed-public-targets.txt
  printf 'Failed public consumer proofs: %s\n' "${failed_targets[*]}" >&2
  exit 1
fi
printf 'All enrolled signed package consumer proofs passed (%s).\n' "${snapshot:-active}" > /evidence/result.txt
