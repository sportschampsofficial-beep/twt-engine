# Running twt-meme-engine 24/7 (free)

Following this guide puts the engine on a free cloud server that is always on. It keeps running
when your computer is off, restarts by itself after a crash or a server reboot, and reports its
health to Telegram.

Expect about 30–45 minutes the first time. Afterwards you never need to touch it unless your X
cookies expire.

---

## What you'll get on Telegram

| Message | When |
|---|---|
| ✅ **engine is online** | Every time it starts, so you notice restarts |
| 🚨 **NEW MEME SIGNAL** | A watched account posts a token that passes the safety checks |
| 📊 **Signal #N result** | 15 min later: UP / DOWN / NEUTRAL |
| 💚 **Heartbeat** | Every 6 h: uptime, last successful X read, signals and win rate for the last 24 h |
| 🚨 **X feed is DOWN** | No successful X read for 30 min (usually expired cookies) |
| ✅ **X feed recovered** | When reading X works again |

**No heartbeat for 6+ hours means the server itself is down.** You can change these intervals in
`config/settings.yaml → engine`.

---

## Step 1: Create a free Oracle Cloud server

1. Sign up at **https://www.oracle.com/cloud/free/**. Oracle asks for a card to verify you, but
   "Always Free" resources are not charged.
   - Pick a **home region** close to you. It can't be changed later.
2. In the console, open **☰ → Compute → Instances → Create instance**.
3. **Image:** click *Change image* and choose **Canonical Ubuntu 24.04**.
   24.04 matters: it includes Python 3.12, and the engine needs 3.11 or newer.
4. **Shape:** click *Change shape* and pick one of these:
   - **Ampere → VM.Standard.A1.Flex**, 1 OCPU / 6 GB RAM (best option), or
   - **Specialty → VM.Standard.E2.1.Micro** (1 GB RAM). Plenty for this bot, and use it if A1
     says "Out of capacity".
5. **SSH keys:** choose *Generate a key pair* and **download the private key**. Keep the file
   safe, because it is your only way into the server.
6. Click **Create**. When the instance shows **Running**, copy its **Public IP address**.

> **Important: Oracle can reclaim idle free servers.** At the time of writing, Oracle may reclaim
> Always Free instances that stay mostly idle (around 20% usage) for 7 days, and this bot uses very
> little CPU. The reliable fix is to upgrade the account to **Pay As You Go** (Billing → Upgrade).
> You still pay nothing while you stay within the Always Free limits, and those accounts are not
> subject to idle reclamation. Check Oracle's current free-tier FAQ to confirm.

No firewall or port changes are needed. The engine only makes outgoing connections, to X,
DexScreener and Telegram.

---

## Step 2: Connect to the server

On **Mac/Linux** (Terminal) or **Windows** (PowerShell), run these commands, replacing the key
filename and the IP address with your own:

```bash
chmod 600 ~/Downloads/ssh-key-*.key
```

```bash
ssh -i ~/Downloads/ssh-key-2026-12-08.key ubuntu@YOUR.PUBLIC.IP
```

Type `yes` the first time. You're in when the prompt reads `ubuntu@...:~$`.

(On Windows, skip the `chmod` line. If `ssh` complains about key permissions, right-click the key
file → Properties → Security → leave only your own user.)

---

## Step 3: Install the engine

On the server:

```bash
git clone https://github.com/sportschampsofficial-beep/twt-engine.git
```

```bash
cd twt-engine && bash deploy/install.sh
```

The installer:
- installs Python;
- creates a virtual environment;
- installs the requirements;
- runs the test suite;
- creates `.env`;
- registers the **`twt-engine`** service, which starts on every boot and restarts after crashes.

> **If you made the GitHub repo private**, `git clone` asks for a username and password. Use your
> GitHub username, and as the password a token from GitHub → Settings → Developer settings →
> Personal access tokens → *Fine-grained*, with **Contents: Read-only** on this repo only.

---

## Step 4: Add your secrets

```bash
nano .env
```

