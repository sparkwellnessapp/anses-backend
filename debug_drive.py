"""Drive 403 diagnostic.

Run from the repo root with the same environment the app uses:
    python debug_drive.py <folder_id>

Reports which credential type is active, whether the Drive API token
includes the drive scope, and whether a test files.list() call works.
"""

import sys

FOLDER_ID = sys.argv[1] if len(sys.argv) > 1 else None
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


def main() -> None:
    # ------------------------------------------------------------------
    # 1. Credential type
    # ------------------------------------------------------------------
    from google.auth import default as google_auth_default

    credentials, project = google_auth_default(scopes=[DRIVE_SCOPE])
    cred_type = type(credentials).__name__

    print("=" * 60)
    print(f"Credential type : {cred_type}")
    print(f"GCP project     : {project}")

    sa_email = getattr(credentials, "service_account_email", None)
    if sa_email:
        print(f"Service account : {sa_email}")
    else:
        # google.oauth2.credentials.Credentials = user credentials from
        # `gcloud auth application-default login`.  The drive scope is NOT
        # included unless you passed --scopes=drive at login time.
        print("Service account : *** NOT A SERVICE ACCOUNT ***")
        print(
            "  → ADC is using your personal gcloud user credentials.\n"
            "  → The drive scope is almost certainly missing from the token.\n"
            "  → Fix: set GOOGLE_APPLICATION_CREDENTIALS to the service\n"
            "    account JSON key file that has Editor access to the folder."
        )

    # ------------------------------------------------------------------
    # 2. Token scopes (if available)
    # ------------------------------------------------------------------
    token_scopes = getattr(credentials, "scopes", None)
    if token_scopes is not None:
        has_drive = any("drive" in s for s in token_scopes)
        print(f"\nToken scopes    : {list(token_scopes)}")
        print(f"Has drive scope : {has_drive}")
    else:
        print("\nToken scopes    : (not yet fetched — will be confirmed after first API call)")

    # ------------------------------------------------------------------
    # 3. Refresh the token and check again
    # ------------------------------------------------------------------
    import google.auth.transport.requests

    try:
        req = google.auth.transport.requests.Request()
        credentials.refresh(req)
        print("\nToken refresh   : OK")
        token_scopes = getattr(credentials, "scopes", None)
        if token_scopes:
            has_drive = any("drive" in s for s in token_scopes)
            print(f"Token scopes    : {list(token_scopes)}")
            print(f"Has drive scope : {has_drive}")
    except Exception as exc:
        print(f"\nToken refresh   : FAILED — {exc}")

    if not FOLDER_ID:
        print("\nNo folder_id supplied — skipping API call test.")
        print("Re-run: python debug_drive.py <your_folder_id>")
        return

    # ------------------------------------------------------------------
    # 4. Drive API: files.list (read-only test)
    # ------------------------------------------------------------------
    import httplib2
    import google_auth_httplib2
    from googleapiclient.discovery import build

    http = httplib2.Http()
    authorized_http = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    service = build("drive", "v3", http=authorized_http, cache_discovery=False)

    print(f"\n--- Testing files.list on folder {FOLDER_ID!r} ---")
    try:
        resp = (
            service.files()
            .list(
                q=f"'{FOLDER_ID}' in parents and trashed=false",
                fields="files(id, name)",
                pageSize=5,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files = resp.get("files", [])
        print(f"files.list OK — {len(files)} item(s) visible")
        for f in files:
            print(f"  {f['name']} ({f['id']})")
    except Exception as exc:
        body = getattr(exc, "content", b"")
        print(f"files.list FAILED: {exc}")
        print(f"Error body: {body.decode(errors='replace') if isinstance(body, bytes) else body}")

    # ------------------------------------------------------------------
    # 5. Drive API: files.create (write test — creates then deletes a 1-byte file)
    # ------------------------------------------------------------------
    print(f"\n--- Testing files.create on folder {FOLDER_ID!r} ---")
    import io
    from googleapiclient.http import MediaIoBaseUpload

    try:
        media = MediaIoBaseUpload(io.BytesIO(b"%PDF-test"), mimetype="application/pdf", resumable=False)
        result = (
            service.files()
            .create(
                body={"name": "_debug_test_delete_me.pdf", "parents": [FOLDER_ID]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        new_id = result["id"]
        print(f"files.create OK — created file id={new_id}")

        # Clean up.
        service.files().delete(fileId=new_id, supportsAllDrives=True).execute()
        print("files.delete OK — test file removed")
    except Exception as exc:
        body = getattr(exc, "content", b"")
        print(f"files.create FAILED: {exc}")
        print(f"Error body: {body.decode(errors='replace') if isinstance(body, bytes) else body}")

    print("\n" + "=" * 60)


if __name__ == "__main__":
    main()
