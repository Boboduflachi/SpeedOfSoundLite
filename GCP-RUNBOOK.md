# Running Soundtst on a Google Cloud free-trial VM — the short version

For a short burst (a few days). Total trial cost for the window: a few dollars
of the $300 credit. **Never click "Activate"/"Upgrade"** in the console —
that converts the trial to a paid account. While the trial is active, your
card cannot be charged; worst case of doing nothing is the VM stops when
the trial ends.

## 1. Console prep (about 10 minutes, once)

1. Go to <https://console.cloud.google.com> → **Billing → Overview**.
   Confirm it says **Free Trial** and note the days/credit remaining.
2. **Billing → Budgets → Create budget:** $50, alert by email to you.
   (Tripwire only — it emails, it doesn't block. If it ever fires, check
   the Overview still says "Free Trial".)
3. **Compute Engine → VM instances → Create instance:**
   - Name: `soundtst`
   - Region/zone: `us-central1` / `a`
   - Machine type: **e2-medium** (2 vCPU, 4 GB) — plenty for ffmpeg renders
   - Boot disk: **Debian 12**, **20 GB**, Balanced persistent disk
   - External IP: Ephemeral (default, free while running)
   - Firewall: add a rule allowing **TCP 8000 from 0.0.0.0/0**
     (named e.g. `soundtst-app`). The default SSH rule (port 22) exists;
     leaving it is acceptable for a few days, restricting it to your IP is better.
   - Create. Wait until the status is green.

## 2. First commands on the VM (SSH button in the console, paste all of this)

```bash
sudo apt-get update && sudo apt-get install -y git docker.io curl
sudo systemctl enable --now docker
git clone -b arena/faafc672-soundtst https://github.com/Boboduflachi/soundtst.git ~/soundtst
cd ~/soundtst && ./deploy/setup-vm.sh
```

The script will ask for an admin password (write it down — it only seeds
the account on first boot), build the Docker image (first build takes a
few minutes: Python + ffmpeg), start the app, and print your URL:
`http://<VM_EXTERNAL_IP>:8000`.

If the repo is private, clone with a read-only token instead:

```bash
git clone -b arena/faafc672-soundtst "https://oauth2:<TOKEN>@github.com/Boboduflachi/soundtst.git" ~/soundtst
git -C ~/soundtst remote set-url origin https://github.com/Boboduflachi/soundtst.git
```

## 3. Verify (2 minutes)

1. Browse to the printed URL → log in as `admin` with the password you set.
2. **Settings → Security: change the password** to your real one.
3. Smoke test: Lite import → **Create sample test import** → Fetch next 5 →
   approve one sound (this exercises ffmpeg rendering inside the container).
4. Logs any time: `docker logs -f soundtst` (add `sudo` if docker complains).

To update later: `cd ~/soundtst && ./deploy/setup-vm.sh` again — it pulls
the branch, rebuilds, restarts, and keeps all data in `./data`.

## 4. Teardown (when the window is over — do not skip)

On the VM:

```bash
cd ~/soundtst && ./deploy/teardown.sh
```

This tarballs all app data (`data/`: database, uploads, exports) to
`~/soundtst-data-<timestamp>.tar.gz` and stops the container.
Download the tarball to your own machine (the script prints the exact
`gcloud compute scp` command), including any exported DBs you care about.

Then in the console: **Compute Engine → VM instances → ⋮ → Delete**, with
**"Delete boot disk"** on. Confirm under Billing that no resources are
running. Done — nothing left running, nothing left to spend credit.

## Notes

- **Why a VM and not Cloud Run:** the app uses SQLite + on-disk uploads and
  ffmpeg; a VM runs it unchanged. Cloud Run would need storage surgery.
- **Cost:** e2-medium + 20 GB disk ≈ $1/day. A 4-day window ≈ $4 of credit.
- **HTTPS/domain (optional):** only worth it if you have a domain for these
  few days — reserve a static IP, point an `A` record at it, and put Caddy
  in front (`reverse_proxy 127.0.0.1:8000`, automatic HTTPS). Plain
  `http://<IP>:8000` is fine for a short, password-protected trial window.
- **Password lost?** The env password only applies to a fresh data volume.
  Keep the backup tarball; restoring it onto a fresh VM brings everything
  back, password included (change it in Settings once in).
