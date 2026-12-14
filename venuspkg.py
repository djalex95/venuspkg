#!/usr/bin/env python3
"""
venuspkg - install and update packages on Venus OS devices (Cerbo GX,
Raspberry Pi, ...) over SSH, from GitHub or from a local folder.

Core library and command line; the GUI (venuspkg_gui.py) uses the same
functions.

A package is a folder in the SetupHelper/PackageManager format:

    <name>/version              one line, e.g. v1.13
    <name>/setup                install / uninstall, works with and
                                without SetupHelper on the device
    <name>/services/<svc>/run   daemontools services (optional)
    <name>/gitHubInfo           "user:branch" (optional)

On the device the package lives in /data/<name>. A deploy

    1. packs the package (local folder or GitHub tag) on the PC
    2. streams it over ssh to the device (the device needs no internet)
    3. moves the current /data/<name> to /data/venuspkg-backups/<name>/
    4. unpacks the new version to /data/<name>
    5. runs /data/<name>/setup install

Rollback puts a backup back and runs setup install again. Backups are
outside /data/<name>, so PackageManager never takes them for packages.

Needs Python 3.8+ and the OpenSSH client (part of Windows 10/11). Login
is by key only (BatchMode), never by password.

Command line:

    venuspkg.py status
    venuspkg.py versions NAME                 tags on GitHub
    venuspkg.py deploy   NAME [REF]           from GitHub (default: newest tag)
    venuspkg.py deploy   --folder DIR         from a local folder
    venuspkg.py rollback NAME [BACKUP]
    venuspkg.py install|uninstall|restart NAME
    venuspkg.py log      NAME [--lines N]
    venuspkg.py scan     [SUBNET]             find Venus devices
    venuspkg.py pack     DIR [-o FILE]        tar.gz for USB/PackageManager

Global options: --host, --user, --key. Defaults come from venuspkg.json
next to this file.
"""

import argparse
import concurrent.futures
import fnmatch
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request

__version__ = "0.1.0"

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "venuspkg.json")

DEFAULT_CONFIG = {
    "host": "",
    "user": "root",
    "key": os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519"),
    "hosts": [],
    # known packages: name -> {"github": "user/repo", "folder": "local dir"}
    # ("folder" is optional, for deploying a working copy)
    "packages": {
        "dbus-n2k-dimmer": {"github": "djalex95/dbus-n2k-dimmer"},
        "dbus-n2k-tempSense": {"github": "djalex95/dbus-n2k-tempSense"},
    },
    "keep_backups": 5,
}

# never packed into a deployed package
EXCLUDE = ["__pycache__", "*.pyc", ".git", ".git*", "test_*.py", "*.orig",
           "*.rej", "*~", ".DS_Store", "DEVELOPMENT.md", ".github"]

BACKUP_ROOT = "/data/venuspkg-backups"
SETUP_HELPER = "/data/SetupHelper"

# Windows: no console window for ssh.exe
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class VenusError(RuntimeError):
    pass


# --------------------------------------------------------------- config

def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")


def resolve(path):
    if not path:
        return ""
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(HERE, path))


# --------------------------------------------------------------- versions

def version_key(v):
    """Sort key for SetupHelper style versions: v1.2 < v1.10, and
    v1.2d3 < v1.2a1 < v1.2b1 (~) < v1.2."""
    m = re.match(r"v?(\d+(?:\.\d+)*)(?:([~abdt-]|beta|alpha)(\d*))?", v.strip(), re.I)
    if not m:
        return ((), -1, 0)
    nums = tuple(int(x) for x in m.group(1).split("."))
    kind = (m.group(2) or "").lower()
    rank = {"": 9, "~": 3, "-": 3, "b": 3, "beta": 3, "a": 2, "alpha": 2,
            "t": 2, "d": 1}.get(kind, 0)
    return (nums, rank, int(m.group(3) or 0))


# --------------------------------------------------------------- local packages

