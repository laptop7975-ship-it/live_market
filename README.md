# ORB dashboard: free website (GitHub + Vercel, no card)

A private, password-protected website for the NSE opening-range dashboard that works from your
phone with your PC switched off.

- **GitHub Actions** (free) scans the Nifty 500 every ~10 minutes, 9:35 AM to 3:05 PM IST on weekdays,
  and saves the result in this repo's `data` branch.
- **Vercel** (free Hobby plan) serves the website: the list, the exit plan, the replay, the budget and
  the risk check, behind your password.

**Limits of the free version (compared with the PC version):**
- Nifty 500 only (not all 2,400 NSE stocks), to stay inside GitHub's 2,000 free minutes a month.
- GitHub often starts scheduled scans **5–15 minutes late** and sometimes skips one. Signals are staler.
- Yahoo Finance or NSE may block GitHub's or Vercel's servers. You only find out after setup.
- The backtest covers up to 40 stocks of the latest scan (Vercel stops a request after 60 seconds).
- It never places orders. This is not financial advice.

---

## 1. GitHub account and repository (you)

1. Sign up at https://github.com/signup (free, no card).
2. Click **+** (top right) → **New repository**.
   - Name: `orb-dashboard`
   - Select **Private**
   - Do **not** add a README, .gitignore or license.
   - Click **Create repository**.
3. Tell Claude your GitHub user name. Claude commits this folder and pushes it.
   The first push opens a browser window: sign in to GitHub there and click **Authorize**.

## 2. A token so the website can save settings and start scans (you)

1. Open https://github.com/settings/personal-access-tokens/new
2. **Token name:** `orb-dashboard`. **Expiration:** 1 year (set a reminder to renew it).
3. **Repository access:** **Only select repositories** → `orb-dashboard`.
4. **Permissions → Repository permissions:**
   - **Contents:** Read and write
   - **Actions:** Read and write
5. Click **Generate token** and copy it (it starts with `github_pat_`). It is shown only once.
   Paste it only into Vercel in the next step, never into a chat.

## 3. Vercel (you)

1. Sign up at https://vercel.com/signup → **Continue with GitHub** → choose the **Hobby** (free) plan.
2. **Add New… → Project** → **Import** `orb-dashboard`.
   (If it isn't listed: **Adjust GitHub App Permissions** → allow the `orb-dashboard` repo.)
3. **Framework Preset:** Other. Leave the build settings empty.
4. Open **Environment Variables** and add three:

   | Name | Value |
   |---|---|
   | `DASH_PASSWORD` | your dashboard password (the same one as on your PC, 8+ characters) |
   | `GH_TOKEN` | the `github_pat_…` token from step 2 |
   | `GH_REPO` | `your-github-user-name/orb-dashboard` |

5. Click **Deploy**. After about a minute you get a link like `https://orb-dashboard-abc.vercel.app`.

## 4. First test

1. Open the Vercel link on your phone. User name: anything. Password: your dashboard password.
2. It says "No scan yet" until the first scan. To run one now: type a past time in the replay box
   (for example `2026-12-01 10:15`, last 5 trading days only) and tap **Scan now**.
   Or on GitHub: your repo → **Actions** → **scan** → **Run workflow**.
3. After 2–3 minutes the list appears. Tap a stock to see its plan, budget and risk check.
4. If the scan shows an error about Yahoo or NSE, tell Claude: those sites may be blocking GitHub.

From then on it scans by itself every market day. Bookmark the link on your phone.

## Updating later

After Claude changes the dashboard on your PC:

```powershell
powershell -ExecutionPolicy Bypass -File C:\Users\LENOVO\Videos\trade\scripts\build_cloud.ps1
```

Then commit and push `cloud\`. Vercel redeploys by itself. Settings and the trade journal saved on
the website are kept in `trader/in/` in the repo and don't trigger a redeploy.
