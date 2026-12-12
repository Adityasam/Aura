from flask import Flask, request, Response, render_template, jsonify, render_template_string, send_file, send_from_directory
import requests
from flask_cors import CORS
import yt_dlp
import os
import io
import re
import sys
import glob
import shutil
import tempfile
import threading
import subprocess

# Windows box keeps ffmpeg here; elsewhere yt-dlp finds it on PATH
FFMPEG_LOCATION = 'C:\\ffmpeg\\bin'

# YouTube blocks this server's IP unless requests are logged in (cookies/*.txt, Netscape format)
# and can solve its JS challenges (Node + yt-dlp-ejs)
COOKIES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cookies')
NODE_PATH = '/opt/node22/bin/node'

def youtube_auth_opts():
    opts = {}
    cookies = sorted(glob.glob(os.path.join(COOKIES_DIR, '*.txt')))
    if cookies:
        opts['cookiefile'] = cookies[0]
    if os.path.exists(NODE_PATH):
        opts['js_runtimes'] = {'node': {'path': NODE_PATH}}
    return opts

app = Flask(__name__)
CORS(app)

@app.route('/')
def home():
    return render_template('index.html')

@app.route('/service-worker.js')
def service_worker():
    return send_from_directory('.', 'service-worker.js')

def format_duration(seconds):
    # seconds (int/float) -> "m:ss" or "h:mm:ss"; empty if unknown
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if s <= 0:
        return ""
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"

def get_search_results(query, search_type, limit=10):
    # yt-dlp uses 'ytsearch' for YouTube search.
    # For 'song', we search specifically on YouTube Music using its search URL.
    if search_type == 'song':
        # Appending 'official audio' often yields better metadata for songs in flat extraction
        search_url = f"ytsearch{limit}:{query} official audio"
    else:
        search_url = f"ytsearch{limit}:{query}"
    
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': True,
        'skip_download': True,
    }

    if search_type == 'song':
        # YouTube Music extraction sometimes needs a specific playlist items limit
        ydl_opts['playlist_items'] = '1-10'

    song_info = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            search_results = ydl.extract_info(search_url, download=False)
            
            entries = []
            if 'entries' in search_results:
                entries = search_results['entries']
            elif search_results.get('_type') == 'playlist':
                entries = search_results.get('entries', [])
            
            for entry in entries:
                if not entry: continue
                
                # Title often contains artist in YouTube Music results
                full_title = entry.get("title", "")
                artist = entry.get("uploader", "")
                song_name = full_title

                # yt-dlp metadata for music often puts artist in uploader or creator
                if not artist:
                    artist = entry.get("creator", "Unknown Artist")
                
                # Better thumbnail detection
                thumbnail = entry.get("thumbnail")
                if not thumbnail:
                    thumbnails = entry.get("thumbnails", [])
                    if thumbnails:
                        # Find the highest quality thumbnail
                        thumbnail = thumbnails[-1].get("url", "")
                
                # If thumbnail is still missing, try to construct it from ID
                if not thumbnail and entry.get("id"):
                    thumbnail = f"https://i.ytimg.com/vi/{entry.get('id')}/hqdefault.jpg"

                duration = entry.get("duration")
                song_info.append({
                    "song_name": song_name,
                    "artist_name": artist,
                    "image": thumbnail or "",
                    "id": entry.get("id", ""),
                    "category": search_type,
                    "resultType": search_type,
                    "duration": duration,
                    "duration_text": format_duration(duration)
                })
    except Exception as e:
        print(f"Search error ({search_type}): {str(e)}")
        # Fallback to standard search if music search fails
        if search_type == 'song':
            return get_search_results(f"{query} audio", 'video_as_song')
        song_info = []

    # If this was a fallback, rename resultType back to 'song'
    if search_type == 'video_as_song':
        for s in song_info:
            s['resultType'] = 'song'
            s['category'] = 'song'

    return song_info

