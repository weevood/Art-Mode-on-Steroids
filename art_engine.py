"""Samsung The Frame runner using isolated, time-bounded TV operations."""
from __future__ import annotations
import json
import logging
import os
import random
import requests
import multiprocessing as mp
from queue import Empty
import sys
import time
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from samsungtvws import SamsungTVWS
from config import IMAGES_DIR, LAST_IMAGE_FILE, MATTE, TV_IP, TV_MAC

LOG = logging.getLogger("art-mode")
ROOT = Path(__file__).resolve().parent
WALLPAPER = ROOT / "current_wallpaper.jpg"
BLOCKLIST = ROOT / "excluded_photos.json"
NEXT_REQUEST = ROOT / ".next_photo_requested"
EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp"}
SIZE = (1920, 1080)  # QE32LS03C native Full HD
CONNECT_ATTEMPTS = 3
PAUSE_BETWEEN_ATTEMPTS = 12
DISPLAY_RESELECT_ATTEMPTS = 2
TV_CHECK_SECONDS = 300
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 7
LOCAL_TIMEZONE = ZoneInfo("Europe/Zurich")


class DisplayVerificationError(RuntimeError):
    """TV responded but did not report the expected artwork after reselects."""



def history() -> list[dict]:
    try:
        value = json.loads(Path(LAST_IMAGE_FILE).read_text(encoding="utf-8"))
        return value.get("uploaded_images", []) if isinstance(value.get("uploaded_images"), list) else []
    except (FileNotFoundError, OSError, ValueError, TypeError) as exc:
        LOG.warning("History unavailable (%s); using empty history", exc)
        return []


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def save_history(items: list[dict]) -> None:
    atomic_write(Path(LAST_IMAGE_FILE), json.dumps({"uploaded_images": items}, indent=2, ensure_ascii=False).encode())


def photo_date(path: Path) -> date | None:
    try:
        y, m, d = path.relative_to(IMAGES_DIR).parts[:3]
        return date(int(y), int(m), int(d))
    except (ValueError, IndexError):
        return None


def priority(when: date | None, today: date) -> tuple[int, int]:
    """Calendar distance, independent of year (including year boundary)."""
    if when is None or when > today:
        return 6, 366
    if (when.month, when.day) == (2, 29) and not _is_leap(today.year):
        anniversary = date(today.year, 2, 28)
    else:
        anniversary = date(today.year, when.month, when.day)
    # Compare dates in adjacent years to handle Dec 31 / Jan 1 properly.
    distances = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            point = anniversary.replace(year=year)
            distances.append(abs((point - today).days))
        except ValueError:
            continue
    distance = min(distances)
    if distance == 0:
        return 0, 0
    if distance <= 1:
        return 1, distance
    if distance <= 3:
        return 2, distance
    if distance <= 7:
        return 3, distance
    if distance <= 14:
        return 4, distance
    return 5, distance


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)