Fill in:
- `TWITTER_ACCOUNTS=username:auth_token:ct0`. Copy the two cookies from a **burner** X account
  logged in on your browser (DevTools → Application → Cookies → https://x.com). Add more
  accounts separated by `;`: each account covers about 3 handles at a 60 s poll.
- `TELEGRAM_BOT_TOKEN`: from @BotFather → `/newbot`.
- `TELEGRAM_CHAT_ID`: send your bot any message, then open
  `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `"chat":{"id": ...}`.

Save with **Ctrl+O, Enter**, then exit with **Ctrl+X**.

Optionally, put the accounts you want to watch in `config/targets.json` (`nano config/targets.json`).

---

## Step 5: Start it

```bash
sudo systemctl restart twt-engine
```

```bash
journalctl -u twt-engine -f
```

You should see `twscrape pool ready`, then `Engine running`, and on Telegram the
**✅ engine is online** message. Press **Ctrl+C** to stop watching the logs; the engine keeps
running. You can now close the terminal and turn off your computer.

---

## Everyday commands (on the server)

| What | Command |
|---|---|
| Is it running? | `sudo systemctl status twt-engine` |
| Live logs | `journalctl -u twt-engine -f` |
| Logs from the last hour | `journalctl -u twt-engine --since "1 hour ago"` |
| Restart (after editing `.env` / config) | `sudo systemctl restart twt-engine` |
| Stop / start | `sudo systemctl stop twt-engine` / `sudo systemctl start twt-engine` |
| Performance stats | `cd ~/twt-engine && .venv/bin/python src/engine.py --stats` |
| Get the newest code from GitHub | `cd ~/twt-engine && bash deploy/update.sh` |

**Download your signal log to your computer.** Run this on your computer, not the server:

```bash
scp -i ~/Downloads/ssh-key-2026-12-08.key ubuntu@YOUR.PUBLIC.IP:twt-engine/data/signals.csv .
```

---

## Get the signals on your laptop (auto-updating text file)

The server keeps a simple log in `data/signals.txt`, newest first. Each signal looks like this:

```
2026-12-08 16:47 UTC | $BONK | POSITIVE
"$BONK is about to send DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
```

The mark is **POSITIVE** (price went up), **NEGATIVE** (went down), **NEUTRAL** (stayed flat) or
**PENDING** (not checked yet). The `laptop/` folder has scripts that copy it to your laptop
**every 5 minutes**, together with `signals.csv`, which has full details (price, contract address,
%) for Excel.

First, download the repo to your laptop: on GitHub, **Code → Download ZIP**, then unzip it.

**Windows**
1. Open `laptop\sync-signals.ps1` in Notepad and set `$ServerIP` and `$KeyPath` (your Oracle key).
2. In that folder, Shift + right-click → *Open PowerShell window here*, then run this to test it:
   ```
   powershell -ExecutionPolicy Bypass -File .\sync-signals.ps1
   ```
3. Make it automatic:
   ```
   powershell -ExecutionPolicy Bypass -File .\sync-signals.ps1 -Install
   ```
   The file is **Documents\twt-signals\signals.txt**.

**Mac / Linux**
1. Open `laptop/sync-signals.sh` and set `SERVER_IP` and `KEY_PATH`.
2. Test it with `bash sync-signals.sh`, then run `bash sync-signals.sh --install`.
   The file is **~/twt-signals/signals.txt**.

The copy only refreshes while your laptop is on. The server keeps recording around the clock, so
the first sync after you switch on brings everything up to date. Problems are written to
`sync.log` in the same folder. Remove the automatic sync with `-Uninstall` (Windows) or
`--uninstall` (Mac/Linux).

---

## When you get "🚨 X feed is DOWN"

X session cookies expire, or a burner gets locked. To fix it:
1. Log in to the burner in your browser. If X shows a lock or captcha, solve it.
2. Copy the fresh `auth_token` and `ct0` cookies.
3. On the server, run `nano ~/twt-engine/.env`, update `TWITTER_ACCOUNTS`, then run
   `sudo systemctl restart twt-engine`.

---

## Alternative: Docker

On any always-on machine with Docker (a VPS, a home server, a Raspberry Pi):

```bash
git clone https://github.com/sportschampsofficial-beep/twt-engine.git
```

```bash
cd twt-engine && cp .env.example .env && nano .env
```

```bash
docker compose up -d --build
```

```bash
docker compose logs -f
```

`restart: unless-stopped` brings the engine back after crashes and reboots. Data lives in `./data`.
