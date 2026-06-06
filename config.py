# config.py
# ─────────────────────────────────────────────
# 2-Step Verification password for Telegram auth
# Change this to your actual Telegram 2FA password
# ─────────────────────────────────────────────

TWO_STEP_PASSWORD = "1234"

# ─────────────────────────────────────────────
# Whitelist: users who SKIP 2FA verification
# Add Telegram user IDs (integers) here.
# If a user's ID is in this list  → no 2FA applied
# If a user's ID is NOT in this list → 2FA password required
# ─────────────────────────────────────────────

TWO_FA_EXEMPT_USERS = [
    {"id": 6835292190, "note": "Admin user"},
    # {"id": 987654321, "note": "Trusted user"},
]