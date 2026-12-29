# Lumios features

What exists today, per role. Planned work is in
[GitHub Issues](https://github.com/Niecke/lumios/issues). A pull request that
changes what a user can see or do updates this file.

## Photographer

### Account

- Sign up with email and password or with Google, accepting the terms of service,
  privacy policy and data processing agreement. An activation link is sent by
  mail; it is valid for 72 hours and can be sent again.
- Registration is capped. When all places are taken, the landing page offers a
  waitlist.
- Account page: plan, storage used, language, password change (password accounts
  only).
- Deactivate the account: login stops at once, the data is deleted after 30 days.

### Libraries and uploads

- Create, rename and delete (after a confirmation) libraries. Each gets a cover
  made from its photos, and a "Reviewed" badge once the customer has finished.
- Upload several files at once, also by drag and drop. Uploads continue while you
  move between pages of the app.
- Photos: JPEG, PNG or WebP, up to 20 MB and 64 megapixels.
- Videos: MP4, MOV, WebM or M4V, up to 200 MB, with a warning for HEVC files that
  may not play in every browser. Video upload is switched on per installation
  (`VIDEO_UPLOADS_ENABLED`, off by default, on in production and staging).
- Private metadata such as GPS position and camera data is stripped from photos.
- Every file is checked after the upload. A rejected file shows the reason and is
  never shown to customers.
- Delete single photos and videos.

### Watermark

- Previews carry a `lumios.at` text watermark by default.
- Or upload your own PNG logo per library (up to 5 MB), set its size and position
  and check the preview.
- Apply the logo to photos that are already uploaded; this runs in the background
  and shows its progress.

### Sharing and selection

- Copy the share link of a library.
- Per library: make it private (disables the link), allow downloads, show the
  originals instead of watermarked previews, allow visitor uploads.
- See what the customer liked and show only those files.

### Notifications and help

- In the app: gallery viewed (at most once per visitor and day), selection
  finished, upload rejected, reply to a support ticket.
- An email when a customer finishes a selection.
- Support tickets with replies, and a feedback form with a rating.
- Interface and mails in German (default) or English.

### Plans

| Plan | Storage |
|---|---|
| free | 5 GB |
| standard | 200 GB |
| premium | 600 GB |

Each plan allows up to 1,000 libraries and 5,000 files per library. An admin sets
the plan; there is no payment in the app.

## Customer

- Opens a gallery with its link, without an account, in German or English.
- Grid and full-screen view with keyboard navigation; videos play in the browser.
- Likes photos and videos and can show only the liked ones.
- Taps "Done selecting" once, after liking at least one file. The photographer is
  notified.
- If downloads are allowed: single files, or everything as a ZIP. Photos come as
  the watermarked preview unless the photographer turned on "Use originals as
  preview"; videos are always the original file.
- On a phone, downloading a photo offers the share sheet ("Save to Photos")
  or a file download, and the ZIP button first explains where the file lands.
  Inside an app's browser (Instagram, Facebook, …) a hint offers to copy the
  link for Safari or Chrome.
- If visitor uploads are allowed: adds own photos and videos. The upload area is
  gone once the selection is finished.

## Admin

A separate web interface served by the backend, mostly in English.

- Dashboard: totals, beta places used, and the status of system, workers,
  scheduled jobs and backups.
- Users: list with usage; create, edit (roles, plan, active), set a password,
  activate, resend the activation mail, delete, and start a GDPR export.
- Support tickets (reply, close) and user feedback with internal notes.
- Announce changes of the terms of service by mail with an effective date; the
  acceptance is applied automatically afterwards.
- System page (builds, dependencies, backups), Workers page (queues, running,
  finished and failed jobs with retry and discard, rejected uploads) and the audit
  log with date and type filters.

## Privacy and security

- Data is stored at Hetzner in the EU, off-site backups at Google Cloud in an EU
  region.
- The audit log is kept for 90 days.
- Login is blocked for 15 minutes after 5 failed attempts from one IP address.
- Only essential cookies.
