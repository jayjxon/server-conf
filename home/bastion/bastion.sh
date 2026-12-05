# bastion (HOST-ADDRESS) — /etc/nixos/bastion.sh, the operator menu behind
# `ssh pilot@HOST-ADDRESS`. No secrets in it.
#!/usr/bin/env bash
# bastion — terminal control panel for the Incus instances on this host.
# Shipped as an immutable package by NixOS; the operator account cannot edit it.
# See server.md §13.
set -uo pipefail

INCUS=${INCUS:-incus}
POOL=${BASTION_POOL:-default}

# ---------------------------------------------------------------- presentation

status_line() {
  local load mem pool
  load=$(awk '{printf "%s %s %s", $1, $2, $3}' /proc/loadavg)
  mem=$(free -h | awk '/^Mem:/{print $3 "/" $2}')
  pool=$("$INCUS" storage info "$POOL" 2>/dev/null |
    awk -F': *' '/space used/ {u=$2} /total space/ {t=$2} END {if (u != "") printf "%s/%s", u, t}')
  printf '%s · load %s · mem %s · pool %s' "$(hostname)" "$load" "$mem" "${pool:-n/a}"
}

banner() {
  gum style --foreground 212 --bold --padding '0 1' "bastion"
  gum style --foreground 240 --padding '0 1' "$(status_line)"
}

instance_rows() {
  "$INCUS" list --format csv -c n,t,s 2>/dev/null |
    sort |
    while IFS=, read -r name type state; do
      # gum collapses padded columns, so use explicit separators
      printf '%s  [%s]  %s\n' "$name" "$type" "$state"
    done
}

# ------------------------------------------------------------------- actions

act() {
  local name=$1 op=$2
  gum confirm "$op $name?" || return 0
  if "$INCUS" "$op" "$name"; then
    gum style --foreground 42 --padding '0 1' "ok: $op $name"
  else
    gum style --foreground 196 --padding '0 1' "failed: $op $name"
  fi
  sleep 1
}

shell_into() {
  local name=$1
  if ! "$INCUS" exec "$name" -- true >/dev/null 2>&1; then
    gum style --foreground 196 --padding '0 1' "$name is not running"
    sleep 1
    return 0
  fi
  clear 2>/dev/null || true
  "$INCUS" exec "$name" -- bash -l 2>/dev/null ||
    "$INCUS" exec "$name" -- sh -li
}

console_into() {
  local name=$1 type
  type=$("$INCUS" list "$name" --format csv -c t 2>/dev/null | head -1)
  clear 2>/dev/null || true
  if [ "$type" = "virtual-machine" ]; then
    gum style --foreground 240 --padding '0 1' "serial console — detach with ctrl-a q"
    sleep 1
    "$INCUS" console "$name" --type console
  else
    "$INCUS" exec "$name" -- bash -l 2>/dev/null ||
      "$INCUS" exec "$name" -- sh -li
  fi
}

snapshot_menu() {
  local name=$1 choice snaps=()
  while true; do
    snaps=()
    while IFS= read -r s; do
      [ -n "$s" ] && snaps+=("$s")
    done < <("$INCUS" snapshot list "$name" --format csv -c name 2>/dev/null)

    gum style --bold --foreground 212 --padding '0 1' "snapshots · $name"
    if [ "${#snaps[@]}" -eq 0 ]; then
      gum style --foreground 244 --padding '0 1' "none yet"
    fi

    choice=$(printf '%s\n' "＋ create snapshot" "${snaps[@]}" "back" |
      gum choose --height 18 --header "pick one") || return 0

    case "$choice" in
      "＋ create snapshot")
        local label
        label=$(gum input --prompt "name: " --placeholder "$(date +%Y%m%d-%H%M%S)")
        [ -n "$label" ] || continue
        if "$INCUS" snapshot create "$name" "$label"; then
          gum style --foreground 42 --padding '0 1' "created $label"
        else
          gum style --foreground 196 --padding '0 1' "failed"
        fi
        sleep 1
        ;;
      back) return 0 ;;
      *)
        local sub
        sub=$(printf '%s\n' "restore" "delete" "back" | gum choose --header "$choice")
        case "$sub" in
          restore)
            gum confirm "restore $name to $choice? current state is replaced" &&
              "$INCUS" snapshot restore "$name" "$choice"
            ;;
          delete)
            gum confirm "delete snapshot $choice?" &&
              "$INCUS" snapshot delete "$name" "$choice"
            ;;
        esac
        sleep 1
        ;;
    esac
  done
}

