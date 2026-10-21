#!/data/data/com.termux/files/usr/bin/sh
# Autostart the tracker after a reboot (Termux:Boot).
#
# Install with:
#   mkdir -p ~/.termux/boot
#   cp termux-boot-start.sh ~/.termux/boot/start.sh
#   chmod +x ~/.termux/boot/start.sh

termux-wake-lock

# do not start a second copy when one is already running
if tmux has-session -t tracker 2>/dev/null; then
    echo "tracker session already running"
else
    tmux new-session -d -s tracker "$HOME/huurtracker/run.sh"
fi
