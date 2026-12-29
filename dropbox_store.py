"""Minimal Dropbox API client for the hosted app: download the data folder and
write records back. Uses a long-lived refresh token (see dropbox_login.py).

Every upload names the revision it replaces, so Dropbox refuses it if the file
has changed since it was loaded (Conflict) and newer work is never overwritten.
"""
from __future__ import annotations
import json
import tempfile
from pathlib import Path
import requests

API = "https://api.dropboxapi.com"
CONTENT = "https://content.dropboxapi.com"
COLLECTION_PREFIX = "fecal_hormone_collection_"
TIMEOUT = 60


class DropboxError(Exception):
    pass


class Conflict(DropboxError):
    """The file in Dropbox is newer than the copy that was loaded."""


def _check(r):
    if r.ok:
        return r
    try:
        body = r.json()
        summary = body.get("error_summary") or body.get("error_description") or str(body)
    except ValueError:
        summary = r.text[:200]
    if r.status_code == 409 and summary.startswith("path/conflict"):
        raise Conflict(summary)
    raise DropboxError(f"Dropbox said {r.status_code}: {summary}")


class Client:
    def __init__(self, app_key, app_secret, refresh_token, folder):
        r = _check(requests.post(f"{API}/oauth2/token", timeout=TIMEOUT, data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": app_key, "client_secret": app_secret}))
        self._auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
        self.folder = "/" + folder.strip("/")

    def _rpc(self, endpoint, args):
        return _check(requests.post(f"{API}/2/{endpoint}", headers=self._auth, json=args,
                                    timeout=TIMEOUT)).json()

    def list_files(self) -> list[str]:
        """Paths of every file, relative to the data folder."""
        page = self._rpc("files/list_folder", {"path": self.folder, "recursive": True})
        entries = page["entries"]
        while page["has_more"]:
            page = self._rpc("files/list_folder/continue", {"cursor": page["cursor"]})
            entries += page["entries"]
        # path_display may differ in case from the configured folder; same length
        return [e["path_display"][len(self.folder) + 1:] for e in entries
                if e[".tag"] == "file"]

    def download(self, rel: str) -> tuple[bytes, str]:
        """(content, revision)."""
        r = _check(requests.post(f"{CONTENT}/2/files/download", timeout=TIMEOUT, headers={
            **self._auth, "Dropbox-API-Arg": json.dumps({"path": f"{self.folder}/{rel}"})}))
        return r.content, json.loads(r.headers["Dropbox-API-Result"])["rev"]

    def upload(self, rel: str, data: bytes, rev: str | None):
        """Replace revision `rev`, or create the file if rev is None."""
        arg = {"path": f"{self.folder}/{rel}", "autorename": False, "mute": True,
               "strict_conflict": True,
               "mode": {".tag": "update", "update": rev} if rev else "add"}
        _check(requests.post(f"{CONTENT}/2/files/upload", data=data, timeout=TIMEOUT, headers={
            **self._auth, "Dropbox-API-Arg": json.dumps(arg),
            "Content-Type": "application/octet-stream"}))


def fetch(client: Client, tables) -> tuple[str, dict]:
    """Download what the app reads (record tables + newest collection file) to a
    new temporary folder. Returns (folder, {records/<table>.csv: revision})."""
    files = client.list_files()
    wanted = [f for f in files if f in {f"records/{t}.csv" for t in tables}]
    coll = [f for f in files if f.startswith(COLLECTION_PREFIX)
            and f.lower().endswith((".csv", ".xlsx"))]
    if coll:
        newest = max(f.split("/")[0] for f in coll)
        wanted += [f for f in coll if f.split("/")[0] == newest]
    out, revs = Path(tempfile.mkdtemp(prefix="myassays_")), {}
    for rel in wanted:
        data, rev = client.download(rel)
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if rel.startswith("records/"):
            revs[rel] = rev
    return str(out), revs


def push(client: Client, before: Path, after: Path, revs: dict):
    """Upload the records in `after` that differ from `before`."""
    for f in sorted((after / "records").glob("*.csv")):
        rel, data = f"records/{f.name}", f.read_bytes()
        old = before / rel
        if not old.exists() or old.read_bytes() != data:
            client.upload(rel, data, revs.get(rel))