delete_instance() {
  local name=$1
  gum confirm "delete $name and all its data?" \
    --affirmative "delete" --negative "cancel" || return 0
  if "$INCUS" delete "$name" --force; then
    gum style --foreground 42 --padding '0 1' "deleted $name"
  else
    gum style --foreground 196 --padding '0 1' "failed"
  fi
  sleep 1
}

new_instance() {
  local image type name args
  image=$(printf '%s\n' alpine/3.22 debian/13 ubuntu/24.04 fedora/42 archlinux nixos/25.11 |
    gum choose --height 12 --header "image") || return 0
  type=$(printf '%s\n' container virtual-machine |
    gum choose --header "kind") || return 0
  name=$(gum input --prompt "name: " --placeholder "box-1") || return 0
  [ -n "$name" ] || return 0

  args=(launch "images:$image" "$name")
  if [ "$type" = "virtual-machine" ]; then
    args+=(--vm)
    # Alpine VMs are signed without secureboot; see server.md §9.
    case "$image" in alpine/*) args+=(-c security.secureboot=false) ;; esac
  fi

  gum style --foreground 240 --padding '0 1' "incus ${args[*]}"
  if "$INCUS" "${args[@]}"; then
    gum style --foreground 42 --padding '0 1' "created $name"
  else
    gum style --foreground 196 --padding '0 1' "launch failed"
  fi
  sleep 1
}

# --------------------------------------------------------------------- menus

instance_menu() {
  local name=$1 choice
  while true; do
    clear 2>/dev/null || true
    gum style --bold --foreground 212 --padding '0 1' "$name"
    "$INCUS" info "$name" 2>/dev/null |
      awk '/^(Status|Type|Architecture|IPv4|Processes|Disk usage|Memory \(current\))/ {print "  " $0}' |
      gum style --foreground 240

    choice=$(printf '%s\n' \
      "shell      open a shell inside" \
      "console    attach to the console" \
      "start" \
      "stop" \
      "restart" \
      "snapshots" \
      "delete" \
      "back" | gum choose --height 16 --header "action") || return 0

    case "$choice" in
      shell*) shell_into "$name" ;;
      console*) console_into "$name" ;;
      start) act "$name" start ;;
      stop) act "$name" stop ;;
      restart) act "$name" restart ;;
      snapshots) snapshot_menu "$name" ;;
      delete)
        delete_instance "$name"
        return 0
        ;;
      back) return 0 ;;
    esac
  done
}

main_menu() {
  local choice rows=()
  while true; do
    clear 2>/dev/null || true
    banner
    rows=()
    while IFS= read -r r; do
      [ -n "$r" ] && rows+=("$r")
    done < <(instance_rows)
    if [ "${#rows[@]}" -eq 0 ]; then
      gum style --foreground 244 --padding '0 1' "no instances yet"
    fi

    choice=$(printf '%s\n' "${rows[@]}" "＋ new instance" "shell (exit menu)" "quit" |
      gum choose --height 22 --header "instances on $(hostname)") || return 0

    case "$choice" in
      "＋ new instance") new_instance ;;
      "shell (exit menu)")
        BASTION_PLAIN=1 exec bash -l
        ;;
      quit) return 0 ;;
      *) instance_menu "${choice%% *}" ;;
    esac
  done
}

# ------------------------------------------------------------------ self test

if [ "${1:-}" = "--selftest" ]; then
  echo "host:      $(hostname)"
  echo "status:    $(status_line)"
  echo "incus:     $("$INCUS" version 2>/dev/null | tr '\n' ' ')"
  echo "gum:       $(command -v gum || echo MISSING)"
  echo "instances:"
  instance_rows | sed 's/^/  /'
  exit 0
fi

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  printf '%s\n' \
    "bastion — control panel for Incus containers and VMs" \
    "" \
    "  bastion              start the menu" \
    "  bastion --selftest   print what the menu would show, then exit" \
    "" \
    "Inside the menu: esc goes back, ctrl-c leaves without changing anything."
  exit 0
fi

main_menu
