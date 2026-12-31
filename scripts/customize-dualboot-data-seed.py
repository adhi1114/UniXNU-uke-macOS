#!/usr/bin/env python3
"""Customize a mounted macOS 27.3 Data seed volume for dual-boot uke (sda33 + HyperOS 4).

Runs as root on a macos-26 CI runner right before make-macos-data-seed.py packs the image.
Installs ONLY small (<2 MiB total) verified essentials so data.dbr stays well inside vendor_boot_a.
"""
import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

BOOT_TO_HYPEROS_SH = """#!/bin/sh
set -eu
SLOTS="$(/usr/sbin/sysctl -n kern.unixnu_ota_slots)"
echo "$SLOTS" | /usr/bin/grep -q 'ok=1' || { echo "ERR: ota slots not ready: $SLOTS" >&2; exit 1; }
echo "$SLOTS" | /usr/bin/grep -q 'active=a' || { echo "ERR: active slot is not a: $SLOTS" >&2; exit 1; }
echo "$SLOTS" | /usr/bin/grep -q 'target=b' || { echo "ERR: target slot is not b: $SLOTS" >&2; exit 1; }
echo "Switching active slot A -> B..."
/usr/sbin/sysctl -w kern.unixnu_ota_slot_ctrl=switch_slot
AFTER="$(/usr/sbin/sysctl -n kern.unixnu_ota_slots)"
echo "$AFTER"
echo "$AFTER" | /usr/bin/grep -q 'active=b' || { echo "ERR: verify active=b failed: $AFTER" >&2; exit 2; }
/bin/sync
/bin/sleep 1
exec /sbin/reboot
"""

APP_MAIN_C = r"""#include <stdlib.h>
#include <unistd.h>

int main(void) {
    const int rc = system(
        "/usr/bin/osascript -e 'display dialog "
        "\"Pindah ke HyperOS 4 (Slot B) sekarang?\\n\\n"
        "Data macOS tetap tersimpan aman di Slot A.\" "
        "with title \"Boot ke HyperOS 4\" "
        "buttons {\"Batal\", \"Boot ke HyperOS 4\"} "
        "default button \"Boot ke HyperOS 4\"' >/dev/null 2>&1"
    );
    if (rc == 0) {
        char *const args[] = {"/usr/bin/sudo", "-n", "/usr/local/bin/boot-to-hyperos4", NULL};
        execv(args[0], args);
        return 127;
    }
    return 0;
}
"""

def write_file(path: Path, data: bytes, mode: int, uid: int = 0, gid: int = 0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)
    os.chown(path, uid, gid)

