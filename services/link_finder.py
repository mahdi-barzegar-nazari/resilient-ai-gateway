"""Which links of a page are worth offering as downloads for ``/get``.

From a page's own links: those that end like a file or are marked for download, then those that speak of downloading (they
lead to another page, which is looked at in the same way). A GitHub repository or release page is asked through GitHub's
public API instead, because that page fills in its file list with JavaScript. Nothing here runs a page's scripts.
"""
import os
import re
from collections import namedtuple
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit

from services import fetch_service

Link = namedtuple("Link", "url name size is_file", defaults=(None, True))

MAX_LINKS = 20
# the order of a list: what is most likely wanted first, pictures (often just decoration) last
KINDS = (
    "apk apks apkm xapk exe msi dmg pkg deb rpm appimage ipa jar whl iso img".split(),
    "zip rar 7z tar gz tgz xz bz2 zst".split(),
    "pdf epub mobi doc docx xls xlsx ppt pptx csv".split(),
    "mp3 m4a ogg opus wav flac mp4 mkv webm mov avi".split(),
)
PICTURES = "jpg jpeg png gif webp svg".split()
RANK = {ending: rank for rank, endings in enumerate(KINDS) for ending in endings}
MARKED, PAGE, PICTURE = len(KINDS), len(KINDS) + 1, len(KINDS) + 2
RANK.update(dict.fromkeys(PICTURES, PICTURE))
SPEAKS_OF_DOWNLOAD = re.compile("download|دانلود|بارگیری", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _rank(name):
    return RANK.get(os.path.splitext(name)[1][1:].lower())


def from_page(anchors, base):
    """The offered links of a page, best first. Addresses are checked again when one is fetched."""
    found, seen = [], {urldefrag(base)[0]}
    for href, label, marked in anchors:
        try:
            url = urldefrag(urljoin(base, href.strip()))[0]
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.netloc or url in seen:
            continue
        name = unquote(parts.path.rstrip("/").split("/")[-1])
        rank = _rank(name)
        if rank is None and marked:
            rank = MARKED
        if rank is None and (SPEAKS_OF_DOWNLOAD.search(label) or SPEAKS_OF_DOWNLOAD.search(parts.path)):
            rank = PAGE
        if rank is None:
            continue
        seen.add(url)
        shown = " ".join(((label or name) if rank == PAGE else (name or label)).split()) or parts.netloc
        found.append((rank, Link(url, shown, None, rank != PAGE)))
    return [link for _, link in sorted(found, key=lambda pair: pair[0])]


def github(url):
    """The files of a GitHub release for a repository or release address; ``[]`` for anything else, or when the API fails."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return []
    path = [piece for piece in parts.path.split("/") if piece]
    if parts.hostname not in ("github.com", "www.github.com") or len(path) < 2:
        return []
    owner, repo, rest = path[0], path[1].removesuffix(".git"), path[2:]
    if not (_NAME.fullmatch(owner) and _NAME.fullmatch(repo)):
        return []
    if rest in ([], ["releases"], ["releases", "latest"]):
        which = "latest"
    elif len(rest) > 2 and rest[:2] == ["releases", "tag"]:
        which = "tags/" + quote(unquote("/".join(rest[2:])), safe="")
    else:
        return []
    api = f"https://api.github.com/repos/{owner}/{repo}"
    try:
        release = fetch_service.fetch_json(f"{api}/releases/{which}")
    except fetch_service.FetchError as e:
        # a repository without any release still has its source
        return [Link(f"{api}/zipball", f"{repo}-source.zip")] if e.status == 404 and not rest else []
    if not isinstance(release, dict):
        return []
    links = []
    for asset in release.get("assets") or []:
        address, name = asset.get("browser_download_url"), asset.get("name")
        if isinstance(address, str) and isinstance(name, str):
            size = asset.get("size")
            links.append(Link(address, name, size if isinstance(size, int) else None))
    links.sort(key=lambda link: RANK.get(os.path.splitext(link.name)[1][1:].lower(), MARKED))
    if isinstance(release.get("zipball_url"), str):
        links.append(Link(release["zipball_url"], f"{repo}-{release.get('tag_name', 'source')}-source.zip"))
    return links
