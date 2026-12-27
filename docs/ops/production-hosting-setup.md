# Production hosting and secrets setup

This is the setup for step 1 of the launch plan: put the backend on Render, the
frontend on Vercel, and fill the environment values the first launch needs.

I cannot create accounts or click in a dashboard for you. This page says what is
already in the repo, what you must do, and which values you must get yourself.

## What is already in the repo

| Item | File | State |
|------|------|-------|
| Backend hosting definition | `render.yaml` | New. Creates `lexisense-backend` (Docker) and `lexisense-redis`. |
| Frontend hosting definition | `frontend/vercel.json` | Already there (Create React App, SPA rewrites). |
| CI deploy to Render | `.github/workflows/ci-cd.yml` | Already there. Runs only on `main`, only after tests pass. |
| CI deploy to Vercel | `.github/workflows/ci-cd.yml` | Already there. |
| Env templates | `.env.example`, `backend/.env.example`, `frontend/.env.example` | Already there. |

`render.yaml` sets a few non-secret values for you and marks each secret with
`sync: false`, so Render asks you for it in the dashboard. It also asks Render
to make `JWT_SECRET` itself with a strong random value. That value stays in
Render and is never written here.

Everything else comes from the code defaults: JWT algorithm and lifetime,
logging format, upload limit, Mongo pool size, proxy hop count, billing grace
days and tax behaviour. Do not set them at launch.

## 1. MongoDB Atlas (you)

1. Sign up at <https://cloud.mongodb.com> and make a project called `LexiSense`.
2. Create an **M10** cluster (M0 free is fine for a smoke test, not for launch).
   Pick **AWS** and region **us-west-2 (Oregon)** to match Render.
3. Database Access: add a user `lexisense_user` with a long password.
   Give it **Read and write to any database**.
4. Network Access: add the Render egress IPs, or `0.0.0.0/0` at first and tighten
   it later.
5. Clusters -> Connect -> Drivers -> Python. Copy the string and put your
   password in it. The database name at the end is `lexisense`.

Value to save: `DATABASE_URL`
(`mongodb+srv://lexisense_user:PASSWORD@cluster.xxxxx.mongodb.net/lexisense?retryWrites=true&w=majority`)

## 2. Render (you)

1. Sign up at <https://render.com> with the GitHub account that owns the repo.
2. Dashboard -> **New** -> **Blueprint** -> pick `austy854-gif/LexiSense`.
3. Render reads `render.yaml` and shows two services. Apply them.
4. Open `lexisense-backend` -> **Environment**. Fill each value marked as
   needing a value. The list is below.
5. Deploy once. The first deploy builds `backend/Dockerfile` and starts the API.
6. Copy the service URL, for example `https://lexisense-backend.onrender.com`.

Values to fill in the dashboard:

| Value | Meaning |
|-------|---------|
| `DATABASE_URL` | The Atlas string from step 1. |
| `OPENAI_API_KEY` | AI analysis. Without it AI features return an error. |
| `RESEND_API_KEY` | Invite and password-reset email. |
| `SENDER_EMAIL` | The From address, for example `LexiSense <no-reply@yourdomain.com>`. Until your domain is verified in Resend, only `onboarding@resend.dev` works, and it only delivers to your own address. |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET` | Contract uploads. Without them uploads fail (there is no mock storage). |
| `APP_URL`, `CORS_ORIGINS` | Leave empty now. Set them in step 4. |

`AWS_REGION` is set to `us-east-1` in `render.yaml`. Change it if your bucket is
in another region, or uploads fail with a signature error.

Later deploys come from CI, not from Render's own auto-deploy.
`render.yaml` turns auto-deploy off for this reason.

Note: the image starts 2 gunicorn workers on the `starter` plan (512 MB). That
keeps memory low. Rate limits stay correct because both workers share them
through `REDIS_URL`. Watch the memory graph in step 2. If the service restarts
by itself, lower `--workers` to 1 in `backend/Dockerfile`.

## 3. Vercel (you)

1. Sign up at <https://vercel.com> with the same GitHub account.
2. **Add New** -> **Project** -> import `austy854-gif/LexiSense`.
3. Set **Root Directory** to `frontend`. The framework is detected from
   `frontend/vercel.json`.
4. **Settings** -> **Environment Variables** -> add
   `REACT_APP_BACKEND_URL` = the Render URL from step 2.6.
   Put it in Production, Preview and Development.
   No trailing slash, no `/api/v1` suffix.
5. Deploy. Copy the production domain, for example
   `https://lexisense.vercel.app`.

## 4. Close the loop on Render (you)

The backend needs the frontend URL, and the frontend needs the backend URL, so
this comes last.

1. In Render -> `lexisense-backend` -> Environment, set:
   - `APP_URL` = `https://lexisense.vercel.app`
   - `CORS_ORIGINS` = `https://lexisense.vercel.app`
     (exact origin, no trailing slash, no `*`; add a custom domain here too,
     comma-separated, after the domain step)
2. Save. Render redeploys the API.
3. Check it: `curl https://lexisense-backend.onrender.com/api/v1/health`
   must answer 200, and `/api/v1/ready` must show the database as healthy.
   A missing `APP_URL` breaks links in email, and a missing `CORS_ORIGINS`
   stops the API from starting in production.

## 5. GitHub repository secrets (you)

