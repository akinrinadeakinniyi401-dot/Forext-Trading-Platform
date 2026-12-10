"""Generate strong random values for the Render environment variables. Prints to your screen only."""
import base64
import os
import secrets

print("MASTER_ENCRYPTION_KEY =", base64.urlsafe_b64encode(os.urandom(32)).decode())
print("VPS_AGENT_SIGNING_SECRET =", secrets.token_urlsafe(48))
print("ENROLLMENT_TOKEN_SECRET =", secrets.token_urlsafe(48))
print("\nSave these in a password manager. Losing MASTER_ENCRYPTION_KEY makes stored credentials unreadable "
      "(users would have to reconnect). Never commit them to GitHub.")