def read_version(folder):
    try:
        with open(os.path.join(folder, "version"), encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def check_package_tree(files, name):
    """files: dict relative path -> bytes. Returns a list of problems."""
    problems = []
    ver = files.get("version", b"").decode(errors="replace").strip()
    if not ver.startswith("v"):
        problems.append("version file missing or not starting with 'v'")
    if "setup" not in files:
        problems.append("setup script missing")
    for rel, data in files.items():
        if _is_text_script(rel, data) and b"\r\n" in data:
            problems.append("CRLF line endings in %s" % rel)
    if not re.match(r"^[A-Za-z0-9_.-]+$", name):
        problems.append("package name %r not allowed" % name)
    return problems


def _excluded(rel):
    parts = rel.replace("\\", "/").split("/")
    return any(fnmatch.fnmatch(part, pat) for part in parts for pat in EXCLUDE)


def _is_text_script(rel, data):
    name = rel.rsplit("/", 1)[-1]
    return (name in ("setup", "run", "packageHooks") or name.endswith((".sh", ".py"))
            or name.startswith("config") or data[:2] == b"#!")


def _is_executable(rel, data):
    name = rel.rsplit("/", 1)[-1]
    return name in ("setup", "run") or name.endswith((".sh", ".py")) or data[:2] == b"#!"


def read_folder(folder):
    files = {}
    for root, dirs, names in os.walk(folder):
        rel_root = os.path.relpath(root, folder)
        dirs[:] = [d for d in dirs if not _excluded(os.path.join(rel_root, d))]
        for fn in names:
            rel = os.path.normpath(os.path.join(rel_root, fn)).replace("\\", "/")
            if not _excluded(rel):
                with open(os.path.join(root, fn), "rb") as f:
                    files[rel] = f.read()
    return files


def build_archive(files, name):
    """tar.gz bytes with everything below <name>/, scripts executable."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in sorted(files):
            data = files[rel]
            info = tarfile.TarInfo(name + "/" + rel)
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o755 if _is_executable(rel, data) else 0o644
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# --------------------------------------------------------------- GitHub

def _http_get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "venuspkg/" + __version__,
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def github_tags(repo):
    """Version tags of user/repo, newest first. 'latest' is left out,
    it points at one of the others."""
    data = json.loads(_http_get("https://api.github.com/repos/%s/tags?per_page=100" % repo))
    tags = [t["name"] for t in data if re.match(r"^v\d", t["name"])]
    return sorted(tags, key=version_key, reverse=True)


def github_files(repo, ref):
    """Download user/repo at ref (tag or branch); dict rel path -> bytes."""
    data = _http_get("https://codeload.github.com/%s/tar.gz/%s" % (repo, ref), timeout=60)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            parts = m.name.split("/", 1)       # strip "<repo>-<ref>/"
            if len(parts) < 2 or _excluded(parts[1]):
                continue
            files[parts[1]] = tar.extractfile(m).read()
    return files


# --------------------------------------------------------------- ssh

class Device:
    def __init__(self, host, user="root", key=None, timeout=8):
        self.host, self.user, self.key, self.timeout = host, user, key, timeout

    def _ssh(self):
        win = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "OpenSSH", "ssh.exe")
        return win if os.name == "nt" and os.path.exists(win) else (shutil.which("ssh") or "ssh")

    def _ssh_cmd(self, remote):
        cmd = [self._ssh(), "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=%d" % self.timeout,
               "-o", "StrictHostKeyChecking=accept-new",
               "-o", "LogLevel=ERROR"]
        if self.key:
            cmd += ["-i", resolve(self.key), "-o", "IdentitiesOnly=yes"]
        return cmd + ["%s@%s" % (self.user, self.host), remote]

    def run(self, remote, stdin=None, check=True, timeout=300):
        """Run a remote command; returns (rc, output text)."""
        p = subprocess.run(self._ssh_cmd(remote), input=stdin,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=None if stdin is not None else subprocess.DEVNULL,
                           timeout=timeout, creationflags=_NO_WINDOW)
        out = p.stdout.decode("utf-8", "replace")
        if check and p.returncode != 0:
            raise VenusError("'%s' failed on %s (rc %d):\n%s"
                             % (remote[:60], self.host, p.returncode, out.strip()))
        return p.returncode, out

    def script(self, text, check=True, timeout=300):
        """Run a POSIX sh script on the device (busybox sh)."""
        return self.run("sh -s", stdin=text.encode(), check=check, timeout=timeout)


def _q(s):
    return shlex.quote(s)


# --------------------------------------------------------------- device state

STATUS_SCRIPT = r'''
echo "venus=$(head -n 1 /opt/victronenergy/version 2>/dev/null)"
echo "machine=$(cat /etc/venus/machine 2>/dev/null)"
echo "setuphelper=$(cat %(sh)s/version 2>/dev/null)"
for d in /data/*/; do
    d=${d%%/}; n=${d##*/}
    [ -f "$d/setup" ] && [ -f "$d/version" ] || continue
    echo "pkg=$n"
    echo "  stored=$(head -n 1 $d/version)"
    echo "  installed=$(cat /etc/venus/installedVersion-$n 2>/dev/null)"
    echo "  github=$(cat $d/gitHubInfo 2>/dev/null)"
    for s in $(ls $d/services 2>/dev/null); do
        st=$(svstat /service/$s 2>/dev/null | cut -d' ' -f2-)
        echo "  svc=$s ${st:-missing}"
    done
    [ -d %(bk)s/$n ] && for b in $(ls -1 %(bk)s/$n | awk '{print substr($0, length($0)-14) " " $0}' | sort -r | cut -d" " -f2); do echo "  backup=$b"; done
done
''' % {"sh": SETUP_HELPER, "bk": BACKUP_ROOT}


def device_status(dev):
    """Dict with device info and the packages in /data."""
    _, out = dev.script(STATUS_SCRIPT, timeout=60)
    info = {"packages": {}}
    pkg = None
    for line in out.splitlines():
        if line.startswith("pkg="):
            pkg = {"name": line[4:], "services": {}, "backups": []}
            info["packages"][pkg["name"]] = pkg
        elif line.startswith("  ") and pkg is not None:
            k, _, v = line.strip().partition("=")
            if k == "svc":
                s, _, state = v.partition(" ")
                pkg["services"][s] = state.strip()
            elif k == "backup":
                pkg["backups"].append(v)
            else:
                pkg[k] = v
        elif "=" in line:
            k, _, v = line.partition("=")
            info[k] = v
    return info


def scan(subnet=None, port=22, timeout=0.4, workers=64):
    """Hosts in subnet (default: the PC's /24) with an open SSH port."""
    if not subnet:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))      # no packet is sent
            subnet = ipaddress.ip_network(s.getsockname()[0] + "/24", strict=False)
        finally:
            s.close()
    net = ipaddress.ip_network(subnet, strict=False)

    def probe(ip):
        try:
            with socket.create_connection((str(ip), port), timeout=timeout):
                return str(ip)
        except OSError:
            return None
    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        return [h for h in ex.map(probe, net.hosts()) if h]