CI deploys only when these exist. Add them at
**GitHub -> repo -> Settings -> Secrets and variables -> Actions**.

| Secret | Where to get it |
|--------|-----------------|
| `RENDER_API_KEY` | Render -> Account Settings -> API Keys |
| `RENDER_SERVICE_ID` | Render -> `lexisense-backend` -> Settings -> Service ID (`srv-...`) |
| `VERCEL_TOKEN` | Vercel -> Account Settings -> Tokens |
| `VERCEL_ORG_ID` | Vercel project -> Settings -> General -> Team ID |
| `VERCEL_PROJECT_ID` | Vercel project -> Settings -> General -> Project ID |
| `BACKEND_URL` | The Render URL (`https://lexisense-backend.onrender.com`) |

If a Render or Vercel secret is empty, that deploy step is skipped without an
error. The tests still run.

Optional: `OPENAI_API_KEY`, `RESEND_API_KEY`, `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_S3_BUCKET` as repository secrets. Only the
opt-in integration test job reads them (it needs the variable
`RUN_INTEGRATION_TESTS=true`). The unit and end-to-end tests do not.

## Values you must get yourself

These are account credentials or account IDs. Nobody can make them for you.

| Value | Service | Goes to |
|-------|---------|---------|
| `DATABASE_URL` | MongoDB Atlas | Render env |
| `OPENAI_API_KEY` | OpenAI | Render env |
| `RESEND_API_KEY` | Resend | Render env |
| `SENDER_EMAIL` | Resend (your verified domain) | Render env |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET` | AWS S3 | Render env |
| `RENDER_API_KEY`, `RENDER_SERVICE_ID` | Render | GitHub secrets |
| `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` | Vercel | GitHub secrets |
| `BACKEND_URL` | Render | GitHub secret |

Plus the two URLs you learn during setup: `APP_URL` and `CORS_ORIGINS` (Render),
and `REACT_APP_BACKEND_URL` (Vercel).

## Values the code sets for you (no action)

`DB_NAME=lexisense`, `ENVIRONMENT=production`, `PORT=8000`, `AWS_REGION=us-east-1`
and `REDIS_URL` (from the Render Key Value service) are in `render.yaml`.

`JWT_SECRET` is generated by Render on first deploy. Do not copy it into `.env`
files or CI.

## 6. Step 2 checklist: first real deploy and smoke test

Do these in order. Stop at the first failure and fix it before you go on.

### Before the deploy

- [ ] `render.yaml` and this page are on `main`.
- [ ] The six CI secrets in section 5 are in GitHub.
- [ ] `DATABASE_URL` points at the launch cluster and the Atlas IP allow list
      lets Render connect.

### Backend deploy

- [ ] Apply the Blueprint on Render. The build of `backend/Dockerfile` passes.
- [ ] The log shows `Listening at: http://0.0.0.0:8000` and two worker
      processes start.
- [ ] The log shows no startup error about `JWT_SECRET` or `CORS_ORIGINS`.
- [ ] `curl https://<backend>/api/v1/health` answers 200.
- [ ] `curl https://<backend>/api/v1/ready` shows the database as healthy.
      If it answers 503, the Atlas string or the IP allow list is wrong.
- [ ] The service URL uses HTTPS and the certificate is valid.

### Frontend deploy

- [ ] The Vercel project builds from `frontend` with no error.
- [ ] The production domain opens the sign-in page.
- [ ] The browser console has no CORS or mixed-content error.
- [ ] `REACT_APP_BACKEND_URL` has no trailing slash and no `/api/v1`.

### One real user path

Use a test account, not a real customer.

- [ ] Sign up. You reach the app.
- [ ] Log out and log in again.
- [ ] Upload a small contract. It uploads without an S3 error.
- [ ] Run one analysis. It returns a result and does not fail on the OpenAI key.
- [ ] Ask for a password reset. The email arrives from `SENDER_EMAIL`.
- [ ] Open the link in that email. It points at the Vercel domain, not localhost.

### Memory and limits

- [ ] Render -> `lexisense-backend` -> Metrics: memory stays well below 512 MB
      during the upload and the analysis.
- [ ] The instance count stays at 1 and there is no restart in the log.
- [ ] Repeat the login and the upload. Rate limits do not lock you out too soon.

### CI takes over

- [ ] Push a small change to `main`. Tests pass and `deploy-backend` and
      `deploy-frontend` run.
- [ ] Render shows the new deploy. Its trigger is still off, so CI is the only
      path that deploys.

### Record the result

Write the date, both URLs and the result of each block above in the launch
notes. This is the baseline for later steps.

## Not in this step

- Step 3: Resend domain verification (SPF and DKIM) in the Resend dashboard.
  After that, `SENDER_EMAIL` can use your domain and the approval-email webhook
  secret (`RESEND_WEBHOOK_SECRET`) can be added.
- Step 4: Stripe live mode. Add `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` and
  the six `STRIPE_PRICE_*` ids then, and set `BILLING_UI_ENABLED=true`.
  The billing webhook path is `https://<backend>/api/v1/webhooks/stripe`.
- Step 7: the Celery worker and beat process. `CELERY_BROKER_URL` and
  `CELERY_RESULT_BACKEND` default to `REDIS_URL`, so the existing Key Value
  service is enough.
- Step 8: Sentry. Add `SENTRY_DSN` on Render and `REACT_APP_SENTRY_DSN` on
  Vercel when you get there.
