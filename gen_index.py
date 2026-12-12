#!/usr/bin/env python3
"""Generate an opkg Packages index from a directory of .ipk files.

Usage: python3 gen_index.py <pkg_dir> <out_dir>
Reads every *.ipk in pkg_dir, extracts the control metadata from the
ar-archive's control.tar.gz, and writes <out_dir>/Packages and Packages.gz.

Why not ipkg-make-index.sh: it depends on bash + sha256sum and was observed
to truncate the index in our VM environment. This pure-python version avoids
that and produces a deterministic, complete index.
"""
import sys, os, io, gzip, tarfile, hashlib, re

FIELD_ORDER = [
    "Package", "Version", "Depends", "Provides", "Source", "Section",
    "Category", "Architecture", "Maintainer", "Description", "License",
    "Priority", "ABIVersion", "Recommends", "Suggests", "Conflicts",
    "Filename", "Size", "SHA256sum", "MD5sum",
]


def read_ar_members(path):
    """Yield (name, bytes) for each member of an ar archive (.ipk)."""
    with open(path, "rb") as f:
        magic = f.read(8)
        if magic != b"!<arch>\n":
            raise ValueError("not an ar archive: %s" % path)
        while True:
            header = f.read(60)
            if not header:
                break
            if len(header) < 60:
                raise ValueError("truncated ar header: %s" % path)
            if header[58:60] != b"`\n":
                raise ValueError("bad ar header magic: %s" % path)
            name = header[0:16].decode("ascii", "replace").strip().rstrip("/").strip()
            size = int(header[48:58].decode("ascii").strip())
            data = f.read(size)
            if size % 2 == 1:
                f.read(1)
            yield name, data


def iter_ipk_members(path):
    """Yield (name, bytes) for each member of an ipk.

    Supports both layouts:
    - classic: outer ar archive ("!<arch>\\n") with control.tar.gz inside
    - openwrt >= 24.x snapshot: outer tar archive (optionally compressed)
      with control.tar.gz inside
    """
    with open(path, "rb") as f:
        magic = f.read(8)
    if magic == b"!<arch>\n":
        yield from read_ar_members(path)
        return
    try:
        tf = tarfile.open(path, mode="r:*")
    except Exception:
        raise ValueError("not an ar or tar archive: %s" % path)
    with tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            fh = tf.extractfile(m)
            if fh is None:
                continue
            yield m.name, fh.read()


def extract_control_text(member_bytes):
    """control.tar.(gz|xz|bz2|) member bytes -> control file text, or None."""
    try:
        tf = tarfile.open(fileobj=io.BytesIO(member_bytes), mode="r:*")
    except Exception:
        return None
    with tf:
        for m in tf.getmembers():
            if os.path.basename(m.name) == "control":
                fh = tf.extractfile(m)
                if fh is None:
                    return None
                return fh.read().decode("utf-8", "replace")
    return None


def parse_control(ipk_path):
    """Return the control dict from an ipk, or None if unreadable."""
    try:
        members = list(iter_ipk_members(ipk_path))
    except Exception as exc:
        print("WARN unreadable ipk %s: %s" % (ipk_path, exc), file=sys.stderr)
        return None
    for name, data in members:
        # opkg 2.0 layout packs members as "./control.tar.gz" (leading ./
        # from tar -c .); normalize before matching.
        norm = name[2:] if name.startswith("./") else name
        base = os.path.basename(norm)
        if base == "control":
            raw = data.decode("utf-8", "replace")
        elif norm.startswith("control.tar"):
            raw = extract_control_text(data)
            if raw is None:
                continue
        else:
            continue
        ctrl = {}
        for line in raw.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip() and v.strip():
                    ctrl[k.strip()] = v.strip()
        if ctrl:
            return ctrl
    return None


