# Advanced Telegram Subscription Bot — Fixed Build

Manual UPI payment + screenshot/image verification + admin approval + MongoDB Atlas + Render.

## Fixes in this build

- **Reusable purchase/renewal URL:** The admin-generated `https://t.me/BOT_USERNAME?start=CHANNEL_ID` URL is a permanent bot entry point. It is not the private one-time channel invite. Users can open the same URL again after expiry and see the plan menu, as long as the channel is active.
- **Private channel invite stays one-time:** After payment approval, the bot creates a fresh user-bound join-request link. That link expires with the subscription and is not intended for buying/renewing.
- **Separate revenue menu:** `/admin` now has a dedicated 💰 Revenue button with 24-hour, 7-day, and 1-month (rolling 30-day) reports. Only approved payments are counted, using approval time.
- **Duplicate payment protection:** One in-flight payment per user/channel is enforced, including legacy in-flight records from the previous build.
- **Approval retry safety:** A payment ID is recorded on the subscription so retrying an interrupted approval does not extend the subscription twice.
- **Screenshot handling:** Accepts Telegram photos and image documents; invalid upload prompts the user again instead of losing the upload step.
- **Channel state validation:** Admin cannot approve a payment while its channel is inactive.
- **Local configuration:** Loads `.env` for local development; Render variables continue to work.

## Windows local setup

1. Install Python 3.11 or 3.12.
2. Open PowerShell in this folder.
3. Run:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

4. Edit `.env` and enter your real values. Never upload `.env` to GitHub.
5. Start the bot:

   ```powershell
   python bot.py
   ```

## Render deployment

- Build command: `pip install -r requirements.txt`
- Start command: `python bot.py`
- Health check path: `/health`
- Add variables from `.env.example` in Render Environment.
- Run exactly one instance of this polling bot.

## Admin workflow

- `/admin` — admin panel
- `/add` — add a channel and plans
- `/pending` — pending screenshot/image payments
- `/stats` — operational statistics
- `/payments` — recent payment records
- `/grant USER_ID CHANNEL_ID MINUTES` — manual access grant
- `/revoke USER_ID CHANNEL_ID` — revoke access

After adding a channel, share the **Permanent purchase/renewal URL** printed by the bot. Do not share a user's personal one-time join-request invite as the purchase link.

## Payment safety

Manual UPI screenshots are not bank verification. Admin must check the actual UPI/bank transaction, amount, recipient, and transaction reference before approving. Do not approve based only on a screenshot. This bot does not automatically verify bank settlement.

## Telegram permissions

Make the bot an administrator in every managed channel with Invite Users and Restrict Members permissions. It needs these permissions to create join-request invites, approve requests, and remove expired members.

## Testing before production

Use a private test channel and low-value test plan. Test: purchase link opened twice; expiry then purchase again from the same URL; duplicate payment attempt; screenshot as photo and image document; approve/reject; renewal extension; revenue period totals; channel deactivation; expiry removal; bot restart; and Render health check.
