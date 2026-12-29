"""Run once on your own computer to let the hosted app save to Dropbox:

    .venv\\Scripts\\python dropbox_login.py

Prints the lines to paste into Streamlit Cloud > Settings > Secrets. They give
access to your Dropbox: never commit or email them. Setup steps are in README.md.
"""
import getpass
import secrets
import urllib.parse
import requests
from dropbox_store import API, Client, DropboxError, _check

SCOPES = "files.metadata.read files.content.read files.content.write"
DEFAULT_FOLDER = "/Projects/hormone_data_app"


def ask_secret() -> str:
    """Hidden prompt that says how much arrived, since a paste can fail unseen."""
    while True:
        s = getpass.getpass("App secret (hidden; paste, then Enter): ").strip()
        if s.isalnum():
            print(f"  received {len(s)} characters")
            return s
        print("  That paste didn't work (empty or stray characters). Try right-click "
              "to paste, or type it.")


def get_token(key, app_secret, code):
    """(refresh token, app secret), asking for the secret again if it's wrong."""
    while True:
        try:
            r = _check(requests.post(f"{API}/oauth2/token", timeout=60, data={
                "grant_type": "authorization_code", "code": code,
                "client_id": key, "client_secret": app_secret}))
            return r.json()["refresh_token"], app_secret
        except DropboxError as e:
            if "invalid_client" not in str(e):
                raise
            print("\nDropbox didn't accept that App secret. Copy it again from the app's "
                  "Settings tab (click Show).")
            app_secret = ask_secret()


def main():
    key = input("App key: ").strip()
    app_secret = ask_secret()
    print("\nOpen this address, click Allow, and copy the code:\n")
    print("https://www.dropbox.com/oauth2/authorize?" + urllib.parse.urlencode({
        "client_id": key, "response_type": "code", "token_access_type": "offline",
        "scope": SCOPES}))
    code = input("\nCode: ").strip()
    token, app_secret = get_token(key, app_secret, code)

    while True:
        folder = input(f"Data folder inside your Dropbox [{DEFAULT_FOLDER}]: ").strip() \
            or DEFAULT_FOLDER
        client = Client(key, app_secret, token, folder)
        try:
            files = client.list_files()
            break
        except DropboxError as e:
            print(f"Can't open {folder}: {e}")
    n = sum(f.startswith("records/") for f in files)
    print(f"\nFound {len(files)} files, {n} of them in records/.")
    if not n:
        print("WARNING: no records there. Check this is the right folder.")
    print("\nPaste into Streamlit Cloud > Settings > Secrets:\n")
    print(f'dropbox_app_key = "{key}"')
    print(f'dropbox_app_secret = "{app_secret}"')
    print(f'dropbox_refresh_token = "{token}"')
    print(f'dropbox_folder = "{client.folder}"')
    print(f'edit_password = "{secrets.token_urlsafe(12)}"   # or choose your own')


if __name__ == "__main__":
    try:
        main()
    except DropboxError as e:
        raise SystemExit(f"\n{e}")
