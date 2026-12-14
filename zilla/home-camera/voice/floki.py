# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["sherpa-onnx==1.13.8", "sentencepiece==0.2.3", "sounddevice==0.5.6", "websockets==17.4"]
# ///
"""Listen for Floki on macOS and run the local Home Assistant voice pipeline."""

# ruff: noqa: T201

import argparse
from contextlib import suppress
from getpass import getpass
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urljoin
from urllib.request import urlopen

import audioop
import sentencepiece
import sherpa_onnx
import sounddevice
from websockets.sync.client import connect

RATE = 16000
COMMAND_SECONDS = 5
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
    tokens = " ".join(tokenizer.encode("FLOW KEY", out_type=str))
    with TemporaryDirectory() as directory:
        keywords = Path(directory) / "keywords.txt"
        keywords.write_text(f"{tokens} :3 #0.1 @Floki\n", encoding="utf-8")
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


def assist(audio, token):
    """Send one captured command to Assist and play the generated reply."""
    base = "http://localhost:8123"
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
                    "input": {"sample_rate": RATE},
                }
            )
        )
        audio_url = None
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
            elif event_type == "tts-end":
                audio_url = data["tts_output"]["url"]
            elif event_type == "run-end":
                break

    if audio_url:
        with TemporaryDirectory() as directory:
            audio_path = Path(directory) / "reply.mp3"
            with urlopen(urljoin(base, audio_url), timeout=15) as response:
                audio_path.write_bytes(response.read())
            subprocess.run(["afplay", str(audio_path)], check=True)


def main():
    """Test model loading or listen for local wake-word commands."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-model", action="store_true")
    args = parser.parse_args()
    if not MODEL_DIR.is_dir():
        parser.exit(1, "Run voice/download-wake-model.sh first.\n")
    spotter = build_spotter()
    if args.check_model:
        print("INT8 wake-word model loaded with keyword Floki")
        return

    token = os.environ.get("FLOKI_HA_TOKEN") or getpass("Home Assistant token: ")
    input_rate = int(sounddevice.query_devices(kind="input")["default_samplerate"])
    print("Listening for Floki. Pause for the prompt, then speak your command.")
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
            print("\aFloki is listening", flush=True)
            frames, _ = mic.read(input_rate * COMMAND_SECONDS)
            audio, _ = audioop.ratecv(bytes(frames), 2, 1, input_rate, RATE, None)
        try:
            assist(audio, token)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            print(f"Assist request failed: {error}", flush=True)


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        main()
