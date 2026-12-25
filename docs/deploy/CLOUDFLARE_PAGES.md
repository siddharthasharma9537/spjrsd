# Publishing the website to Cloudflare Pages

A merge to `main` that changes `frontend/**` builds the site and publishes it to the Cloudflare Pages project
`cheruvugattu-web` (`cheruvugattu.online` and `www`), through
[`deploy-website.yml`](../../.github/workflows/deploy-website.yml). It needs the one-time setup below first; until
then the run fails and the live site stays as it is.

Why a GitHub workflow: the project was made by direct upload, and Cloudflare does not let such a project be connected
to GitHub later ([Cloudflare docs](https://developers.cloudflare.com/pages/get-started/direct-upload/)). Connecting it
would mean a new project and moving the domains.

The run publishes nothing if `BACKEND_URL` or `GOOGLE_CLIENT_ID` is missing, if the build fails, or if the built site
contains `onrender.com`.

## One-time setup (owner)

The token goes straight from Cloudflare to GitHub. Never paste it in a chat, a file or a terminal.

1. **Create the token.** Cloudflare dashboard, the account that holds `cheruvugattu-web`, Manage Account,
   [Account API tokens](https://dash.cloudflare.com/?to=/:account/api-tokens), Create Token, Custom Token.
   Name: `spjrsd-github-pages`. Permission: **Account, Cloudflare Pages, Edit**, and nothing else. If it asks for account
   resources, choose only this account. Create it and copy it; Cloudflare shows it once. The permission covers every
   Pages project in the account; Cloudflare's guide offers no per-project choice.
2. **Copy the account ID.** Cloudflare dashboard, `cheruvugattu.online`, Overview, API section on the right.
3. **Save both in GitHub.** Repository
   [Settings, Secrets and variables, Actions](https://github.com/siddharthasharma9537/spjrsd/settings/secrets/actions),
   tab **Secrets**, New repository secret, twice:
   - `CLOUDFLARE_API_TOKEN`: the token from step 1
   - `CLOUDFLARE_ACCOUNT_ID`: the ID from step 2
4. **Add one variable.** Same page, tab **Variables**, New repository variable:
   - `GOOGLE_CLIENT_ID`: `540572007318-tmsptfb7u25hsu9tcma8gid1jiv7aask.apps.googleusercontent.com`
     (public; the value in the live site, and it must equal the server's `GOOGLE_CLIENT_ID`)

   `BACKEND_URL` is already there (`https://spjrsd-backend-zcjttwuqqa-el.a.run.app`); the scheduled jobs use it too.

## First run

1. After the workflow is on `main`: Actions, **Publish Website**, Run workflow, branch `main`.
   **This publishes to the live site.**
2. In Cloudflare, Workers & Pages, `cheruvugattu-web`, Deployments: the new deployment must be marked **Production**.
   If it says **Preview**, the project's production branch is not `main` and the live site did not change; that setting
   has to be corrected first (for a direct-upload project, only through Cloudflare's API).
3. Open `https://cheruvugattu.online/sevas` and check that the sevas are listed.

## Undo

In Cloudflare, `cheruvugattu-web`, Deployments, open the three-dot menu on the earlier production deployment and choose **Rollback to this deployment**.
The next merge that changes `frontend/**` publishes again, so revert the bad change on `main` too.

To stop publishing: GitHub, Actions, Publish Website, Disable workflow; or delete the token in Cloudflare.
