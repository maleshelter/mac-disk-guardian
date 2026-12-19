#!/usr/bin/env python3
"""Mac 磁盘只读体检。所有输出均写到标准输出，默认只查磁盘余量。"""
from __future__ import annotations
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import stat
import struct
import subprocess
from collections import defaultdict
from pathlib import Path

HOME = Path.home()
SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "site-packages",
    ".Spotlight-V100",
    ".fseventsd",
    "Photos Library.photoslibrary",
    ".Trash",
}

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".ts"}
INSTALLER_EXTS = {".dmg", ".pkg", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".iso", ".xip"}
F_LOG2PHYS_EXT = 65  # macOS fcntl for APFS physical extent lookup


def fmt_size(num_bytes: int) -> str:
    gb = num_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.2f} GiB"
    mb = num_bytes / (1024 ** 2)
    return f"{mb:.1f} MiB"


def get_disk_usage() -> dict:
    target = "/System/Volumes/Data" if os.path.exists("/System/Volumes/Data") else "/"
    total = used = avail = 0
    pct = 0.0
    try:
        out = subprocess.check_output(["/bin/df", "-k", target], text=True, timeout=5)
        lines = [ln for ln in out.strip().splitlines() if ln.strip()]
        if len(lines) >= 2:
            parts = lines[-1].split()
            total = int(parts[1]) * 1024
            used = int(parts[2]) * 1024
            avail = int(parts[3]) * 1024
            pct = float(parts[4].rstrip("%")) if parts[4].endswith("%") else 0.0
    except Exception:
        st = os.statvfs(target)
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        used = total - avail
        pct = (used / total * 100.0) if total else 0.0

    return {
        "mount": target,
        "total_bytes": total,
        "used_bytes": used,
        "avail_bytes": avail,
        "used_pct": round(pct, 1),
        "total_str": fmt_size(total),
        "used_str": fmt_size(used),
        "avail_str": fmt_size(avail),
    }