def compile_and_sign(src: Path, out: Path, extra_args: list[str], sdk: str, ident: str):
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        'xcrun', '--sdk', 'macosx', 'clang',
        '-target', 'arm64e-apple-macos27.0', '-isysroot', sdk,
        '-O2', '-Wall', '-Wextra',
        *extra_args, str(src), '-o', str(out)
    ], check=True)
    subprocess.run([
        'codesign', '--force', '--sign', '-', '--pagesize', '16384',
        '--identifier', ident, str(out)
    ], check=True)
    subprocess.run(['codesign', '--verify', '--strict', str(out)], check=True)
    os.chmod(out, 0o755)
    os.chown(out, 0, 0)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mount', type=Path, required=True)
    ap.add_argument('--device', type=Path, required=True)
    ap.add_argument('--user', default='unixnu')
    args = ap.parse_args()

    mount = args.mount.resolve()
    dev = args.device.resolve()
    user = args.user
    sdk = subprocess.check_output(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True).strip()

    # 1. Timezone Asia/Jakarta + system locale/language
    tz_link = mount / 'private/etc/localtime'
    tz_link.parent.mkdir(parents=True, exist_ok=True)
    if tz_link.exists() or tz_link.is_symlink():
        tz_link.unlink()
    os.symlink('/var/db/timezone/zoneinfo/Asia/Jakarta', tz_link)
    os.lchown(tz_link, 0, 0)

    gprefs = mount / 'Library/Preferences/.GlobalPreferences.plist'
    gp = plistlib.loads(gprefs.read_bytes()) if gprefs.is_file() else {}
    gp['AppleLocale'] = 'en_US'
    gp['AppleLanguages'] = ['en']
    write_file(gprefs, plistlib.dumps(gp, fmt=plistlib.FMT_BINARY), 0o644)

    # 2. SecureToken on local admin user (prevents AKS Code: 0xe00002c7 on password change)
    uplist = mount / f'private/var/db/dslocal/nodes/Default/users/{user}.plist'
    if uplist.is_file():
        urec = plistlib.loads(uplist.read_bytes())
        auth = list(urec.get('authentication_authority', []))
        if not any('SecureToken' in s for s in auth):
            auth.append(';DisabledTags;SecureToken')
        urec['authentication_authority'] = auth
        write_file(uplist, plistlib.dumps(urec, fmt=plistlib.FMT_BINARY), 0o600)
        print('OK: SecureToken added to', user)

    # 3. Trackpad Tap-to-Click enabled by default for Xiaomi keyboard cover trackpad
    uprefs = mount / f'Users/{user}/Library/Preferences'
    uprefs.mkdir(parents=True, exist_ok=True)
    os.chown(uprefs, 501, 20)
    os.chmod(uprefs, 0o700)
    tp = {
        'Clicking': True,
        'Dragging': False,
        'DragLock': False,
        'TrackpadRightClick': True,
        'TrackpadTwoFingerDoubleTapGesture': 1,
        'TrackpadTwoFingerFromRightEdgeSwipeGesture': 3,
        'TrackpadThreeFingerHorizSwipeGesture': 2,
        'TrackpadPinch': 1,
        'TrackpadRotate': 1,
        'TrackpadScroll': True,
        'TrackpadMomentumScroll': True,
    }
    for name in ('com.apple.AppleMultitouchTrackpad.plist', 'com.apple.driver.AppleBluetoothMultitouch.trackpad.plist'):
        write_file(uprefs / name, plistlib.dumps(tp, fmt=plistlib.FMT_BINARY), 0o600, 501, 20)
    ugp_path = uprefs / '.GlobalPreferences.plist'
    ugp = plistlib.loads(ugp_path.read_bytes()) if ugp_path.is_file() else {}
    ugp['com.apple.mouse.tapBehavior'] = 1
    ugp['AppleLocale'] = 'en_US'
    ugp['AppleLanguages'] = ['en']
    write_file(ugp_path, plistlib.dumps(ugp, fmt=plistlib.FMT_BINARY), 0o600, 501, 20)

    # 4. uke-sep-tool (REQUIRED for acm=3 sep=3) + com.uke.sep-sync.plist
    sep_out = mount / 'usr/local/bin/uke-sep-tool'
    compile_and_sign(
        dev / 'tools/sep/uke_sep_tool.c', sep_out,
        ['-I' + str(dev / 'package/minimal-applesep'), '-framework', 'IOKit', '-framework', 'CoreFoundation'],
        sdk, 'org.unixnu.uke-sep-tool',
    )
    write_file(
        mount / 'Library/LaunchDaemons/com.uke.sep-sync.plist',
        (dev / 'tools/sep/com.uke.sep-sync.plist').read_bytes(), 0o644,
    )
    print('OK: uke-sep-tool installed')

    # 5. uke-rotationsync (4-way auto-rotation) + com.uke.rotationsync.plist
    rot_out = mount / 'usr/local/bin/uke-rotationsync'
    compile_and_sign(
        dev / 'tools/rotationsync/uke-rotationsync.m', rot_out,
        ['-fobjc-arc', '-framework', 'Foundation', '-framework', 'CoreGraphics', '-framework', 'IOKit'],
        sdk, 'org.unixnu.uke-rotationsync',
    )
    write_file(
        mount / 'Library/LaunchDaemons/com.uke.rotationsync.plist',
        (dev / 'tools/rotationsync/com.uke.rotationsync.plist').read_bytes(), 0o644,
    )
    print('OK: uke-rotationsync installed')

    # 6. 1-tap Boot ke HyperOS 4 (script + sudoers + native .app + Desktop symlink)
    write_file(mount / 'usr/local/bin/boot-to-hyperos4', BOOT_TO_HYPEROS_SH.encode(), 0o755)
    sudoers_path = mount / 'private/etc/sudoers.d/boot-to-hyperos4'
    write_file(sudoers_path, f'{user} ALL=(root) NOPASSWD: /usr/local/bin/boot-to-hyperos4\n'.encode(), 0o440)
    subprocess.run(['visudo', '-cf', str(sudoers_path)], check=True)

    app_dir = mount / 'Applications/Boot ke HyperOS 4.app/Contents'
    (app_dir / 'MacOS').mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        main_c = Path(td) / 'main.c'
        main_c.write_text(APP_MAIN_C)
        compile_and_sign(main_c, app_dir / 'MacOS/BootToHyperOS4', [], sdk, 'org.unixnu.boot-to-hyperos4')
    info_plist = {
        'CFBundleName': 'Boot ke HyperOS 4',
        'CFBundleDisplayName': 'Boot ke HyperOS 4',
        'CFBundleIdentifier': 'org.unixnu.boot-to-hyperos4',
        'CFBundleExecutable': 'BootToHyperOS4',
        'CFBundlePackageType': 'APPL',
        'CFBundleVersion': '1.0',
        'CFBundleShortVersionString': '1.0',
        'LSMinimumSystemVersion': '15.0',
        'LSUIElement': True,
    }
    write_file(app_dir / 'Info.plist', plistlib.dumps(info_plist, fmt=plistlib.FMT_XML), 0o644)
    subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', '16384', str(app_dir.parent)], check=True)
    subprocess.run(['chown', '-R', '0:0', str(app_dir.parent)], check=True)

    desktop = mount / f'Users/{user}/Desktop'
    desktop.mkdir(parents=True, exist_ok=True)
    os.chown(desktop, 501, 20)
    os.chmod(desktop, 0o700)
    dlink = desktop / 'Boot ke HyperOS 4.app'
    if dlink.exists() or dlink.is_symlink():
        dlink.unlink()
    os.symlink('/Applications/Boot ke HyperOS 4.app', dlink)
    os.lchown(dlink, 501, 20)
    print('OK: Boot ke HyperOS 4.app installed')

    # 7. Auto mark Slot A successful on boot
    mark_plist = {
        'Label': 'com.uke.mark-successful',
        'ProgramArguments': ['/bin/sh', '-c', 'sleep 12; /usr/sbin/sysctl -w kern.unixnu_ota_slot_ctrl=mark_successful || true'],
        'RunAtLoad': True,
        'StandardOutPath': '/var/log/uke_mark_successful.log',
        'StandardErrorPath': '/var/log/uke_mark_successful.log',
    }
    write_file(mount / 'Library/LaunchDaemons/com.uke.mark-successful.plist', plistlib.dumps(mark_plist, fmt=plistlib.FMT_XML), 0o644)

    # 8. Enable Remote Login (SSH)
    disabled_path = mount / 'private/var/db/com.apple.xpc.launchd/disabled.plist'
    if disabled_path.is_file():
        dis = plistlib.loads(disabled_path.read_bytes())
        dis['com.openssh.sshd'] = False
        write_file(disabled_path, plistlib.dumps(dis, fmt=plistlib.FMT_XML), 0o644)
    ssh_plist = {
        'Label': 'com.uke.enable-ssh',
        'ProgramArguments': ['/bin/sh', '-c', 'launchctl enable system/com.openssh.sshd; launchctl bootstrap system /System/Library/LaunchDaemons/ssh.plist 2>/dev/null || true'],
        'RunAtLoad': True,
        'StandardOutPath': '/var/log/uke_enable_ssh.log',
        'StandardErrorPath': '/var/log/uke_enable_ssh.log',
    }
    write_file(mount / 'Library/LaunchDaemons/com.uke.enable-ssh.plist', plistlib.dumps(ssh_plist, fmt=plistlib.FMT_XML), 0o644)
    print('OK: SSH enable daemon installed')

    # 9. Install official UniXNU Updater v0.4.12 (SHA-256 verified)
    base_url = 'https://github.com/TongHuaQWQ/UniXNU-Updater/releases/download/v0.4.12/UniXNU-Updater-macos-arm64.zip'
    with tempfile.TemporaryDirectory() as td:
        zpath = Path(td) / 'updater.zip'
        spath = Path(td) / 'updater.zip.sha256'
        urllib.request.urlretrieve(base_url, zpath)
        urllib.request.urlretrieve(base_url + '.sha256', spath)
        expected = spath.read_text().strip().split()[0].lower()
        actual = hashlib.sha256(zpath.read_bytes()).hexdigest().lower()
        if actual != expected:
            raise SystemExit(f'UniXNU-Updater SHA-256 mismatch: {actual} != {expected}')
        ext = Path(td) / 'ext'
        subprocess.run(['ditto', '-xk', str(zpath), str(ext)], check=True)
        apps = list(ext.rglob('UniXNU Updater.app'))
        if len(apps) != 1:
            raise SystemExit(f'Expected 1 UniXNU Updater.app in zip, got {apps}')
        dst = mount / 'Applications/UniXNU Updater.app'
        if dst.exists():
            shutil.rmtree(dst)
        subprocess.run(['ditto', str(apps[0]), str(dst)], check=True)
        subprocess.run(['chown', '-R', '0:0', str(dst)], check=True)
        print(f'OK: UniXNU Updater v0.4.12 installed (sha256={actual[:16]}...)')

if __name__ == '__main__':
    main()
