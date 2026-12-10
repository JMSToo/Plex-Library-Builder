# Plex Library Builder

**No seedbox?** Click *I don't have a seedbox* during setup. The app then opens **Get videos**,
where you can search Internet Archive or YouTube (or paste a link,
including a page with video files), save into a Plex folder and
have Plex rescan. If you have a seedbox, the page is at `http://localhost:8765/get`. Download only public domain or openly licensed videos, your own uploads, or
videos the owner allows; YouTube's terms generally prohibit downloading without permission.

Pick finished downloads on your seedbox from a web page and copy **only those**
into your Plex library. No syncing, nothing copied that you didn't choose.
It runs quietly on your Plex PC, and you use it from any browser at home.

- Two panes: your seedbox on the left, your Plex folders on the right, a big button in the middle.
- Drag a `.torrent` onto the page to start it on the seedbox (needs ruTorrent).
- Optional: search your trackers through Prowlarr and click **Get**. It downloads on
  the seedbox, then copies just that item into the Plex folder you picked when it finishes.
- Updates itself.

**Safety:** it never deletes or changes anything on the seedbox, never overwrites
anything on the Plex PC (existing files are skipped), only copies into the folders you
list during setup, and shows you exactly what will be copied before it starts.

## What you need

- A **Windows PC that runs Plex** (that's where this goes).
- A **seedbox** you can reach with FTPS or SFTP. If you use FileZilla with it, you have
  everything: the server, port, type, username and password are in FileZilla's Site Manager
  (or your seedbox provider's welcome email).
- Optional: the **ruTorrent** web address of your seedbox (for download progress, drag-and-drop
  torrents and the Get button).
- Optional: **Prowlarr** (free, https://prowlarr.com) if you want tracker search.

## Install (about 5 minutes)

1. On the Plex PC, open https://github.com/JMSToo/Plex-Library-Builder
2. Click the green **Code** button, then **Download ZIP**.
3. Unzip it somewhere permanent, for example `C:\PlexLibraryBuilder`
   (not inside Downloads or Program Files).
4. Double-click **start.bat**.
   - If Windows shows "Windows protected your PC", click **More info → Run anyway**.
   - If Python isn't installed, it offers to install it. Press **Y**. If it then asks you
     to run start.bat again, do that.
5. Your browser opens the **setup page**. Fill in the four steps:
   1. **Seedbox**: server, FTPS or SFTP, port, username, password. Click **Test connection**.
   2. **ruTorrent** (optional): its web address, and optionally the seedbox folder new
      downloads should go to.
   3. **Plex libraries**: add Movies, TV Shows, etc., and pick the folder(s) on this PC
      where each one lives.
   4. **Prowlarr** (optional), then **Finish setup**.
6. Done. The app now runs in the background and starts with Windows by itself.
   Open **http://localhost:8765** on the Plex PC.

Passwords are saved in Windows Credential Manager on that PC, never in a file.

## Use it from another computer at home

1. On the Plex PC, open Command Prompt, run `ipconfig`, and note the **IPv4 Address**
   (for example `192.168.1.50`).
2. On your other computer, open `http://192.168.1.50:8765` and bookmark it.
3. If it doesn't load: on the Plex PC, Windows Firewall may have asked about Python.
   Allow it on **Private networks**. (Or run `start.bat --console` once and click Allow.)

Not on the same network? Don't open ports on your router. Install **Tailscale** (free)
on both PCs and use the Plex PC's Tailscale address instead.

## Tracker search with Prowlarr (optional)

1. Install Prowlarr on the PC you want searches to come from (e.g. the one with your VPN).
2. In Prowlarr: **Indexers → Add Indexer**, add your trackers and click **Test**.
3. In Prowlarr: **Settings → General**, copy the **API Key**.
4. In Plex Library Builder click **⚙ Settings**, enter Prowlarr's address
   (e.g. `http://192.168.1.20:9696`) and the API key, and Save.
5. If it can't connect, allow Prowlarr through that PC's firewall on Private networks and,
   if you use a VPN, turn on its "allow LAN access" option.

Then search, pick the library and drive on the right, and click **Get**.

## Magnet links and torrents (Get videos page)

- Paste a **magnet link** or a **.torrent address**, pick the video files, and download.
- Internet Archive results have a **Torrent** button next to **Get**.
- Paste a web page to list the magnet and torrent links on it.
- If Prowlarr is set up, choose **My indexers (magnets)** in the search box.
- These download **on the Plex PC itself**, not on a seedbox, so other peers can see your
  internet address. The app stops sharing as soon as a download finishes.
- The first time, the app downloads [aria2](https://aria2.github.io) into its `tools`
  folder. If Windows Firewall asks about it, allow it on **Private networks**.

## Everyday stuff

- **Stop it:** run `stop.bat`. **Start it again:** run `start.bat`.
- **Log:** `app.log` in the app folder.
- **Password changed:** run `start.bat --reset-password`.
- **Change settings:** most are in **⚙ Settings** on the page. Everything else is in
  `config.json` in the app folder (stop the app, edit, start it again).
  To redo setup from scratch, stop the app and delete `config.json`.
- **Updates:** when one is ready, a glowing **Update** button shows in the top-left
  corner. Updates only replace the app's own files, never your settings or passwords.
  To turn automatic updates off, clear **Update source** in ⚙ Settings.
- **Certificate error connecting:** tick "self-signed certificate" during setup, or set
  `"allow_untrusted_certificate": true` in `config.json`.
- Copies run one at a time and appear as `name.partial` until complete, so Plex never
  sees half-copied files. A copy won't start unless the drive has room plus 1 GB spare.

## Optional: instant Plex scan after copying

Plex usually notices new files by itself. To trigger a scan right away, put your
Plex token in `config.json` under `plex.token`, and each library's section number
(from the Plex Web URL, `source=N`) in `plex_section_id`.
