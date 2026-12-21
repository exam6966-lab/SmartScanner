# Updating and testing remote updates

1. Set `GITHUB_REPO=exam6966-lab/SmartScanner` in `/etc/smartscanner/config.env` (or Settings > Updates).
2. Commit, then create a GitHub Release tagged `v<VERSION>` (the `VERSION` file holds the number).
3. In SmartScanner: Settings > Updates > Check for Updates > Update Now. Progress: `/var/log/smartscanner-update.log`.
4. Verify the new version number, scans, users and settings are intact.

**Rollback test:** publish a release (for example `v9.9.9`) whose `app.py` raises an error on import. Apply it; the
health check fails (no answer on `/login` within 45 s) and the previous commit, `config.env` and database are restored
automatically. Delete the test release afterwards.

**First move from 1.0.0:** the 1.0.0 updater does not re-render the systemd unit. After the first OTA to 1.1.x run
`sudo ./install.sh` once (it enables port 80 and refreshes sudo permissions). Later updates do this automatically.
