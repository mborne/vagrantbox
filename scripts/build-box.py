#!/usr/bin/env python3
"""Build a Vagrant box for VirtualBox from the official Ubuntu 24.04 cloud image.

Requirements: VirtualBox (VBoxManage) and pycdlib (scripts/requirements.txt).
"""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import pycdlib

IMAGE_BASE_URL = "https://cloud-images.ubuntu.com/releases/noble/release"
IMAGE_NAME = "ubuntu-24.04-server-cloudimg-amd64.ova"
BOX_NAME = "ubuntu-24.04-virtualbox.box"
SUCCESS_MARKER = "VAGRANTBOX_BUILD_OK"

# https://github.com/hashicorp/vagrant/blob/main/keys/vagrant.pub
# (replaced by a generated key on first "vagrant up")
VAGRANT_PUBLIC_KEYS = [
    "ssh-rsa AAAAB3NzaC1yc2EAAAABIwAAAQEA6NF8iallvQVp22WDkTkyrtvp9eWW6A8YVr+kz4TjGYe7gHzIw+niNltGEFHzD8+v1I2YJ6oXevct1YeS0o9HZyN1Q9qgCgzUFtdOKLv6IedplqoPkcmF0aYet2PkEDo3MlTBckFXPITAMzF8dJSIFo9D8HfdOV0IAdx4O7PtixWKn5y2hMNG0zQPyUecp4pzC6kivAIhyfHilFR61RGL+GPXQ2MWZWFYbAGjyiYJnAmCP3NOTd0jMZEnDkbUvxhMmBYSdETk1rRgm+R4LOzFUGaHqHDLKLX+FIPKcF96hrucXzcWyLbIbEgE98OHlnVYCzRdK8jlqm8tehUc9c9WhQ== vagrant insecure public key",
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN1YdxBpNlzxDqfJyw/QKow1F+wvG9hXGoqiysfJOn5Y vagrant insecure public key",
]

# cloud-init is disabled in the box: this service takes over the two
# per-machine tasks that are still required.
BOOT_SCRIPT = """\
#!/bin/sh
# Generate missing SSH host keys (removed from the box: must not be shared)
ssh-keygen -A
# Grow the root partition if the disk has been resized (growpart fails if there is nothing to do)
root=$(findmnt -n -o SOURCE /)
disk=/dev/$(lsblk -n -o PKNAME "$root")
part=$(cat "/sys/class/block/$(basename "$root")/partition")
if growpart "$disk" "$part"; then
  resize2fs "$root"
fi
exit 0
"""

# Not "Before=ssh.socket": sockets start before regular services, so this would
# be an ordering cycle and systemd would drop ssh.socket.
BOOT_SERVICE = """\
[Unit]
Description=Generate SSH host keys and grow root partition
After=local-fs.target
Before=ssh.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/vagrantbox-boot

[Install]
WantedBy=multi-user.target
RequiredBy=ssh.service
"""

# The cloud image logs to console=ttyS0, which makes the boot very slow (+30s) or
# hang when the serial port is missing or disconnected.
GRUB_CONFIG = """\
GRUB_CMDLINE_LINUX_DEFAULT="console=tty1"
GRUB_TERMINAL=console
"""

FINALIZE_SCRIPT = f"""\
#!/bin/sh
set -eu
systemctl enable vagrantbox-boot.service
update-grub
apt-get clean
cloud-init clean --logs
touch /etc/cloud/cloud-init.disabled
rm -f /etc/ssh/ssh_host_* /var/lib/systemd/random-seed
truncate -s 0 /etc/machine-id
rm -f /root/finalize.sh
sync
echo {SUCCESS_MARKER} > /dev/ttyS0
"""

# Match by name: Vagrant changes the MAC address of the NAT adapter.
# The "zz-" prefix matters: networkd uses the first matching file, so the
# configuration written by Vagrant for a given interface (ex: enp0s8, fixed IP)
# must sort before this one.
NETWORK_CONFIG = {
    "version": 2,
    "ethernets": {
        "zz-dhcp": {"match": {"name": "en*"}, "dhcp4": True, "optional": True}
    },
}


