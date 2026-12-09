#!/usr/bin/env python3
"""Generate an opkg Packages index from a directory of .ipk files.

Usage: python3 gen_index.py <pkg_dir> <out_dir>
Reads every *.ipk in pkg_dir, extracts the control metadata from the
ar-archive's control.tar.gz, and writes <out_dir>/Packages and Packages.gz.

Why not ipkg-make-index.sh: it depends on bash + sha256sum and was observed
to truncate the index in our VM environment. This pure-python version avoids
that and produces a deterministic, complete index.
"""
import sys, os, io, gzip, tarfile, hashlib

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


def parse_control(ipk_path):
    """Return the control dict from an ipk, or None if unreadable."""
    for name, data in read_ar_members(ipk_path):
        if not name.startswith("control.tar"):
            continue
        # control.tar.gz / control.tar.xz / control.tar.zst -> try gzip/xz first
        mode = "r:*"
        try:
            tf = tarfile.open(fileobj=io.BytesIO(data), mode=mode)
        except Exception:
            return None
        with tf:
            member = None
            for m in tf.getmembers():
                base = os.path.basename(m.name)
                if base == "control":
                    member = m
                    break
            if member is None:
                return None
            fh = tf.extractfile(member)
            if fh is None:
                return None
            raw = fh.read().decode("utf-8", "replace")
        ctrl = {}
        for line in raw.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip() and v.strip():
                    ctrl[k.strip()] = v.strip()
        return ctrl
    return None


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
        print("WARN skipped %d unreadable ipk: %s" % (len(skipped), ", ".join(skipped[:10])))
        sys.exit(3)


if __name__ == "__main__":
    main()