def identify(host, user, key):
    """Venus version of host, or None if it is not a Venus device or the
    key is not accepted."""
    try:
        rc, out = Device(host, user, key, timeout=4).run(
            "head -n 1 /opt/victronenergy/version; cat /etc/venus/machine",
            check=False, timeout=15)
    except subprocess.TimeoutExpired:
        return None
    lines = out.split()
    return " ".join(lines[:2]) if rc == 0 and lines and lines[0].startswith("v") else None


# --------------------------------------------------------------- actions

# services that are symlinks into $D (old install.sh style) must stop
# before $D moves: their supervise would lose its control fifo and keep
# the old driver running
STOP_LINKED = r"""
for l in /service/*; do
    [ -L "$l" ] || continue
    case "$(readlink "$l")" in
        "$D"|"$D"/*)
            svc -dx "$l/log" "$l" 2>/dev/null
            echo "stopped old service ${l##*/} (symlink into $D)" ;;
    esac
done"""

def deploy_files(dev, files, name, install=True, keep_backups=5, log=print):
    problems = check_package_tree(files, name)
    if problems:
        raise VenusError("package %s not deployable:\n  %s" % (name, "\n  ".join(problems)))
    version = files["version"].decode().strip()
    data = build_archive(files, name)
    log("packed %s %s (%d files, %d bytes)" % (name, version, len(files), len(data)))
    tmp = "/tmp/venuspkg-%s.tgz" % name
    dev.run("cat > %s" % _q(tmp), stdin=data)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    script = r'''
set -e
N=%(n)s; D=/data/$N; T=%(tmp)s; B=%(bk)s/$N; NEW=/data/.venuspkg-new
rm -rf "$NEW"; mkdir -p "$NEW"
tar -xzf "$T" -C "$NEW"; rm -f "$T"
test -f "$NEW/$N/setup"
if [ -d "$D" ]; then
%(stop)s
    OLD=$(head -n 1 "$D/version" 2>/dev/null || echo unknown)
    # installs from before the package format kept the config in $D
    if [ -f "$D/config" ] && [ ! -f "/data/setupOptions/$N/config" ]; then
        mkdir -p "/data/setupOptions/$N"
        cp "$D/config" "/data/setupOptions/$N/config"
        echo "config taken over to /data/setupOptions/$N/config"
    fi
    mkdir -p "$B"
    mv "$D" "$B/$OLD-%(stamp)s"
    echo "previous version saved as $B/$OLD-%(stamp)s"
fi
mv "$NEW/$N" "$D"; rmdir "$NEW"
chmod +x "$D/setup"
ls -1 "$B" 2>/dev/null | awk '{print substr($0, length($0)-14) " " $0}' | sort -r \
    | cut -d" " -f2 | tail -n +%(keep1)d | while read x; do
    rm -rf "$B/$x"; echo "removed old backup $x"; done
echo "stored $(head -n 1 $D/version) in $D"
''' % {"n": _q(name), "tmp": _q(tmp), "bk": BACKUP_ROOT,
       "stamp": stamp, "keep1": keep_backups + 1, "stop": STOP_LINKED}
    _, out = dev.script(script)
    log(out.rstrip())
    if install:
        setup(dev, name, "install", log=log)


