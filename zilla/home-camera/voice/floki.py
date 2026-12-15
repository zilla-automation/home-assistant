# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["sherpa-onnx==1.13.8", "sentencepiece==0.2.3", "sounddevice==0.5.6", "websockets==17.4", "PyChromecast==14.1.1", "webrtcvad-wheels==2.0.14.post1"]
# ///
"""Listen for Floki on macOS and run the local Home Assistant voice pipeline."""

# ruff: noqa: T201

import argparse
from contextlib import ExitStack, contextmanager, suppress
from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from uuid import uuid4
import wave

import audioop
import pychromecast
from pychromecast.error import ChromecastConnectionError
import sentencepiece
import sherpa_onnx
import sounddevice
import webrtcvad
from websockets.sync.client import connect

RATE = 16000
COMMAND_SECONDS = 10
SPEECH_START_TICKS = 35
SPEECH_END_TICKS = 6
VAD_FRAME_BYTES = RATE * 2 // 50
MODEL_DIR = (
    Path(__file__).resolve().parents[1]
    / "voice-models"
    / "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
)


def build_spotter():
    """Load the INT8 model and tokenize the custom keyword."""
    tokenizer = sentencepiece.SentencePieceProcessor(
        model_file=str(MODEL_DIR / "bpe.model")
    )
    pronunciations = {
        "FLOW KEY": 4,
        "FLO KEY": 3,
        "FLOKI": 3,
        "FLOCKY": 2.5,
    }
    with TemporaryDirectory() as directory:
        keywords = Path(directory) / "keywords.txt"
        keywords.write_text(
            "".join(
                f"{' '.join(tokenizer.encode(phrase, out_type=str))} :{score} #0.1 @Floki\n"
                for phrase, score in pronunciations.items()
            ),
            encoding="utf-8",
        )
        suffix = "epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        return sherpa_onnx.KeywordSpotter(
            tokens=str(MODEL_DIR / "tokens.txt"),
            encoder=str(MODEL_DIR / f"encoder-{suffix}"),
            decoder=str(MODEL_DIR / f"decoder-{suffix}"),
            joiner=str(MODEL_DIR / f"joiner-{suffix}"),
            keywords_file=str(keywords),
            num_threads=1,
        )


def detect(spotter, stream, pcm):
    """Feed one chunk and return the decoded keyword, if present."""
    samples = memoryview(pcm).cast("h")
    stream.accept_waveform(RATE, [sample / 32768 for sample in samples])
    while spotter.is_ready(stream):
        spotter.decode_stream(stream)
        keyword = spotter.get_result(stream)
        if keyword:
            return keyword
    return ""


@contextmanager
def connect_speaker(speaker_name):
    """Keep a connection to the selected Cast speaker while Floki is running."""
    speakers, browser = pychromecast.get_listed_chromecasts(
        friendly_names=[speaker_name], discovery_timeout=6
    )
    try:
        if len(speakers) != 1:
            raise RuntimeError(f"Expected one Cast speaker named {speaker_name!r}")
        speaker = speakers[0]
        speaker.wait(timeout=8)
        yield speaker
    finally:
        if len(speakers) == 1:
            speakers[0].disconnect()
        browser.stop_discovery()


def cast_reply(speaker, audio, content_type, *, started=None):
    """Serve the current reply and wait for the speaker to finish playing it."""
    speaker_ip = speaker.cast_info.host
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect((speaker_ip, speaker.cast_info.port))
        local_ip = route.getsockname()[0]

    path = f"/{uuid4().hex}/reply"
    fetched = Event()
    streaming = not isinstance(audio, bytes)
    stream_failed = Event()
    stream_claim = Lock()

    class ReplyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.client_address[0] != speaker_ip or self.path != path:
                self.send_error(404)
                return
            if streaming and not stream_claim.acquire(blocking=False):
                self.send_error(409)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if streaming:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            try:
                if streaming:
                    for chunk in audio:
                        self.wfile.write(
                            f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                        )
                        fetched.set()
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(audio)
                    fetched.set()
            except (OSError, RuntimeError, subprocess.SubprocessError) as _error:
                stream_failed.set()
                self.close_connection = True

        def log_message(self, format, *args):
            pass

    controller = speaker.media_controller
    with ThreadingHTTPServer((local_ip, 0), ReplyHandler) as server:
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            media_url = f"http://{local_ip}:{server.server_port}{path}"
            controller.play_media(
                media_url,
                content_type,
                stream_type="LIVE" if streaming else "BUFFERED",
                title="Floki",
            )
            if not fetched.wait(timeout=12):
                raise RuntimeError(f"{speaker.name} did not fetch the reply")
            deadline = monotonic() + 90
            playing = False
            while monotonic() < deadline:
                if stream_failed.is_set():
                    raise RuntimeError("Google Cast audio transfer stopped")
                status = controller.status
                if (
                    status.content_id == media_url
                    and status.player_state == "PLAYING"
                    and not playing
                ):
                    playing = True
                    if started is not None:
                        print(
                            f"Floki timing: voice to speaker {monotonic() - started:.1f}s",
                            flush=True,
                        )
                if (
                    status.content_id == media_url
                    and status.player_state == "IDLE"
                    and status.idle_reason
                ):
                    if status.idle_reason != "FINISHED":
                        raise RuntimeError(
                            f"{speaker.name} stopped the reply ({status.idle_reason})"
                        )
                    print(f"Floki reply finished on {speaker.name}", flush=True)
                    return
                sleep(0.25)
            raise RuntimeError(f"{speaker.name} did not confirm playback finished")
        finally:
            server.shutdown()


