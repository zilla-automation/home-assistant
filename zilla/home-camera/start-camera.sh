#!/bin/bash
set -euo pipefail
exec ffmpeg -hide_banner -loglevel warning -f avfoundation \
  -framerate 30 -video_size 1280x720 -i "${1:-0}:none" -an \
  -c:v libx264 -pix_fmt yuv420p -preset ultrafast -tune zerolatency \
  -vf fps=10 -g 10 -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:18554/laptop
