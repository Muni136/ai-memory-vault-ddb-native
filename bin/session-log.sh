#!/bin/bash
# Usage: session-log.sh "finding description"
# Appends a timestamped one-liner to session.log
LOG="$HOME/.ai-memory-vault/session.log"
echo "[$(date -u '+%Y-%m-%d %H:%M UTC')] $*" >> "$LOG"
