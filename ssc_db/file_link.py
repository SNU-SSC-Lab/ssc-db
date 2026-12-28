"""The signed address of a file of the records (SPEC-0004). The site makes the same one, and nginx checks it
(deploy/nginx-ssc-db.conf)."""
import base64
import hashlib
from urllib.parse import quote


def signed_path(key: str, sha256: str, *, name: str, media_type: str, expires: int) -> str:
    """The path and the query of the address. Until expires, in seconds since 1970, a browser gets the file with it."""
    path, name = f"/files/{sha256}", quote(name, safe="")
    # nginx knows only MD5. With the key at both ends nobody can prepare a text or add to a signed one.
    digest = hashlib.md5(f"{key} {expires} {path} {media_type} {name} {key}".encode(), usedforsecurity=False).digest()
    signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"{path}?name={name}&type={media_type}&expires={expires}&signature={signature}"
