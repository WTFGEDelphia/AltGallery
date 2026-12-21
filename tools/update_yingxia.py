#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Detect new Yingxia releases and update its hand-written AltStore source.

Yingxia does not publish its iOS IPA on GitHub, so AltGen cannot track it.
The author's site links versioned downloads, which makes the homepage a
reliable "latest version" signal. This script compares that version with
apps/Yingxia/apps.json and, when a newer release exists, verifies the IPA
(size, bundle identifier, version) before prepending a version entry.

Every failure is non-fatal: the script prints a ::warning:: and exits 0 so
the scheduled update workflow is never blocked by the author's site.
"""

import io
import json
import os
import plistlib
import re
import struct
import sys
import urllib.request
import zlib
from email.utils import parsedate_to_datetime
from pathlib import Path

SITE_URL = "https://yingxia.getmegaportal.com/"
DOWNLOAD_TEMPLATE = (
    "https://download.getmegaportal.com/yingxia/{version}/"
    "Yingxia-{version}-ios.ipa"
)
BUNDLE_ID = "com.jo32.yingxia.ios"
MIN_IPA_SIZE = 100 * 1024 * 1024
APPS_JSON = Path(__file__).resolve().parent.parent / "apps" / "Yingxia" / "apps.json"
USER_AGENT = "AltGallery update_yingxia (+https://github.com/WTFGEDelphia/AltGallery)"


def warn(message: str) -> None:
    print(f"::warning title=update_yingxia::{message}")


def fetch(url: str, method: str = "GET", headers: dict | None = None) -> tuple[dict, bytes]:
    request = urllib.request.Request(
        url, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return dict(response.headers), response.read()


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def latest_site_version() -> str:
    _, body = fetch(SITE_URL)
    versions = re.findall(r"yingxia/(\d+\.\d+\.\d+)/", body.decode("utf-8", "replace"))
    if not versions:
        raise ValueError("no versioned download link found on the homepage")
    return max(versions, key=version_key)


def range_read(url: str, start: int, end: int) -> bytes:
    """Read bytes [start, end] inclusive via an HTTP Range request."""
    _, body = fetch(url, headers={"Range": f"bytes={start}-{end}"})
    if len(body) != end - start + 1:
        raise ValueError(f"range request returned {len(body)} bytes, expected {end - start + 1}")
    return body


def read_ipa_plist(url: str, total_size: int) -> dict:
    """Extract Payload/*.app/Info.plist using only Range requests.

    Parses the ZIP end-of-central-directory and central directory by hand so
    the 255 MB IPA never has to be downloaded in full.
    """
    tail_size = min(total_size, 65557)  # EOCD record plus max comment length
    tail = range_read(url, total_size - tail_size, total_size - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise ValueError("end of central directory not found")
    cd_size, cd_offset = struct.unpack_from("<II", tail, eocd + 12)
    if cd_offset + cd_size > total_size:
        raise ValueError("central directory points outside the file")
    central = range_read(url, cd_offset, cd_offset + cd_size - 1)

    entry = None
    pos = 0
    while pos + 46 <= len(central) and central[pos : pos + 4] == b"PK\x01\x02":
        method, comp_size = struct.unpack_from("<HI", central, pos + 10)[0], struct.unpack_from(
            "<I", central, pos + 20
        )[0]
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", central, pos + 28)
        local_offset = struct.unpack_from("<I", central, pos + 42)[0]
        name = central[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
        if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name):
            entry = (method, comp_size, local_offset)
            break
        pos += 46 + name_len + extra_len + comment_len
    if entry is None:
        raise ValueError("Info.plist not found in central directory")

    method, comp_size, local_offset = entry
    header = range_read(url, local_offset, local_offset + 29)
    if header[:4] != b"PK\x03\x04":
        raise ValueError("local file header signature mismatch")
    name_len, extra_len = struct.unpack_from("<HH", header, 26)
    data_start = local_offset + 30 + name_len + extra_len
    compressed = range_read(url, data_start, data_start + comp_size - 1)
    if method == 0:
        raw = compressed
    elif method == 8:
        raw = zlib.decompress(compressed, -zlib.MAX_WBITS)
    else:
        raise ValueError(f"unsupported ZIP compression method {method}")
    return plistlib.loads(raw)


def main() -> int:
    try:
        source = json.loads(APPS_JSON.read_text(encoding="utf-8"))
        app = source["apps"][0]
        current = app["versions"][0]["version"]

        latest = latest_site_version()
        if version_key(latest) <= version_key(current):
            print(f"Yingxia {current} is already the latest (site shows {latest}).")
            return 0

        url = DOWNLOAD_TEMPLATE.format(version=latest)
        headers, _ = fetch(url, method="HEAD")
        size = int(headers["Content-Length"])
        if size < MIN_IPA_SIZE:
            raise ValueError(f"IPA size {size} is below the {MIN_IPA_SIZE} sanity floor")
        modified = parsedate_to_datetime(headers["Last-Modified"])
        date = modified.strftime("%Y-%m-%dT%H:%M:%SZ")

        plist = read_ipa_plist(url, size)
        if plist.get("CFBundleIdentifier") != BUNDLE_ID:
            raise ValueError(f"bundle identifier mismatch: {plist.get('CFBundleIdentifier')}")
        if plist.get("CFBundleShortVersionString") != latest:
            raise ValueError(
                f"plist version {plist.get('CFBundleShortVersionString')} != site version {latest}"
            )

        entry = {
            "version": latest,
            "buildVersion": str(plist["CFBundleVersion"]),
            "date": date,
            "localizedDescription": f"映匣 Yingxia {latest} 更新。",
            "downloadURL": url,
            "size": size,
            "minOSVersion": str(plist["MinimumOSVersion"]),
        }
        app["versions"] = [entry, *app["versions"]]
        news = {
            "title": f"映匣 Yingxia {latest} · {date[:10]}",
            "identifier": f"yingxia-{latest}",
            "caption": f"映匣 Yingxia {latest} 已发布，点击查看官网。",
            "date": date,
            "tintColor": app.get("tintColor", "#000000"),
            "imageURL": app["versions"][0].get("imageURL")
            or source["news"][0]["imageURL"],
            "url": SITE_URL,
            "appID": BUNDLE_ID,
            "notify": True,
        }
        source["news"] = [news, *source.get("news", [])]

        tmp = APPS_JSON.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, APPS_JSON)
        print(f"Yingxia updated {current} -> {latest} (size {size}, date {date}).")
        return 0
    except Exception as error:  # noqa: BLE001 - never block the pipeline
        warn(f"Yingxia update check failed, keeping existing source: {error}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
