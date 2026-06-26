#!/bin/zsh
# 더블클릭 실행 — cmux 워크스페이스 안에서 띄워야 클릭/이동 인가가 통과 (in-tree)
exec /opt/homebrew/bin/python3 "$HOME/.claude/fleet/fleet.py" up