def get_physical_signature(path: str, size: int) -> tuple | None:
    """Return physical APFS disk offsets as a hint only."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            probes = [0]
            if size > 65536:
                probes.append((size // 2) & ~4095)
            offsets = []
            for off in probes:
                buf = struct.pack("=Iqq", 0, 4096, off)
                res = fcntl.fcntl(fd, F_LOG2PHYS_EXT, buf)
                _flags, _contig, devoffset = struct.unpack("=Iqq", res)
                if devoffset < 0:
                    return None
                offsets.append(devoffset)
            return tuple(offsets)
        finally:
            os.close(fd)
    except Exception:
        return None


def audit(roots, exclusions, cfg, compare):
    """Count allocated blocks once per inode. Never follow links or read dataless files."""
    ignored, seen, grouped = [], set(), defaultdict(list)
    videos, git_dirs, archives, sizes = [], [], [], {}
    def skip(p):
        return (any(p == e or e in p.parents for e in exclusions)
                or p.is_symlink() or any(part.lower().endswith('.photoslibrary') for part in p.parts))
    def error(exc):
        ignored.append(str(exc.filename or '无权限'))
    def walk(p, git=False):
        if skip(p):
            return 0
        subtotal = 0
        clips = []
        try:
            with os.scandir(p) as entries:
                for ent in entries:
                    child = Path(ent.path)
                    if skip(child):
                        continue
                    try:
                        info = ent.stat(follow_symlinks=False)
                    except OSError as exc:
                        error(exc)
                        continue
                    if getattr(info, 'st_flags', 0) & 0x40000000 or child.name.endswith('.icloud'):
                        ignored.append(str(child))
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if child.name == '.git':
                            amount = walk(child, True)
                            subtotal += amount
                            if amount >= cfg['min_giant_git_mb'] * 2**20:
                                git_dirs.append([str(child), amount])
                        elif child.name not in SKIP_DIR_NAMES:
                            subtotal += walk(child, git)
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    identity = (info.st_dev, info.st_ino)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    subtotal += info.st_blocks * 512
                    if git:
                        continue
                    ext, n = child.suffix.lower(), info.st_size
                    if ext in VIDEO_EXTS:
                        clips.append(n)
                    if ext in INSTALLER_EXTS and n >= cfg['min_installer_mb'] * 2**20:
                        archives.append([str(child), n])
                    if compare and n > 0 and n >= cfg['min_dup_mb'] * 2**20:
                        grouped[n].append((child, info))
        except OSError as exc:
            error(exc)
        if len(clips) >= cfg['min_multi_video_count'] and sum(clips) >= cfg['min_multi_video_total_mb']*2**20:
            videos.append([str(p), sum(clips)])
        return subtotal
    for root in roots:
        sizes[str(root)] = walk(root)
    duplicates = []
    for size, candidates in grouped.items():
        if len(candidates) < 2:
            continue
        matches = defaultdict(list)
        for p, prior in candidates:
            try:
                digest = hashlib.sha256()
                with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                    now = os.fstat(f.fileno())
                    if not stat.S_ISREG(now.st_mode) or not os.path.samestat(now, prior) or now.st_mtime_ns != prior.st_mtime_ns or now.st_size != size:
                        ignored.append(str(p))
                        continue
                    for chunk in iter(lambda: f.read(1024*1024), b''):
                        digest.update(chunk)
                    if f.tell() != size or os.fstat(f.fileno()).st_mtime_ns != prior.st_mtime_ns:
                        ignored.append(str(p))
                        continue
                matches[digest.digest()].append((p, now.st_dev))
            except OSError as exc:
                error(exc)
        for group in matches.values():
            if len(group) < 2:
                continue
            offsets = [(dev, get_physical_signature(str(p), size)) for p,dev in group]
            known = [pair for pair in offsets if pair[1] is not None]
            duplicates.append(dict(paths=[str(p) for p,_ in group], bytes_each=size,
                                   sharing_hint='部分位置可能共享' if len(known)>len(set(known)) else '无法确认共享情况'))
    return dict(root_allocated_bytes=sizes, git=git_dirs, videos=videos, archives=archives,
                duplicates=duplicates, skipped=len(ignored))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, action='append', help='只检查指定目录，可重复')
    parser.add_argument('--config', type=Path, help='明确指定 JSON 配置')
    parser.add_argument('--compare', action='store_true', help='完整读取同大小候选文件，比对 SHA-256')
    parser.add_argument('--homes', action='store_true', help='列出本机用户目录名称供核对')
    parser.add_argument('--previous', type=Path, help='以前一次 JSON 输出作为比较基准')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    cfg = json.loads((Path(__file__).resolve().parent.parent/'references/config-example.json').read_text())
    cfg['roots'] = []
    if args.config:
        cfg.update(json.loads(args.config.read_text()))
    roots, excluded = [], [Path(p).expanduser().resolve() for p in cfg['whitelist_paths']]
    for r in args.root or map(Path, cfg['roots']):
        r = r.expanduser().absolute()
        if r.is_symlink() or not r.is_dir() or r.resolve() == Path('/'):
            parser.error('请选择真实子目录，不能是根目录或符号链接')
        r = r.resolve()
        if any(r == p or r in p.parents or p in r.parents for p in roots):
            parser.error('请勿指定重复或互相包含的目录')
        if any(p in SKIP_DIR_NAMES or p.endswith('.photoslibrary') for p in r.parts) or any(r == p or p in r.parents for p in excluded):
            parser.error('选择的目录在保护范围内')
        roots.append(r)
    disk = get_disk_usage()
    report = dict(date=datetime.date.today().isoformat(), disk=disk, warnings=[],
                  **audit(roots, excluded, cfg, args.compare))
    if args.homes:
        report['homes_to_review'] = sorted(p.name for p in Path('/Users').iterdir()
            if not p.name.startswith('.') and p.name != 'Shared' and not p.is_symlink() and p.is_dir() and p != HOME)
    if disk['avail_bytes'] < cfg['warn_avail_gb']*2**30:
        report['warnings'].append('磁盘可用空间低于预警线')
    if args.previous:
        old = json.loads(args.previous.read_text())
        if old['disk']['mount'] != disk['mount']:
            parser.error('两份报告的磁盘挂载点不同')
        delta = disk['avail_bytes'] - old['disk']['avail_bytes']
        report['change_bytes'] = delta
        report['root_change_bytes'] = {p: b-old['root_allocated_bytes'][p] for p,b in report['root_allocated_bytes'].items() if p in old.get('root_allocated_bytes',{})}
        if -delta >= cfg['warn_daily_drop_gb'] * 2**30:
            report['warnings'].append('较上次可用空间下降超过预警值')
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(report['date'], '可用', disk['avail_str'], '已用', disk['used_str'])
    for warning in report['warnings']:
        print('提醒', warning)
    if args.previous:
        print('较上次可用空间变化 %+.2f GiB' % (delta/2**30))
        for p,b in report['root_change_bytes'].items():
            print('目录变化 %+.2f GiB' % (b/2**30), repr(p))
    for p,b in report['root_allocated_bytes'].items():
        print('目录估算', fmt_size(b), repr(p))
    for label,key in [('历史仓库','git'),('多视频目录','videos'),('压缩包或安装包','archives')]:
        for p,b in sorted(report[key], key=lambda item:-item[1])[:12]:
            print(label, fmt_size(b), repr(p))
    for p in report.get('homes_to_review', []):
        print('其他用户目录，归属待核实', repr(p))
    for group in report['duplicates'][:12]:
        print('内容相同',fmt_size(group['bytes_each']),group['sharing_hint'],repr(group['paths']))
    print('不可读或离线项', report['skipped'], '。各项可能重叠，不能据此推算能腾出的空间。')


if __name__ == '__main__':
    main()