def deploy_folder(dev, folder, name=None, **kw):
    folder = resolve(folder)
    if not os.path.isdir(folder):
        raise VenusError("folder %s not found" % folder)
    deploy_files(dev, read_folder(folder), name or os.path.basename(folder), **kw)


def deploy_github(dev, repo, name, ref=None, log=print, **kw):
    if not ref:
        tags = github_tags(repo)
        if not tags:
            raise VenusError("%s has no version tags" % repo)
        ref = tags[0]
    log("downloading %s %s from GitHub ..." % (repo, ref))
    deploy_files(dev, github_files(repo, ref), name, log=log, **kw)


def setup(dev, name, action, log=print):
    """Run /data/<name>/setup install|uninstall (no prompts)."""
    if action not in ("install", "uninstall"):
        raise ValueError(action)
    log("%s: setup %s ..." % (name, action))
    rc, out = dev.run("/data/%s/setup %s deferReboot deferGuiRestart" % (_q(name), action),
                      check=False, timeout=600)
    # SetupHelper prints a lot of blank lines; keep the output compact
    log("\n".join(l for l in out.splitlines() if l.strip()))
    # SetupHelper exit codes: 0 ok, 123 reboot needed, 124 GUI restart
    # needed, everything else is a failure (254 = Venus version not
    # supported, 253 = platform, 247 = needs GUI v1, ...)
    if rc == 123:
        log("NOTE: the package asks for a reboot")
    elif rc == 124:
        log("NOTE: the package asks for a GUI restart")
    elif rc != 0:
        raise VenusError("setup %s of %s failed (rc %d); log: /data/log/SetupHelper "
                         "or /data/log/%s-setup.log" % (action, name, rc, name))
    return rc


def rollback(dev, name, backup=None, log=print):
    pkg = device_status(dev)["packages"].get(name)
    backups = pkg["backups"] if pkg else []
    if not backups:
        _, out = dev.run("ls -1 %s/%s 2>/dev/null" % (BACKUP_ROOT, _q(name)), check=False)
        backups = sorted(out.split(), key=lambda b: b[-15:], reverse=True)
    if not backups:
        raise VenusError("no backups of %s on %s" % (name, dev.host))
    backup = backup or backups[0]
    if backup not in backups:
        raise VenusError("backup %s not found; available: %s" % (backup, ", ".join(backups)))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    script = r'''
set -e
N=%(n)s; D=/data/$N; B=%(bk)s/$N
if [ -d "$D" ]; then
%(stop)s
    OLD=$(head -n 1 "$D/version" 2>/dev/null || echo unknown)
    mv "$D" "$B/$OLD-%(stamp)s"
    echo "current version saved as $B/$OLD-%(stamp)s"
fi
mv "$B/"%(b)s "$D"
echo "restored $(head -n 1 $D/version)"
''' % {"n": _q(name), "bk": BACKUP_ROOT, "b": _q(backup), "stamp": stamp,
       "stop": STOP_LINKED}
    _, out = dev.script(script)
    log(out.rstrip())
    setup(dev, name, "install", log=log)


def services_of(dev, name):
    _, out = dev.run("ls -1 /data/%s/services 2>/dev/null" % _q(name), check=False)
    return out.split()


def restart(dev, name, log=print):
    svcs = services_of(dev, name)
    if not svcs:
        raise VenusError("%s has no services" % name)
    for s in svcs:
        dev.run("svc -t /service/%s" % _q(s))
    time.sleep(3)
    for s in svcs:
        _, out = dev.run("svstat /service/%s" % _q(s), check=False)
        log(out.strip())


def service_log(dev, name, lines=100):
    out = []
    for s in services_of(dev, name):
        _, txt = dev.run("tail -n %d /var/log/%s/current 2>/dev/null | tai64nlocal"
                         % (int(lines), _q(s)), check=False)
        out.append("== %s ==\n%s" % (s, txt.rstrip()))
    return "\n".join(out) or "(no services)"