def version_key(v):
    """Orderable key for opkg-ish version strings ("1.2.3-r4", dates, etc.).

    Tokens split on non-alphanumeric chars; numeric tokens compare as ints,
    non-numeric as strings. Mixed-type positions are decided by the type tag,
    so the comparison never raises.
    """
    return tuple(
        (1, int(t)) if t.isdigit() else (0, t)
        for t in re.split(r"[^0-9A-Za-z]+", v or "")
    )


def dedupe(entries):
    """Keep only the newest ipk per Package name (higher Version wins).

    Over time the release accumulates several ipk files of the same package
    (daily -r bumps); an index listing all of them confuses opkg.
    """
    best = {}
    dropped = []
    for ctrl in entries:
        name = ctrl.get("Package", "")
        cur = best.get(name)
        if cur is None:
            best[name] = ctrl
            continue
        old_v = cur.get("Version", "")
        new_v = ctrl.get("Version", "")
        if version_key(new_v) > version_key(old_v):
            dropped.append(cur.get("Filename", name))
            best[name] = ctrl
        else:
            dropped.append(ctrl.get("Filename", name))
    kept = sorted(best.values(), key=lambda c: c.get("Package", ""))
    return kept, dropped


def main():
    if len(sys.argv) != 3:
        print("usage: gen_index.py <pkg_dir> <out_dir>", file=sys.stderr)
        sys.exit(2)
    pkg_dir, out_dir = sys.argv[1], sys.argv[2]
    if not os.path.isdir(pkg_dir):
        print("pkg_dir not found: %s" % pkg_dir, file=sys.stderr)
        sys.exit(2)
    os.makedirs(out_dir, exist_ok=True)

    entries = []
    skipped = []
    for fn in sorted(os.listdir(pkg_dir)):
        if not fn.endswith(".ipk"):
            continue
        full = os.path.join(pkg_dir, fn)
        if not os.path.isfile(full):
            continue
        ctrl = parse_control(full)
        if not ctrl or "Package" not in ctrl:
            skipped.append(fn)
            continue
        st = os.stat(full)
        with open(full, "rb") as f:
            blob = f.read()
        ctrl["Filename"] = fn
        ctrl["Size"] = str(st.st_size)
        ctrl["SHA256sum"] = hashlib.sha256(blob).hexdigest()
        ctrl["MD5sum"] = hashlib.md5(blob).hexdigest()
        entries.append(ctrl)

    entries, dropped = dedupe(entries)
    if dropped:
        print("dedupe: dropped %d stale ipk from index: %s" % (len(dropped), ", ".join(dropped[:10])))
        # Filenames of superseded versions; the release-prune step consumes
        # this list to delete the stale assets (release caps at 1000 files).
        with open(os.path.join(out_dir, "superseded.txt"), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(dropped) + "\n")

    blocks = []
    for ctrl in entries:
        lines = []
        for key in FIELD_ORDER:
            if key in ctrl:
                val = ctrl[key]
                if key == "Description":
                    lines.append("Description: %s" % val)
                else:
                    lines.append("%s: %s" % (key, val))
        for key in sorted(ctrl):
            if key not in FIELD_ORDER and key not in ("Description",):
                lines.append("%s: %s" % (key, ctrl[key]))
        blocks.append("\n".join(lines) + "\n")

    content = "\n".join(blocks)
    pkg_path = os.path.join(out_dir, "Packages")
    gz_path = os.path.join(out_dir, "Packages.gz")
    with open(pkg_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    with gzip.open(gz_path, "wb") as f:
        f.write(content.encode("utf-8"))

    print("indexed %d packages -> %s (%d bytes)" % (len(entries), pkg_path, len(content)))
    print("wrote %s" % gz_path)
    if skipped:
        # A few broken third-party ipk must not kill the whole feed; the
        # packages are simply absent from the index (opkg ignores them).
        print("WARN skipped %d unreadable ipk: %s" % (len(skipped), ", ".join(skipped[:10])))
    if not entries:
        print("ERROR: no package indexed, refusing to publish an empty feed", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
