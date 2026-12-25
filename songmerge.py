#!/usr/bin/env python3
"""songmerge - merge several music folders into one, keeping each song only once.

Duplicates are found in four passes:

  1. same file name         normalised: track numbers, "(Official Audio)", extensions
                            and punctuation are ignored
  2. identical bytes        sha256 of the file
  3. same recording         Chromaprint acoustic fingerprint (fpcalc), so the same
                            song as 320k mp3 and as flac counts once
  4. same artist + title    tag fallback, for files fpcalc cannot read

A name match is vetoed when both files have fingerprints and those disagree clearly,
so two unrelated "track01.mp3" are not merged. --trust-names disables the veto.

Of each group of duplicates one file is kept: lossless over lossy, then higher
bitrate, then larger file, then the earlier folder on the command line.

Source folders are never modified unless --move is given.
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

AUDIO_EXT = {
    ".mp3", ".flac", ".m4a", ".mp4", ".aac", ".opus", ".ogg", ".oga", ".wav",
    ".wma", ".aiff", ".aif", ".alac", ".ape", ".wv", ".mpc",
}
LOSSLESS_EXT = {".flac", ".wav", ".aiff", ".aif", ".alac", ".ape", ".wv"}

# fingerprint matching
DURATION_BUCKET = 4      # seconds; only compare tracks of similar length
MAX_OFFSET = 12          # fingerprint frames to slide when aligning
MIN_MATCH = 0.88         # fraction of matching bits to call it the same recording
MIN_OVERLAP = 40         # frames that must overlap to trust a comparison
CMP_FRAMES = 400         # frames actually compared (~33 s): plenty to tell tracks apart


def log(msg=""):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# reading the files
# --------------------------------------------------------------------------
class Track:
    __slots__ = ("path", "root", "priority", "size", "sha", "fp", "duration",
                 "artist", "title", "bitrate", "lossless", "keep_reason")

    def __init__(self, path, root, priority):
        self.path = path
        self.root = root
        self.priority = priority
        self.size = os.path.getsize(path)
        self.sha = None
        self.fp = None
        self.duration = 0.0
        self.artist = ""
        self.title = ""
        self.bitrate = 0
        self.lossless = os.path.splitext(path)[1].lower() in LOSSLESS_EXT
        self.keep_reason = ""

    @property
    def name(self):
        if self.artist and self.title:
            return f"{self.artist} - {self.title}"
        return os.path.splitext(os.path.basename(self.path))[0]

    @property
    def quality(self):
        """Higher is better."""
        return (1 if self.lossless else 0, self.bitrate, self.size)


def collect(folders):
    tracks, seen_paths = [], set()
    for priority, folder in enumerate(folders):
        folder = os.path.abspath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            raise SystemExit(f"not a folder: {folder}")
        found = 0
        for dirpath, _dirs, files in os.walk(folder):
            for f in sorted(files):
                if os.path.splitext(f)[1].lower() not in AUDIO_EXT:
                    continue
                p = os.path.realpath(os.path.join(dirpath, f))
                if p in seen_paths:        # same file reachable through two folders
                    continue
                seen_paths.add(p)
                try:
                    tracks.append(Track(p, folder, priority))
                    found += 1
                except OSError as e:
                    log(f"  skipped {f}: {e}")
        log(f"  {found:5d} audio files in {folder}")
    return tracks


def sha256(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def read_tags(t):
    try:
        import mutagen
        m = mutagen.File(t.path, easy=True)
    except Exception:
        m = None
    if m is None:
        return
    if getattr(m, "info", None) is not None:
        t.duration = float(getattr(m.info, "length", 0.0) or 0.0)
        t.bitrate = int(getattr(m.info, "bitrate", 0) or 0)
        if t.lossless and not t.bitrate and t.duration:
            t.bitrate = int(t.size * 8 / t.duration)
    try:
        t.artist = (m.get("artist") or m.get("albumartist") or [""])[0].strip()
        t.title = (m.get("title") or [""])[0].strip()
    except Exception:
        pass


def fingerprint(t, seconds):
    """Raw chromaprint fingerprint as a list of ints, or None."""
    try:
        out = subprocess.run(
            ["fpcalc", "-raw", "-length", str(seconds), t.path],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    fp, dur = None, None
    for line in out.stdout.splitlines():
        if line.startswith("FINGERPRINT="):
            fp = [int(v) for v in line[12:].split(",") if v]
        elif line.startswith("DURATION="):
            try:
                dur = float(line[9:])
            except ValueError:
                pass
    if dur and not t.duration:
        t.duration = dur
    return fp


# --------------------------------------------------------------------------
# comparing
# --------------------------------------------------------------------------
def fp_similarity(a, b):
    """Best fraction of matching bits over a small alignment window."""
    a, b = a[:CMP_FRAMES], b[:CMP_FRAMES]
    best = 0.0
    for off in range(-MAX_OFFSET, MAX_OFFSET + 1):
        x = a[off:] if off >= 0 else a
        y = b if off >= 0 else b[-off:]
        n = min(len(x), len(y))
        if n < MIN_OVERLAP:
            continue
        differing = sum((p ^ q).bit_count() for p, q in zip(x[:n], y[:n]))
        score = 1.0 - differing / (n * 32)
        if score > best:
            best = score
    return best


NOISE = re.compile(
    r"\((?:official|official video|official audio|audio|video|lyrics?|lyric video|"
    r"hd|hq|4k|visualizer|explicit|clean|remaster(?:ed)?(?:\s*\d{4})?)\)|"
    r"\[(?:official|audio|video|lyrics?|hd|hq|4k|explicit|clean)\]", re.I)


def norm(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = NOISE.sub(" ", text.lower())
    text = re.sub(r"\b(?:feat|ft|featuring|with)\b.*$", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


TRACK_NO = re.compile(r"^\s*(?:\d{1,3}\s*[-._)\]]\s*|\d{1,3}\s+)")


def name_key(t):
    """Normalised file name: 'pl/02 - B song.mp3' -> 'b song'."""
    base = os.path.splitext(os.path.basename(t.path))[0]
    base = TRACK_NO.sub("", base)
    key = norm(base)
    return key or None


def tag_key(t):
    if not (t.artist and t.title):
        return None
    return (norm(t.artist), norm(t.title))


# --------------------------------------------------------------------------
# grouping
# --------------------------------------------------------------------------
def group_duplicates(tracks, args):
    """Return a list of groups; each group is a list of tracks that are one song."""
    parent = {id(t): id(t) for t in tracks}
    by_id = {id(t): t for t in tracks}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(id(a)), find(id(b))
        if ra != rb:
            parent[rb] = ra

    # metadata first: the name pass needs durations to sanity-check a match
    log("\nreading tags...")
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(read_tags, tracks))

    # 1. file name --------------------------------------------------------
    name_pairs = []
    if args.match_names:
        by_name = defaultdict(list)
        for t in tracks:
            k = name_key(t)
            if k:
                by_name[k].append(t)
        for same in by_name.values():
            for other in same[1:]:
                if abs(same[0].duration - other.duration) > args.duration_slack:
                    continue          # same name, different length: different songs
                name_pairs.append((same[0], other))
                union(same[0], other)
        log(f"  {len(name_pairs)} matches by file name")

    # 2. identical bytes --------------------------------------------------
    log("hashing files...")
    by_size = defaultdict(list)
    for t in tracks:
        by_size[t.size].append(t)
    to_hash = [t for same in by_size.values() if len(same) > 1 for t in same]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for t, sha in zip(to_hash, pool.map(lambda x: sha256(x.path), to_hash)):
            t.sha = sha
    by_sha = defaultdict(list)
    for t in to_hash:
        by_sha[t.sha].append(t)
    exact = 0
    for same in by_sha.values():
        for other in same[1:]:
            union(same[0], other)
            exact += 1
    log(f"  {exact} identical copies")

    # 3. fingerprints -----------------------------------------------------
    if args.fingerprint:
        log(f"fingerprinting {len(tracks)} files (first {args.length}s each)...")
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            fps = pool.map(lambda t: fingerprint(t, args.length), tracks)
            for t, fp in zip(tracks, fps):
                t.fp = fp
        missing = sum(1 for t in tracks if not t.fp)
        if missing:
            log(f"  {missing} files could not be fingerprinted (tags used instead)")

        buckets = defaultdict(list)
        for t in tracks:
            if t.fp:
                b = int(t.duration // DURATION_BUCKET)
                for nb in (b - 1, b, b + 1):       # straddle the bucket edges
                    buckets[nb].append(t)
        compared, matched = set(), 0
        for group in buckets.values():
            for i, a in enumerate(group):
                for b in group[i + 1:]:
                    pair = (min(id(a), id(b)), max(id(a), id(b)))
                    if pair in compared:
                        continue
                    compared.add(pair)
                    if find(id(a)) == find(id(b)):
                        continue
                    if abs(a.duration - b.duration) > args.duration_slack:
                        continue
                    if fp_similarity(a.fp, b.fp) >= args.similarity:
                        union(a, b)
                        matched += 1
        log(f"  {matched} further matches by fingerprint")

        # a name match that the audio contradicts is undone
        if name_pairs and not args.trust_names:
            vetoed = []
            for a, b in name_pairs:
                if a.fp and b.fp and fp_similarity(a.fp, b.fp) < args.veto_below:
                    vetoed.append((a, b))
            if vetoed:
                for a, b in vetoed:
                    log(f"  name match rejected, the audio differs: "
                        f"{os.path.basename(a.path)} / {os.path.basename(b.path)}")
                # rebuild the groups without the rejected name matches
                rejected = {(min(id(a), id(b)), max(id(a), id(b))) for a, b in vetoed}
                for k in parent:
                    parent[k] = k
                for a, b in name_pairs:
                    if (min(id(a), id(b)), max(id(a), id(b))) not in rejected:
                        union(a, b)
                for same in by_sha.values():
                    for other in same[1:]:
                        union(same[0], other)
                for group in buckets.values():
                    for i, a in enumerate(group):
                        for b in group[i + 1:]:
                            if find(id(a)) != find(id(b)) \
                                    and abs(a.duration - b.duration) <= args.duration_slack \
                                    and fp_similarity(a.fp, b.fp) >= args.similarity:
                                union(a, b)

    # 4. tag fallback -----------------------------------------------------
    by_tag = defaultdict(list)
    for t in tracks:
        k = tag_key(t)
        if k:
            by_tag[k].append(t)
    by_tags = 0
    for same in by_tag.values():
        for other in same[1:]:
            if find(id(same[0])) != find(id(other)):
                union(same[0], other)
                by_tags += 1
    if by_tags:
        log(f"  {by_tags} further matches by artist + title")

    groups = defaultdict(list)
    for t in tracks:
        groups[find(id(t))].append(t)
    return [sorted(g, key=lambda t: (-t.quality[0], -t.quality[1], -t.quality[2],
                                     t.priority, t.path))
            for g in groups.values()]


# --------------------------------------------------------------------------
# writing the result
# --------------------------------------------------------------------------
def safe_name(text, limit=120):
    text = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "-", text).strip(" .-")
    text = re.sub(r"\s+", " ", text)
    return text[:limit] or "track"


def place(keeper, outdir, mode, used):
    ext = os.path.splitext(keeper.path)[1].lower()
    base = safe_name(keeper.name)
    name, n = base + ext, 2
    while name.lower() in used:
        name = f"{base} ({n}){ext}"
        n += 1
    used.add(name.lower())
    dest = os.path.join(outdir, name)
    if mode == "dry-run":
        return dest
    if mode == "hardlink":
        try:
            os.link(keeper.path, dest)
            return dest
        except OSError:
            pass                     # different filesystem: fall back to a copy
    elif mode == "symlink":
        os.symlink(keeper.path, dest)
        return dest
    elif mode == "move":
        shutil.move(keeper.path, dest)
        return dest
    shutil.copy2(keeper.path, dest)
    return dest


def main():
    p = argparse.ArgumentParser(
        description="Merge music folders into one, keeping each song only once.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  songmerge.py ~/pl1 ~/pl2 ~/pl3 -o ~/Music/All
  songmerge.py ~/pl1 ~/pl2 ~/pl3 -o ~/Music/All --dry-run   # just show the plan
  songmerge.py ~/pl1 ~/pl2 -o ~/Music/All --hardlink         # no extra disk space
  songmerge.py ~/pl1 ~/pl2 -o ~/Music/All --no-fingerprint   # fast, tags only

The folders are read in the order given: when two copies are otherwise equal, the
one from the earlier folder wins. Nothing in them is changed unless --move is used.
""")
    p.add_argument("folders", nargs="+", help="the folders to merge")
    p.add_argument("-o", "--outdir", required=True, help="where the result goes")
    p.add_argument("--dry-run", action="store_true", help="show the plan, write nothing")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--hardlink", action="store_true",
                   help="hard-link instead of copying (same filesystem only)")
    g.add_argument("--symlink", action="store_true", help="symlink instead of copying")
    g.add_argument("--move", action="store_true",
                   help="move the kept files out of the source folders")
    p.add_argument("--no-match-names", dest="match_names", action="store_false",
                   help="do not compare file names at all")
    p.add_argument("--trust-names", action="store_true",
                   help="accept a name match even when the fingerprints disagree")
    p.add_argument("--veto-below", type=float, default=0.70,
                   help="fingerprint score under which a name match is rejected "
                        "(default 0.70)")
    p.add_argument("--no-fingerprint", dest="fingerprint", action="store_false",
                   help="skip acoustic fingerprinting (faster, misses re-encodes)")
    p.add_argument("--length", type=int, default=120,
                   help="seconds of audio to fingerprint (default 120)")
    p.add_argument("--similarity", type=float, default=MIN_MATCH,
                   help=f"fingerprint match threshold 0-1 (default {MIN_MATCH})")
    p.add_argument("--duration-slack", type=float, default=8.0,
                   help="allowed length difference in seconds (default 8)")
    p.add_argument("-j", "--jobs", type=int, default=min(8, (os.cpu_count() or 4)),
                   help="parallel workers")
    p.add_argument("--playlist", action="store_true",
                   help="also write merged.m3u8 listing the result")
    args = p.parse_args()

    mode = ("dry-run" if args.dry_run else
            "hardlink" if args.hardlink else
            "symlink" if args.symlink else
            "move" if args.move else "copy")

    if args.fingerprint and not shutil.which("fpcalc"):
        log("fpcalc not found: install chromaprint, or pass --no-fingerprint")
        return 1

    log("scanning folders:")
    tracks = collect(args.folders)
    if not tracks:
        log("no audio files found")
        return 1
    log(f"  {len(tracks)} files in total")

    groups = group_duplicates(tracks, args)
    dupe_groups = [g for g in groups if len(g) > 1]

    log(f"\n{len(groups)} unique songs, {len(tracks) - len(groups)} duplicates dropped")
    if dupe_groups:
        log("\nduplicates:")
        for g in sorted(dupe_groups, key=lambda g: g[0].name.lower()):
            log(f"  {g[0].name}")
            log(f"      keep {short(g[0])}")
            for d in g[1:]:
                log(f"      drop {short(d)}")

    outdir = os.path.abspath(os.path.expanduser(args.outdir))
    if mode != "dry-run":
        os.makedirs(outdir, exist_ok=True)
    log(f"\n{mode} {len(groups)} songs -> {outdir}")

    used, written = set(), []
    for g in sorted(groups, key=lambda g: g[0].name.lower()):
        dest = place(g[0], outdir, mode, used)
        written.append(dest)
    if args.playlist and mode != "dry-run":
        with open(os.path.join(outdir, "merged.m3u8"), "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for d in written:
                f.write(os.path.basename(d) + "\n")
    log("done" if mode != "dry-run" else "dry run: nothing was written")
    return 0


def short(t):
    kind = "lossless" if t.lossless else f"{round(t.bitrate / 1000)}k"
    return (f"{os.path.relpath(t.path, t.root)}  "
            f"[{kind}, {t.size / 1048576:.1f} MB, {t.root}]")


if __name__ == "__main__":
    sys.exit(main())
