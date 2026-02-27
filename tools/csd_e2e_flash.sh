#!/usr/bin/env bash
# Shared flash/keyset staging helpers for csd_e2e_smoke.sh.

track_loopdev() {
  local loopdev="$1"
  local existing
  for existing in "${CSD_KEYSET_LOOPDEVS[@]}"; do
    if [ "$existing" = "$loopdev" ]; then
      return 0
    fi
  done
  CSD_KEYSET_LOOPDEVS+=("$loopdev")
}

lookup_keyset_loopdev_map() {
  local keyset_abs="$1"
  local map_file="$CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE"
  if [ ! -f "$map_file" ]; then
    return 0
  fi
  awk -F'|' -v key="$keyset_abs" '$1==key {print $2; exit}' "$map_file" 2>/dev/null || true
}

update_keyset_loopdev_map() {
  local keyset_abs="$1"
  local loopdev="$2"
  local map_file="$CSD_SESSION_KEYSET_LOOPDEV_MAP_FILE"
  local tmp_file
  tmp_file="$(mktemp)"
  if [ -f "$map_file" ]; then
    awk -F'|' -v key="$keyset_abs" '$1!=key' "$map_file" >"$tmp_file" 2>/dev/null || true
  fi
  printf '%s|%s\n' "$keyset_abs" "$loopdev" >>"$tmp_file"
  mv "$tmp_file" "$map_file"
}

