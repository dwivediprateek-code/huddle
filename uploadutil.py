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
