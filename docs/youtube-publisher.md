# Set up the optional YouTube publisher

This workflow is for your own channel and authorized, finished media. It is separate from inherited Upload-Post, from clip generation, and from the read-only YouTube Growth connection. You don't need it to save a local Short.

## Connect from the native installation

1. Use the loopback dashboard and backend. Use an unlocked native OS keyring. Do not expose the callback or dashboard to another machine.
2. In your own Google Cloud project, enable YouTube Data API v3, configure the OAuth consent screen and, if the app is in testing, add your account as a test user. Create an OAuth client of type **Desktop app** and download its JSON. Use a distinct client for publishing rather than reusing the Growth client.
3. In **YouTube Auto-Publisher**, open the setup/connection controls and provide that Desktop app client file. Complete Google consent in your browser. The publisher requests `youtube.upload` and `youtube.readonly`, and verifies the exact grant.
4. Confirm the intended channel ID in the dashboard after consent. Don't approve anything if you see the wrong account or channel. OAuth tokens are stored in the OS keyring, not in media packs or browser storage. Keep the client JSON out of Git.

## Review a finished batch

1. Open the saved pack. Prepare the clips you actually want. Read the video and metadata for every clip and review rights, audience, synthetic-media and paid-promotion disclosures.
2. Check duplicates and existing uploads. Pick visibility and a schedule you intend to use. Verify the date and timezone in the exact preview; use a fresh schedule only when you mean to replace the draft recommendation.
3. Approve the exact finished assets and request. Editing a file or changing approved request details requires a new review. A generation job or a prepared draft is **not** upload consent.
4. Keep the native backend, network and keyring available until the send is accepted, or handle it manually. Track the upload receipt and video ID. Availability, `publishAt`, and public visibility depend on Google's API/project restrictions and channel state. Unverified projects can be restricted to private uploads. Verify actual visibility and disclosures in YouTube Studio. An accepted but unverified ID should be reconciled, not re-uploaded.

Local deletion is separate from upload approval. Leave cleanup off unless you explicitly want it and have backed up the relevant media and state. Never use clearing history or rotating projects to work around quotas or to bypass deduplication.

The CLI can inspect and prepare a single saved pack without approving uploads. From the repository root:

```sh
.venv/bin/python -m backend.publishing.youtube_auto_publish --path /absolute/path/to/your-pack --prepare-only
```

Use the folder from the saved pack catalog, not a directory of arbitrary MP4s. You can disconnect the publisher independently of Growth. Remove private local data or revoke the Google grant through the appropriate local controls and your Google account, not by deleting the deduplication database during an active job.