def excluded_photos() -> set[str]:
    try:
        entries = json.loads(BLOCKLIST.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError("Invalid exclusion list")
        return set(str(x) for x in entries)
    except FileNotFoundError:
        return set()


def request_next() -> None:
    atomic_write(NEXT_REQUEST, b"next")


def choose_photo(skip_paths: set[str] | None = None) -> tuple[Path, list[dict]] | None:
    files = sorted(p for p in IMAGES_DIR.rglob("*") if p.is_file() and p.suffix.lower() in EXTENSIONS) if IMAGES_DIR.is_dir() else []
    excluded = excluded_photos()
    skip_paths = skip_paths or set()
    files = [p for p in files if p.relative_to(IMAGES_DIR).as_posix() not in excluded
             and p.relative_to(IMAGES_DIR).as_posix() not in skip_paths]
    if not files:
        LOG.error("No images found under %s", IMAGES_DIR)
        return None
    items = history()
    seen = {e.get("filename") for e in items if isinstance(e, dict)}
    remaining = [p for p in files if p.relative_to(IMAGES_DIR).as_posix() not in seen and p.name not in seen]
    if not remaining:
        LOG.info("All %d photos used; starting a fresh rotation", len(files))
        remaining = files
        # Keep ownership records so previously uploaded TV artworks can be cleaned up.
    today = date.today()
    # Favour anniversary photos but mix in general memories and avoid repeating
    # one day/album burst. Recent history is scoped to today's available candidates.
    recent = [str(e.get("filename", "")) for e in items[-12:] if isinstance(e, dict)]
    recent_days = []
    for name in recent[-6:]:
        parts = name.split("/")
        if len(parts) >= 3:
            recent_days.append("/".join(parts[:3]))
    choices = []
    for path in remaining:
        category, distance = priority(photo_date(path), today)
        day_key = "/".join(path.relative_to(IMAGES_DIR).parts[:3])
        weight = (12, 9, 6, 4, 2, 1)[category]
        if day_key in recent_days:
            weight *= 0.15
        choices.append(weight)
    selected = random.choices(remaining, weights=choices, k=1)[0]
    LOG.info("Selected %s (anniversary priority %d, distance %d days)",
             selected.relative_to(IMAGES_DIR), *priority(photo_date(selected), today))
    return selected, items


def make_image(path: Path) -> bytes:
    with Image.open(path) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
        image = ImageOps.fit(image, SIZE, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        image = image.filter(ImageFilter.SMOOTH_MORE)
        image = ImageEnhance.Contrast(image).enhance(1.08)
        image = ImageEnhance.Color(image).enhance(0.95)
        image = ImageEnhance.Sharpness(image).enhance(0.8)
        stream = BytesIO()
        image.save(stream, "JPEG", quality=92)
        return stream.getvalue()


def wake_tv() -> None:
    mac = TV_MAC.strip()
    if not mac:
        LOG.warning("TV_MAC missing in config.py: cannot wake the TV")
        return
    try:
        from wakeonlan import send_magic_packet
        send_magic_packet(mac)
        LOG.info("Sent Wake-on-LAN to %s", mac)
    except Exception:
        LOG.exception("Wake-on-LAN failed")


def artwork_ids(art) -> set[str]:
    return {str(x["content_id"]) for x in art.available() if isinstance(x, dict) and x.get("content_id")}


def _tv_worker(queue, command: str, payload=None):
    """One fresh connection per operation; the parent can terminate a hung API."""
    tv = None
    try:
        tv = SamsungTVWS(host=TV_IP, name="ArtModeWorker")
        art = tv.art()
        if command == "current":
            result = art.get_current()
        elif command == "inventory":
            result = artwork_ids(art)
        elif command == "upload":
            result = art.upload(payload, file_type="jpeg", matte=MATTE)
        elif command == "select":
            result = art.select_image(payload)
        elif command == "delete":
            result = art.delete(payload)
        elif command == "art_status":
            result = str(art.get_artmode()).lower()
        elif command == "power_off":
            # Only after positively confirming power ON; never blindly toggle.
            tv.hold_key("KEY_POWER", 3)
            result = True
        else:
            raise ValueError(command)
        queue.put(("ok", result))
    except BaseException as exc:
        queue.put(("error", repr(exc)))
    finally:
        if tv:
            try:
                tv.close()
            except Exception:
                pass


def tv_call(command: str, payload=None, timeout: int = 15):
    """Hard deadline regardless of a hung Samsung WebSocket recv()."""
    queue = mp.Queue()
    proc = mp.Process(target=_tv_worker, args=(queue, command, payload))
    proc.start()
    try:
        try:
            status, result = queue.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError(f"Samsung {command} did not respond within {timeout}s") from exc
        if status != "ok":
            raise RuntimeError(f"Samsung {command} error: {result}")
        return result
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(timeout=2)
        if proc.is_alive():
            proc.kill()
            proc.join()
        queue.close()


def night_now(now=None) -> bool:
    local = (now or datetime.now(LOCAL_TIMEZONE)).astimezone(LOCAL_TIMEZONE)
    return local.hour >= NIGHT_START_HOUR or local.hour < NIGHT_END_HOUR


def read_tv_state() -> tuple[str, dict]:
    """Read a fast bounded REST status first, then Art Mode only when needed.

    The old combined Samsung worker could hang before returning either result,
    freezing the daytime rotation in "unknown". Both independent checks now
    have strict deadlines. Connection by itself is never treated as power ON.
    """
    rest = "unknown"
    art = "unknown"
    try:
        response = requests.get(f"http://{TV_IP}:8001/api/v2/",
                                timeout=(2, 3))
        response.raise_for_status()
        info = response.json()
        device = info.get("device", {}) if isinstance(info, dict) else {}
        rest = str(device.get("PowerState", "unknown")).lower()
    except Exception as exc:
        LOG.debug("TV REST power status unavailable: %s", exc)

    if rest in ("on", "poweron", "power_on"):
        return "on", {"rest": rest, "art": art}

    # Art Mode reports "on" while a Frame displays artwork, even when REST
    # says standby; use it to resume rotation without waking the television.
    try:
        art = str(tv_call("art_status", timeout=8)).lower()
    except Exception as exc:
        LOG.debug("TV Art Mode status unavailable: %s", exc)

    state = {"rest": rest, "art": art}
    if rest in ("off", "poweroff", "power_off"):
        return "off", state
    if art in ("on", "true", "1"):
        # Art Mode can be cached; allow daytime operation, never power-toggle
        # at night based on this ambiguous combination.
        return "ambiguous", state
    if rest in ("standby", "stand_by"):
        return "off", state
    LOG.warning("TV state unconfirmed (REST=%s, art=%s); retry in five minutes",
                rest, art)
    return "unknown", state


def nighttime_guard() -> None:
    """Request standby only when REST explicitly confirms ON."""
    state, details = read_tv_state()
    if state == "on":
        LOG.warning("Night: TV reports ON; requesting standby")
        try:
            tv_call("power_off", timeout=12)
        except Exception:
            LOG.exception("Nighttime power-off failed")
    elif state == "ambiguous":
        LOG.warning("Night: REST standby + art on (ambiguous); "
                    "not toggling power to avoid waking an already-off TV: %s", details)
    elif state == "unknown":
        LOG.warning("Night: TV status unavailable; cannot confirm shutdown")
    else:
        LOG.info("Night: TV off (%s)", details)


def inventory() -> set[str]:
    return tv_call("inventory", timeout=18)


class ArtChannelUnavailable(RuntimeError):
    """Samsung Art Mode did not answer before any photo was uploaded."""


def initial_inventory() -> set[str]:
    """Check Art Mode before upload; retry only this read-only operation."""
    for attempt in range(2):
        try:
            return inventory()
        except (TimeoutError, RuntimeError) as exc:
            LOG.warning("Art Mode inventory unavailable (%d/2): %s",
                        attempt + 1, exc)
            if attempt == 0:
                time.sleep(3)
    raise ArtChannelUnavailable(
        "Samsung REST says TV is on, but Art Mode API is not responding; "
        "no image uploaded. Retrying on next 5-minute TV check."
    )


def reported_as_current(result, expected_id: str) -> bool:
    """Confirm actual reported current artwork, not select_image acknowledgement."""
    if not isinstance(result, dict):
        return False
    shown = str(result.get("is_shown", "")).strip().lower()
    return (str(result.get("content_id", "")) == expected_id
            and shown not in ("no", "false", "0"))


def select_and_verify(content_id: str) -> None:
    """Reselect already uploaded artwork, then verify with independent TV reads.

    A transient misleading get_current() result must not trigger another upload.
    """
    got_response = False
    for attempt in range(DISPLAY_RESELECT_ATTEMPTS + 1):
        try:
            ack = tv_call("select", content_id, timeout=18)
            LOG.info("Select command %d/%d for %s: %r",
                     attempt + 1, DISPLAY_RESELECT_ATTEMPTS + 1, content_id, ack)
        except Exception as exc:
            LOG.warning("Reselect %d for %s not acknowledged: %s",
                        attempt + 1, content_id, exc)
        # Selection was sent immediately; verify without an artificial wait.
        # Require two independent matching reads to rule out momentary glitches.
        matches = 0
        for poll in range(3):
            try:
                current = tv_call("current", timeout=15)
                got_response = True
                LOG.info("Current artwork check %d (attempt %d): %r",
                         poll + 1, attempt + 1, current)
                if reported_as_current(current, content_id):
                    matches += 1
                    if matches >= 2:
                        LOG.info("TV confirmed artwork %s on two reads", content_id)
                        return
                else:
                    matches = 0
            except Exception as exc:
                LOG.warning("Could not read current artwork: %s", exc)
                matches = 0

    if not got_response:
        # TV status unavailable: do not upload another photo blindly.
        raise RuntimeError(f"Cannot verify TV display of {content_id}: no current state returned")
    raise DisplayVerificationError(
        f"TV did not confirm artwork {content_id} after "
        f"{DISPLAY_RESELECT_ATTEMPTS + 1} selections; choosing a different photo")


def upload_and_select(data: bytes, allow_wake: bool = True) -> str:
    """Upload once, identify the TV artwork ID, then verify the displayed state."""
    if allow_wake:
        wake_tv()
    before = initial_inventory()
    LOG.info("TV inventory before upload: %d unique artworks", len(before))
    try:
        tv_call("upload", data, timeout=15)
        LOG.info("Samsung upload returned normally")
    except (TimeoutError, RuntimeError) as exc:
        LOG.warning("Upload call not acknowledged (%s); checking actual TV inventory", exc)

    # Never repeat upload on an absent acknowledgment: it might already exist.
    deadline = time.monotonic() + 50
    new_id = None
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            additions = inventory() - before
        except Exception as exc:
            LOG.warning("Inventory check failed: %s", exc)
            continue
        LOG.info("New artwork IDs after upload: %s", sorted(additions))
        if len(additions) > 1:
            raise RuntimeError("Ambiguous multiple TV additions; refusing to select")
        if len(additions) == 1:
            new_id = next(iter(additions))
            break
    if not new_id:
        raise RuntimeError("Unconfirmed upload: refusing to resend blindly")

    # Never start displaying a new artwork after the overnight cutoff,
    # even if the upload began shortly before 23:00.
    if night_now():
        raise RuntimeError("Night window began during upload; skip selecting artwork")
    # Keep Art Mode untouched: OFF/ON is harmful on this Frame firmware.
    select_and_verify(new_id)
    return new_id


def remove_expired_artwork(previous: dict | None, current_id: str) -> None:
    """Delete only the immediately preceding artwork after its replacement is shown.

    Never sweep the history or delete Samsung/user-owned artwork. A failed
    upload or an unverified display cannot trigger deletion.
    """
    if not previous or previous.get("managed_by") != "art-mode-on-steroids-v2":
        return
    old_id = str(previous.get("content_id") or "")
    if not old_id or old_id == current_id or previous.get("deleted") is True:
        return
    try:
        # Check the new photo remains displayed immediately before deletion.
        if not reported_as_current(tv_call("current", timeout=15), current_id):
            LOG.warning("Skip expired artwork deletion: new photo is not current")
            return
        present = inventory()
        if old_id not in present:
            records = history()
            for record in reversed(records):
                if record.get("content_id") == old_id and record.get("managed_by") == "art-mode-on-steroids-v2":
                    record["deleted"] = True
                    break
            save_history(records)
            return
        if current_id not in present:
            LOG.warning("Skip expired artwork deletion: replacement not in inventory")
            return
        tv_call("delete", old_id, timeout=15)
        if old_id not in inventory():
            records = history()
            for record in reversed(records):
                if record.get("content_id") == old_id and record.get("managed_by") == "art-mode-on-steroids-v2":
                    record["deleted"] = True
                    break
            save_history(records)
            LOG.info("Confirmed deletion of expired artwork %s", old_id)
        else:
            LOG.warning("Expired artwork %s still in inventory", old_id)
    except Exception as exc:
        LOG.warning("Could not safely delete expired artwork %s: %s", old_id, exc)



def run_cycle(allow_wake: bool = True) -> bool:
    if night_now():
        LOG.info("Night window: photo rotation forbidden")
        return False
    failed_paths = set()
    # A second photo is attempted ONLY if the TV answers but refuses to display
    # the first. Unknown upload outcomes or unavailable TV status stop safely.
    for photo_attempt in range(2):
        if night_now():
            LOG.info("Night window started during cycle; stopping")
            return False
        choice = choose_photo(skip_paths=failed_paths)
        if not choice:
            return False
        path, items = choice
        relative = path.relative_to(IMAGES_DIR).as_posix()
        try:
            data = make_image(path)
            content_id = upload_and_select(data, allow_wake=allow_wake)
            # Store exactly the same processed JPEG as the one sent to the TV.
            atomic_write(WALLPAPER, data)
            when = photo_date(path)
            previous = next((record for record in reversed(items)
                             if record.get("managed_by") == "art-mode-on-steroids-v2"
                             and record.get("deleted") is not True), None)
            items.append({
                "filename": relative,
                "content_id": content_id,
                "managed_by": "art-mode-on-steroids-v2",
                "deleted": False,
                "image_date": when.isoformat() if when else None,
                "activated_at": datetime.now(timezone.utc).isoformat(),
            })
            save_history(items)
            remove_expired_artwork(previous, content_id)
            LOG.info("Cycle finished; wallpaper updated at %s", WALLPAPER)
            return True
        except ArtChannelUnavailable as exc:
            LOG.warning("%s", exc)
            # This failure is before any upload: retry safely after a TV poll.
            raise
        except DisplayVerificationError as exc:
            LOG.warning("Photo %s not displayed after retries: %s", relative, exc)
            failed_paths.add(relative)
            if photo_attempt == 0:
                LOG.warning("Trying one different photo (no reupload of failed photo)")
        except Exception:
            LOG.exception("Cycle failed; will retry on next cycle")
            return False
    LOG.error("Two photos could not be displayed; ending cycle without further uploads")
    return False


def main(continuous: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not continuous:
        run_cycle()
        return
    from config import INTERVAL
    LOG.info("Continuous TV-aware mode: check=%ds, rotation=%ds, night=%02d-%02d %s",
             TV_CHECK_SECONDS, INTERVAL, NIGHT_START_HOUR,
             NIGHT_END_HOUR, LOCAL_TIMEZONE)
    next_check = 0.0
    next_rotation = 0.0
    last_state = None
    while True:
        now = time.monotonic()
        if now >= next_check:
            next_check = now + TV_CHECK_SECONDS
            if night_now():
                nighttime_guard()
                last_state = "night"
            else:
                state, details = read_tv_state()
                if state != last_state:
                    LOG.info("TV state: %s %s", state, details)
                if state in ("on", "ambiguous") and last_state not in ("on", "ambiguous"):
                    next_rotation = now
                last_state = state

        # Some Frames report REST standby even while actively showing Art Mode.
        if not night_now() and last_state in ("on", "ambiguous") and time.monotonic() >= next_rotation:
            try:
                success = run_cycle(allow_wake=False)
            except ArtChannelUnavailable:
                # Read-only failure: safe to recheck at the next five-minute poll.
                success = False
                next_rotation = time.monotonic() + TV_CHECK_SECONDS
            else:
                # After a possibly ambiguous upload, keep the longer backoff.
                next_rotation = time.monotonic() + (INTERVAL if success else max(INTERVAL, 1200))
            next_check = min(next_check, time.monotonic())

        if NEXT_REQUEST.exists() and last_state in ("on", "ambiguous") and not night_now():
            NEXT_REQUEST.unlink(missing_ok=True)
            LOG.info("Immediate rotation requested")
            next_rotation = 0.0
        time.sleep(2)

if __name__ == "__main__":
    main("--loop" in sys.argv)
