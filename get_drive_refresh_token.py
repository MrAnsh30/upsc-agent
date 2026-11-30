#!/usr/bin/env python3
"""ONE-TIME, run on your own laptop (needs a browser). Prints the three values for the GitHub secrets
DRIVE_CLIENT_ID, DRIVE_CLIENT_SECRET and DRIVE_REFRESH_TOKEN.

1. console.cloud.google.com -> pick/create a project -> APIs & Services -> Library -> enable "Google Drive API".
2. OAuth consent screen: External, add yourself as a test user, then click "PUBLISH APP" (In production).
   While the app is in 'Testing', refresh tokens expire after 7 days and the daily upload would stop working.
3. Credentials -> Create credentials -> OAuth client ID -> Desktop app -> download the JSON as client_secret.json
4. pip install google-auth-oauthlib && python get_drive_refresh_token.py   (sign in with the Google account that owns the Drive)

Scope drive.file: the agent can only see the folder and PDFs it creates itself, nothing else in your Drive.
"""
from google_auth_oauthlib.flow import InstalledAppFlow

flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", ["https://www.googleapis.com/auth/drive.file"])
creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
print("\nDRIVE_CLIENT_ID     =", creds.client_id)
print("DRIVE_CLIENT_SECRET =", creds.client_secret)
print("DRIVE_REFRESH_TOKEN =", creds.refresh_token)
