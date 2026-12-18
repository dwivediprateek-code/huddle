"""Multipart parser for the recording upload form. Stdlib only."""
import re

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB


def parse_file_upload(body, content_type):
    """Return (filename, file_bytes) for the form part named file.

    Raises ValueError when the body is not a single file upload.
    """
    if not body:
        raise ValueError("empty upload")
    if len(body) > MAX_UPLOAD_BYTES + 256 * 1024:
        raise ValueError("file is larger than 1 GB")
    match = re.search(r"""boundary=(?:"([^"]+)"|([^;\s]+))""", content_type or "", re.I)
    if not match:
        raise ValueError("upload is missing its boundary")
    boundary = (match.group(1) or match.group(2)).encode("utf-8", "replace")
    delimiter = b"--" + boundary
    for raw in body.split(delimiter):
        if not raw or raw in (b"--", b"--\r\n") or raw.startswith(b"--"):
            continue
        if raw.startswith(b"\r\n"):
            raw = raw[2:]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        header_blob, sep, data = raw.partition(b"\r\n\r\n")
        if not sep:
            continue
        header = header_blob.decode("utf-8", "replace")
        disposition = ""
        for line in header.split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disposition = line
                break
        if not disposition or not re.search(r"""name=["']file["']""", disposition, re.I):
            continue
        found = re.search(r"""filename=["']([^"']*)["']""", disposition, re.I)
        filename = (found.group(1) if found else "").strip()
        if not filename:
            raise ValueError("choose a recording to upload")
        return filename, data
    raise ValueError("no recording was attached")


CHUNK = 1024 * 1024


def save_file_upload(rfile, length, content_type, dest_dir):
    """Stream a multipart upload to disk and return (filename, temp_path).

    Memory stays at about one chunk: the body is spooled to a temp file in
    dest_dir, the file part is located with mmap, and its bytes are copied
    out in chunks. The caller renames or removes temp_path.
    Raises ValueError for the same cases as parse_file_upload.
    """
    import mmap
    import os
    import tempfile
    if length <= 0:
        raise ValueError("empty upload")
    if length > MAX_UPLOAD_BYTES + 256 * 1024:
        raise ValueError("file is larger than 1 GB")
    match = re.search(r"""boundary=(?:"([^"]+)"|([^;\s]+))""", content_type or "", re.I)
    if not match:
        raise ValueError("upload is missing its boundary")
    delimiter = b"--" + (match.group(1) or match.group(2)).encode("utf-8", "replace")
    os.makedirs(dest_dir, exist_ok=True)
    spool_fd, spool = tempfile.mkstemp(prefix=".upload-", dir=dest_dir)
    out_fd, out = tempfile.mkstemp(prefix=".recording-", dir=dest_dir)
    try:
        with os.fdopen(spool_fd, "w+b") as f:
            left = length
            while left:
                chunk = rfile.read(min(CHUNK, left))
                if not chunk:
                    raise ValueError("the upload was cut off")
                f.write(chunk)
                left -= len(chunk)
            f.flush()
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as body:
                pos = body.find(delimiter)
                while pos != -1:
                    start = pos + len(delimiter)
                    if body[start:start + 2] == b"--":
                        break
                    nxt = body.find(b"\r\n" + delimiter, start)
                    end = nxt if nxt != -1 else len(body)
                    head_end = body.find(b"\r\n\r\n", start, min(end, start + 16384))
                    if head_end != -1:
                        header = body[start:head_end].decode("utf-8", "replace")
                        disp = next((ln for ln in header.split("\r\n")
                                     if ln.lower().startswith("content-disposition:")), "")
                        if disp and re.search(r"""name=["']file["']""", disp, re.I):
                            found = re.search(r"""filename=["']([^"']*)["']""", disp, re.I)
                            filename = (found.group(1) if found else "").strip()
                            if not filename:
                                raise ValueError("choose a recording to upload")
                            with os.fdopen(out_fd, "wb") as o:
                                out_fd = None
                                for i in range(head_end + 4, end, CHUNK):
                                    o.write(body[i:min(i + CHUNK, end)])
                            return filename, out
                    if nxt == -1:
                        break
                    pos = nxt + 2
        raise ValueError("no recording was attached")
    except BaseException:
        if out_fd is not None:
            os.close(out_fd)
        if os.path.exists(out):
            os.remove(out)
        raise
    finally:
        if os.path.exists(spool):
            os.remove(spool)