def cors_thumbnail(songid, url):
    """YouTube's WebP thumbnails (i.ytimg.com/vi_webp/...) are sent without CORS headers, so the player
    (which loads cover art with crossOrigin) can't show or save them. The JPEG twins under /vi/ have CORS.
    Use the max-res JPEG when it exists, else hqdefault (present for every video)."""
    m = re.match(r'https://i\.ytimg\.com/vi(?:_webp)?/[\w-]+/(\w+)\.(?:webp|jpg)', url or '')
    if url and not m:
        return url                       # not a YouTube thumbnail (e.g. music album art): leave as is
    name = m.group(1) if m else 'maxresdefault'
    jpg = f"https://i.ytimg.com/vi/{songid}/{name}.jpg"
    try:
        if requests.head(jpg, timeout=5).status_code == 200:
            return jpg
    except requests.RequestException:
        pass
    return f"https://i.ytimg.com/vi/{songid}/hqdefault.jpg"


@app.route('/get_song_info', methods=['GET'])
def get_song_info():
    songid = request.args.get('id')
    if not songid:
        return jsonify({"error": "No ID provided"}), 400
    
    url = "https://www.youtube.com/watch?v=" + songid
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        **youtube_auth_opts(),
    }
    
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return jsonify({
                "song_name": info.get("title", "Unknown Song"),
                "artist_name": info.get("uploader", info.get("creator", "Unknown Artist")),
                "image": cors_thumbnail(songid, info.get("thumbnail", "")),
                "id": songid,
                "resultType": "song"
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/search', methods=['GET'])
def proxy():
    query = request.args.get('search')
    if not query:
        return jsonify({"song_list": []})

    # Fetch 10 songs and 20 videos to allow for deduplication
    songs = get_search_results(query, 'song', limit=10)
    videos = get_search_results(query, 'video', limit=20)

    # Track seen IDs to prevent duplicates
    # We prioritize songs, so we process them first
    seen_ids = set()
    final_songs = []
    final_videos = []

    # Add songs first (up to 10)
    for song in songs:
        if song['id'] not in seen_ids:
            if len(final_songs) < 10:
                final_songs.append(song)
                seen_ids.add(song['id'])

    # Add videos only if the ID hasn't been seen in songs (up to 10)
    for video in videos:
        if video['id'] not in seen_ids:
            if len(final_videos) < 10:
                final_videos.append(video)
                seen_ids.add(video['id'])

    # Combine for the final list
    deduplicated_list = final_songs + final_videos

    return jsonify({
        "url": "",
        "link_count": len(deduplicated_list),
        "links": [],
        "song_list": deduplicated_list
    })

@app.route("/load_song", methods=['GET'])
def load_song():
    songid = request.args.get("id")
    # Get the type from the request, default to 'song' (audio)
    request_type = request.args.get("type", "song")

    if not songid:
        return jsonify({"error": "No ID provided"}), 400

    url = "https://www.youtube.com/watch?v=" + songid
    ext = "mp4" if request_type == "video" else "m4a"
    mimetype = "video/mp4" if request_type == "video" else "audio/mp4"

    # Download into a throwaway temp dir, return bytes to the UI, delete on the way out.
    # Nothing is persisted server-side; the browser handles offline caching (IndexedDB).
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            ydl_opts = {
                'format': 'bestvideo+bestaudio/best' if request_type == 'video' else 'bestaudio/best',
                'outtmpl': os.path.join(tmpdir, f'{songid}.%(ext)s'),
                'quiet': True,
                'no_warnings': True,
            }
            if os.path.isdir(FFMPEG_LOCATION):
                ydl_opts['ffmpeg_location'] = FFMPEG_LOCATION
            ydl_opts.update(youtube_auth_opts())

            if request_type == 'song':
                ydl_opts['postprocessors'] = [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'm4a',
                }]
            else:
                ydl_opts['merge_output_format'] = 'mp4'

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            # Locate the produced file
            path = os.path.join(tmpdir, f"{songid}.{ext}")
            if not os.path.exists(path):
                matches = glob.glob(os.path.join(tmpdir, f"{songid}.*"))
                if not matches:
                    return jsonify({"error": "File not found after download"}), 500
                path = matches[0]

            # Read into memory before the temp dir is removed
            with open(path, "rb") as fh:
                data = io.BytesIO(fh.read())

        data.seek(0)
        return send_file(data, mimetype=mimetype, as_attachment=False,
                         download_name=f"{songid}.{ext}")

    except Exception as e:
        print(f"Error downloading {request_type}: {str(e)}")
        return jsonify({"error": str(e)}), 500


# ---------- Streaming song download ----------
# yt-dlp writes the audio to a pipe, ffmpeg re-wraps it as fragmented MP4 (fMP4) cut into ~10 s fragments, and
# each fragment is sent to the browser as soon as it exists. Nothing is written to disk on the server.
# The browser plays the fragments through MediaSource as they arrive and saves the whole file when it's done.
CHUNK_SECONDS = 10
YTDLP_BIN = os.path.join(os.path.dirname(sys.executable), 'yt-dlp')
FFMPEG_BIN = (os.path.join(FFMPEG_LOCATION, 'ffmpeg.exe') if os.path.isdir(FFMPEG_LOCATION)
              else shutil.which('ffmpeg') or 'ffmpeg')
YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}')


