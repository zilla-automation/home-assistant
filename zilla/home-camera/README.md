# Zilla home camera

This directory contains the Frigate webcam trial and its optional Telegram
alert service. Home Assistant connects to Frigate via its integration.

## Run the camera trial

This configuration uses an ARM64 Frigate image and the macOS AVFoundation
webcam capture script. Run these commands from this directory:

```sh
mkdir -p config media
cp -n frigate.example.yml config/config.yml
docker compose up -d
./start-camera.sh
```

Open http://localhost:15000 on the host. The capture runs in the foreground.
Press Ctrl+C to stop capturing, then run `docker compose down`.
Stop any older copy of the webcam stack first so it releases the ports.

For a cutover from an existing installation, stop that stack before copying
its local config and media here to preserve the face library and settings.
Keep the copied config and media in the ignored directories.

## Add Telegram alerts

Copy `telegram.env.example` to `telegram.env` with owner-only permissions.
Set the bot token, private chat ID, and comma-separated face labels exactly
as they appear in Frigate. The worker waits eight seconds for an approved
match before alerting on a tracked person. Frigate retains event snapshots
locally for one day by default. Video recording is disabled.

```sh
docker compose run --rm telegram --test
docker compose --profile telegram up -d
```

## Connect Home Assistant

Install the [Frigate integration](https://docs.frigate.video/integrations/home-assistant/)
and configure Home Assistant and Frigate to use the same MQTT broker. The
Compose broker and local Frigate UI are scoped to the Docker network and
loopback as applicable. For a separate Home Assistant host, arrange private
network access to Frigate and use a shared, authenticated MQTT broker.

## Recreate Floki on an Apple Silicon Mac

Use the [M1 setup guide](voice/README.md) for the Home Assistant container,
local speech models, Floki wake word, and optional Ollama conversation agent.
