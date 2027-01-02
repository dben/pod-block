"""A stand-in for a Whisper with OpenAI's transcription API, for the screenshots.

It is sent a piece of a made-up episode, finds where in the episodes that audio is, and answers with that part of
the script feeds.py wrote.

usage: transcriber.py SITE_DIR   (listens on 127.0.0.1:9000)
"""

import email
import hashlib
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SITE = Path(sys.argv[1])
SECOND = 16000 * 2  # bytes, as pod-block decodes an episode before it splits it


def samples(source, data=None):
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:a:0", "-f", "s16le", "-acodec",
                           "pcm_s16le", "-ar", "16000", "-ac", "1", "pipe:1"],
                          input=data, capture_output=True, check=True).stdout


def script(mp3):
    return json.loads((SITE / "script" / f"{hashlib.sha256(mp3.read_bytes()).hexdigest()}.json").read_text())


EPISODES = [(samples(mp3), script(mp3)["segments"]) for mp3 in sorted(SITE.glob("*/*.mp3"))]


def heard(piece):
    for audio, segments in EPISODES:
        at = audio.find(piece)
        if at < 0:
            continue
        start, end = at / SECOND, (at + len(piece)) / SECOND
        said = [s for s in segments if start <= s["start"] < end]
        return {"language": "english", "text": "".join(s["text"] for s in said),
                "segments": [{"start": s["start"] - start, "end": s["end"] - start, "text": s["text"]} for s in said],
                "words": [{"start": a - start, "end": b - start, "word": w} for s in said for a, b, w in s["words"]]}
    return None


class Transcriber(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        form = email.message_from_bytes(f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + body)
        sent = next(part for part in form.get_payload() if part.get_filename())
        found = heard(samples("pipe:0", sent.get_payload(decode=True)))
        answer = json.dumps(found or {"error": {"message": "not one of the made-up episodes"}}).encode()
        self.send_response(200 if found else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("127.0.0.1", 9000), Transcriber).serve_forever()
