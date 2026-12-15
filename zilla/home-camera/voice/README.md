# Floki on an M1 MacBook

This deployment keeps camera inference, wake-word detection, transcription,
and speech synthesis on your equipment. Telegram sends selected snapshots to
Telegram when you enable that profile.

## Start Home Assistant and the local voice services

Install Colima, Docker with Compose, FFmpeg, and uv on the Mac. Start Colima
with the macOS Virtualization framework and allocate about 4 GB for the
containers to start. Run the following from `zilla/home-camera`:

```sh
mkdir -p config media home-assistant-data
cp -n frigate.example.yml config/config.yml
docker compose --profile home --profile voice up -d
```

Open [Home Assistant](http://localhost:8123) and restore your backup during
onboarding if you want to transfer your account and dashboard. The Home
Assistant, Frigate configuration, and media directories are ignored by Git.
Copy the original Frigate config and media after stopping the old stack to
preserve enrolled faces and event data. Use the parent README to restore
Telegram privately. Run `./start-camera.sh` for the Mac webcam or update
Frigate's configuration for the Tapo's local stream.

In **Settings → Devices & services**, add **Wyoming Protocol** twice:

| Service | Host | Port | Model loaded on first run |
| --- | --- | --- | --- |
| Speech recognition | `whisper` | 10300 | Faster Whisper `tiny-int8`, English |
| Spoken replies | `piper` | 10200 | Piper `en_US-lessac-medium` |

In **Settings → Voice assistants**, name the default assistant **Floki**.
Keep **Home Assistant** as the conversation agent, choose **faster-whisper**
and **piper**, and save. Reload the page and try the Assist microphone first.

For the camera dashboard, install the [Frigate integration][frigate] into
Home Assistant's `custom_components/frigate` directory from the
[5.16.0 release][frigate-release], restart Home Assistant, and add it with
`http://frigate:5000`. Add **MQTT** with host `mosquitto`, port `1883`.

## Listen for Floki

The wake model is the 3.3-million-parameter English sherpa-onnx Zipformer.
The script fetches the upstream archive (about 18 MB), verifies its SHA-256,
and uses the INT8 weights with a single CPU thread. No separate cloud service
or training account is required. [Upstream model documentation][sherpa]

```sh
./voice/download-wake-model.sh
uv run --script voice/floki.py --check-model
uv run --script voice/floki.py
```

Create a Home Assistant long-lived access token in your local profile and
enter it at the hidden prompt. The script also accepts `FLOKI_HA_TOKEN` from
your process environment. Keep tokens and backups outside the repository.
Give the terminal microphone permission when macOS asks. Say **Floki**,
wait for the MacBook's short chime, then speak your command. The listener
detects a short pause to end the command, with a ten-second cap, and plays
the reply through the Mac.
Keep the Mac awake and the terminal process running for hands-free use.
Ctrl+C stops the listener.

## Optional local conversation model

Run [Ollama for macOS][ollama-mac] on the host to use Apple Silicon
acceleration. Pull the Home Assistant-recommended small model:

```sh
ollama pull qwen3:4b-instruct
```

On Colima, verify that Home Assistant can reach Ollama over the VM's host
route before adding the [Ollama integration][ollama-ha]:

```sh
docker compose --profile home exec homeassistant python3 -c \
  'import urllib.request; print(urllib.request.urlopen("http://host.lima.internal:11434/api/tags", timeout=5).status)'
```

Use `http://host.lima.internal:11434` as the integration URL if the check
passes. If it fails, keep Ollama on loopback and use a private host-to-VM
connection before proceeding. Ollama's port should stay off the public
internet. Add an Ollama conversation agent, select `qwen3:4b-instruct`,
and start with a **2,048-token** context. Keep Floki's built-in agent for
straightforward home commands while testing a separate Ollama conversation
agent for open-ended questions. On an 8 GB M1, run the model on demand,
check memory pressure with Frigate active, and leave device control with
the built-in agent. On a 16 GB M1, test the two workloads together before
increasing the context. Keep locks out of model-controlled tools.

[frigate]: https://docs.frigate.video/integrations/home-assistant/
[frigate-release]: https://github.com/blakeblackshear/frigate-hass-integration/releases/tag/v5.16.0
[sherpa]: https://k2-fsa.github.io/sherpa/onnx/kws/index.html
[ollama-mac]: https://docs.ollama.com/macos
[ollama-ha]: https://www.home-assistant.io/integrations/ollama/

## Play Floki's replies through Google Home

Keep the Mac and speaker on the same local network. Run the same listener
with the speaker's exact Google Home display name:

```sh
uv run --script voice/floki.py --cast-speaker "Living Room speaker"
```

The MacBook microphone still detects the wake word and captures the command.
The Mac serves only the current spoken reply to the selected speaker through
a short-lived local HTTP endpoint. Floki keeps the Cast connection open between
replies and waits for playback to finish before listening again. The speaker
may chime again if its receiver closes while idle. Home Assistant can stay on
localhost.
Start the listener without `--cast-speaker` to use the MacBook speakers.

## Optional Codex subscription voice on the Mac

Floki can send the finished Home Assistant reply text to an experimental
[Codex Voice bridge](https://github.com/AurelioB/ha-codex-voice) on localhost.
The Mac still captures the wake word, Whisper transcribes the command, and the
existing Home Assistant or Qwen agent writes the reply. The bridge uses
Codex's experimental Realtime transport for speech synthesis only.

Use the bridge from commit
[`065413f`](https://github.com/AurelioB/ha-codex-voice/tree/065413f517ee9150b5bdce47cd685212db169bf9).
Follow its bridge setup with a separate, file-backed Codex login, a private
bridge token file, and the bridge bound to `127.0.0.1:8787`. Leave the device
token unset. The current Home Assistant installation uses the bridge directly
through the Mac listener because the optional Home Assistant component failed
to load on this version. Keep Piper configured in the Home Assistant pipeline.

```sh
uv run --script voice/floki.py --cast-speaker "Living Room speaker" \
  --codex-voice-token-file voice-models/codex-voice/bridge.token
```

The listener uses the Spruce voice. For Google Cast, FFmpeg encodes the
bridge’s audio as streaming MP3 so the speaker can start before synthesis
finishes. Without `--cast-speaker`, the listener streams the reply directly
to the Mac's default audio output. If synthesis fails or the bridge is offline,
the same reply plays through Piper. Omit the token-file option for local-only
speech. The Codex login and bridge token are local secrets.
