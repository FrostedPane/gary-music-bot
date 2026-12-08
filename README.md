# Discord YouTube Music Bot

Plays music from YouTube in your Discord voice channel using slash commands.

## Commands

| Command | What it does |
|---|---|
| `/play <song or link>` | Type a song name to get the top 5 YouTube results and pick one with the buttons (only you see the list), or paste a YouTube video or playlist link to queue it straight away. |
| `/skip` | Skip the current song. Instant for whoever requested it, for DJs (moderators, or anyone with a role named **DJ**), or when 2 or fewer people are listening; otherwise it's a vote, and a majority of listeners skips it |
| `/skipto <number>` | Jump to that song in the queue, skipping everything before it (DJs, or 2 or fewer listening) |
| `/back` | Play the previous song again |
| `/seek <time>` | Jump within the song: `1:30` goes there, `+30` / `-15` skips ahead / back by seconds |
| `/pause` / `/resume` | Pause or resume |
| `/stop` | Stop and clear the queue |
| `/queue` | Show what's coming up |
| `/nowplaying` | Show the current song, a progress bar, and its link |
| `/remove <number>` | Remove a song from the queue |
| `/shuffle` | Shuffle the queue |
| `/loop` | Repeat the current song (toggle) |
| `/volume <1-100>` | Set volume |
| `/leave` | Disconnect |

The bot leaves automatically when everyone else leaves the voice channel, or after 5 minutes with nothing queued.

Songs start playing while they download, and the next 3 songs in the queue are prepared in the background so song changes are near-instant. Audio is kept in a fixed RAM budget (64 MB per server): already-played audio is freed as it goes, so even an 8-hour video uses no more memory than a short song.

## Setup

### 1. Install Python and FFmpeg
- **Python 3.10 or newer**: https://www.python.org/downloads/ (on Windows, tick "Add Python to PATH")
- **FFmpeg**:
  - Windows: `winget install ffmpeg` (then open a new terminal)
  - macOS: `brew install ffmpeg`
  - Linux: `sudo apt install ffmpeg`

Check that it worked: `ffmpeg -version`

### 2. Create the bot on Discord
1. Go to https://discord.com/developers/applications and click **New Application**.
2. Open **Bot**, click **Reset Token**, and copy the token.
3. Open **OAuth2 → URL Generator**:
   - Scopes: `bot` and `applications.commands`
   - Bot permissions: `Send Messages`, `Embed Links`, `Connect`, `Speak`
4. Open the generated URL and add the bot to your server.

### 3. Configure
Copy `.env.example` to `.env` and paste your token in:
```
DISCORD_TOKEN=your-token-here
GUILD_ID=your-server-id
```
`GUILD_ID` is optional but recommended, because it makes the slash commands appear immediately. To get it, turn on Developer Mode (Discord Settings → Advanced), then right-click your server → Copy Server ID.

### 4. Run it

**Recommended: in a locked-down container (Linux, with Podman).** In this folder:
```
./run.sh             # builds the image the first time, then starts the bot
podman logs -f music-bot    # watch it (Ctrl+C stops watching, the bot keeps running)
podman stop music-bot       # stop it
./run.sh rebuild     # after changing bot.py or requirements.lock
```
The container can't see any of your files, can't change itself, has no special privileges, and only gets the token at start-up (see the comments in `run.sh`). Every Python package is pinned to an exact version and checksum in `requirements.lock`.

Docker works too (Windows/macOS: Docker Desktop). Build once, then run with the same restrictions:
```
docker build -t music-bot -f Containerfile .
docker run -d --name music-bot --init --read-only --tmpfs /tmp:rw,nosuid,nodev,noexec,size=256m --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=256 --memory=768m --cpus=1.5 --env-file .env music-bot
```

**Without a container** (Python 3.10+ and FFmpeg installed):
```
python -m venv venv
venv\Scripts\activate        # Windows
source venv/bin/activate     # macOS / Linux
pip install --require-hashes -r requirements.lock   # or: pip install -r requirements.txt
python bot.py
```
When you see `Logged in as ...`, join a voice channel and type `/play` followed by a song name.

**Only run one copy per token.** If two computers run the bot with the same token, both answer every command. Whoever hosts it should be the only one running it.

## Troubleshooting

- **Songs won't load, or you get "Sign in to confirm you're not a bot"**: YouTube changes things often, so yt-dlp needs updating now and then. Regenerate the lock file (`pip-compile --generate-hashes --allow-unsafe --no-strip-extras -o requirements.lock requirements.txt`) and run `./run.sh rebuild`; without a container, `pip install -U "yt-dlp[default,deno]"`. If it keeps happening, YouTube may be blocking your IP (common on cloud servers), and running the bot from a home PC usually works.
- **Bot joins but there's no sound**: FFmpeg isn't installed, or it isn't on your PATH. Run `ffmpeg -version` in the same terminal you start the bot from.
- **Bot can't connect to voice / times out**: make sure `discord.py` is version 2.7.1 or newer. Discord has required end-to-end encrypted voice (DAVE) since March 2026, and older versions can't join.
- **Bot shows as speaking but nobody hears anything**: the `davey` package must be below 0.2 with discord.py 2.7.1 (already pinned in `requirements.txt`). davey 0.2 changed its API and discord.py 2.7.1 never finishes the encryption handshake with it.
- **Age-restricted videos are skipped**: YouTube only plays those to signed-in adult accounts. The bot isn't signed in.
- **Slash commands don't show up**: set `GUILD_ID` in `.env` and restart the bot, or wait up to an hour for global commands to sync.

## Note
Streaming YouTube audio this way isn't allowed by YouTube's Terms of Service. Big public music bots have been shut down over it. For a private bot on your own server, people rarely run into trouble, but don't make it public or charge for it.
