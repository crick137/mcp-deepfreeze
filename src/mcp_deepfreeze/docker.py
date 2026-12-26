"""Pin container images to a content digest.

`docker run image:tag` pulls whatever the tag points at today. Docker
enforces a digest when the reference carries one (`image:tag@sha256:...`),
so freezing an image only needs the digest the tag points at now. It is read
from the registry's v2 API with an anonymous token, or from the docker CLI
when the registry needs a login.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

from .launch import split_image
from .util import FreezeError, run, which

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])


def _registry_host(registry: str) -> str:
    return "registry-1.docker.io" if registry in ("docker.io", "index.docker.io") else registry


def _bearer_token(challenge: str, repo: str) -> Optional[str]:
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.pop("realm", None)
    if not realm or not challenge.lower().startswith("bearer"):
        return None
    params.setdefault("scope", f"repository:{repo}:pull")
    url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(params)
    with urllib.request.urlopen(urllib.request.Request(url), timeout=20) as r:
        data = json.loads(r.read().decode())
    return data.get("token") or data.get("access_token")


def _http_digest(registry: str, repo: str, ref: str) -> str:
    url = f"https://{_registry_host(registry)}/v2/{repo}/manifests/{ref}"
    headers = {"Accept": ACCEPT, "User-Agent": "mcp-deepfreeze"}
    for attempt in range(2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                digest = r.headers.get("Docker-Content-Digest")
                body = r.read()
                return digest or "sha256:" + hashlib.sha256(body).hexdigest()
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                token = _bearer_token(e.headers.get("WWW-Authenticate", ""), repo)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    continue
            if e.code == 404:
                raise FreezeError(f"The registry has no image {repo}:{ref}") from None
            raise FreezeError(f"The registry refused {repo}:{ref} (HTTP {e.code})") from None
    raise FreezeError(f"The registry wants a login for {repo}")


def _cli_digest(image: str) -> str:
    exe = "docker" if which("docker") else "podman"
    proc = run([exe, "buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}"]
               if exe == "docker" else [exe, "manifest", "inspect", image],
               what="read the image digest")
    m = re.search(r'"digest"\s*:\s*"(sha256:[0-9a-f]{64})"', proc.stdout)
    if not m:
        raise FreezeError(f"Couldn't read a digest for {image}")
    return m.group(1)


def resolve(image: str) -> Tuple[str, str]:
    """Return (pinned reference, digest) for an image reference."""
    registry, repo, tag, digest = split_image(image)
    if digest:
        return image, digest
    try:
        digest = _http_digest(registry, repo, tag)
    except (FreezeError, urllib.error.URLError, OSError) as first:
        if which("docker") or which("podman"):
            digest = _cli_digest(image)
        else:
            raise FreezeError(f"Couldn't read the digest of {image}: {first}") from None
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest or ""):
        raise FreezeError(f"Got an unexpected digest for {image}: {digest}")
    return f"{image}@{digest}", digest


def unpin(image: str) -> str:
    return image.split("@", 1)[0]
