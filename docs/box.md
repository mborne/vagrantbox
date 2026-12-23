# Ubuntu 24.04 box

The default box (`vagrantbox/ubuntu-24.04`, VirtualBox only) is built from the [official Ubuntu cloud image](https://cloud-images.ubuntu.com/releases/noble/release/) with [scripts/build-box.py](../scripts/build-box.py). It is **not** an official Ubuntu box.

* The versions are listed in [boxes/ubuntu-24.04.json](../boxes/ubuntu-24.04.json), which is referenced by the [Vagrantfile](../Vagrantfile)
* The `.box` files are published as [release assets](https://github.com/mborne/vagrantbox/releases)

> The catalog is referenced by its local path, as `raw.githubusercontent.com` serves JSON files as `text/plain` and vagrant requires `application/json`. Run `git pull` before `vagrant box outdated --global` / `vagrant box update` to discover new versions.

Good to know :

* The `vagrant` user has no password (SSH key only)
* SSH host keys are generated and the root partition is extended to the disk size at boot (cloud-init is disabled)
* VMs have 1 CPU by default: with more, the kernel often freezes at boot when VirtualBox runs on top of Hyper-V (Windows host with WSL2). Use `vb.cpus` in the [Vagrantfile](../Vagrantfile) to change it.

## Build

Requirements: VirtualBox, Python 3.11+ and [pycdlib](https://pypi.org/project/pycdlib/).

```bash
python3 -m venv build/venv
build/venv/bin/pip install -r scripts/requirements.txt
build/venv/bin/python scripts/build-box.py
```

The box is created in `build/ubuntu-24.04-virtualbox.box`. In case of failure, see `build/console.log`.

With WSL and VirtualBox on Windows, use a working directory on the Windows filesystem (ex: `--work-dir /mnt/c/Temp/vagrantbox-build`).

## Test before publishing

```bash
vagrant box add --name vagrantbox/local build/ubuntu-24.04-virtualbox.box
VAGRANTBOX_BOX=vagrantbox/local vagrant up
# cleanup
vagrant destroy -f
vagrant box remove vagrantbox/local
```

## Publish

The version is `YYYYMMDD.N`, where `YYYYMMDD` is the image serial displayed by the script and `N` is incremented when the same image is rebuilt :

```bash
VERSION=20261213.0
gh release create "box-ubuntu-24.04-$VERSION" build/ubuntu-24.04-virtualbox.box \
  --latest=false \
  --title "Ubuntu 24.04 box $VERSION" \
  --notes "VirtualBox box built from the official Ubuntu 24.04 cloud image (this is not an official Ubuntu box)"
```

Then add the version (URL and SHA-256) to [boxes/ubuntu-24.04.json](../boxes/ubuntu-24.04.json).
