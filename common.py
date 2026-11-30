"""Settings shared by every page: where the data folder is, and loaders.

Two modes:
  local   data_dir (secrets.toml) or MYASSAYS_DATA_DIR is set: read and write
          that folder (the lab laptop, pointing at the Dropbox folder).
  hosted  only dropbox_url is set (Streamlit Cloud secrets): download the shared
          Dropbox folder as a zip and show it READ-ONLY. Saving is switched off,
          because changes made there could never reach the real files.
"""
import datetime as dt
import io
import os
import tempfile
import tomllib
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
import pandas as pd
import streamlit as st
import records as rec

REPO = Path(__file__).parent
SERIES, MUTED = "#2a78d6", "#898781"     # charts: one series colour + reference lines
REFRESH_SECONDS = 300                    # hosted mode: re-download at most every 5 min


def secret(key):
    """st.secrets only looks in the folder streamlit was started from, so also
    read .streamlit/secrets.toml in the repo directly."""
    try:
        val = st.secrets.get(key)
        if val:
            return val
    except Exception:            # no secrets.toml where streamlit looked
        pass
    try:
        with open(REPO / ".streamlit" / "secrets.toml", "rb") as fh:
            return tomllib.load(fh).get(key)
    except Exception:
        return None


DATA_DIR_SET = bool(secret("data_dir") or os.environ.get("MYASSAYS_DATA_DIR"))
REMOTE_URL = None if DATA_DIR_SET else secret("dropbox_url")
READ_ONLY = bool(REMOTE_URL)
DATA_DIR = rec.data_dir(secret("data_dir"))
REC_DIR = rec.records_dir(DATA_DIR)
RO_HELP = "This hosted copy is view-only. Make changes in the app on the lab laptop."


# ---------------------------------------------------------------- hosted (Dropbox link)
def _direct(url: str) -> str:
    """A Dropbox share link with dl=1, which downloads (a folder comes as a zip)."""
    p = urllib.parse.urlsplit(url.strip())
    q = dict(urllib.parse.parse_qsl(p.query))
    q["dl"] = "1"
    return urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(q)))


@st.cache_data(ttl=REFRESH_SECONDS, show_spinner="Loading records from Dropbox…")
def _download(url: str):
    """Download + unpack the shared folder. Returns (folder, fetched_at)."""
    req = urllib.request.Request(_direct(url), headers={"User-Agent": "myassays-app"})
    with urllib.request.urlopen(req, timeout=60) as r:
        blob = r.read()
    out = Path(tempfile.mkdtemp(prefix="myassays_"))
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            base = Path(name.strip("/"))
            if name.endswith("/") or base.suffix.lower() not in {".csv", ".xlsx"}:
                continue
            # keep only what the app reads: records/*.csv and the collection file
            if base.parent.name == "records":
                dest = out / "records" / base.name
            elif base.name.startswith("fecal_hormone_collection_"):
                dest = out / base.name
            else:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(name))
    return str(out), dt.datetime.now().strftime("%H:%M")


def _remote():
    """(folder, fetched_at, error)."""
    try:
        folder, at = _download(REMOTE_URL)
        return Path(folder), at, None
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"


def data_dir_now() -> Path | None:
    if READ_ONLY:
        return _remote()[0]
    return DATA_DIR


# ---------------------------------------------------------------- loaders
def load_db() -> dict:
    base = data_dir_now()
    if base is None:                         # hosted and the download failed
        return {n: rec.load(n, Path(tempfile.gettempdir()) / "_none") for n in rec.TABLES}
    return rec.load_all(rec.records_dir(base) if READ_ONLY else REC_DIR)


@st.cache_data(show_spinner=False)
def _collection(path: str, mtime: float) -> pd.DataFrame:
    return rec.load_collection(path)


def load_collection():
    """(collection DataFrame or None, file path or None, error text or None)."""
    base = data_dir_now()
    f = rec.find_collection_file(base) if base else None
    if not f:
        return None, None, None
    try:
        return _collection(str(f), f.stat().st_mtime), f, None
    except Exception as e:
        return None, f, str(e)


def sidebar_data_info(coll_file, coll_err):
    with st.sidebar:
        if READ_ONLY:
            folder, at, err = _remote()
            if err:
                st.error(f"Couldn't load the records from Dropbox ({err}). Check the "
                         "dropbox_url secret.")
            else:
                st.info(f"**View-only copy.** Records from the shared Dropbox folder, "
                        f"loaded at {at} (refreshes every {REFRESH_SECONDS // 60} min).")
                if st.button("Refresh now", key="refresh_remote"):
                    _download.clear()
                    st.rerun()
        else:
            st.caption(f"Data folder: `{DATA_DIR}`")
            if not DATA_DIR_SET:
                st.warning("No data folder is set, so the default above is being used. "
                           "Set data_dir in .streamlit/secrets.toml (see README).")
        if coll_err:
            st.warning(f"Couldn't read {coll_file.name}: {coll_err}")
        elif coll_file:
            st.caption(f"Collection file: `{coll_file.name}`")
        elif not READ_ONLY or _remote()[0] is not None:
            st.warning("No fecal_hormone_collection_*.csv in the data folder, so pg/g "
                       "can't be calculated.")