def capture_command(mic, input_rate):
    """Record a command, ending after a brief pause once speech has started."""
    vad = webrtcvad.Vad(1)
    chunks = []
    conversion = None
    heard_speech = False
    voiced_ticks = 0
    quiet_ticks = 0
    for tick in range(COMMAND_SECONDS * 10):
        frames, _ = mic.read(input_rate // 10)
        pcm, conversion = audioop.ratecv(
            bytes(frames), 2, 1, input_rate, RATE, conversion
        )
        chunks.append(pcm)
        voiced = (
            sum(
                vad.is_speech(pcm[offset : offset + VAD_FRAME_BYTES], RATE)
                for offset in range(0, len(pcm) - VAD_FRAME_BYTES + 1, VAD_FRAME_BYTES)
            )
            >= 2
        )

        if voiced:
            voiced_ticks += 1
            quiet_ticks = 0
            if voiced_ticks >= 2:
                heard_speech = True
        elif heard_speech:
            quiet_ticks += 1
            if quiet_ticks >= SPEECH_END_TICKS:
                break
        elif tick >= SPEECH_START_TICKS:
            return b""

    return b"".join(chunks) if heard_speech else b""


def codex_request(reply_text, token, *, stream=False):
    """Build a request containing only the finished reply text."""
    payload = json.dumps(
        {"text": reply_text, "voice": "spruce", "language": "en-US"}
    ).encode()
    url = "http://127.0.0.1:8787/v1/synthesize"
    return Request(
        url + ("/stream" if stream else ""),
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )


def play_codex_locally(reply_text, token, *, started):
    """Feed streamed speech to the Mac audio output in short blocks."""
    with (
        urlopen(codex_request(reply_text, token, stream=True), timeout=38) as source,
        wave.open(source, "rb") as audio,
    ):
        if audio.getnchannels() != 1 or audio.getsampwidth() != 2:
            raise RuntimeError("Codex Voice returned an unsupported audio format")
        input_rate = audio.getframerate()
        output_rate = int(
            sounddevice.query_devices(kind="output")["default_samplerate"]
        )
        block_size = input_rate // 5
        if not (chunk := audio.readframes(block_size)):
            raise RuntimeError("Codex Voice returned no stream audio")

        conversion = None
        with sounddevice.RawOutputStream(
            samplerate=output_rate, channels=1, dtype="int16"
        ) as output:
            while chunk:
                pcm, conversion = audioop.ratecv(
                    chunk, 2, 1, input_rate, output_rate, conversion
                )
                if started is not None:
                    latency = monotonic() - started + output.latency
                    print(
                        f"Floki timing: voice to Mac speakers {latency:.1f}s",
                        flush=True,
                    )
                    started = None
                output.write(pcm)
                chunk = audio.readframes(block_size)
        print("Floki reply finished on the Mac speakers", flush=True)


@contextmanager
def stream_codex(reply_text, token):
    """Encode streaming bridge WAV as progressive MP3 for Google Cast."""
    with (
        urlopen(codex_request(reply_text, token, stream=True), timeout=38) as source,
        subprocess.Popen(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-probesize",
                "2048",
                "-analyzeduration",
                "0",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                "-write_xing",
                "0",
                "-flush_packets",
                "1",
                "-f",
                "mp3",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as encoder,
    ):
        errors = []

        def feed():
            try:
                with encoder.stdin as writer:
                    while chunk := source.read1(4096):
                        writer.write(chunk)
                        writer.flush()
            except (OSError, ValueError) as error:
                errors.append(error)

        feeder = Thread(target=feed, daemon=True)
        feeder.start()
        try:
            first = encoder.stdout.read1(4096)
            if not first:
                raise RuntimeError("Codex Voice returned no stream audio")

            def remaining():
                while chunk := encoder.stdout.read1(4096):
                    yield chunk
                if encoder.wait(timeout=3) or errors:
                    raise RuntimeError("Codex Voice audio stream ended early")

            yield chain((first,), remaining())
        finally:
            if encoder.poll() is None:
                encoder.kill()


def assist(audio, token, speaker=None, codex_voice_token=None):
    """Send one captured command to Assist and play the generated reply."""
    base = "http://localhost:8123"
    started = monotonic()
    transcribed_at = None
    with connect("ws://localhost:8123/api/websocket", open_timeout=5) as socket:
        json.loads(socket.recv(timeout=5))
        socket.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(socket.recv(timeout=5))["type"] != "auth_ok":
            raise RuntimeError("Home Assistant rejected the token")
        socket.send(
            json.dumps(
                {
                    "id": 1,
                    "type": "assist_pipeline/run",
                    "start_stage": "stt",
                    "end_stage": "tts",
                    "input": {"sample_rate": RATE, "no_vad": True},
                }
            )
        )
        audio_url = None
        reply_text = None
        while True:
            message = json.loads(socket.recv(timeout=45))
            if message["type"] == "result" and not message["success"]:
                raise RuntimeError(message["error"]["message"])
            event = message.get("event", {})
            event_type = event.get("type")
            data = event.get("data", {})
            if event_type == "run-start":
                prefix = bytes([data["runner_data"]["stt_binary_handler_id"]])
                for offset in range(0, len(audio), 3200):
                    socket.send(prefix + audio[offset : offset + 3200])
                socket.send(prefix)
            elif event_type == "error":
                raise RuntimeError(data.get("message", "Assist pipeline failed"))
            elif event_type == "stt-end":
                transcribed_at = monotonic()
            elif event_type == "intent-end":
                if transcribed_at is not None:
                    print(
                        f"Floki timing: transcription {transcribed_at - started:.1f}s, "
                        f"reply generation {monotonic() - transcribed_at:.1f}s",
                        flush=True,
                    )
                reply_text = (
                    data["intent_output"]["response"]
                    .get("speech", {})
                    .get("plain", {})
                    .get("speech")
                )
            elif event_type == "tts-end":
                audio_url = data["tts_output"]["url"]
            elif event_type == "run-end":
                break

    if codex_voice_token and reply_text:
        try:
            voice_started = monotonic()
            if speaker:
                with stream_codex(reply_text, codex_voice_token) as chunks:
                    cast_reply(speaker, chunks, "audio/mpeg", started=voice_started)
            else:
                play_codex_locally(reply_text, codex_voice_token, started=voice_started)
        except (
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
            wave.Error,
            EOFError,
            sounddevice.PortAudioError,
        ) as error:
            print(f"Codex Voice unavailable; using local speech: {error}", flush=True)
        else:
            return
    if audio_url is None:
        return
    with urlopen(urljoin(base, audio_url), timeout=15) as response:
        reply = response.read()
        content_type = response.headers.get_content_type()
    if speaker:
        cast_reply(speaker, reply, content_type)
    else:
        with TemporaryDirectory() as directory:
            extension = "wav" if content_type == "audio/wav" else "mp3"
            audio_path = Path(directory) / f"reply.{extension}"
            audio_path.write_bytes(reply)
            subprocess.run(["afplay", str(audio_path)], check=True)


def main():
    """Test model loading or listen for local wake-word commands."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-model", action="store_true")
    parser.add_argument("--cast-speaker", help="Google Cast device display name")
    parser.add_argument(
        "--codex-voice-token-file",
        type=Path,
        help="Read the local Codex Voice bridge token from this file",
    )
    args = parser.parse_args()
    if not MODEL_DIR.is_dir():
        parser.exit(1, "Run voice/download-wake-model.sh first.\n")
    spotter = build_spotter()
    if args.check_model:
        print("INT8 wake-word model loaded with keyword Floki")
        return

    token = os.environ.get("FLOKI_HA_TOKEN") or getpass("Home Assistant token: ")
    codex_token = (
        args.codex_voice_token_file.read_text(encoding="utf-8").strip()
        if args.codex_voice_token_file
        else None
    )
    input_rate = int(sounddevice.query_devices(kind="input")["default_samplerate"])
    print("Listening for Floki. Pause for the prompt, then speak your command.")
    speaker = None
    with ExitStack() as connections:
        while True:
            with sounddevice.RawInputStream(
                samplerate=input_rate, channels=1, dtype="int16"
            ) as mic:
                stream = spotter.create_stream()
                conversion = None
                while True:
                    frames, _ = mic.read(input_rate // 10)
                    pcm, conversion = audioop.ratecv(
                        bytes(frames), 2, 1, input_rate, RATE, conversion
                    )
                    if detect(spotter, stream, pcm):
                        break
                print("Floki is listening", flush=True)
                with subprocess.Popen(["afplay", "/System/Library/Sounds/Pop.aiff"]):
                    capture_started = monotonic()
                    audio = capture_command(mic, input_rate)
                if not audio:
                    print("Floki did not hear a command", flush=True)
                    continue
                print(
                    f"Floki timing: recording {monotonic() - capture_started:.1f}s",
                    flush=True,
                )
                peak = audioop.max(audio, 2)
                if 0 < peak < 10000:
                    audio = audioop.mul(audio, 2, min(4, 10000 / peak))
            try:
                if args.cast_speaker and speaker is None:
                    speaker = connections.enter_context(
                        connect_speaker(args.cast_speaker)
                    )
                assist(audio, token, speaker, codex_token)
            except (
                OSError,
                RuntimeError,
                subprocess.CalledProcessError,
                ChromecastConnectionError,
            ) as error:
                print(f"Assist request failed: {error}", flush=True)


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        main()