def user_data():
    config = {
        "users": [
            {
                "name": "vagrant",
                "shell": "/bin/bash",
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "lock_passwd": True,
                "ssh_authorized_keys": VAGRANT_PUBLIC_KEYS,
            }
        ],
        "write_files": [
            {
                "path": "/usr/local/sbin/vagrantbox-boot",
                "permissions": "0755",
                "content": BOOT_SCRIPT,
            },
            {
                "path": "/etc/systemd/system/vagrantbox-boot.service",
                "content": BOOT_SERVICE,
            },
            {
                "path": "/etc/default/grub.d/90-vagrantbox.cfg",
                "content": GRUB_CONFIG,
            },
            {
                "path": "/root/finalize.sh",
                "permissions": "0700",
                "content": FINALIZE_SCRIPT,
            },
        ],
        "runcmd": [["/root/finalize.sh"]],
        "power_state": {"mode": "poweroff", "timeout": 60},
    }
    # JSON is valid YAML
    return "#cloud-config\n" + json.dumps(config, indent=2)


def find_vboxmanage():
    candidates = [
        os.environ.get("VBOXMANAGE"),
        "VBoxManage",
        # VirtualBox on Windows, from Windows or from WSL
        r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe",
        "/mnt/c/Program Files/Oracle/VirtualBox/VBoxManage.exe",
    ]
    for candidate in candidates:
        path = shutil.which(candidate) if candidate else None
        if path:
            return path
    sys.exit("VBoxManage not found (install VirtualBox or set VBOXMANAGE)")


