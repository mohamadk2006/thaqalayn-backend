# Launch security: steps for you

Things only you can do (they need your accounts). Tick them off as you go.
Never paste keys or passwords into the chat — they go straight onto the server or into Coolify.

## 1. Backups to Cloudflare R2  ☐

The server side is ready (`/root/backup/backup.sh`); it only needs the R2 keys.

1. Open **dash.cloudflare.com** → **R2 Object Storage** (left menu).
   If it asks you to enable R2 / add a payment method, that's normal: the first 10 GB are free,
   we expect about **$1 a month**.
2. **Create bucket**
   - Name: `thaqalayn-backups`
   - Location: Automatic → **Create**
3. Back on the R2 page → **Manage API tokens** → **Create API token** (an *Account* token):
   - Name: `thaqalayn-server-backup`
   - Permissions: **Object Read & Write**
   - Specify bucket: **Apply to specific buckets only** → `thaqalayn-backups`
   - TTL: Forever → **Create**
4. Keep that page open: it shows the **Access Key ID** and **Secret Access Key** (the secret is
   shown only once). You also need the **Account ID** (R2 overview page, on the right).
5. In your Mac's terminal run:

   ```bash
   ssh -t root@187.127.73.238 /root/backup/set-r2-keys.sh
   ```

   It asks for the 4 values (the secret stays hidden while you type), saves them root-only, tests
   the connection and prints **R2 WORKS**.
6. Tell Claude "R2 works". Claude then runs the first backup, adds the 3 a.m. schedule and does a
   test restore.

What gets backed up:

| What | How often | Kept |
|---|---|---|
| Users, chats, sync, catalogue (database without the page-text tables), ~14 MB | daily | 35 days |
| Whole database (40 GB raw) | weekly, Friday night | 5 weeks |
| Book files, workbench drafts, website CMS data (~29 GB, only changes uploaded) | daily | changed/deleted versions 30 days |

## 2. Back up your SSH key  ☐

Password login to the server is now off (2026-12-19): only keys work. Keep a safe copy of your
Mac's `~/.ssh/` folder (encrypted backup or your password manager). In an emergency, Hostinger's
browser terminal (hPanel → VPS → Terminal) still works.

## 3. Admin username (Coolify)  ☐

After the security code is deployed, in Coolify → the **API** app → **Environment Variables**:

- Change `ADMIN_USERNAME` from `admin` to something not guessable (e.g. a word + digits).
  Keep the password as is (it's already strong) or change it too. Save → **Redeploy**.
- Your browser will ask for the admin login again; use the new name.

## 4. API docs (later)  ☐

`/docs` stays public for now because the website developer may use it. Once he no longer needs
it, add `API_DOCS=false` to the API app's environment variables in Coolify and Redeploy.