keyset_flash_prepare_one() {
  local keyset_host="$1"
  local base_slba="$2"
  local keyset_abs
  local keyset_bytes
  local keyset_bytes_aligned
  local base_blk

  KEYSET_FLASH_LOOPDEV_OUT=""
  keyset_abs="$(abs_path "$keyset_host")"
  keyset_bytes="$(stat -c %s "$keyset_host" 2>/dev/null || true)"
  if [ -z "$keyset_bytes" ]; then
    echo "[err] failed to stat keyset file: $keyset_host" >&2
    exit 1
  fi

  log "  [KEYSET_FLASH] host=$keyset_host bytes=$keyset_bytes"
  log "  [KEYSET_FLASH] dev=$DEV slba=$base_slba margin_mb=$CSD_KEYSET_FLASH_MARGIN_MB"

  # Align up to 512B: losetup will otherwise truncate the tail and warn.
  keyset_bytes_aligned=$(( ((keyset_bytes + 511) / 512) * 512 ))
  base_blk=$((base_slba / 8))

  local mid_blk
  local tail_blk
  mid_blk=$(( (keyset_bytes / 2) / 4096 ))
  tail_blk=0
  if [ "$keyset_bytes" -ge 4096 ]; then
    # Sample the last *full* 4KB block to avoid partial-block compare pitfalls.
    tail_blk=$(( (keyset_bytes / 4096) - 1 ))
  fi

  # Avoid false positives: regenerating a keyset typically keeps the same header layout.
  # Compare a few 4KB samples (head/mid/tail) to decide whether flash already contains this keyset.
  local blocks=()
  blocks+=(0)
  if [ "$mid_blk" -ne 0 ]; then
    blocks+=("$mid_blk")
  fi
  if [ "$tail_blk" -ne 0 ] && [ "$tail_blk" -ne "$mid_blk" ]; then
    blocks+=("$tail_blk")
  fi

  local match_ok=1
  for blk in "${blocks[@]}"; do
    local tmp_host
    local tmp_dev
    tmp_host="$(mktemp)"
    tmp_dev="$(mktemp)"
    # NOTE: Avoid `sudo dd ... of=/tmp/tmp.*` because some systems enable
    # sticky-dir protections that deny root from truncating user-owned files in /tmp.
    dd if="$keyset_host" of="$tmp_host" bs=4096 skip="$blk" count=1 status=none conv=sync
    # Use direct I/O to avoid Linux page-cache false positives when comparing flash contents.
    # Fall back to buffered reads if O_DIRECT is unsupported on this system.
    sudo dd if="$DEV" bs=4096 skip=$((base_blk + blk)) count=1 status=none iflag=direct >"$tmp_dev" || \
      sudo dd if="$DEV" bs=4096 skip=$((base_blk + blk)) count=1 status=none >"$tmp_dev"
    if ! cmp -s "$tmp_host" "$tmp_dev"; then
      match_ok=0
      rm -f "$tmp_host" "$tmp_dev" >/dev/null 2>&1 || true
      break
    fi
    rm -f "$tmp_host" "$tmp_dev" >/dev/null 2>&1 || true
  done

  if [ "$match_ok" = "1" ]; then
    log "  [KEYSET_FLASH] samples match; skip programming"
  else
    log "  [KEYSET_FLASH] program keyset -> $DEV (this can take a while)"
    # Use 4KB blocks so seek aligns with base_slba/8.
    sudo dd if="$keyset_host" of="$DEV" bs=4096 seek="$base_blk" status=progress
    sudo sync
  fi

  local saved_loop=""
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    saved_loop="$(lookup_keyset_loopdev_map "$keyset_abs")"
    if [ -z "$saved_loop" ] && [ -f "$CSD_SESSION_KEYSET_LOOPDEV_FILE" ]; then
      saved_loop="$(cat "$CSD_SESSION_KEYSET_LOOPDEV_FILE" 2>/dev/null || true)"
    fi
  fi

  if [ -n "$saved_loop" ] && [ -b "$saved_loop" ]; then
    local loop_name
    loop_name="$(basename "$saved_loop")"
    local loop_sys="/sys/block/${loop_name}/loop"
    if [ -r "$loop_sys/backing_file" ] && [ -r "$loop_sys/offset" ] && [ -r "$loop_sys/sizelimit" ]; then
      local backing_file
      local offset_bytes
      local sizelimit_bytes
      backing_file="$(cat "$loop_sys/backing_file" 2>/dev/null || true)"
      offset_bytes="$(cat "$loop_sys/offset" 2>/dev/null || true)"
      sizelimit_bytes="$(cat "$loop_sys/sizelimit" 2>/dev/null || true)"
      if [ -n "$backing_file" ] && [ "$backing_file" = "$DEV" ] && \
         [ "$offset_bytes" = "$((base_slba * 512))" ] && \
         { [ "$sizelimit_bytes" = "0" ] || [ "$sizelimit_bytes" -ge "$keyset_bytes_aligned" ]; }; then
        log "  [SESSION] reuse keyset loopdev: $saved_loop"
        sudo chown "$(id -u):$(id -g)" "$saved_loop" >/dev/null 2>&1 || true
        sudo chmod 0644 "$saved_loop" >/dev/null 2>&1 || true
        KEYSET_FLASH_LOOPDEV_OUT="$saved_loop"
        track_loopdev "$saved_loop"
        return 0
      fi
    fi
  fi

  local loopdev
  loopdev="$(sudo losetup --find --show --offset $((base_slba * 512)) --sizelimit "$keyset_bytes_aligned" "$DEV")"
  if [ -z "${loopdev:-}" ]; then
    echo "[err] failed to create loop device for keyset flash view" >&2
    exit 1
  fi
  log "  [KEYSET_FLASH] loopdev=$loopdev"
  # Allow the current user-mode gpu_runtime_service to read the loopdev.
  sudo chown "$(id -u):$(id -g)" "$loopdev" >/dev/null 2>&1 || true
  sudo chmod 0644 "$loopdev" >/dev/null 2>&1 || true

  # Quick sanity: loopdev must expose the same header as the host keyset file.
  local tmp_loop_hdr
  local tmp_host_hdr2
  tmp_loop_hdr="$(mktemp)"
  tmp_host_hdr2="$(mktemp)"
  dd if="$keyset_host" of="$tmp_host_hdr2" bs=4096 count=1 status=none
  # Use direct I/O to avoid page-cache artifacts (loop devices are still block devices).
  # Fall back to buffered reads if O_DIRECT is unsupported on this system.
  sudo dd if="$loopdev" bs=4096 count=1 status=none iflag=direct >"$tmp_loop_hdr" || \
    sudo dd if="$loopdev" bs=4096 count=1 status=none >"$tmp_loop_hdr"
  if ! cmp -s "$tmp_host_hdr2" "$tmp_loop_hdr"; then
    echo "[err] keyset loopdev header mismatch (host vs $loopdev)" >&2
    rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true
    exit 1
  fi
  rm -f "$tmp_loop_hdr" "$tmp_host_hdr2" >/dev/null 2>&1 || true

  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    update_keyset_loopdev_map "$keyset_abs" "$loopdev"
  fi
  track_loopdev "$loopdev"
  KEYSET_FLASH_LOOPDEV_OUT="$loopdev"
}

