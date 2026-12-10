# Seedbox Picker

**Everyday flow, all from the browser on your main PC:**
1. Download the .torrent from your tracker as usual.
2. Drag it onto the dashed box at the top of the page. It goes into the
   seedbox's `torrents_blackhole` folder and ruTorrent starts it.
3. Watch progress under "Downloading on seedbox" (and on the badges in `files/`).
   Items still downloading can't be ticked.
4. When it shows "✓ downloaded", tick it, choose library + drive, Copy.

Pick finished downloads on your seedbox from a web page and copy **only those**
into your Plex library. Runs on the Plex PC; you use it from any browser at home.

**Safety:** it never deletes or changes anything on the seedbox (the only thing it
writes there is new .torrent files into the watch folder, never replacing one), never overwrites
anything on the Plex PC (existing files are skipped and listed), and shows you a
confirmation of exactly what will be copied before it starts.

## One-time setup (on the Plex PC)

1. Install Python 3 from https://www.python.org/downloads/ and tick
   **"Add python.exe to PATH"** in the installer.
2. Put this `seedbox-picker` folder anywhere, for example `C:\SeedboxPicker`.
3. Double-click **start.bat**. The first time, it installs what it needs and opens
   `config.json` in Notepad. Set:
   - Your Movies, TV Shows, Anime and AudioBooks folders are already filled in
     from your Plex screenshots. Add or remove drives under `paths` if that changes
     (use double backslashes, e.g. `"G:\\1_movies"`).
   - Leave the seedbox section as is (it matches your FileZilla settings).
   Save and close Notepad, then double-click **start.bat** again.
4. It asks for your seedbox password once (same one FileZilla uses; in FileZilla's
   Site Manager you can't view it, so use the one from your Seedboxes.cc account).
   It's stored in Windows Credential Manager, not in any file.
5. When it says **Connected OK**, open `http://localhost:8765` on the Plex PC.

## Picking where things go

Choose the library, then the drive folder. Each folder shows its free space and
the one with the most room is pre-selected. The optional **Subfolder** box
suggests folders that already exist there (handy for adding an episode to a show
you already have, e.g. `Some Show/Season 02`). The copy refuses to start if the
drive doesn't have room plus 1 GB spare.

## Runs in the background

After the first `start.bat` (where you enter your seedbox password once), the app
moves itself to the background, with no window, and adds itself to Windows startup,
so it's always running. `stop.bat` stops it; `app.log` has its log. Running
`start.bat --console` runs it in a window instead (handy for troubleshooting).

## Using it from your main computer (no RustDesk needed day to day)

After the one-time setup above, make it start by itself on the Plex PC:
Win+R → `shell:startup` → put a shortcut to `start.bat` in that folder. From then
on you only ever use the browser on your main computer.

**If both PCs are on the same home network:**
- On the Plex PC run `ipconfig` and note the IPv4 address (e.g. `192.168.1.50`).
- On your main computer open `http://192.168.1.50:8765` and bookmark it.
- The first time, Windows Firewall on the Plex PC may ask about Python. Click
  **Allow** for *Private networks* only.

**If the PCs are in different places (different networks):** don't open ports on
your router. Instead install **Tailscale** (free) on both PCs and sign in to the
same account on each. The Plex PC gets an address like `100.x.y.z` (shown in the
Tailscale app). Open `http://100.x.y.z:8765` on your main computer and bookmark it.
Only your own devices can reach it.

Optional: set `"access_pin": "1234"` in config.json for an extra lock.

## Optional: automatic Plex scan after copying

Plex usually notices new files on its own. To trigger a scan right away:
- `plex.token`: your Plex token (see Plex's support article "Finding an
  authentication token / X-Plex-Token").
- `plex_section_id` for each library: open the library in Plex Web; the URL
  contains `source=N` or `/sections/N` — that number is the id.

## Search your trackers (Prowlarr on your main PC)

Searches run through **Prowlarr** on your main PC, so tracker traffic goes
through your main PC's VPN. The Plex PC only talks to Prowlarr on your home
network.

1. On your **main PC**, install Prowlarr from https://prowlarr.com (Windows
   installer, run as a service). It opens at `http://localhost:9696`; set a
   login for it when asked.
2. In Prowlarr: **Indexers → Add Indexer** → TorrentLeech, then IPTorrents.
   Enter your tracker details there (they stay in Prowlarr, on your main PC).
   Click **Test** on each.
3. In Prowlarr: **Settings → General** → copy the **API Key**.
4. In Seedbox Picker click **⚙ Settings**. The Prowlarr address is pre-filled
   with your main PC's address; paste the API key and Save. It should say
   "Connected to Prowlarr ✓".
5. If it can't connect: allow Prowlarr through Windows Firewall on your main PC
   (Private networks), and make sure your VPN's "Allow LAN access" / "Local
   network sharing" setting is on.

Then search, pick the library and drive on the right, and click **Get**. The
torrent goes to the seedbox, and when it finishes the app copies **just that
item** to the folder you chose (shown under "⚡ Auto-copy when finished"). You can
cancel an auto-copy any time; it never touches the seedbox.

Tip: your main PC's address can change after a router restart. If search stops
connecting, check ⚙ Settings.

## Automatic updates

This is already set up (⚙ Settings → Update source). The app checks for updates every time it starts and
shows a **✨ Update available** button in the page. Updates only replace the
app's own files: `config.json`, your saved passwords, the auto-copy list and
`start.bat` are never touched. The previous version is kept in
`previous_version\` just in case.

## Download progress (ruTorrent)

Progress comes from your ruTorrent page using the same username and password as
FTP. If the startup window says "download progress won't show (login not
accepted)", your ruTorrent login is different: set `"separate_login": true` under
`"rutorrent"` in config.json and restart; it'll ask for that password once.
Everything else works even without progress.

## Notes

- If the password changes: run `start.bat --reset-password`.
- Copies run one at a time. Files appear as `name.partial` while copying and are
  renamed when complete, so Plex never sees half-finished files.
- If you get a certificate error connecting, set
  `"allow_untrusted_certificate": true` (FileZilla may have asked you to trust
  the seedbox's certificate once, which is the same thing).