def read_config_file(dev, name):
    _, out = dev.run("cat /data/setupOptions/%s/config 2>/dev/null" % _q(name), check=False)
    return out


def write_config_file(dev, name, text):
    path = "/data/setupOptions/%s/config" % name
    dev.run("mkdir -p /data/setupOptions/%s && { cp -f %s %s.bak 2>/dev/null; true; } && cat > %s"
            % (_q(name), _q(path), _q(path), _q(path)),
            stdin=text.replace("\r\n", "\n").encode())


# --------------------------------------------------------------- CLI

def _print_status(st, cfg):
    print("Venus %s on %s, SetupHelper %s" % (
        st.get("venus") or "?", st.get("machine") or "?", st.get("setuphelper") or "not installed"))
    known = cfg.get("packages", {})
    names = sorted(set(st["packages"]) | set(known), key=str.lower)
    print("%-22s %-10s %-10s %-10s %s" % ("package", "installed", "stored", "github", "services"))
    for n in names:
        d = st["packages"].get(n, {})
        gh = ""
        repo = known.get(n, {}).get("github")
        if repo:
            try:
                tags = github_tags(repo)
                gh = tags[0] if tags else "no tags"
            except Exception:
                gh = "?"
        svcs = ", ".join("%s %s" % (k, v.split(" ")[0]) for k, v in d.get("services", {}).items())
        print("%-22s %-10s %-10s %-10s %s" % (n, d.get("installed") or "-",
                                             d.get("stored") or "-", gh, svcs))
        for b in d.get("backups", []):
            print("    backup %s" % b)


def main(argv=None):
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Install and update packages on Venus OS devices.")
    ap.add_argument("--host", default=cfg["host"])
    ap.add_argument("--user", default=cfg["user"])
    ap.add_argument("--key", default=cfg["key"])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("versions").add_argument("name")
    p = sub.add_parser("deploy")
    p.add_argument("name", nargs="?")
    p.add_argument("ref", nargs="?", help="tag or branch, default newest tag")
    p.add_argument("--folder", help="deploy a local folder instead of GitHub")
    p.add_argument("--no-install", action="store_true")
    p = sub.add_parser("rollback"); p.add_argument("name"); p.add_argument("backup", nargs="?")
    for c in ("install", "uninstall", "restart"):
        sub.add_parser(c).add_argument("name")
    p = sub.add_parser("log"); p.add_argument("name"); p.add_argument("--lines", type=int, default=50)
    sub.add_parser("scan").add_argument("subnet", nargs="?")
    p = sub.add_parser("pack"); p.add_argument("folder"); p.add_argument("-o", "--out")
    a = ap.parse_args(argv)

    known = cfg.get("packages", {})
    dev = Device(a.host, a.user, a.key)
    kw = {"keep_backups": cfg.get("keep_backups", 5)}
    try:
        if a.cmd == "status":
            _print_status(device_status(dev), cfg)
        elif a.cmd == "versions":
            print("\n".join(github_tags(known[a.name]["github"])))
        elif a.cmd == "deploy":
            if a.folder:
                deploy_folder(dev, a.folder, a.name, install=not a.no_install, **kw)
            elif a.name in known and known[a.name].get("github"):
                deploy_github(dev, known[a.name]["github"], a.name, a.ref,
                              install=not a.no_install, **kw)
            else:
                ap.error("unknown package %r; use --folder or add it to venuspkg.json" % a.name)
        elif a.cmd == "rollback":
            rollback(dev, a.name, a.backup)
        elif a.cmd in ("install", "uninstall"):
            setup(dev, a.name, a.cmd)
        elif a.cmd == "restart":
            restart(dev, a.name)
        elif a.cmd == "log":
            print(service_log(dev, a.name, a.lines))
        elif a.cmd == "scan":
            for h in scan(a.subnet):
                print("%-16s %s" % (h, identify(h, a.user, a.key) or "(ssh, not Venus or key refused)"))
        elif a.cmd == "pack":
            folder = resolve(a.folder)
            name = os.path.basename(folder)
            files = read_folder(folder)
            probs = check_package_tree(files, name)
            if probs:
                print("\n".join(probs), file=sys.stderr)
                return 1
            out = a.out or "%s-%s.tar.gz" % (name, files["version"].decode().strip())
            with open(out, "wb") as f:
                f.write(build_archive(files, name))
            print(out)
    except (VenusError, subprocess.TimeoutExpired, OSError) as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