setup_keyset_flash() {
  if [ "$CSD_KEYSET_IN_FLASH" != "1" ]; then
    return 0
  fi
  if [ "$CSD_KEEP_SESSION" = "1" ]; then
    mkdir -p "$CSD_SESSION_DIR" >/dev/null 2>&1 || true
  fi
  local keyset_paths=()
  if [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
    declare -A keyset_seen_map=()
    for entry in "${VARIANT_GPU_SERVICES[@]}"; do
      IFS='|' read -r _socket _binpath _timeout v_keyset _v_id _v_name <<< "$entry"
      if [ -n "$v_keyset" ] && [ -z "${keyset_seen_map[$v_keyset]+x}" ]; then
        keyset_paths+=("$v_keyset")
        keyset_seen_map[$v_keyset]=1
      fi
    done
  else
    keyset_paths+=("$KEYSET")
  fi
  if [ "${#keyset_paths[@]}" -eq 0 ]; then
    echo "[err] CSD_KEYSET_IN_FLASH=1 requires at least one keyset" >&2
    exit 1
  fi
  for keyset_host in "${keyset_paths[@]}"; do
    if [ ! -f "$keyset_host" ]; then
      echo "[err] CSD_KEYSET_IN_FLASH=1 requires host keyset file: $keyset_host" >&2
      exit 1
    fi
  done

  local dev_base
  dev_base="$(basename "$DEV")"
  local dev_sectors
  dev_sectors="$(cat "/sys/block/${dev_base}/size" 2>/dev/null || true)"
  if [ -z "$dev_sectors" ]; then
    echo "[err] failed to read /sys/block/${dev_base}/size for dev=$DEV" >&2
    exit 1
  fi

  local margin_sectors
  margin_sectors=$(( (CSD_KEYSET_FLASH_MARGIN_MB * 1024 * 1024) / 512 ))

  local cursor
  if [ -n "${CSD_KEYSET_FLASH_SLBA:-}" ]; then
    cursor="$CSD_KEYSET_FLASH_SLBA"
  else
    cursor=$(( dev_sectors - margin_sectors ))
  fi
  cursor=$(( (cursor / 8) * 8 ))

  local min_base=""
  local idx=0
  for keyset_host in "${keyset_paths[@]}"; do
    local keyset_bytes
    local keyset_sectors
    local base_slba
    keyset_bytes="$(stat -c %s "$keyset_host" 2>/dev/null || true)"
    if [ -z "$keyset_bytes" ]; then
      echo "[err] failed to stat keyset file: $keyset_host" >&2
      exit 1
    fi
    keyset_sectors=$(( (keyset_bytes + 511) / 512 ))
    if [ -n "${CSD_KEYSET_FLASH_SLBA:-}" ] && [ "$idx" -eq 0 ]; then
      base_slba="$cursor"
    else
      base_slba=$(( cursor - keyset_sectors ))
    fi
    # Align to 4KB (8x512B) to keep mmap offsets sane.
    base_slba=$(( (base_slba / 8) * 8 ))
    if [ "$base_slba" -le 0 ]; then
      echo "[err] keyset base_slba invalid: $base_slba (dev_sectors=$dev_sectors keyset_sectors=$keyset_sectors)" >&2
      if [ "${#keyset_paths[@]}" -gt 1 ]; then
        echo "[err] keyset flash capacity too small for ${#keyset_paths[@]} variants; set CSD_KEYSET_FLASH_VARIANTS to limit." >&2
      fi
      exit 1
    fi
    if [ $((base_slba + keyset_sectors)) -ge "$dev_sectors" ]; then
      echo "[err] keyset does not fit: base_slba=$base_slba keyset_sectors=$keyset_sectors dev_sectors=$dev_sectors" >&2
      exit 1
    fi
    local keyset_abs
    keyset_abs="$(abs_path "$keyset_host")"
    KEYSET_FLASH_BASE_SLBA_BY_PATH["$keyset_abs"]="$base_slba"
    if [ -z "$min_base" ] || [ "$base_slba" -lt "$min_base" ]; then
      min_base="$base_slba"
    fi
    cursor="$base_slba"
    idx=$((idx + 1))
  done

  CSD_KEYSET_FLASH_BASE_SLBA="$min_base"

  step "1.5/6" "Provision keyset into nvmevirt flash + loopdev"
  CSD_KEYSET_FLASH_MAP_FILE="$(mktemp)"
  for keyset_host in "${keyset_paths[@]}"; do
    local keyset_abs
    keyset_abs="$(abs_path "$keyset_host")"
    local base_slba
    base_slba="${KEYSET_FLASH_BASE_SLBA_BY_PATH[$keyset_abs]:-}"
    if [ -z "$base_slba" ]; then
      echo "[err] missing keyset flash base_slba for $keyset_host" >&2
      exit 1
    fi
    keyset_flash_prepare_one "$keyset_host" "$base_slba"
    if [ -z "${KEYSET_FLASH_LOOPDEV_OUT:-}" ]; then
      echo "[err] failed to provision keyset loopdev for $keyset_host" >&2
      exit 1
    fi
    KEYSET_FLASH_LOOPDEV_BY_PATH["$keyset_abs"]="$KEYSET_FLASH_LOOPDEV_OUT"
    printf '%s|%s\n' "$keyset_abs" "$KEYSET_FLASH_LOOPDEV_OUT" >>"$CSD_KEYSET_FLASH_MAP_FILE"
  done

  local default_keyset_host="$KEYSET"
  if [ -n "${VARIANT_KEYSET0:-}" ]; then
    default_keyset_host="$VARIANT_KEYSET0"
  fi
  local default_keyset_abs
  default_keyset_abs="$(abs_path "$default_keyset_host")"
  if [ -n "${KEYSET_FLASH_LOOPDEV_BY_PATH[$default_keyset_abs]:-}" ]; then
    KEYSET="${KEYSET_FLASH_LOOPDEV_BY_PATH[$default_keyset_abs]}"
    CSD_KEYSET_LOOPDEV="$KEYSET"
    cfg "keyset(loopdev)" "$KEYSET"
    log "  [KEYSET_FLASH] keyset(loopdev)=$KEYSET"
    if [ "$CSD_KEEP_SESSION" = "1" ]; then
      echo "$KEYSET" >"$CSD_SESSION_KEYSET_LOOPDEV_FILE"
    fi
  fi

  if [ -n "$CSD_VARIANTS_JSON" ] && [ -f "$CSD_VARIANTS_JSON" ] && [ "${#VARIANT_GPU_SERVICES[@]}" -gt 0 ]; then
    if [ "$CSD_KEEP_SESSION" = "1" ]; then
      CSD_KEYSET_FLASH_VARIANTS_JSON="$CSD_SESSION_DIR/variants_keyset_flash.json"
    else
      CSD_KEYSET_FLASH_VARIANTS_JSON="$(mktemp /tmp/csd_variants_flash.XXXXXX.json)"
    fi
    python3 - "$CSD_VARIANTS_JSON" "$CSD_KEYSET_FLASH_VARIANTS_JSON" "$CSD_KEYSET_FLASH_MAP_FILE" <<'PY'
import json
import sys
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
map_path = Path(sys.argv[3])

mapping = {}
for line in map_path.read_text().splitlines():
    if not line.strip():
        continue
    host, loopdev = line.split("|", 1)
    mapping[str(Path(host).expanduser().resolve())] = loopdev

obj = json.loads(src.read_text())
records = obj.get("variants", obj) if isinstance(obj, dict) else obj
if not isinstance(records, list):
    raise SystemExit(f"variants_json must be list or dict with 'variants': {src}")

updated = False
for rec in records:
    if not isinstance(rec, dict):
        continue
    host = rec.get("keyset", "")
    if not host:
        continue
    host_abs = str(Path(host).expanduser().resolve())
    loopdev = mapping.get(host_abs)
    if not loopdev:
        raise SystemExit(f"keyset flash map missing for {host_abs}")
    rec["keyset"] = loopdev
    updated = True

if not updated:
    raise SystemExit(f"no keyset entries updated for {src}")

dst.write_text(json.dumps(obj, indent=2))
PY
    CSD_VARIANTS_JSON="$CSD_KEYSET_FLASH_VARIANTS_JSON"
    cfg "csd_variants_json_flash" "$CSD_VARIANTS_JSON"
  fi
}

setup_data_flash_regions() {
  if [ "$CSD_TLWE_IN_FLASH" != "1" ] && [ "$CSD_GLWE_OUT_FLASH" != "1" ]; then
    return 0
  fi

  local dev_base
  dev_base="$(basename "$DEV")"
  local dev_sectors
  dev_sectors="$(cat "/sys/block/${dev_base}/size" 2>/dev/null || true)"
  if [ -z "$dev_sectors" ]; then
    echo "[err] failed to read /sys/block/${dev_base}/size for dev=$DEV" >&2
    exit 1
  fi

  local end_slba
  if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ]; then
    end_slba="$CSD_KEYSET_FLASH_BASE_SLBA"
  else
    local margin_sectors
    margin_sectors=$(( (CSD_DATA_FLASH_MARGIN_MB * 1024 * 1024) / 512 ))
    end_slba=$(( dev_sectors - margin_sectors ))
  fi
  end_slba=$(( (end_slba / 8) * 8 ))
  if [ "$end_slba" -le 0 ]; then
    echo "[err] data flash end_slba invalid: $end_slba (dev_sectors=$dev_sectors)" >&2
    exit 1
  fi

  local cursor
  cursor="$end_slba"

  if [ "$CSD_GLWE_OUT_FLASH" = "1" ]; then
    local glwe_slba
    if [ -n "${CSD_GLWE_FLASH_SLBA:-}" ]; then
      glwe_slba="$CSD_GLWE_FLASH_SLBA"
    else
      glwe_slba=$(( cursor - GLWE_FLASH_SECTORS ))
    fi
    glwe_slba=$(( (glwe_slba / 8) * 8 ))
    if [ "$glwe_slba" -le 0 ]; then
      echo "[err] GLWE flash slba invalid: $glwe_slba" >&2
      exit 1
    fi
    if [ $((glwe_slba + GLWE_FLASH_SECTORS)) -gt "$dev_sectors" ]; then
      echo "[err] GLWE flash region out of range: slba=$glwe_slba sectors=$GLWE_FLASH_SECTORS dev=$dev_sectors" >&2
      exit 1
    fi
    if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ] && \
       [ $((glwe_slba + GLWE_FLASH_SECTORS)) -gt "$CSD_KEYSET_FLASH_BASE_SLBA" ]; then
      echo "[err] GLWE flash region overlaps keyset: glwe_slba=$glwe_slba glwe_sectors=$GLWE_FLASH_SECTORS keyset_slba=$CSD_KEYSET_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    CSD_GLWE_FLASH_BASE_SLBA="$glwe_slba"
    cursor="$glwe_slba"
    log "  [DATA_FLASH] glwe slba=$CSD_GLWE_FLASH_BASE_SLBA sectors=$GLWE_FLASH_SECTORS bytes=$GLWE_BYTES_EFF"
  fi

  if [ "$CSD_TLWE_IN_FLASH" = "1" ]; then
    local tlwe_slba
    if [ -n "${CSD_TLWE_FLASH_SLBA:-}" ]; then
      tlwe_slba="$CSD_TLWE_FLASH_SLBA"
    else
      tlwe_slba=$(( cursor - TLWE_FLASH_SECTORS ))
    fi
    tlwe_slba=$(( (tlwe_slba / 8) * 8 ))
    if [ "$tlwe_slba" -le 0 ]; then
      echo "[err] TLWE flash slba invalid: $tlwe_slba" >&2
      exit 1
    fi
    if [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$dev_sectors" ]; then
      echo "[err] TLWE flash region out of range: slba=$tlwe_slba sectors=$TLWE_FLASH_SECTORS dev=$dev_sectors" >&2
      exit 1
    fi
    if [ -n "${CSD_KEYSET_FLASH_BASE_SLBA:-}" ] && \
       [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$CSD_KEYSET_FLASH_BASE_SLBA" ]; then
      echo "[err] TLWE flash region overlaps keyset: tlwe_slba=$tlwe_slba tlwe_sectors=$TLWE_FLASH_SECTORS keyset_slba=$CSD_KEYSET_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    if [ -n "${CSD_GLWE_FLASH_BASE_SLBA:-}" ] && [ $((tlwe_slba + TLWE_FLASH_SECTORS)) -gt "$CSD_GLWE_FLASH_BASE_SLBA" ]; then
      echo "[err] TLWE/GLWE flash regions overlap: tlwe_slba=$tlwe_slba tlwe_sectors=$TLWE_FLASH_SECTORS glwe_slba=$CSD_GLWE_FLASH_BASE_SLBA" >&2
      exit 1
    fi
    CSD_TLWE_FLASH_BASE_SLBA="$tlwe_slba"
    log "  [DATA_FLASH] tlwe slba=$CSD_TLWE_FLASH_BASE_SLBA sectors=$TLWE_FLASH_SECTORS bytes=$TLWE_STAGE_BYTES_EFF"
  fi
}
