#!/usr/bin/env python3
"""Turns the QEMU command line of a running Cuttlefish into a portable Holy Cart VM bundle.

Usage: vm-args.py <qemu-cmdline-file> <bundle-dir>

<qemu-cmdline-file> is /proc/<qemu pid>/cmdline of a Cuttlefish started with
--vm_manager=qemu_cli (NUL-separated). The script copies every disk (flattened to
standalone qcow2), the bootloader and the pmem files into <bundle-dir>, and writes
<bundle-dir>/qemu.args: one argument per line, with these placeholders that the
Android app's start-holycart.sh fills in on the phone:

  @VM@         the bundle directory on the phone
  @RUN@        a scratch directory for sockets and logs
  @CPUS@       virtual CPUs
  @MEMORY_MB@  guest RAM
  @MAXMEM_MB@  guest RAM plus the pmem regions

On the phone nothing from the Cuttlefish host runs: no launcher, no vsock, no
WebRTC, no TAP network. So the script:
  * removes KVM, host CPU, -no-shutdown, gdb and the vsock devices,
  * points every host-daemon socket or pipe at a null or log-file chardev,
  * swaps TAP networking for QEMU user networking,
  * shows the screen on QEMU's VNC server at 127.0.0.1:5901,
  * swaps the virtio mouse for a virtio tablet, so touches land where the finger is.
"""
import os
import re
import shutil
import subprocess
import sys


def parse_opts(value):
    """'a,b=c,d=e' -> ('a', [('b','c'), ('d','e')]). QEMU escapes ',' as ',,'."""
    parts, cur, i = [], '', 0
    while i < len(value):
        if value[i] == ',':
            if value[i + 1:i + 2] == ',':
                cur += ','
                i += 2
                continue
            parts.append(cur)
            cur = ''
        else:
            cur += value[i]
        i += 1
    parts.append(cur)
    head = parts[0]
    kv = [tuple(p.split('=', 1)) if '=' in p else (p, None) for p in parts[1:]]
    return head, kv


def join_opts(head, kv):
    out = [head] + [k if v is None else f'{k}={v.replace(",", ",,")}' for k, v in kv]
    return ','.join(out)


def get(kv, key):
    for k, v in kv:
        if k == key:
            return v
    return None


def without(kv, *keys):
    return [(k, v) for k, v in kv if k not in keys]


class Bundle:
    def __init__(self, out):
        self.out = out
        self.disks = 0
        os.makedirs(os.path.join(out, 'disks'), exist_ok=True)

    def disk(self, path):
        name = f'disks/disk{self.disks}.qcow2'
        self.disks += 1
        print(f'  disk {path} -> {name}', flush=True)
        # Flattens qcow2 overlays and raw aggregates alike into one standalone image.
        subprocess.run(['qemu-img', 'convert', '-p', '-O', 'qcow2', '-o', 'cluster_size=64k',
                        path, os.path.join(self.out, name)], check=True)
        return '@VM@/' + name

    def file(self, path, name):
        print(f'  file {path} -> {name}', flush=True)
        dest = os.path.join(self.out, name)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(path, dest)
        return '@VM@/' + name


