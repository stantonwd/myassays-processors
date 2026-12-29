"""Settings shared by every page: where the data folder is, and loaders.

Three modes:
  local   data_dir (secrets.toml) or MYASSAYS_DATA_DIR is set: read and write
          that folder (the lab laptop, pointing at the Dropbox folder).
  hosted  the dropbox_app_key/... secrets are set (Streamlit Cloud): read and
          write the Dropbox folder through its API. View-only for each visitor
          until they enter edit_password.
  link    only dropbox_url is set: download the shared folder as a zip and show
          it READ-ONLY (a share link can't be written to).

Pages save with commit(), never by writing to a folder themselves.
"""
import datetime as dt
import hmac
import io
import os
import shutil
import tempfile
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
import pandas as pd
import streamlit as st
import dropbox_store as dbx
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
API_KEYS = ["dropbox_app_key", "dropbox_app_secret", "dropbox_refresh_token", "dropbox_folder"]
API_CONF = {} if DATA_DIR_SET else {k: secret(k) for k in API_KEYS if secret(k)}
API_MISSING = [k for k in API_KEYS if k not in API_CONF] if API_CONF else []
USE_API = bool(API_CONF) and not API_MISSING
REMOTE_URL = None if DATA_DIR_SET or USE_API else secret("dropbox_url")
HOSTED = bool(API_CONF or REMOTE_URL)
EDIT_PASSWORD = str(secret("edit_password") or "") if USE_API else ""
DATA_DIR = rec.data_dir(secret("data_dir"))
REC_DIR = rec.records_dir(DATA_DIR)
SAVES_TO = f"Dropbox {API_CONF['dropbox_folder']}" if USE_API else str(REC_DIR)
RO_HELP = ("View-only. Enter the edit password in the sidebar to make changes." if EDIT_PASSWORD
           else "This hosted copy is view-only. Make changes in the app on the lab laptop.")
_save_lock = threading.Lock()            # one hosted save at a time


# ---------------------------------------------------------------- who can edit
def read_only() -> bool:
    """Per visitor: hosted copies are view-only until unlocked with the password."""
    return HOSTED and not (EDIT_PASSWORD and st.session_state.get("can_edit", False))


def sidebar_unlock():
    if not EDIT_PASSWORD:
        return
    with st.sidebar:
        if not read_only():
            if st.button("Lock editing", key="lock_editing"):
                st.session_state["can_edit"] = False
                st.rerun()
            return
        with st.expander("Unlock editing"), st.form("unlock", border=False):
            pw = st.text_input("Edit password", type="password")
            if st.form_submit_button("Unlock"):
                if hmac.compare_digest(pw.encode(), EDIT_PASSWORD.encode()):
                    st.session_state["can_edit"] = True
                    st.rerun()
                time.sleep(1)            # slows down guessing
                st.error("Wrong password.")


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


def _client() -> dbx.Client:
    return dbx.Client(*(API_CONF[k] for k in API_KEYS))


@st.cache_data(ttl=REFRESH_SECONDS, show_spinner="Loading records from Dropbox…")
def _fetch_api():
    """Same through the API. Returns (folder, fetched_at, file revisions)."""
    folder, revs = dbx.fetch(_client(), rec.TABLES)
    return folder, dt.datetime.now().strftime("%H:%M"), revs


def _remote():
    """(folder, fetched_at, error)."""
    try:
        if API_MISSING and not REMOTE_URL:
            raise ValueError("missing secrets: " + ", ".join(API_MISSING))
        folder, at = _fetch_api()[:2] if USE_API else _download(REMOTE_URL)
        return Path(folder), at, None
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"


def commit(change):
    """Save: run change(records_folder), which edits the CSVs there, and return
    its result. Hosted, the edit is made on a copy of the records THIS page run
    was worked out from and then uploaded; if Dropbox has newer records the save
    is refused, the page's data is reloaded and the user is asked to save again.
    Saves are upserts, so repeating one that stopped halfway is safe."""
    if read_only():
        st.error(RO_HELP)
        st.stop()
    if not HOSTED:
        return change(REC_DIR)
    snap = st.session_state.get("_snapshot")
    if snap is None:                     # never save on top of a failed load
        st.error("Not saved: the records couldn't be loaded from Dropbox.")
        st.stop()
    before, revs = Path(snap[0]), snap[1]
    try:
        with (_save_lock, st.spinner("Saving to Dropbox…"),
              tempfile.TemporaryDirectory(prefix="myassays_save_") as tmp):
            after = Path(tmp)
            (after / "records").mkdir()
            for f in (before / "records").glob("*.csv"):
                shutil.copy(f, after / "records")
            result = change(rec.records_dir(after))
            dbx.push(_client(), before, after, revs)
        return result
    except dbx.Conflict:
        st.error("Not saved: the records in Dropbox changed after this page loaded them. "
                 "They have been reloaded; check the page and save again.")
        st.stop()
    except (dbx.DropboxError, OSError) as e:     # requests' errors are OSErrors
        st.error(f"The save may be incomplete ({e}). Please save again.")
        st.stop()
    finally:
        _fetch_api.clear()


def data_dir_now() -> Path | None:
    if HOSTED:
        return _remote()[0]
    return DATA_DIR


# ---------------------------------------------------------------- loaders
def load_db() -> dict:
    if USE_API:              # remember exactly which records this page run used
        try:
            folder, _, revs = _fetch_api()
            st.session_state["_snapshot"] = (folder, revs)
            return rec.load_all(rec.records_dir(folder))
        except Exception:
            st.session_state["_snapshot"] = None
    base = None if USE_API else data_dir_now()
    if base is None:                         # hosted and the download failed
        return {n: rec.load(n, Path(tempfile.gettempdir()) / "_none") for n in rec.TABLES}
    return rec.load_all(rec.records_dir(base) if HOSTED else REC_DIR)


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
        if HOSTED:
            folder, at, err = _remote()
            if err:
                st.error(f"Couldn't load the records from Dropbox ({err}). Check the "
                         "Dropbox secrets (see README).")
            else:
                mode = "View-only copy" if read_only() else "Editing: saves go to Dropbox"
                st.info(f"**{mode}.** Records from the shared Dropbox folder, "
                        f"loaded at {at} (refreshes every {REFRESH_SECONDS // 60} min).")
                if st.button("Refresh now", key="refresh_remote"):
                    _download.clear()
                    _fetch_api.clear()
                    st.rerun()
            if API_MISSING:
                st.warning("Saving is off; missing secrets: " + ", ".join(API_MISSING))
            elif USE_API and not EDIT_PASSWORD:
                st.warning("Saving is off until edit_password is added to the secrets.")
        else:
            st.caption(f"Data folder: `{DATA_DIR}`")
            if not DATA_DIR_SET:
                st.warning("No data folder is set, so the default above is being used. "
                           "Set data_dir in .streamlit/secrets.toml (see README).")
        if coll_err:
            st.warning(f"Couldn't read {coll_file.name}: {coll_err}")
        elif coll_file:
            st.caption(f"Collection file: `{coll_file.name}`")
        elif not HOSTED or _remote()[0] is not None:
            st.warning("No fecal_hormone_collection_*.csv in the data folder, so pg/g "
                       "can't be calculated.")