class VBox:
    def __init__(self):
        self.exe = find_vboxmanage()
        self.wsl = os.name == "posix" and self.exe.endswith(".exe")

    def path(self, path):
        """Path as seen by VBoxManage (converted for Windows from WSL)"""
        if not self.wsl:
            return str(path)
        return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()

    def __call__(self, *args):
        result = subprocess.run(
            [self.exe, *map(str, args)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(f"VBoxManage {args[0]} failed:\n{result.stderr}")
        return result.stdout

    def info(self, vm):
        output = self("showvminfo", vm, "--machinereadable")
        return dict(
            (key.strip('"'), value.strip('"'))
            for key, _, value in (line.partition("=") for line in output.splitlines())
        )


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def download_image(work_dir):
    """Download the OVA (if required) and check it against SHA256SUMS"""
    with urllib.request.urlopen(f"{IMAGE_BASE_URL}/SHA256SUMS") as response:
        sums = dict(
            reversed(line.split(" *", 1))
            for line in response.read().decode().splitlines()
        )
    expected = sums[IMAGE_NAME]
    ova = work_dir / IMAGE_NAME
    if not ova.exists() or sha256(ova) != expected:
        print(f"Downloading {IMAGE_BASE_URL}/{IMAGE_NAME}")
        with urllib.request.urlopen(f"{IMAGE_BASE_URL}/{IMAGE_NAME}") as response:
            with open(ova, "wb") as f:
                shutil.copyfileobj(response, f, 1024 * 1024)
        if sha256(ova) != expected:
            sys.exit(f"SHA-256 mismatch for {ova}")
    print(f"{IMAGE_NAME}: SHA-256 OK ({expected})")
    return ova


def image_serial(ova):
    """Read the image serial (YYYYMMDD) from the OVF descriptor"""
    with tarfile.open(ova) as tar:
        name = next(n for n in tar.getnames() if n.endswith(".ovf"))
        ovf = tar.extractfile(name).read().decode()
    return re.search(r"<Product>Ubuntu 24\.04 Server \((\d{8})", ovf).group(1)


def create_seed(path):
    """Create the cloud-init NoCloud ISO"""
    files = {
        "user-data": user_data(),
        "meta-data": json.dumps({"instance-id": "vagrantbox-build"}),
        "network-config": json.dumps(NETWORK_CONFIG),
    }
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident="cidata")
    for name, content in files.items():
        data = content.encode()
        iso.add_fp(
            io.BytesIO(data),
            len(data),
            f"/{name.replace('-', '').upper()}.;1",
            rr_name=name,
            joliet_path=f"/{name}",
        )
    iso.write(str(path))
    iso.close()


def create_vm(vbox, vm, ova, seed, serial_log, vm_dir):
    print(f"Importing {ova.name} as {vm}")
    vbox("import", vbox.path(ova), "--vsys", 0, "--vmname", vm,
         "--basefolder", vbox.path(vm_dir))

    # Replace the VMware-oriented controllers of the OVA by a single SATA one
    info = vbox.info(vm)
    disk = next(v for k, v in info.items()
                if v.endswith(".vmdk") and "ImageUUID" not in k)
    controllers = [v for k, v in info.items() if k.startswith("storagecontrollername")]
    for controller in controllers:
        vbox("storagectl", vm, "--name", controller, "--remove")
    vbox("storagectl", vm, "--name", "SATA Controller", "--add", "sata",
         "--controller", "IntelAhci", "--portcount", 2, "--bootable", "on")
    vbox("storageattach", vm, "--storagectl", "SATA Controller", "--port", 0,
         "--device", 0, "--type", "hdd", "--medium", disk)
    vbox("storageattach", vm, "--storagectl", "SATA Controller", "--port", 1,
         "--device", 0, "--type", "dvddrive", "--medium", vbox.path(seed))

    # Serial port: required by the cloud image to boot properly, see GRUB_CONFIG
    # 1 CPU: with more, the kernel often freezes at boot when VirtualBox runs on
    # top of Hyper-V (Windows host with WSL2)
    vbox("modifyvm", vm, "--cpus", 1, "--memory", 2048, "--vram", 16,
         "--graphicscontroller", "vmsvga", "--audio-enabled", "off",
         "--nic1", "nat", "--nictype1", "82540EM", "--cableconnected1", "on",
         "--uart1", "0x3F8", 4, "--uartmode1", "file", vbox.path(serial_log))


def provision_vm(vbox, vm, serial_log, timeout):
    print(f"Booting {vm} (console: {serial_log})")
    vbox("startvm", vm, "--type", "headless")
    deadline = time.monotonic() + timeout
    while vbox.info(vm)["VMState"] != "poweroff":
        if time.monotonic() > deadline:
            sys.exit(f"Timeout after {timeout}s, see {serial_log}")
        time.sleep(2)
    if SUCCESS_MARKER not in serial_log.read_text(errors="replace"):
        sys.exit(f"Provisioning failed, see {serial_log}")


def wait_unlocked(vbox, vm):
    """The VM session may stay locked for a short time after poweroff"""
    for _ in range(30):
        if "SessionName" not in vbox.info(vm):
            return
        time.sleep(1)
    sys.exit(f"{vm} is still locked")


def package_box(vbox, vm, export_dir, box):
    print(f"Packaging {box}")
    vbox("storageattach", vm, "--storagectl", "SATA Controller", "--port", 1,
         "--device", 0, "--medium", "none")
    # No longer required, and the log path is specific to the build host
    vbox("modifyvm", vm, "--uart1", "off")
    vbox("export", vm, "--output", vbox.path(export_dir / "box.ovf"))
    (export_dir / "metadata.json").write_text(json.dumps({"provider": "virtualbox"}))
    # Not compressed: the exported disk already is
    with tarfile.open(box, "w") as tar:
        for path in sorted(export_dir.iterdir()):
            tar.add(path, arcname=path.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work-dir", type=Path, default=Path("build"),
                        help="working directory (default: %(default)s)")
    parser.add_argument("--timeout", type=int, default=900,
                        help="provisioning timeout in seconds (default: %(default)s)")
    args = parser.parse_args()

    vbox = VBox()
    print(f"VirtualBox {vbox('--version').strip()} ({vbox.exe})")

    work_dir = args.work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    ova = download_image(work_dir)
    serial = image_serial(ova)

    vm = f"vagrantbox-build-{serial}-{os.getpid()}"
    vm_dir = work_dir / vm
    export_dir = vm_dir / "export"
    export_dir.mkdir(parents=True)
    seed = vm_dir / "seed.iso"
    serial_log = work_dir / "console.log"
    serial_log.unlink(missing_ok=True)
    box = work_dir / BOX_NAME

    create_seed(seed)
    try:
        create_vm(vbox, vm, ova, seed, serial_log, vm_dir)
        provision_vm(vbox, vm, serial_log, args.timeout)
        wait_unlocked(vbox, vm)
        package_box(vbox, vm, export_dir, box)
    finally:
        cleanup(vbox, vm, vm_dir)

    print(f"Image serial: {serial}")
    print(f"Box:          {box} ({box.stat().st_size / 1024**2:.0f} MiB)")
    print(f"SHA-256:      {sha256(box)}")


def cleanup(vbox, vm, vm_dir):
    """Remove the build VM (the name is unique to this build)"""
    try:
        if vbox.info(vm)["VMState"] not in ("poweroff", "aborted"):
            vbox("controlvm", vm, "poweroff")
        wait_unlocked(vbox, vm)
        vbox("unregistervm", vm, "--delete")
    except RuntimeError as e:
        print(f"Cleanup of {vm}: {e}", file=sys.stderr)
    shutil.rmtree(vm_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
