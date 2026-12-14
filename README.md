# Plex Library Builder

A small web app for your Plex PC. Search Internet Archive or YouTube, or paste a link, and
save videos straight into your Plex library folders. Magnet links and torrents are handed to
**qBittorrent**. Use it from any browser at home.

Download only public domain or openly licensed videos, your own uploads, or videos the owner
allows; YouTube's terms generally prohibit downloading without permission.

**Safety:** it never deletes or overwrites anything in your library, and only saves into the
folders you list. Each torrent gets its own new folder.

## What you need

- A **Windows PC that runs Plex** (that's where this goes).
- **qBittorrent** on the same PC, for magnet links and torrents (free, https://www.qbittorrent.org).
- Optional: **Prowlarr** (free, https://prowlarr.com) to search your own indexers.

## Set up qBittorrent

In qBittorrent: **Tools → Options → Web UI**. Tick **Web User Interface**, set a username and
password, and click **Apply**. The address is normally `http://127.0.0.1:8080`.

Also recommended, under **Tools → Options → Downloads**: tick **Append .!qB extension to
incomplete files**, so Plex ignores files that are still downloading.

## Install (about 5 minutes)

1. On the Plex PC, open https://github.com/JMSToo/Plex-Library-Builder
2. Click the green **Code** button, then **Download ZIP**.
3. Unzip it somewhere permanent, for example `C:\PlexLibraryBuilder`.
4. Double-click **start.bat**.
   - If Windows shows "Windows protected your PC", click **More info → Run anyway**.
   - If Python isn't installed, it offers to install it. Press **Y**.
5. Your browser opens the setup page: connect qBittorrent, add your Plex library folders,
   and finish.
6. Done. The app runs in the background and starts with Windows. Open **http://localhost:8765**.

Already installed an older version? Open **⚙ Settings** at the bottom of the page and enter
your qBittorrent username and password.

## Using it

- Pick the library and folder, then paste a link or search.
- **Magnet links** go straight to qBittorrent, which downloads everything in them.
- **.torrent links and files** (and the **Torrent** button on Internet Archive results) let you
  tick which files to download first.
- Paste a web page to list the videos, magnet links and torrents on it.
- Results from **My indexers (Prowlarr)** can be sorted by seeders, date added, file size or indexer name, filtered to a single indexer, and show how old each one is.
- **Auto library:** when you press Get, the app works out whether it's a movie, TV show or anime and picks
  the matching library for you (a library counts as a match if its name has words like Movies, TV, Anime or
  Music). It reads the name (season and episode numbers, a year, release-group tags like `[SubsPlease]`)
  and, if you've added a TMDB key, checks TMDB too, which is more reliable. If you choose a library yourself
  before pressing Get, it leaves your choice alone. YouTube links are never guessed.
- **Cancel** stops a torrent in qBittorrent. Remove it there if you don't want it.
- When a torrent finishes, qBittorrent keeps sharing it according to your qBittorrent settings.
  Other peers can see your internet address.
- **Want list:** compare a Letterboxd or IMDb list with what's in your Plex folders.
- **Plex Watchlist:** in the Want list, the Watchlist buttons fill in your Plex Watchlist and show which
  of those you don't have yet. No key needed.
- **What am I missing?** Scans your Plex libraries and lists episodes missing from the shows you have,
  and movies missing from franchises you've started (for example, you have 1 and 2 but not 3). It needs a
  free TMDB key: make a free account at themoviedb.org, open Settings, then API, and paste the **API Key**
  into ⚙ Settings here. Plex must be running on this PC. Each result has **Find** (searches for it) and
  **Ignore** (hides it). Shows whose episodes are numbered differently on TMDB, like some anime, can show
  false gaps, so Ignore them. Only episodes that have already aired count.
- **Find everything missing:** **Find all** on a show searches for every missing episode and season at once and
  merges the results into one list (each result says which episode it was found for). Open **Every episode**
  on a show to see each season laid out: bright buttons are missing, dim ones you have, faint ones haven't
  aired yet. Click any episode to search for it, or **Search whole season** to look for a season pack.
- **Airing and pinned shows:** shows that are still airing get an **Airing** tag and the date of the next
  episode. **Pin** a show (or pin all the airing ones at once) and it moves to a **Pinned shows** list that
  is re-checked with fresh data every 6 hours while the app is running, or any time you press Check now.
- **What's popular:** browse trending, popular, new and top-rated movies and TV shows from TMDB (uses your
  TMDB key), and anime from AniList (no key needed): trending this week, this season, coming soon, most
  popular and top rated. Ones you already have in Plex are hidden (or marked, if you untick the box), and
  **Find** on a movie searches for it right away. On a TV show or anime it opens a dropdown with
  every season and episode: click an episode to search for it, or Search whole season (Search batch for anime)
  for a pack. Faint buttons haven't aired yet. If a list fails to load, press Try again.
- **Search by person:** in the same section, type an actor's or director's name, pick Actor or Director,
  and it lists their movies and shows that you don't have. Little-known titles are hidden by default, and
  one-off guest spots and talk-show appearances are left out. Uses the same TMDB key.

## Use it from another computer at home

1. On the Plex PC, run `ipconfig` and note the **IPv4 Address** (for example `192.168.1.50`).
2. On the other computer, open `http://192.168.1.50:8765`.
3. If it doesn't load, allow Python through Windows Firewall on **Private networks**.

Not on the same network? Don't open ports on your router. Use **Tailscale** (free).

## Everyday stuff

- **Stop it:** run `stop.bat`. **Start it again:** run `start.bat`.
- **Log:** `app.log` in the app folder.
- **Settings:** **⚙ Settings** on the page. Everything else is in `config.json`.
  To redo setup from scratch, stop the app and delete `config.json`.
- **Updates:** a glowing **Update** button shows when one is ready. Updates never touch your
  settings or passwords.
- Passwords are saved in Windows Credential Manager, never in a file.

## Optional: instant Plex scan

The app asks Plex to rescan after each download. If that fails, put your Plex token in
`config.json` under `plex.token`.
