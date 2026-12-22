#!/bin/bash
# cloud-setup.sh — prepare an Ubuntu 24.04 cloud session for the real-kernel test (kpatch-build)
#
# Use as the "Setup script" of a Claude Code cloud environment:
#
#     bash tools/cloud-setup.sh
#
# or run it by hand in a session.  Installs what docs/CLOUD-TEST.md needs:
# the toolchain FreeBSD itself uses to cross-build its kernel on Ubuntu
# (.github/workflows/cross-bootstrap-tools.yml in freebsd-src), libelf for
# buildpatch(8), QEMU (amd64 and arm64) and helpers for booting a FreeBSD VM.
# Idempotent.
#
# Author: Vladyslav V. Prodan
# Contact: github.com/click0
# Version: 0.3.0
# Idea: Federico Angelilli (FreeBSD kernel live-patching, GSoC 2026)

set -eu

SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

PKGS="
	bmake libarchive-dev libarchive-tools clang-18 lld-18 llvm-18
	libelf-dev
	qemu-system-x86 qemu-utils
	qemu-system-arm qemu-efi-aarch64
	xz-utils mtools dosfstools
	python3-pexpect expect
	patch curl ca-certificates time flex
"

export DEBIAN_FRONTEND=noninteractive
$SUDO apt-get update -q || true
# shellcheck disable=SC2086
$SUDO apt-get install -y -q --no-install-recommends $PKGS

# Plain names for the LLVM 18 tools used by the tests.
for t in clang ld.lld llvm-readelf llvm-objdump llvm-nm; do
	if ! command -v "$t" >/dev/null 2>&1 && [ -x "/usr/lib/llvm-18/bin/$t" ]; then
		$SUDO ln -sf "/usr/lib/llvm-18/bin/$t" "/usr/local/bin/$t"
	fi
done

echo "cloud-setup: done"
echo "  clang:   $(clang --version | head -1)"
echo "  bmake:   $(command -v bmake)"
echo "  qemu:    $(qemu-system-x86_64 --version | head -1)"
echo "           $(qemu-system-aarch64 --version | head -1)"
if [ -e /dev/kvm ]; then
	echo "  kvm:     /dev/kvm present"
else
	echo "  kvm:     not available (QEMU will use TCG emulation: slower)"
fi
echo "  cpus:    $(nproc), disk free: $(df -h --output=avail / | tail -1)"
