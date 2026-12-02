# Deploying the hosted server

One VPS serves every office at `https://<host>/tribunais/mcp` (every court system and DJEN) plus
`https://<host>/advbox/mcp` and `https://<host>/juridiq/mcp` for the offices that use them; `https://<host>/mcp`
(everything at one URL) is deprecated and kept for existing setups (see `docs/hosted.md` for the design and
`docs/roadmap.md` for the order of the offices). Everything here is a script; the only manual
inputs are the VPS address, the domain (or none yet) and the CAPTCHA key.

| File | Runs on | Does |
|---|---|---|
| `push.sh` | our machine | `git archive HEAD` → VPS, then `install.sh` there. Only committed files travel. |
| `install.sh` | VPS (root) | packages, Google Chrome, LibreOffice, user `jurisync`, code in `/opt/jurisync/app` (root's, read-only for the service), `uv sync --extra captcha-ocr --extra pdf-ocr` as root, the OCR models in `/opt/jurisync/models`, vault key, systemd units, proxy. Idempotent: run again to update. |
| `set-secret.sh` | VPS (root) | stores `JURISYNC_VAULT_KEY` / `JURISYNC_CAPTCHA_API_KEY` as systemd credentials (`systemd-creds` encrypted when available). |
| `jurisync-admin` | VPS (root) | `jurisync-hosted` as user `jurisync` with the service's settings and credentials (installed in `/usr/local/bin`). |
| `check-office.sh` | VPS (root) | the first login of each portal of one office, one at a time, stopping at the first failure. |
| `backup.sh` + `systemd/jurisync-backup.timer` | VPS | daily store + vault + profiles tarball in `/var/backups/jurisync` (14 days; optional rclone copy). |
| `quick-tunnel.sh` + `systemd/jurisync-quicktunnel.service` | VPS | temporary `https://<random>.trycloudflare.com` while there is no domain. |
| `caddy/Caddyfile`, `cloudflared/config.yml.example` | VPS | HTTPS with a domain: Caddy (ports 80/443) or a named Cloudflare Tunnel (no open port). |
| `smoke_test.py` | anywhere | OAuth metadata, 401, sign-in, tools per office, isolation. No portal login. |

Layout on the VPS: code `/opt/jurisync/app` (with `.venv`; `root:jurisync`, the service only reads it), uv and any
Python it downloads in `/opt/jurisync/bin` and `/opt/jurisync/python`, OCR models `/opt/jurisync/models` (root's,
read-only for the service), settings `/etc/jurisync/jurisync.env` (no
secrets), state `/var/lib/jurisync/hosted` (`store.sqlite` in WAL mode, `vault/`), connector sessions and downloads
`/var/lib/jurisync/data` and `/var/lib/jurisync/downloaded_files` (`JURISYNC_STATE_DIR`), customer profiles
`/var/lib/jurisync/customers`, credentials `/etc/credstore.encrypted/` (or `/etc/credstore/`), backups
`/var/backups/jurisync`. The service writes only under `/var/lib/jurisync`.

## 1. Server (once; again for each update)

Ubuntu 24.04 x86_64, 2 vCPU / 4 GB at least (each Eproc password login is a headless Chrome; `JURISYNC_MAX_LOGINS=2`),
Brazilian region if possible (some portals challenge foreign datacenter IPs). From our machine, on a commit:

```bash
deploy/push.sh ubuntu@<vps> --proxy quick                                  # no domain yet: trycloudflare address
deploy/push.sh ubuntu@<vps> --proxy caddy --domain mcp.<dominio>.com.br    # domain pointing at the VPS (A record)
deploy/push.sh ubuntu@<vps> --proxy tunnel --domain mcp.<dominio>.com.br   # domain on Cloudflare, then cloudflared/
```

Before an update, record the running commit and take a fresh backup with
`sudo systemctl start jurisync-backup.service`. Keep its timestamp for an application rollback.
The installer stops the quick tunnel first, then the hosted service, before replacing the code. It runs
`jurisync-admin init` to migrate SQLite and starts the new service after migration succeeds. When kept in use,
the quick tunnel starts after the new service responds to its health check. For a manual update, stop any other
units that can restart the service and all processes serving the old version before replacing the code.

Then on the VPS:

```bash
sudo /opt/jurisync/app/deploy/set-secret.sh JURISYNC_CAPTCHA_API_KEY   # OpenRouter key (TJES WAF, TJTO image); typed, not echoed
sudo /opt/jurisync/app/deploy/set-secret.sh --reveal JURISYNC_VAULT_KEY # once: keep it in the password manager
sudo /opt/jurisync/app/deploy/set-secret.sh --generate JURISYNC_MONITOR_TOKEN   # monitoring API (/monitor, docs/hosted.md)
sudo systemctl restart jurisync-hosted
journalctl -u jurisync-quicktunnel -n 5                                  # the temporary address (quick tunnel only)
```

The initial vault key is generated on the server. Keep a secure copy to restore backups elsewhere. To replace
the key, follow the rotation procedure below. Moving from the quick tunnel to the domain is
`push.sh ... --proxy caddy --domain ...`:
the base URL changes, so each office adds the connector again.

### OCR of scanned PDFs

On by default. `install.sh` installs the `pdf-ocr` extra and fetches pdf-inspector's models once into
`/opt/jurisync/models` (`python -m jurisync.core.ocr`, checked by an offline read); the unit points
`PDF_INSPECTOR_MODEL_CACHE` there, and a document read never downloads. A scanned document is read up to
`JURISYNC_OCR_MAX_PAGES` pages (30) and `JURISYNC_OCR_SECONDS` (90). Kill switch: `JURISYNC_OCR=off` in
`/etc/jurisync/jurisync.env` and `systemctl restart jurisync-hosted`; scanned documents then come back as
`ocr_needed`, as they do when the models are missing (install.sh warns and goes on).

## 2. Offices

On our machine (the folder with `customers/<name>/.env`, A1 files and QR images), for the offices of the wave:

```bash
uv run jurisync-hosted provision export --out ~/rollout --passphrase-file ~/.config/jurisync/rollout.passphrase \
  --customers-dir ~/orca/jurisync/customers --customer victor fernanda herica
```

It prints, per office, the portals going to the server, the connectors, and what is left out and why (A3 token,
missing secrets, portals not served). An office whose `customers/<name>/settings.toml` has `[hosted] mode = "local"`
(barbara, cinthia: A3 on their own computers) gets no bundle, connectors or users; `apply` only records it, and
`check-office.sh` has nothing to test for it. `~/rollout/plan.json` has no values: add each office's lawyers to its `users`
list, then export again (users are kept). The passphrase file is created once (0600) and is never printed.

```bash
scp -r ~/rollout <vps>:/tmp/rollout
ssh <vps> 'sudo install -m 600 -o jurisync /dev/stdin /var/lib/jurisync/rollout.passphrase' < ~/.config/jurisync/rollout.passphrase
ssh <vps> 'sudo rsync -a --chown=jurisync:jurisync /tmp/rollout/ /var/lib/jurisync/rollout/ && rm -rf /tmp/rollout'
ssh -t <vps> sudo jurisync-admin provision apply /var/lib/jurisync/rollout \
  --passphrase-file /var/lib/jurisync/rollout.passphrase --office victor fernanda herica
ssh <vps> 'sudo shred -u /var/lib/jurisync/rollout.passphrase'
```

`apply` creates or updates each tenant (connectors from the plan), installs its profile, stores the bundle in the
vault without logging in, and creates the users with random passwords written to
a new `/var/lib/jurisync/hosted/new-user-passwords-<date>-<id>.txt` per run (0600; hand each one over through another
channel, then delete the file; no user is forced to replace that password, and anyone may choose a new one by ticking
"Quero trocar minha senha" on the sign-in page). Then, one office at a time, the first real login of each portal, from the VPS:

```bash
sudo /opt/jurisync/app/deploy/check-office.sh victor     # one login per portal, 30 s apart, stops at the first failure
```

## 3. Check

```bash
/opt/jurisync/app/.venv/bin/python /opt/jurisync/app/deploy/smoke_test.py https://<host>          # public checks
/opt/jurisync/app/.venv/bin/python /opt/jurisync/app/deploy/smoke_test.py https://<host> \
  --plan /var/lib/jurisync/rollout/plan.json --user advogada@victor.com.br=/root/victor.password --call-saved-searches
sudo jurisync-admin calls victor --limit 20
```

The smoke test signs in on `/tribunais/mcp` (only the office's court systems, no `advbox_*`/`juridiq_*` there), on
`/advbox/mcp` and `/juridiq/mcp` for an office that has them (that system's tools only) and on the deprecated `/mcp`.

In Claude (Settings → Connectors → Add custom connector) or ChatGPT (developer mode connector), add "Jurisync
Tribunais" at `https://<host>/tribunais/mcp` and, for an office with ADVBOX or Juridiq, "Jurisync ADVBOX" at
`https://<host>/advbox/mcp` / "Jurisync Juridiq" at `https://<host>/juridiq/mcp` (the office's `endpoints` in
`plan.json`); the sign-in page asks for the user's e-mail and password, once per connector. After Claude and ChatGPT have both
signed in once, set `JURISYNC_REQUIRE_TOKEN_RESOURCE=1` in `/etc/jurisync/jurisync.env` and restart.

## Rotate the vault master key

1. Stop the hosted service and pause other hosted administration commands. Run the backup and verify that you can
   recover the current vault key from your password manager.

   ```bash
   sudo systemctl stop jurisync-hosted
   sudo /opt/jurisync/app/deploy/backup.sh
   sudo jurisync-admin vault prepare --out /var/lib/jurisync/hosted/vault-rotate.credential
   sudo sh -c '/opt/jurisync/app/deploy/set-secret.sh JURISYNC_VAULT_KEY < /var/lib/jurisync/hosted/vault-rotate.credential'
   sudo systemctl start jurisync-hosted
   ```

   Keep a secure copy of the two-key credential before removing the temporary file. The service and new
   administration commands now write only with the new key and read with both. The rotation below can run while
   requests are served.

2. Run `sudo jurisync-admin vault rotate`. It reciphers vault entries, user MFA secrets, and encrypted filing
   process numbers and authors, and recalculates their HMACs. It also updates the seals for portal login cooldowns that
   still match the office's credentials. Every office commits independently. If interrupted, rerun the same command
   with the same installed credential. A completed office remains readable, including if interrupted while removing
   the transitional copy of its vault file.

   Jobs created before encrypted process numbers were available only have a HMAC. If the command lists a missing
   job ID, get the number from the authorized original record and place it in a private JSON file readable by
   the `jurisync` user (mode 0600). The format is an object mapping opaque job IDs to the exact original strings.
   Resume with `sudo jurisync-admin vault rotate --process-map /path/to/private-map.json`.
   The command verifies each supplied number against the stored HMAC and leaves an unresolved office on its
   previous versions. Remove the temporary map when done. Keep the old key installed while any job is unresolved.

   For jobs with only an author HMAC, rotation first tries the office's registered users. If the original author
   is absent, pass `--author-map /path/to/private-authors.json` with the same file protections. Map each reported
   job ID to the exact original authenticated subject. Rotation verifies the subject against the stored HMAC.

3. After `vault rotate` succeeds, stop the service and pause hosted administration commands for the final switch.
   The retirement check refuses to export a single-key credential while the database or any vault entry still
   needs rotation. It also refuses while a valid filing confirmation still depends on a previous key. Users can
   submit with those confirmations during the transition. For confirmations left pending, wait up to five minutes
   for them to expire and retry retirement. Users can confirm the same draft again after expiration.

   ```bash
   sudo systemctl stop jurisync-hosted
   sudo jurisync-admin vault retire --out /var/lib/jurisync/hosted/vault-active.credential
   sudo sh -c '/opt/jurisync/app/deploy/set-secret.sh JURISYNC_VAULT_KEY < /var/lib/jurisync/hosted/vault-active.credential'
   sudo systemctl start jurisync-hosted
   sudo /opt/jurisync/app/deploy/backup.sh
   ```

   Save the new active key in the password manager and remove the temporary credential files. Retain the previous
   key offline while you keep backups that require it. A backup taken during rotation can require both keys.

## Restore

```bash
sudo systemctl stop jurisync-hosted
sudo tar -xzf /var/backups/jurisync/jurisync-<stamp>.tar.gz -C /tmp
sudo rm -f /var/lib/jurisync/hosted/store.sqlite-wal /var/lib/jurisync/hosted/store.sqlite-shm  # the old WAL is not the backup's
sudo rsync -a /tmp/jurisync-<stamp>/store.sqlite /tmp/jurisync-<stamp>/vault /var/lib/jurisync/hosted/
sudo rsync -a /tmp/jurisync-<stamp>/customers/ /var/lib/jurisync/customers/
sudo chown -R jurisync:jurisync /var/lib/jurisync
sudo jurisync-admin init >/dev/null && sudo systemctl start jurisync-hosted
```

On a new VPS, after `install.sh` generates its first key, install the credential that matches the backup before
restoring. `sudo deploy/set-secret.sh JURISYNC_VAULT_KEY` accepts the credential without echo or from a private
file on stdin. For a backup taken during rotation, install the saved two-key credential and rerun `vault rotate`.

### Roll back an application version

Pair the previous commit with the SQLite database and entire `vault/` directory from the same pre-upgrade
backup, along with the compatible vault credential saved separately for that backup. The upgrade writes v2
vault envelopes that the previous release cannot read. Restoring the snapshot discards later database and vault
changes. Prepare the previous code archive from your checkout and copy the installer
from the current checkout separately, so it can enforce the stop, migrate and start order with the old code.

```bash
git archive --format=tar.gz -o jurisync-previous.tar.gz "$PREVIOUS_COMMIT"
scp jurisync-previous.tar.gz deploy/install.sh "$VPS:"
```

On the VPS, stop any additional units that can start the app. Set `STAMP` to the pre-upgrade backup's
timestamp and run this block together. It stops the quick tunnel if present, stops the hosted service and
backups, and requires the hosted service to be inactive before touching the store. Adjust the store and backup
paths if you configured different directories.

```bash
(
  set -euo pipefail
  : "${STAMP:?Set STAMP to the backup timestamp}"
  tunnel=$(sudo systemctl list-units --all --full --plain --no-legend jurisync-quicktunnel.service)
  if [[ -n "$tunnel" ]]; then
    sudo systemctl stop jurisync-quicktunnel.service
  fi
  sudo systemctl stop jurisync-hosted.service jurisync-backup.timer jurisync-backup.service
  state=$(sudo systemctl is-active jurisync-hosted.service) || test "$?" -eq 3
  if [[ "$state" != inactive ]]; then
    echo "Expected jurisync-hosted.service to be inactive, got: $state" >&2
    exit 1
  fi
  restore=$(mktemp -d)
  trap 'sudo rm -rf "$restore"' EXIT
  sudo tar -xzf "/var/backups/jurisync/jurisync-$STAMP.tar.gz" -C "$restore"
  snapshot="$restore/jurisync-$STAMP"
  sudo sqlite3 "$snapshot/store.sqlite" 'pragma integrity_check' | grep -qx ok
  sudo /opt/jurisync/app/deploy/set-secret.sh JURISYNC_VAULT_KEY  # enter the credential saved for this backup
  sudo mkdir -p "$snapshot/vault"  # backups of an empty vault may omit the directory
  sudo install -d -m 0700 -o jurisync -g jurisync /var/lib/jurisync/hosted/vault
  sudo rsync -a --delete --chown=jurisync:jurisync "$snapshot/vault/" /var/lib/jurisync/hosted/vault/
  sudo rm -f /var/lib/jurisync/hosted/store.sqlite-wal /var/lib/jurisync/hosted/store.sqlite-shm
  sudo install -m 0600 -o jurisync -g jurisync "$snapshot/store.sqlite" /var/lib/jurisync/hosted/store.sqlite
)
```

After the restore succeeds, run the copied installer with the previous archive and the proxy options for the VPS.
Use `--proxy quick` if the quick tunnel should come back. For example, on a VPS using a domain with Caddy:

```bash
sudo bash "$HOME/install.sh" --archive "$HOME/jurisync-previous.tar.gz" --proxy caddy --domain "$DOMAIN"
```

Check `/healthz` on the public URL after startup.
