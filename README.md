# songmerge

Merges several music folders into one, keeping **each song only once**.

    ./songmerge.py ~/playlist1 ~/playlist2 ~/playlist3 -o ~/Music/All --dry-run
    ./songmerge.py ~/playlist1 ~/playlist2 ~/playlist3 -o ~/Music/All

Start with `--dry-run`: it prints every duplicate group and what it would keep,
without writing anything.

## How a duplicate is recognised

Four passes:

1. **File name** — normalised first: the extension, a leading track number (`02 - `,
   `03.`), case, accents, punctuation, `(Official Audio)`, `[Lyrics]`, `feat. …` and
   similar are all ignored, so `pl1/02 - B song.mp3` and `pl2/B song.mp3` both reduce
   to `b song`. A pair whose lengths differ by more than `--duration-slack` is not
   matched even if the names agree.
2. **Identical bytes** — files of equal size are sha256'd. Catches plain copies.
3. **Same recording** — Chromaprint acoustic fingerprints (`fpcalc`), compared bit by
   bit with a small alignment window. This catches the same song as a 320 kbps MP3 in
   one folder and as FLAC in another, or an Opus re-encode — cases no filename or hash
   comparison can see.
4. **Same artist + title** — tag fallback for files `fpcalc` cannot read.

### The veto

Names lie in both directions, so pass 3 also checks pass 1's work: if a name match's two
files both have fingerprints and those score below `--veto-below` (0.70), the name match
is **rejected** and they stay separate songs. That is what stops two unrelated
`track01.mp3` from merging, and it keeps a live take from swallowing the studio cut.

    --trust-names        accept name matches even when the audio disagrees
    --no-match-names     ignore file names entirely, audio and tags only

`--trust-names` is the risky one: on the test set it merges two genuinely different
`track01.mp3` files and silently loses one of them.

Only tracks of similar length are compared (`--duration-slack`, default 8 s), so a
3-minute edit and a 7-minute extended mix stay separate songs.

## Which copy is kept

Lossless beats lossy, then higher bitrate, then larger file, then the folder listed
**earlier on the command line**. So put your most trusted folder first.

## Options

    --dry-run            show the plan, write nothing
    --no-match-names     ignore file names entirely
    --trust-names        accept a name match even if the audio disagrees
    --veto-below 0-1     score under which a name match is rejected (default 0.70)
    --hardlink           hard-link instead of copying: no extra disk space
    --symlink            symlink instead of copying
    --move               move the kept files out of the source folders
    --playlist           also write merged.m3u8
    --no-fingerprint     skip pass 2: fast, but misses re-encodes
    --length N           seconds of audio to fingerprint (default 120)
    --similarity 0-1     fingerprint match threshold (default 0.88)
    --duration-slack N   allowed length difference in seconds (default 8)
    -j N                 parallel workers

Without `--move`, the source folders are never modified. Output files are named
`Artist - Title.ext` from the tags, falling back to the original filename, with
`(2)`, `(3)` … on name collisions.

## Requires

Python 3.10+, `mutagen`, and `fpcalc` from chromaprint (`pacman -S chromaprint
python-mutagen`). Without fpcalc, run with `--no-fingerprint`.

## Accuracy notes

* The fingerprint threshold is deliberately strict. If two near-identical versions of
  a track survive as separate entries, lower `--similarity` a little (0.80–0.85) and
  re-run with `--dry-run`.
* The tag fallback trusts the tags: two different songs tagged with the same artist and
  title would be merged. It only applies to files that could not be fingerprinted.
* A name match on files that cannot be fingerprinted cannot be vetoed either — there is
  no audio evidence to check it against. `--dry-run` is where you catch those.
* Live versions, remixes and remasters are different recordings and are kept apart,
  which is usually what you want.
