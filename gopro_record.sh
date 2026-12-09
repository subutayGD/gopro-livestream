#!/usr/bin/env bash
# Record the GoPro RTMP stream to MP4 files on this PC.
#
#   ./gopro_record.sh start     # start recording in the background
#   ./gopro_record.sh stop      # stop recording (current file is closed cleanly)
#   ./gopro_record.sh status    # running? which files?
#
# Files: $GOPRO_REC_DIR (default ~/cam_recordings/gopro)/gopro_<start time>.mp4, ONE continuous file from
# start until stop. No re-encoding (-c copy). Fragmented MP4, so a file cut off by a crash or power loss
# still plays. Only if the stream itself drops: it waits, reconnects and continues in a new file
# (gopro_<reconnect time>.mp4), since a closed MP4 cannot be appended to without re-encoding.
# Stream URL: $GOPRO_RTMP_URL (default rtmp://localhost:1935/live/gopro).
set -euo pipefail

URL=${GOPRO_RTMP_URL:-rtmp://localhost:1935/live/gopro}
BASE=${GOPRO_REC_DIR:-$HOME/cam_recordings/gopro}
STATE=${XDG_RUNTIME_DIR:-/tmp}/gopro_record
PIDF=$STATE/pid
mkdir -p "$STATE"

running() { [[ -f $PIDF ]] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

case ${1:-} in
start)
    if running; then echo "already recording (pid $(cat "$PIDF")) -> $(cat "$STATE/dir")"; exit 0; fi
    DIR=$BASE; mkdir -p "$DIR"; echo "$DIR" > "$STATE/dir"
    rm -f "$STATE/stop"
    # own process group, so stop can signal the loop and ffmpeg together
    setsid bash -c '
        url=$1; dir=$2; stopf=$3
        while [[ ! -f $stopf ]]; do
            ffmpeg -nostdin -hide_banner -loglevel warning -rw_timeout 15000000 -i "$url" \
                -c copy -map 0 -f mp4 -movflags +frag_keyframe+empty_moov+default_base_moof \
                "$dir/gopro_$(date +%F_%H%M%S).mp4" || true
            [[ -f $stopf ]] && break
            echo "$(date +%T) stream ended or not available, retrying in 5 s"
            sleep 5
        done' _ "$URL" "$DIR" "$STATE/stop" >>"$DIR/record.log" 2>&1 < /dev/null &
    echo $! > "$PIDF"
    sleep 4
    if running; then echo "recording -> $DIR  (log: $DIR/record.log)"; else echo "failed to start, see $DIR/record.log"; exit 1; fi
    ;;
stop)
    if ! running; then echo "not recording"; rm -f "$PIDF"; exit 0; fi
    PGID=$(cat "$PIDF")
    touch "$STATE/stop"                               # the loop must not reconnect
    kill -TERM -- "-$PGID" 2>/dev/null || true        # ffmpeg closes the file cleanly on SIGTERM
    for _ in $(seq 20); do pgrep -g "$PGID" >/dev/null || break; sleep 0.5; done
    kill -KILL -- "-$PGID" 2>/dev/null || true
    rm -f "$PIDF"
    echo "stopped. latest files in $(cat "$STATE/dir"):"; ls -lht "$(cat "$STATE/dir")"/*.mp4 2>/dev/null | head -3 || echo "  (none)"
    ;;
status)
    if running; then echo "recording (pid $(cat "$PIDF")) -> $(cat "$STATE/dir")"; ls -lht "$(cat "$STATE/dir")"/*.mp4 2>/dev/null | head -1
    else echo "not recording"; fi
    ;;
*)
    echo "usage: $0 start|stop|status"; exit 2
    ;;
esac
