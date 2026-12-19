#!/usr/bin/env python3
"""
Run this ONCE on your laptop. It opens a browser, you log in with the Google
account that owns your YouTube channel, and it saves token.json.
Needs client_secret.json in the same folder.
"""
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")

with open("token.json", "w") as f:
    f.write(creds.to_json())

print("\nDone! token.json was created.")
print("Open it, copy ALL of its text, and save it as a GitHub secret named YT_TOKEN_JSON.")
print("Never upload token.json or client_secret.json to GitHub.")
