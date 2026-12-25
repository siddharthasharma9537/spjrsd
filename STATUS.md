# Temple sites status            updated 2026-12-25 (website, WhatsApp and Cloud Run; the rest 2026-10-31) by Desk · Temple sites

Covers `spjrsd` (this repository, folder `spjrsd-src`; temple site `cheruvugattu.online`, Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu), one temple among many that SoHum will serve. Any future temple website SoHum builds and runs gets its own section here. `~/Workspace/spjrsd` is not a git repository; it holds posters, packages and outputs. How this ledger works: `sohum-contracts` docs/OPERATING_MODEL.md.

**Darshan platform: see darshan-gateway STATUS.md.** Darshan (`darshan-gateway`, `darshan-web`) belongs to Desk · Darshan; this desk and Darshan meet only at the gateway's service endpoint (contract). Needs go through HQ.

Facts below were checked on 2026-10-27 unless marked. "Not verified" means exactly that.

## Now

### Website moved from Render to Cloudflare Pages, done 2026-12-25 (owner's decision)

Render had suspended `cheruvugattu-web` for billing, so `cheruvugattu.online` showed "Service Suspended". Now:

- **Site:** Cloudflare Pages project `cheruvugattu-web`, built from `main` at `0f35d07`, with `cheruvugattu.online` and `www` attached. **A merge that changes `frontend/` does not publish until the owner finishes the setup in the next line.** Until then, build with `REACT_APP_BACKEND_URL` and `REACT_APP_GOOGLE_CLIENT_ID` set, then upload `frontend/build` to the project.
- **Publishing from GitHub:** workflow `.github/workflows/deploy-website.yml` builds and uploads on a merge to `main` that changes `frontend/**` (Cloudflare does not let a direct-upload project be connected to GitHub later). **Waiting on the owner:** secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`, variable `GOOGLE_CLIENT_ID`, then a first run by hand; steps in `docs/deploy/CLOUDFLARE_PAGES.md`. Tested on a laptop only: the same build gives the live site's own bundle (`main.fb7fdd04.js`), and the checks for missing values and `onrender.com` stop it. **Not run:** the workflow on GitHub, or an upload to Cloudflare. Not verified: that the project's production branch is `main` (the first run shows it).
- **DNS:** moved from GoDaddy to Cloudflare (nameservers `mark` and `veronica.ns.cloudflare.com`); GoDaddy is still the registrar. All 21 records were copied; only the two website records then changed.
- **Checked:** both addresses 200 over HTTPS, `/sevas` lists the real sevas, `/admin/login` shows the staff form, `/api/health` ok for every service, mail records the same as at GoDaddy. No sign-in, booking or email was tried.
- **Rollback:** nameservers back to `ns17` and `ns18.domaincontrol.com` (GoDaddy still holds the old records). That points at the suspended Render site, so it helps only if Render is paid and resumed. The Render service is left in place.

- **Cut-over of the spjrsd backend to Cloud Run.** Letters A to D are the owner's change labels. **A, B and C are done; D is pending.**

| | Change | State |
|---|---|---|
| A | Website build variable `REACT_APP_BACKEND_URL` on Render static site `cheruvugattu-web` | **Done 2026-10-27**, verified |
| B | Meta WhatsApp webhook callback URL | **Done 2026-12-25** by the owner, verified |
| C | GitHub Actions variable `BACKEND_URL` | **Done 2026-10-27 05:27 UTC** by HQ; workflows not run by hand |
| D | Cloud Build trigger for `backend/**` | Pending, not approved |

### WhatsApp bot: live on Cloud Run (2026-12-25)

[#53](https://github.com/siddharthasharma9537/spjrsd/pull/53) (which contains #50 to #52) was merged and deployed as Cloud Run revision `spjrsd-backend-00003-vb2` (now `00005-2hv`, with #56 and the new verify token), and the owner moved Meta's webhook there. Meta's check passed, `messages` is subscribed, and a real message from another phone got the "select your language" reply; Meta's three calls were answered 200 with no errors. **Rollback:** traffic back to `spjrsd-backend-00002-wp6`; the old callback was `https://spjrsd-backend.onrender.com/api/whatsapp/webhook` (suspended).

- Meta's dashboard shows the app "In development" and says unpublished apps get only test webhooks, yet real messages from the owner's phones arrive, so that block is not in effect.
- **Verify token replaced 2026-12-25.** The old one had been written to the server's log on each Meta check and was shown in a session. Now the app logs the webhook without its query ([#56](https://github.com/siddharthasharma9537/spjrsd/pull/56)), a Cloud Logging exclusion `whatsapp-verify-token` drops any entry holding it, and the server uses secret version 2 (version 1 is disabled, not deleted). A made-up token sent to the live server appeared in no log. Not confirmed: that Meta stored the new token, because it made no check on either save; the bot does not need it until the callback address is next saved.
- Checked live on `00005-2hv`: the English menus and "Logout" reply correctly, with no errors in the log.
- Not tested live: the menu options themselves, Telugu, registration, and devotees with a hidden number. No new Telugu wording was added by #53.

### WhatsApp bot hardening (from the read-only review of 2026-10-31), three stacked pull requests, merged through #53 and deployed 2026-12-25

1. [#50](https://github.com/siddharthasharma9537/spjrsd/pull/50): the registration password is never stored in plaintext (newsletter asked first; the first password entry kept only as a salted bcrypt hash for the confirmation; the confirmed plaintext goes straight to account creation); an unfinished registration clears after 30 minutes; `menu` / `help` / `options` leave it.
2. [#51](https://github.com/siddharthasharma9537/spjrsd/pull/51) (on #50): each message handled separately (one failure no longer 500s the delivery), repeated `wa_message_id` skipped, and the webhook refuses when `META_APP_SECRET` is unset (logged; `WHATSAPP_ALLOW_UNSIGNED=true` for local development only).
3. [#52](https://github.com/siddharthasharma9537/spjrsd/pull/52) (on #51): non-text messages (audio, image, location, reaction, sticker, empty) get a short bilingual note and never reach the model; per-number limit of 30 messages per 10 minutes (one notice, then silence), in memory per instance.

Tests: `backend/tests/test_whatsapp_bot.py` (fake db), whole backend suite 139 passed on this branch (Python 3.14 venv, requirements minus jq and the linters). Not run: nothing against live WhatsApp, Meta, Cloud Run or MongoDB. Telugu in the new notes (`expired`, non-text, rate limit) is AI-written and awaits a native reader.

### A, done (set by HQ with the owner's approval)

`REACT_APP_BACKEND_URL` set to `https://spjrsd-backend-zcjttwuqqa-el.a.run.app`; Render deploy `dep-dbg39i59el5s73bp0rh0`, built from `main` at `fdbe25a`. Live bundle `static/js/main.fb7fdd04.js` has no `onrender.com`; its one backend address is the Cloud Run one. **Rollback:** set the variable back to `https://spjrsd-backend.onrender.com` and redeploy (that backend is suspended, so this restores a broken state; only if Cloud Run misbehaves). The rebuild also published whatever was on `main` since 2026-10-21.

Read-only checks after the deploy (no sign-in, booking, message or payment): `/sevas` lists the real sevas; a seva page shows its real description, price and samagri; `/admin/login` shows the staff form; Cloud Run answers 200 for `/api/sevas` (27), seva detail, `/api/slots/available?seva_id=&date=` (real slots), news, gallery, stotrams, accommodations and `panchangam/upcoming`. **Online booking is paused by design** (`BOOKINGS_PAUSED` in the frontend): seva pages tell devotees to contact the temple office, so no booking form exists to load. The only console error is a 404 for `/_vercel/insights/script.js` (Vercel analytics, older than this change; removable in a later code change). The browser tool does not list cross-origin calls, so "no onrender calls" rests on the bundle containing no such address, not a network log.

### B, done 2026-12-25: Meta WhatsApp webhook

Where: Meta App Dashboard, WhatsApp, Configuration, Webhooks. Old: `https://spjrsd-backend.onrender.com/api/whatsapp/webhook`. New: `https://spjrsd-backend-zcjttwuqqa-el.a.run.app/api/whatsapp/webhook`; the verify token must equal `WHATSAPP_VERIFY_TOKEN` (in Secret Manager; the owner pastes it, no session handles it). Rollback: put the old URL back. Checked: see "WhatsApp bot" above.

### C, done: Actions variable `BACKEND_URL`

Set to `https://spjrsd-backend-zcjttwuqqa-el.a.run.app` by HQ on 2026-10-27 05:27 UTC. **Rollback:** delete the variable (workflows fall back to the suspended Render address). Before it, every scheduled run failed from 2026-10-24 16:53 UTC (live-blog publish about every 4 hours, Daily Aashirvachanam Blessings on 25 and 26 Oct, Weekly Panchangam Digest on 26 Oct). The three jobs only email signed-up devotees on their own dates, email subscribers on Mondays, and publish staff-scheduled posts; **nothing missed is resent**. The workflows have not been run by hand since the change. Not verified: that the next scheduled run succeeds (check the Actions tab; the Cloud Run `CRON_SECRET` came from Render's).

### D, pending: Cloud Build trigger

Where: Cloud Build in `sohum-509918`; repository `siddharthasharma9537/spjrsd`, branch `main`, included files `backend/**`, configuration `backend/cloudbuild.yaml`. Old: none. Rollback: delete the trigger. Effect: merging a backend change to `main` would deploy it. Not urgent.

### Daily blessings on time: merged 2026-12-23, deployed to Cloud Run 2026-12-25

**Cause:** the job emails whoever's date matches the day it happens to run, and kept no record. GitHub starts it 5 to 20 hours late, so no run fell on 2 or 15 December (India time) and two fell on the 16th; runs also failed on 25 to 27 October and 11 and 12 November. **Fix** (`backend/app/services/blessings.py`): each blessing is recorded in a new collection `blessing_sends` (hashes only, no names or addresses) before it is emailed, so a second run never repeats it; each run also sends what was missed in the last 3 days, worded as late; one refused address no longer stops the rest; 29 February is kept on the 28th in other years. The first run never looks back, so nothing from before it is sent.

Tests: `backend/tests/test_aashirvachanam_blessings.py`, 16 passed with made-up people and a fake database, on a machine without FastAPI or a MongoDB driver (stand-ins used). **Not run:** the full backend suite, or anything against the live database, MSG91 or Cloud Run. No overlap with #50 to #52 in code.

Deployed 2026-12-25; the job was not started by hand. The owner created the Cloud Scheduler job `temple-daily-blessings` (`asia-south1`, 6:00 AM India time, 3 retries) the same day; its settings were checked. **Not verified yet:** its first run, due 2026-12-26 06:00. The GitHub workflow stays as the backup. Undo: delete the job (`docs/deploy/CLOUD_RUN.md`, "Daily blessings at 6 AM"). The weekly digest has the same gap (no record of what was sent, a failed Monday is not resent); not changed.

### Cloud Run `spjrsd-backend` (read-only findings)

`https://spjrsd-backend-zcjttwuqqa-el.a.run.app`, revision `spjrsd-backend-00005-2hv` since 2026-12-25 (before that day: `spjrsd-backend-00002-wp6`; the findings below were read on that one). `/api/health` ok, database ok, msg91, whatsapp and google_oauth configured; CORS allows `https://cheruvugattu.online`. 14 plain settings and 14 secrets present (names checked, never values). **`SEED_SECRET` is not set**, so `POST /api/seed` refuses everyone (safe); `SITE_URL` and `ANTHROPIC_API_KEY` are also unset.

After the cut-over (a pull request, no live effect): point the `.github/workflows` fallbacks and `frontend/scripts/generate-sitemap.js` at the new address; fix `docs/deploy/CLOUD_RUN.md`, `docs/PROJECT_SANNIDHI.md` and the README (Vercel, Render).

## Next

1. Owner sets up publishing from GitHub (`docs/deploy/CLOUDFLARE_PAGES.md`); owner approves D.
2. Done, checked 2026-12-23 (C): the scheduled runs succeed on the Cloud Run address, and all three workflows are active. GitHub switches off scheduled workflows in a public repository after 60 days without repository activity; this dated line is the activity that restarts that count (expected; the last change to `main` was 2026-10-27).
3. Upload the yearly panchangam (Vishvavasu 2025, Parabhava 2026, Plavanga 2027-28) from the engine to MongoDB: staging copy `spjrsd_staging.panchangam` first, dry run, then `--apply`, run by the owner (needs `MONGO_URL`). The earlier generated files were in a session scratchpad and are gone; regenerate with the engine (Panchangam repo, `integrations.temple_export`, now 2.6.0), which is Desk · Jyotisha's, so HQ routes. Not verified: how many days of `panchangam` the live database holds (a read-only count settles it).
4. **Stotram texts**: the 12 entries exist with empty `text_telugu`; the Devasthanam supplies the wording (admin, Stotrams). Telugu liturgy is never AI-authored.

## Blocked

- **SMS OTP**: needs Jio DLT steps 2 to 5 (step 1, PE registration, was the owner's; state unknown here): (2) sender ID `SPJRSD` under the PE, (3) each OTP template approved, (4) PE-TM chain binding with MSG91 as telemarketer (MSG91 confirmation form, then approve the chain on the DLT portal), (5) Entity/PE ID and sender ID entered in MSG91's "Add Sender ID Details". Until then e-mail OTP is the working path. Source: old session `local_1a91d509`.
- **Google Business Profile API approval**: syndication and review replies are inert without the `GBP_*` credentials; approval status unknown here. Source: old session `local_31f6ea5c`.
- **Panchangam upload** (Next 3) waits on the owner running it.

## Waiting on the owner

1. Set up website publishing: one Cloudflare token, two GitHub secrets, one variable, one first run (`docs/deploy/CLOUDFLARE_PAGES.md`). Approve **D**.
2. **WhatsApp bot, owner decisions** (not decided by any session): (a) password entry in chat: keep as now (hashed, expiring), or remove it and send a website sign-up link instead (recommended: nothing sensitive typed into a chat, and the minimum of 4 characters stays on the website's rules); (b) retention of `whatsapp_messages` and `whatsapp_sessions.chat_history` (currently kept forever; no deletion exists); (c) whether the bot tells devotees that free-text questions go to a model (Gemini) and are kept. Options and recommendation are in the report to HQ.
3. Run the MongoDB panchangam upload (Next 3).
4. **Jio DLT steps 2 to 5** and **Google Business Profile API approval** (Blocked): the owner's accounts.
5. **`ANTHROPIC_API_KEY`** for the website chat agent (`intent_router.py`; without it intent classification falls back to menu replies). Decide: keep the chat agent (set the key) or retire it.
6. **Original panchangam source file** (for the 11 uncertain Vinayaka Chaturthi labels): probably moot, since data is engine-only since 2026-10-01 and the upload with `--overwrite` replaces those labels. Say so if the file still exists; otherwise it closes with the upload.
7. **Seed endpoints**: closed. `POST /api/seed` needs `X-Seed-Secret` and refuses everyone while `SEED_SECRET` is unset (it is, on Cloud Run); `POST /api/seed/stotrams` needs the `stotrams:create` permission. Nothing to do unless a fresh database is to be seeded.
8. **Cleanup proposals** (nothing done; each is the owner's call):
   - Merged-by-squash remote branches, safe to delete: `claude/google-review-replies`, `fix/review-reply-templates`, `fix/review-sync-paging`, `fix/review-sync-speed`, `fix/devotee-signin-and-ticket-lookup`, `samagri-api`, `claude/new-session-etjmny`, `feat/live-blog-pagination`, `claude/temple-digital-presence-naming-rlyugg` (merged PRs #20 to #24, #31, #47, #48).
   - `feat/panchangam-day-shape`: PR #19 closed unmerged, superseded by #33 and the engine-only decision; also exists locally.
   - `claude/website-mobile-app-conversion-4w4ybb` (5 Sept, 12 commits, no pull request, 224 files different from `main`): an Android/APK conversion far behind `main`. Keep as a reference or delete; revive only as a fresh step if an app is wanted.
   - Local `main` is 12 commits behind `origin/main`; no local changes, so a fast-forward is safe (not done).
9. The README still says the frontend is on Vercel; it is on Cloudflare Pages. One-line docs fix for the next step that touches the README.

## Open pull requests

- #50, #51 and #52 (WhatsApp hardening): still open, but their changes are on `main` through #53, so they can be closed.

## Live

Master document: `sohum-contracts` docs/SOHUM_SUITE_AND_CLOUD_CONSOLE.md, section 3.1, row **spjrsd** (not re-read after the cut-over; it still says the cut-over is unfinished).

- **Frontend**: Cloudflare Pages project `cheruvugattu-web` since 2026-12-25, uploaded by hand until the GitHub workflow is set up, calling the Cloud Run backend. DNS at Cloudflare.
- **Backend**: Cloud Run `spjrsd-backend` (`sohum-509918`, `asia-south1`, revision `00005`) since 2026-10-25; the Render copy is suspended and not a fallback. No Cloud Build trigger yet (D), so merging does not deploy it.
- **Data**: MongoDB Atlas `sohum-cluster`, database `spjrsd`. Uploads: Cloudflare R2. Scheduled jobs: Cloud Scheduler for the daily blessings, and three GitHub Actions workflows calling `/api/cron/...`.
- **Backend build**: Cloud Run service built from `backend/Dockerfile` (Python 3.12, `uvicorn app.main:app` on `$PORT`), min 0, max 2 instances, 14 secrets in Secret Manager; moved from Render by spjrsd#48 (merged 2026-10-25) after Render suspended the old service on 2026-10-24 ("Free Tier Usage Exceeded"). Checked on the new address then: `/api/health` ok with database ok, `/api/sevas` 27 sevas, a cron endpoint refuses a call without the secret.
- **Frontend history**: moved off Vercel after the 12 Oct pause (owner-reported 2026-10-14) to Render, and off Render on 2026-12-25; the repository README still says Vercel.
- **Panchangam**: comes from the engine's yearly export (engine-only since 2026-10-01). New full panchangam page with six cards and upcoming festivals (spjrsd#33, #36), festival reminders ("Today" / "Tomorrow") in the ticker (spjrsd#35), all merged on 13 Oct. spjrsd#33 kept staff editing of panchangam entries as a fallback; the owner confirmed that on 2026-10-14 (decision in section 9 of the master document).
- **Reached only through Darshan** by an HMAC service endpoint (`GATEWAY_SERVICE_SECRET`, same value on both sides). `darshan-gateway` calls it through its `SPJRSD_BASE_URL`, changed to the Cloud Run address on 2026-10-25 (Desk · Darshan's ledger records that side).
- On `main` (checked in code): ticket-lookup leak and Google sign-in fixes (#20); seed endpoint protection; Google review replies (#21 to #24); seva samagri API (#47).
