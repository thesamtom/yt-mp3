# YouTube to MP3 Downloader

A single-file Windows desktop app that saves audio from YouTube videos, playlists, and Mixes as **192 kbps MP3s** in your Downloads folder. It downloads audio-only streams and keeps the title and artist tags when available.

> [!NOTE]
> Only download content you own or have permission to download. The app does not bypass sign-in requirements, DRM, or other access restrictions.

## Quick start

1. On **64-bit Windows 10 or 11**, install [Python 3.10 or newer](https://www.python.org/downloads/windows/) with Tcl/Tk enabled.
2. Open [`youtube_downloader.py`](./youtube_downloader.py) on GitHub and click **Download raw file**. This is the only file you need.
3. In the folder where you saved the script, open PowerShell and run this command.

   ```powershell
   python .\youtube_downloader.py
   ```

4. When you see **Ready to download**, paste a YouTube link and click **Download**. Use **Open Download Folder** to view the results.

The first launch needs internet access and may take several minutes. Setup runs automatically without administrator privileges or permanent changes to your system PATH.

## Choosing what to download

| Link | What happens |
| --- | --- |
| Video, Short, or `youtu.be` link | Saves one MP3 directly in Downloads. |
| Playlist | Saves tracks in a subfolder named after the playlist. |
| YouTube Mix (`list=RD…`) | Shows **Maximum Mix tracks**, set to **25** by default. Saves tracks in a subfolder named after the Mix. |
| Video with a playlist or Mix attached | Choose **Yes** for the collection or **No** for just the video. |

**Parallel Downloads** lets you download 1, 2, **4** (default), or 8 tracks at once. Conversion runs alongside downloads. The app retries temporary network failures and slows down when YouTube limits requests.

**Mixes** can change as YouTube adds recommendations. The app reads up to your limit and calculates progress from the entries it finds. Duplicates and unavailable entries count toward that limit, so you may get fewer MP3s. This limit only applies to Mixes.

## Saved files

```text
Downloads/
├── Field Recording.mp3
└── Voice Notes/
    ├── Morning Walk.mp3
    └── മഴയുടെ ശബ്ദം.mp3
```

Filenames use the original title without track numbers or video IDs. The app preserves Unicode, replaces characters Windows disallows, and shortens long names when needed.

To retry failed tracks, paste the same link again. The app skips matching, valid MP3s and reports filename conflicts without overwriting files. The final summary shows download counts, elapsed time, and the output folder.

## Troubleshooting

| Problem | What to try |
| --- | --- |
| PowerShell cannot find `python` | Try `py .\youtube_downloader.py` in the script folder. |
| The Mix has no starting video | Open the Mix on YouTube and copy the full watch link containing both `v=` and `list=RD…`. |
| A track is private or unavailable | Check the download details. Other accessible tracks can still finish. |
| Two tracks have the same filename | Move or rename the existing file, then retry the other video using its individual link. |
| YouTube reports HTTP 429 | Let the app finish its retries. If the limit persists, wait before retrying with fewer parallel downloads. |

For detailed errors, launch the app from PowerShell and keep the window open. The console shows dependency versions, yt-dlp messages, and exception tracebacks.

## Automatic setup

The app reuses compatible tools and installs missing dependencies under `%LOCALAPPDATA%\YouTubeToMP3`.

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) handles audio downloads. It uses Deno or Node.js. Setup installs Deno if neither runtime is compatible.
- FFmpeg converts audio to MP3, and FFprobe checks the result. Setup verifies the [Gyan Windows build](https://www.gyan.dev/ffmpeg/builds/) against its published SHA-256 checksum before extraction.