def rewrite(args, bundle):
    """Returns (new argument list, extra MB that -m maxmem needs above the guest RAM)."""
    out = []
    dropped_chardevs = set()
    extra_mb = 0
    has_vnc = False
    has_tablet = False
    i = 0
    if args and not args[0].startswith('-'):
        i = 1  # the qemu binary itself
    pairs = []
    while i < len(args):
        opt = args[i]
        val = None
        if i + 1 < len(args) and not args[i + 1].startswith('-'):
            val = args[i + 1]
            i += 1
        pairs.append((opt, val))
        i += 1

    # First pass: chardevs that feed vhost-user devices go away with their device.
    for opt, val in pairs:
        if opt == '-device' and val:
            head, kv = parse_opts(val)
            if head.startswith('vhost-user-blk'):
                sys.exit('vhost-user-blk disks cannot be packaged. Start Cuttlefish with '
                         '--vhost_user_block=false.')
            if head.startswith('vhost-user') or head.startswith('vhost-vsock'):
                if get(kv, 'chardev'):
                    dropped_chardevs.add(get(kv, 'chardev'))

    for opt, val in pairs:
        if opt in ('-accel', '-cpu', '-smp', '-S', '-gdb', '-no-shutdown', '-enable-kvm'):
            continue
        if opt == '-m':
            head, kv = parse_opts(val)
            size = int(re.sub(r'[Mm]$', '', (head.split('=', 1)[1] if head.startswith('size=') else head)))
            maxmem = get(kv, 'maxmem')
            if maxmem:
                extra_mb = int(re.sub(r'[Mm]$', '', maxmem)) - size
            slots = get(kv, 'slots')
            v = 'size=@MEMORY_MB@M' + (',maxmem=@MAXMEM_MB@M' if maxmem else '') + (f',slots={slots}' if slots else '')
            out += ['-m', v]
            continue
        if opt == '-L':
            out += ['-L', '/usr/share/qemu']
            continue
        if opt in ('-bios', '-kernel', '-initrd'):
            out += [opt, bundle.file(val, os.path.basename(val) if opt != '-bios' else 'bootloader')]
            continue
        if opt == '-vnc':
            out += ['-vnc', '127.0.0.1:1']
            has_vnc = True
            continue
        if opt == '-object':
            head, kv = parse_opts(val)
            if head == 'memory-backend-file' and get(kv, 'id') == 'vm_ram':
                out += ['-object', 'memory-backend-ram,size=@MEMORY_MB@M,id=vm_ram']
                continue
            if head == 'memory-backend-file' and get(kv, 'mem-path'):
                path = get(kv, 'mem-path')
                new = bundle.file(path, 'pmem/' + os.path.basename(path))
                kv = [(k, new if k == 'mem-path' else v) for k, v in kv]
                out += ['-object', join_opts(head, kv)]
                continue
            out += [opt, val]
            continue
        if opt == '-chardev':
            head, kv = parse_opts(val)
            cid = get(kv, 'id')
            if cid in dropped_chardevs:
                continue
            if cid == 'charmonitor':
                out += ['-chardev', f'socket,id={cid},path=@RUN@/monitor.sock,server=on,wait=off']
                continue
            if head in ('socket', 'file', 'pipe'):
                path = get(kv, 'path') or ''
                if re.search(r'console|kernel', cid + path, re.I):
                    out += ['-chardev', f'file,id={cid},path=@RUN@/{cid}.log']
                else:
                    out += ['-chardev', f'null,id={cid}']
                continue
            out += [opt, val]
            continue
        if opt == '-device':
            head, kv = parse_opts(val)
            if head.startswith('vhost-user') or head.startswith('vhost-vsock'):
                continue
            if head == 'virtio-mouse-pci':
                # VNC sends absolute positions; a tablet in the mouse's slot keeps the PCI layout.
                out += [opt, join_opts('virtio-tablet-pci', kv)]
                has_tablet = True
                continue
            out += [opt, val]
            continue
        if opt == '-netdev':
            head, kv = parse_opts(val)
            if head == 'tap':
                out += ['-netdev', f'user,id={get(kv, "id")}']
                continue
            out += [opt, val]
            continue
        if opt == '-drive':
            head, kv = parse_opts(val)
            # -drive has no head; parse_opts put the first key=value there.
            kv = [tuple(head.split('=', 1))] + kv
            path = get(kv, 'file')
            if get(kv, 'if') == 'pflash' and get(kv, 'readonly') == 'on':
                new = bundle.file(path, 'pflash/' + os.path.basename(path))
            else:
                new = bundle.disk(path)
            kv = [(k, new if k == 'file' else v) for k, v in kv]
            kv = without(kv, 'format') + [('format', 'qcow2' if '/disks/' in new else 'raw')]
            out += ['-drive', join_opts(f'file={new}', [p for p in kv if p[0] != 'file'])]
            continue
        out += [opt] + ([val] if val is not None else [])

    out = ['-accel', 'tcg,thread=multi,tb-size=512', '-cpu', 'max,pauth-impdef=on',
           '-smp', '@CPUS@'] + out
    if not has_vnc:
        out += ['-vnc', '127.0.0.1:1']
    if not has_tablet:
        out += ['-device', 'virtio-tablet-pci,disable-legacy=on']
    return out, extra_mb


def main():
    src, dest = sys.argv[1], sys.argv[2]
    with open(src, 'rb') as f:
        args = [a.decode() for a in f.read().split(b'\0') if a]
    bundle = Bundle(dest)
    new, extra_mb = rewrite(args, bundle)
    with open(os.path.join(dest, 'qemu.args'), 'w') as f:
        f.write('\n'.join(new) + '\n')
    with open(os.path.join(dest, 'vm.env'), 'w') as f:
        f.write(f'EXTRA_MB={extra_mb}\n')
    print(f'wrote {dest}/qemu.args ({len(new)} arguments)')


if __name__ == '__main__':
    main()
