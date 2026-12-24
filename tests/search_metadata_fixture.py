"""Verify embedded tags through the integration container's public HTTP API."""

import io
import json
import struct
import sys
import time
import urllib.request
import zipfile
import zlib

BUCKET = "public-bucket"
PREFIX = "embedded/"
WRITE_HEADERS = {"Authorization": "Bearer pub-key", "Content-Type": "application/octet-stream"}
EXTRACTION_DEADLINE = 20
POLL_INTERVAL = 0.2


def mp3(title):
    text = b"\x00" + title.encode()
    tag = b"TIT2" + struct.pack(">I", len(text)) + b"\x00\x00" + text
    header = b"ID3\x03\x00\x00\x00\x00\x00" + bytes([len(tag)])
    frame = b"\xff\xfb\x90\x64" + bytes(413)
    return header + tag + frame * 3


def wav(title):
    description = title.encode().ljust(256, b"\x00")
    bext = description + bytes(602 - len(description))
    fmt = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    chunks = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
    chunks += b"bext" + struct.pack("<I", len(bext)) + bext
    chunks += b"data" + struct.pack("<I", 32) + bytes(32)
    return b"RIFF" + struct.pack("<I", len(chunks)) + chunks


def png(title):
    def chunk(name, body):
        return (
            struct.pack(">I", len(body)) + name + body + struct.pack(">I", zlib.crc32(name + body))
        )

    description = b"Photographic sprocket\x00"
    ifd_offset = 8
    description_offset = 26
    exif = b"II" + struct.pack("<HI", 42, ifd_offset)
    exif += struct.pack("<HHHIII", 1, 0x010E, 2, len(description), description_offset, 0)
    exif += description
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)),
            chunk(b"tEXt", b"Title\x00" + title.encode()),
            chunk(b"eXIf", exif),
            chunk(b"IDAT", zlib.compress(bytes(4))),
            chunk(b"IEND", b""),
        )
    )


def docx(title):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as doc:
        doc.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>',
        )
        doc.writestr("word/document.xml", "<document/>")
        doc.writestr(
            "docProps/core.xml",
            "<cp:coreProperties "
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{title}</dc:title></cp:coreProperties>",
        )
    return result.getvalue()


def pdf(title):
    objects = (
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 0 /Kids [] >>",
        f"<< /Title ({title}) >>",
    )
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n{body}\nendobj\n".encode())
    xref = len(output)
    output.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size 4 /Root 1 0 R /Info 3 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(output)


def make_request(method, path, *, headers=None, body=None):
    request = urllib.request.Request(
        f"{sys.argv[1]}/{path}", data=body, headers=headers or {}, method=method
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read()


def search(options):
    return json.loads(
        make_request(
            "POST",
            f"search/{BUCKET}",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"prefix": PREFIX, **options}).encode(),
        )
    )["objects"]


def wait_for_search(title):
    deadline = time.monotonic() + EXTRACTION_DEADLINE
    while time.monotonic() < deadline:
        matches = search({"query": title})
        if matches:
            return matches
        time.sleep(POLL_INTERVAL)
    raise AssertionError(f"Missing embedded metadata for {title}: {search({})!r}")


def run():
    cases = (
        ("track.mp3", "Orchestratable", mp3),
        ("impact.wav", "Resonance", wav),
        ("thumbnail.png", "Lenticular", png),
        ("memo.docx", "Tessellation", docx),
        ("brief.pdf", "Polychrome", pdf),
    )
    try:
        for key, title, fixture in cases:
            make_request(
                "PUT", f"{BUCKET}/{PREFIX}{key}", headers=WRITE_HEADERS, body=fixture(title)
            )
        for key, title, _ in cases:
            [result] = wait_for_search(title)
            assert result["key"] == f"{PREFIX}{key}", result
            tags = result["embedded_metadata"]
            matching_tags = [name for name, value in tags.items() if value == title]
            assert matching_tags, (title, tags)
            assert not any(name.startswith("System:") for name in tags)
            [filtered] = search({"embedded_metadata_filters": {matching_tags[0]: title}})
            assert filtered["key"] == result["key"]

        [image] = wait_for_search("photographic sprocket")
        assert image["embedded_metadata"]["IFD0:ImageDescription"] == "Photographic sprocket"
        assert image["file_properties"] == {"width_px": 1, "height_px": 1}
        [sound] = search({"min_duration_seconds": 0.002, "max_duration_seconds": 0.002})
        assert sound["key"] == f"{PREFIX}impact.wav"
        assert sound["file_properties"] == {
            "duration_seconds": 0.002,
            "sample_rate_hz": 8000,
            "channels": 1,
            "bits_per_sample": 16,
        }
        [track] = search({"extension": "mp3", "min_duration_seconds": 0.01})
        assert track["file_properties"]["sample_rate_hz"] == 44100
        assert search({"extension": "png", "max_duration_seconds": 10}) == []
        make_request(
            "PUT", f"{BUCKET}/{PREFIX}track.mp3", headers=WRITE_HEADERS, body=b"replacement data"
        )
        assert search({"query": "Orchestratable"}) == []
        assert len(search({"extension": "mp3"})) == 1
        assert search({"extension": "mp3", "min_duration_seconds": 0}) == []
    finally:
        for key, _, _ in cases:
            make_request("DELETE", f"{BUCKET}/{PREFIX}{key}", headers=WRITE_HEADERS)


if __name__ == "__main__":
    run()