def ytdlp_cli_auth():
    # same cookies + JS runtime as the Python API calls (see youtube_auth_opts)
    opts, args = youtube_auth_opts(), []
    if 'cookiefile' in opts:
        args += ['--cookies', opts['cookiefile']]
    if 'js_runtimes' in opts:
        args += ['--js-runtimes', f"node:{opts['js_runtimes']['node']['path']}"]
    return args


def _kill(*procs):
    for p in procs:
        if p and p.poll() is None:
            p.kill()
    for p in procs:
        if p:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


@app.route("/stream_song", methods=['GET'])
def stream_song():
    songid = request.args.get("id", "")
    if not YOUTUBE_ID.fullmatch(songid):
        return jsonify({"error": "Invalid ID"}), 400

    # m4a (AAC) first: it is copied into the stream as-is; anything else (webm/opus) is re-encoded to AAC,
    # because every browser that has MediaSource can play AAC in MP4. bestaudio/best: bare bestaudio fails on
    # YouTube's SABR-only sessions.
    ytdlp = subprocess.Popen(
        [YTDLP_BIN, '-q', '--no-warnings', '--no-part', '--no-progress', '-f', 'bestaudio[ext=m4a]/bestaudio/best',
         *ytdlp_cli_auth(), '-o', '-', 'https://www.youtube.com/watch?v=' + songid],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ff = None
    try:
        head = ytdlp.stdout.read(4096)
        if not head:
            err = ytdlp.stderr.read().decode(errors='replace').strip().splitlines()
            ytdlp.wait()
            print(f"Error streaming song {songid}: {err[-1] if err else 'yt-dlp produced no audio'}")
            return jsonify({"error": err[-1] if err else "No audio received"}), 502

        threading.Thread(target=ytdlp.stderr.read, daemon=True).start()  # drain, so a chatty yt-dlp can't stall
        is_aac_mp4 = head[4:8] == b'ftyp'  # MP4/M4A container; YouTube's m4a audio is AAC
        ff = subprocess.Popen(
            [FFMPEG_BIN, '-hide_banner', '-loglevel', 'error', '-i', 'pipe:0', '-vn', '-map', '0:a:0',
             *(['-c:a', 'copy'] if is_aac_mp4 else ['-c:a', 'aac', '-b:a', '160k']),
             '-f', 'mp4', '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
             '-frag_duration', str(CHUNK_SECONDS * 1_000_000), '-flush_packets', '1', 'pipe:1'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def feed():
            # yt-dlp -> ffmpeg; runs in its own thread so reading ffmpeg's output never blocks on it
            try:
                ff.stdin.write(head)
                for block in iter(lambda: ytdlp.stdout.read(65536), b''):
                    ff.stdin.write(block)
            except (BrokenPipeError, ValueError, OSError):
                pass  # ffmpeg was stopped (listener left)
            finally:
                try:
                    ff.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=feed, daemon=True).start()

        first = ff.stdout.read1(65536)  # init segment (+ first fragment): proves the stream works before we say 200
        if not first:
            _kill(ytdlp, ff)
            return jsonify({"error": "Could not convert audio"}), 502
    except Exception as e:
        _kill(ytdlp, ff)
        print(f"Error streaming song {songid}: {e}")
        return jsonify({"error": str(e)}), 500

    def generate():
        try:
            yield first
            for block in iter(lambda: ff.stdout.read1(65536), b''):
                yield block
        finally:
            _kill(ytdlp, ff)  # also runs when the listener switches songs and the connection drops

    return Response(generate(), mimetype='audio/mp4', headers={
        'X-Accel-Buffering': 'no',   # nginx: pass chunks on immediately instead of buffering the whole response
        'Cache-Control': 'no-store',
    })


if __name__ == '__main__':
    app.run(debug=True, port=5000)
