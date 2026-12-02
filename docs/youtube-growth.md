# Set up optional read-only YouTube Growth

Growth reads supported account and analytics evidence; it cannot upload, edit, or delete YouTube videos. It is not required for local editing or publishing. Use it from the native loopback installation with an unlocked OS keyring.

1. In your own Google Cloud project, enable **YouTube Data API v3** and **YouTube Analytics API**. Configure the OAuth consent screen and add your Google account if it is a test user.
2. Create a dedicated **Desktop app** OAuth client for Growth and download its JSON. Do not reuse the publisher’s client or combine its permissions with Growth.
3. Open **YouTube Growth** in the dashboard and supply that client file. Complete Google consent for `youtube.readonly` and `yt-analytics.readonly`, then verify and confirm the intended channel ID. A wrong account or partial grant should be corrected before use.
4. Refresh data when needed and link the appropriate existing Short to a saved clip. Review dates, metric names and coverage before interpreting any values. Use the dashboard's available CSV and manual-evidence workflows when API metrics are unavailable.

Only metrics YouTube returns for the authorized channel/report are shown as API evidence; missing is not zero. Editorial diagnostics can show attributes for an exact verified export, but real API-derived scoring, ranking and correlations are disabled. Analytics may lag after publication; audience-retention data is not guaranteed. Direct publisher health, consent, and receipts live in [YouTube Auto-Publisher](youtube-publisher.md), not here.

Keep the client file out of Git. The native connection keeps OAuth tokens in the OS keyring and stores private links and cached evidence locally. Disconnect Growth without affecting the publisher. Use the dashboard’s data controls and revoke access in your Google account when appropriate.
