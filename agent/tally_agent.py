"""Tally Cloud robot (runs on GitHub Actions). Every step reports to the website, which sends it to the owner's
WhatsApp with a screenshot. The secure PIN and the company name come from the owner on WhatsApp, at the moment needed.

Steps (import):  login (email, password, PIN) → Connect → File Manager → D:\\My_Applications\\SFM_TALLY_IMPORT\\<MON YYYY>
→ upload the XML → open TallyPrime → company (asked on WhatsApp) → O: Import → Transactions → path + file → Accept.
Steps (ledger):  login → Connect → TallyPrime → company → Go To Ledger Vouchers → ledger + period → print PDF to D:
→ download it from File Manager → send to WhatsApp.
"""
import base64
import re
import os
import sys
import time
import io
import subprocess
import tempfile
import shutil
import importlib.util
import csv
from pathlib import Path, PureWindowsPath
from datetime import date

import requests
from playwright.sync_api import sync_playwright

JOB = int(os.environ["JOB_ID"].removesuffix(":retry-login"))
if os.environ.get("FLEET_PUMP"):
    # FleetPump: one robot for every pump. Key = HMAC(FLEET_API_TOKEN, "tally:<pump>") — the pump has the same value
    # as TALLY_ROBOT_KEY. The pump's Tally login is fetched from the pump itself (never printed).
    import hashlib
    import hmac
    SITE = os.environ["PUMP_SITE"].rstrip("/")
    if not SITE.startswith("https://"):
        raise SystemExit("PUMP_SITE must be an https:// address")
    _k = hmac.new(os.environ["FLEET_API_TOKEN"].encode(), f"tally:{os.environ['FLEET_PUMP']}".encode(), hashlib.sha256).hexdigest()
    H = {"x-robot-key": _k}
    print(f"::add-mask::{_k}", flush=True)
    _r = requests.get(f"{SITE}/api/tally/job/{JOB}/login", headers=H, timeout=30)
    _r.raise_for_status()
    for _n, _v in (_r.json().get("login") or {}).items():
        if _v:
            print(f"::add-mask::{_v}", flush=True)
            os.environ[_n] = _v
    if not os.environ.get("TALLY_EMAIL") or not os.environ.get("TALLY_PASSWORD"):
        raise SystemExit("This pump has no TALLY_EMAIL / TALLY_PASSWORD in its Vercel settings.")
else:
    SITE, SECRET = os.environ["SFM_SITE"].rstrip("/"), os.environ["SFM_SECRET"]
    H = {"x-cron-secret": SECRET}
LOGIN = "https://in.cloudaccess.tallysolutions.com/login"
IMPORT_ROOT = r"D:\My_Applications\SFM_TALLY_IMPORT"
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


HTTP = requests.Session()


def api(path, **kw):
    r = HTTP.request(kw.pop("method", "GET"), f"{SITE}/api/tally/job/{JOB}{path}", headers=H, timeout=60, **kw)
    r.raise_for_status()
    return r


def step(name, message, page=None, done=False, failed=False, png=None, evidence=None):
    if page is not None and png is None:
        try:
            png = base64.b64encode(page.screenshot(type="png")).decode()
        except Exception:
            png = None
    r = api("/step", method="POST", json={"step": name, "message": message, "png": png, "done": done, "failed": failed, "evidence": evidence}).json()
    if not r.get("ok"):
        raise RuntimeError("Step/screenshot delivery was not accepted; import will not continue")
    print(f"[{name}] {message}", flush=True)


def wait_answer(field, minutes=10):
    end = time.time() + minutes * 60
    while time.time() < end:
        r = api(f"/wait/{field}").json()
        if r.get("state") == "ok":
            return r["answer"]
        if r.get("state") in ("expired", "missing", "cancelled"):
            break
        time.sleep(2)
    raise RuntimeError(f"no {field} received in {minutes} minutes")


def login(ctx):
    page = ctx.new_page()
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(LOGIN, wait_until="domcontentloaded")
    pin = wait_answer("pin")
    inputs = page.locator("input")
    inputs.nth(0).fill(os.environ["TALLY_EMAIL"])
    inputs.nth(1).fill(os.environ["TALLY_PASSWORD"])
    inputs.nth(2).fill(pin)
    pin = None
    page.get_by_role("button", name="Login").click()
    page.wait_for_url("**/dashboard**", timeout=60000)
    step("login", "Login successful")
    return page


LAST_DESK = None


def ui(desk):
    """The part of the page that holds the remote desktop and its side panel / File Manager — when Tally Cloud embeds
    the desktop inside its session page, that is an inner frame, so text and buttons are searched there."""
    for f in desk.frames:
        if _safe(lambda: f.locator("canvas").count() > 0, False):
            return f
    return desk.main_frame


def _safe(fn, default=None):
    """Page checks while Tally Cloud reloads the page (starting the virtual computer) must not crash the robot."""
    try:
        return fn()
    except Exception:
        return default


def connect(page):
    stopped = _safe(lambda: page.get_by_text("Stopped").count(), 0)
    if stopped:
        step("starting", "Starting the virtual computer (it was Stopped) — up to 5 minutes…")
    with page.context.expect_page(timeout=600000) as newp:
        page.get_by_text("Connect", exact=True).click()
    desk = newp.value
    _safe(lambda: desk.wait_for_load_state("domcontentloaded"))
    _safe(lambda: desk.set_viewport_size({"width": 1600, "height": 900}))
    global LAST_DESK
    LAST_DESK = desk
    ready = False
    for _ in range(200):                                    # up to 10 minutes: a stopped virtual computer boots first
        if _safe(lambda: any(f.locator("canvas").count() > 0 for f in desk.frames), False):
            ready = True                                    # the remote screen is there (often embedded in the session page)
            break
        time.sleep(3)
    if not ready:
        raise RuntimeError("the virtual computer did not open within 10 minutes (last address: "
                           + _safe(lambda: desk.url.split("?")[0], "?") + ")")
    # Remote desktop streams may never become network-idle. Wait only for its canvas.
    time.sleep(2)
    dismiss_popups(desk)
    step("connect", "Virtual computer connected", desk)
    return desk


def dismiss_popups(desk):
    """Tally Cloud's "Auto-Shutdown on Timeout" / "Scheduled Shutdown" alerts are drawn inside the remote screen
    (not page buttons): click their "Okay" (measured from a real screenshot: ~x 593, y 453 at 1600×900), then Enter."""
    for label in ("Okay", "OK", "Ok"):
        b = ui(desk).get_by_role("button", name=label)
        if _safe(lambda: b.count(), 0):
            _safe(lambda: b.first.click(timeout=2000))
    text, _ = read_screen(desk)
    if any(label in text.lower() for label in ("auto-shutdown on timeout", "scheduled shutdown")):
        desk.mouse.click(593, 453)
        time.sleep(1)
        text, _ = read_screen(desk)
        if any(label in text.lower() for label in ("auto-shutdown on timeout", "scheduled shutdown")):
            raise RuntimeError("Shutdown alert remains open; stopped before typing into Tally")


# The side panel (opened with « at the right edge): power, full screen, notifications, File Manager, permissions,
# display, help — one button every 72 px, the first 44 px from the top, 49 px from the right edge (measured).
SIDE = {"power": 0, "fullscreen": 1, "notifications": 2, "File Manager": 3, "permissions": 4, "display": 5, "help": 6}


def _fm_open(desk):
    return _safe(lambda: any(f.get_by_text("Navigate to folders").count() > 0 or f.get_by_text("Drop files here").count() > 0 for f in desk.frames), False)


def side_button(desk, title):
    vw, vh = desk.viewport_size["width"], desk.viewport_size["height"]
    fr = ui(desk)
    btn = fr.locator(f"[title='{title}'], [aria-label='{title}']")
    if _safe(lambda: btn.count(), 0):
        btn.first.click(); time.sleep(2)
        if title != "File Manager" or _fm_open(desk):
            return
    if not _safe(lambda: fr.locator("[title='File Manager'], [aria-label='File Manager']").count(), 0):
        desk.mouse.click(vw - 55, vh // 2); time.sleep(1.5)            # « open the panel (if it is closed)
    idx = SIDE[title]
    for i in (idx, idx - 1, idx + 1):                                  # measured position first, then its neighbours
        desk.mouse.click(vw - 49, 44 + 72 * i); time.sleep(2.5)
        if title != "File Manager" or _fm_open(desk):
            return
        desk.keyboard.press("Escape"); time.sleep(1)                   # a different panel opened — close it
    raise RuntimeError("the File Manager did not open")


def upload_xml(desk, name, xml):
    side_button(desk, "File Manager")
    fm = next((f for f in desk.frames if _safe(lambda: f.get_by_text("Drop files here").count() > 0, False)), ui(desk))
    month = import_month(name)
    for part in ("My_Applications", "SFM_TALLY_IMPORT"):
        fm.get_by_text(part, exact=True).first.dblclick(); time.sleep(2)
    if not _safe(lambda: fm.get_by_text(month, exact=True).count(), 0):     # new month: create the folder
        _safe(lambda: fm.locator("button[title*='older'], button[aria-label*='older']").first.click(timeout=5000))
        time.sleep(1)
        box = fm.get_by_placeholder(re.compile("folder name", re.I))
        if _safe(lambda: box.count(), 0):
            box.first.fill(month)
            _safe(lambda: fm.get_by_role("button", name=re.compile("^create$", re.I)).first.click(timeout=5000))
        else:
            desk.keyboard.type(month); desk.keyboard.press("Enter")
        _safe(lambda: fm.get_by_text(month, exact=True).first.wait_for(timeout=15000))
    if not _safe(lambda: fm.get_by_text(month, exact=True).count(), 0):
        raise RuntimeError(f"Could not create the intended folder {month}; upload stopped")
    fm.get_by_text(month, exact=True).first.dblclick(); time.sleep(2)
    if Path(name).name != name or not re.fullmatch(r"SFM_Tally_Import_\d{2}-\d{2}-\d{4}_to_\d{2}-\d{2}-\d{4}(?:_job\d+)?\.xml", name):
        raise RuntimeError("Unexpected import filename")
    # Browser payload avoids a second disk copy and filename collisions.
    fm.locator("input[type=file]").first.set_input_files({"name": name, "mimeType": "application/xml", "buffer": xml.encode("utf8")})
    fm.get_by_text("Upload", exact=False).last.click()
    fm.get_by_text(name, exact=True).first.wait_for(timeout=120000)
    step("upload", f"Uploaded to {IMPORT_ROOT}\\{month}\\{name}", desk)
    desk.keyboard.press("Escape")
    return PureWindowsPath(IMPORT_ROOT, month, name)


def _tally_on_screen(desk):
    """True when the TallyPrime window is showing: its top bar is blue (#1C4F9C-ish); the empty desktop is dark grey
    (#252525). Looks at a strip across the top of the remote screen (left of the side panel)."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
        w, h = im.size
        blue = total = 0
        for x in range(int(w * 0.10), int(w * 0.85), 12):
            for y in range(int(h * 0.01), int(h * 0.12), 6):
                r, g, b = im.getpixel((x, y))
                total += 1
                if b > 100 and b > r + 40 and b > g + 10:
                    blue += 1
        return blue / max(total, 1) > 0.25
    except Exception:
        return False


TALLY_ICON = (60, 135)            # measured on the remote desktop (1600×900): the TallyPrime icon under Disk (D:)


def close_side_panel(desk):
    vw, vh = desk.viewport_size["width"], desk.viewport_size["height"]
    if _safe(lambda: ui(desk).locator("[title='File Manager'], [aria-label='File Manager']").count(), 0):
        desk.mouse.click(vw - 129, vh // 2); time.sleep(1)        # » closes the side panel when it is open
    # Never send an unconditional Esc here: Gateway would open the quit prompt.
    if _fm_open(desk):
        desk.keyboard.press("Escape"); time.sleep(0.5)


def quit_dialog(text):
    return bool(re.search(r"\bquit\s*\?", text, re.I) or
                (re.search(r"\bquit\b", text, re.I) and re.search(r"\byes\s+or\s+no\b", text, re.I)))


def dismiss_quit(desk):
    # File Manager/side-panel clicks can retain keyboard focus outside Tally.
    # Focus the observed dialog title (not Yes), then cancel it.
    click_setting(desk, ["Quit"], activate=False, ocr_mode=11)
    desk.keyboard.press("Escape", delay=100)
    try:
        return wait_screen(desk, lambda t: not quit_dialog(t), 5)
    except RuntimeError:
        text, png = read_screen(desk)
        if not quit_dialog(text):
            return text, png
        # Only a still-visible Quit confirmation may receive the explicit No key.
        desk.keyboard.press("n", delay=100)
        return wait_screen(desk, lambda t: not quit_dialog(t), 10)


def account_books_menu(text):
    value = compact(text)
    return "ledger" in value and any(label in value for label in
           ("groupvouchers", "cashbankbooks", "salesregister", "journalregister"))


def gateway_menu_visible(text):
    low = text.lower()
    # Day Book and Display More Reports are choices on Gateway itself.
    # Recognise its Masters and Transactions menu before interpreting those labels.
    if ("gateway of tally" not in low or quit_dialog(text) or account_books_menu(text)
            or "accountbooks" in compact(text)):
        return False
    if any(label in low for label in ("import transactions", "specify file path", "select company",
            "list of file formats", "export configuration", "change voucher type", "vch type",
            "vch no", "debit amount", "credit amount", "list of ledgers", "name of ledger")):
        return False
    # The Gateway header is enough to stop navigation if OCR misses a menu item.
    return True


def recover_tally_screen(desk):
    """Return from known reports/dialogs without accepting or modifying vouchers."""
    for _ in range(10):
        text, _ = read_screen(desk)
        low = text.lower()
        if quit_dialog(text):
            text, _ = dismiss_quit(desk)
            low = text.lower()
        if gateway_menu_visible(text):
            return
        if account_books_menu(text) or any(label in low for label in ("specify file path", "incorrect file", "import transactions", "list of file formats",
                                               "day book", "ledger vouchers", "account books", "display more reports",
                                               "name of ledger", "list of ledgers", "export configuration", "change voucher type")):
            desk.keyboard.press("Escape"); time.sleep(0.5)
            continue
        if "gateway of tally" in low or "select company" in low or "list of companies" in low:
            return
        raise RuntimeError("Tally is on an unrecognised screen; return to Gateway of Tally and try again")
    raise RuntimeError("Could not return to Gateway from the previous task")


def _tally_window_somewhere(desk):
    """A TallyPrime window that is not full screen (e.g. left small in the corner with an "Error" box, 21 Nov):
    white/blue window area on the dark desktop in the left part of the screen."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
        w, h = im.size
        light = total = 0
        for x in range(int(w * 0.01), int(w * 0.25), 8):
            for y in range(int(h * 0.05), int(h * 0.70), 8):
                r, g, b = im.getpixel((x, y))
                total += 1
                if (r > 200 and g > 200 and b > 200) or (b > 100 and b > r + 40):
                    light += 1
        return light / max(total, 1) > 0.35
    except Exception:
        return False


def fix_tally_window(desk):
    """Owner (21 Nov): Tally open but small / behind an error → press OK, maximise, and if needed close TallyPrime and
    open it again. Checks the screen after every try; True when Tally fills the screen."""
    tries = [
        ("OK on the error box", lambda: (desk.keyboard.press("Enter"), time.sleep(1), desk.mouse.click(89, 108),
                                         time.sleep(1), desk.keyboard.press("Enter"))),
        ("maximise the window", lambda: (desk.mouse.click(150, 300), desk.keyboard.press("Super+Up"), time.sleep(1),
                                         desk.keyboard.press("Alt+F10"))),
        ("double-click its title bar", lambda: desk.mouse.dblclick(150, 6)),
    ]
    for name, act in tries:
        if _tally_on_screen(desk):
            return True
        _safe(act)
        time.sleep(3)
    if _tally_on_screen(desk):
        return True
    # close TallyPrime and open it again from the desktop icon
    step("tally", "Tally was open in a small window — closing TallyPrime and opening it again…", desk)
    for _ in range(2):
        _safe(lambda: desk.mouse.click(150, 300)); time.sleep(0.5)
        desk.keyboard.press("Alt+F4"); time.sleep(2)
        desk.keyboard.press("y"); time.sleep(0.5); desk.keyboard.press("Enter"); time.sleep(4)
        if not _tally_window_somewhere(desk):
            break
    desk.mouse.dblclick(*TALLY_ICON)
    for _ in range(30):
        time.sleep(3)
        if _tally_on_screen(desk):
            return True
        if _tally_window_somewhere(desk):
            for name, act in tries:
                _safe(act); time.sleep(2)
                if _tally_on_screen(desk):
                    return True
    return _tally_on_screen(desk)


def open_tally(desk):
    close_side_panel(desk)
    dismiss_popups(desk)
    opened = _tally_on_screen(desk)
    if not opened and _tally_window_somewhere(desk):             # Tally already open, but small / behind an error
        opened = fix_tally_window(desk)
    for attempt in range(2):
        if opened:
            break
        desk.mouse.dblclick(*TALLY_ICON)
        for _ in range(30):                                      # up to 90 s for TallyPrime to start
            time.sleep(3)
            if _tally_on_screen(desk):
                opened = True
                break
        if not opened and _tally_window_somewhere(desk):         # it opened, but not full screen
            opened = fix_tally_window(desk)
        if opened:
            break
    if not opened:
        raise RuntimeError("TallyPrime did not open (the screen still shows the desktop) — nothing was imported")
    time.sleep(5)
    recover_tally_screen(desk)
    step("tally", "TallyPrime opened — which company?", desk)
    company = wait_answer("company")
    text, _ = read_screen(desk)
    picker = any(w in compact(text) for w in ("createcompany", "selectremotecompany", "specifypath", "datapath",
                                               "listofcompanies", "selectcompany"))
    if picker:                                   # the company list is open → choose the company
        desk.keyboard.type(company, delay=35)
        desk.keyboard.press("Enter")
    elif compact(company) not in compact(text) and "gateway of tally" in text.lower():
        raise RuntimeError("A different company is already open. Select the requested company in Tally and restart the job.")
    # Otherwise the company is already open: type nothing — on the Gateway every letter is a menu shortcut
    # (typing "SAI FUEL MART…" opened BaNking → Deposit Slip on 06 Nov).
    if not _tally_on_screen(desk):
        raise RuntimeError("Tally closed while opening the company — nothing was imported")
    wait_screen(desk, lambda text: compact(company) in compact(text) and "gateway of tally" in text.lower(), 30)
    step("company", f"Company visible: {company}", desk)
    return company


def compact(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def read_screen(desk):
    """Read the remote canvas, never infer import success from a window colour."""
    from PIL import Image, ImageOps
    png = desk.screenshot(type="png")
    image = Image.open(io.BytesIO(png)).convert("RGB")
    image = ImageOps.grayscale(image).resize((image.width * 2, image.height * 2))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "screen.png"
        image.save(path)
        result = subprocess.run(["tesseract", str(path), "stdout", "--psm", "11"],
                                capture_output=True, text=True, timeout=15, check=True)
    return result.stdout, base64.b64encode(png).decode()


MONITOR_STOP = False
LAST_ACTIVE_CHECK = 0.0


def check_active(force=False):
    global LAST_ACTIVE_CHECK
    if MONITOR_STOP and (force or time.monotonic() - LAST_ACTIVE_CHECK >= 2):
        if not api("/active").json().get("active"):
            raise RuntimeError("Tally job stopped")
        LAST_ACTIVE_CHECK = time.monotonic()


def wait_screen(desk, predicate, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        check_active()
        text, png = read_screen(desk)
        if predicate(text):
            return text, png
        time.sleep(1)
    raise RuntimeError("Expected Tally screen was not verified; inspect the screenshot")


def result_counts(text):
    low = text.lower()
    if any(label in low for label in ("file to import", "list of file formats", "file path")):
        return None
    counts = {}
    for key in ("created", "altered", "errors", "ignored"):
        found = re.findall(r"\b" + key + r"\s*[:=]?\s*(\d+)\b", low)
        if len(found) != 1:
            return None
        counts[key] = int(found[0])
    return counts


def import_month(name):
    match = re.fullmatch(r"SFM_Tally_Import_(\d{2}-\d{2}-\d{4})_to_\d{2}-\d{2}-\d{4}(?:_job\d+)?\.xml", name)
    if not match:
        raise RuntimeError("Unexpected import filename")
    from datetime import datetime
    start = datetime.strptime(match[1], "%d-%m-%Y")
    return f"{MON[start.month - 1]} {start.year}"


def remote_type(desk, value):
    # Canvas RDP clients consume physical key events, not browser text insertion.
    shifted = {"_": "Minus", ":": "Semicolon"}
    for char in value:
        if char in shifted or char.isascii() and char.isupper():
            key = shifted.get(char, "Key" + char)
            desk.keyboard.down("Shift")
            try:
                desk.keyboard.press(key, delay=35)
            finally:
                desk.keyboard.up("Shift")
        else:
            key = {"\\": "Backslash", " ": "Space", ".": "Period", "-": "Minus"}.get(char, char)
            desk.keyboard.press(key, delay=35)


def exact_path_visible(text, path):
    # Preserve punctuation: underscores and hyphens are different directory names.
    return path.casefold() in " ".join(text.split()).casefold()


def replace_field(desk, value):
    # Tally fields do not reliably implement Windows Shift+End selection.
    # Home + Delete clears the focused field without Ctrl+A (which would submit).
    desk.keyboard.press("Home")
    for _ in range(260):
        desk.keyboard.press("Delete")
    remote_type(desk, value)


def import_input_focused(desk, file_dialog):
    from PIL import Image
    text, png = read_screen(desk)
    frame = Image.open(io.BytesIO(base64.b64decode(png))).convert("RGB")
    panel = import_form_geometry(frame)
    row = import_active_row(frame, panel) if panel else None
    if row == 1 or format_list_open(text) or path_error(text) or "spellingerror" in compact(text):
        return False
    if file_dialog:
        return path_dialog(text)
    return row == 2 and not path_dialog(text) and not file_picker_open(text)


def replace_import_field(desk, value, *, file_dialog=False):
    # Recheck after selection. Remote navigation can move focus before text arrives.
    if not import_input_focused(desk, file_dialog):
        raise RuntimeError("Path input lost focus before selection")
    desk.keyboard.press("End")
    desk.keyboard.press("Shift+Home")
    if not import_input_focused(desk, file_dialog):
        raise RuntimeError("Path input lost focus before typing")
    remote_type(desk, value)


def path_dialog(text):
    return "specify file path" in text.lower() or "specify folder path" in text.lower()


def path_error(text):
    return any(x in text.lower() for x in ("incorrect file", "invalid path", "path does not exist", "file not found"))


def format_list_open(text):
    return ("listoffileformats" in compact(text) or
            all(re.search(r"\b" + word + r"\b", text, re.I) for word in ("excel", "json", "xml")))


def file_picker_open(text):
    if format_list_open(text) or path_error(text) or path_dialog(text):
        return False
    labels = {compact(line) for line in text.splitlines()}
    option = bool(labels & {"specifypath", "spectypath"}) or "specifypath" in compact(text)
    menu = ("listoffiles" in compact(text) or bool(labels & {"showmore", "seowmore"})
            or "selectfromdrive" in compact(text))
    return (option and menu) or "listoffiles" in compact(text)


def list_popup_open(desk):
    """Tally's "List of Files" (light-blue panel with one orange selected row) open in the lower half of the screen —
    found by colour, because its white-on-blue title and the form behind it are often unreadable / covered."""
    from PIL import Image
    im = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
    W, H = im.size
    def orange(p): r, g, b = p; return r > 225 and 150 < g < 225 and b < 110
    def light_blue(p): r, g, b = p; return 200 < r < 240 and 220 < g < 250 and b > 235
    for y in range(int(H * .5), int(H * .97), 2):
        run = best = 0
        for x in range(int(W * .2), int(W * .85), 2):
            run = run + 1 if orange(im.getpixel((x, y))) else 0
            best = max(best, run)
        if best * 2 >= 0.12 * W:
            blue = sum(light_blue(im.getpixel((x, yy))) for x in range(int(W * .2), int(W * .85), 6)
                       for yy in range(max(0, y - 160), y, 8))
            if blue > 60:
                return True
    return False


def on_file_to_import(desk, text=None):
    text = text if text is not None else read_screen(desk)[0]
    if format_list_open(text):
        return False
    return file_picker_open(text) or active_import_row(desk) == 3 or list_popup_open(desk)


def active_import_row(desk):
    """Which row of the Import Transactions form is highlighted (1 Format, 2 Path, 3 File to Import) — read from the
    yellow highlight, not from OCR (the white-on-blue "List of Files" header is often unreadable)."""
    from PIL import Image
    frame = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
    panel = import_form_geometry(frame)
    return import_active_row(frame, panel) if panel else None


def select_import_path(desk, folder):
    text, _ = read_screen(desk)
    if exact_path_visible(text, folder) or on_file_to_import(desk, text):
        return
    if format_list_open(text) or path_dialog(text) or path_error(text):
        raise RuntimeError("Close the open import dialog before setting File Path")
    click_setting(desk, ["File Path"], value_field=True)
    text, _ = read_screen(desk)
    if on_file_to_import(desk, text):
        return                                          # Tally kept the last folder and is on File to Import
    if format_list_open(text) or path_dialog(text) or path_error(text):
        raise RuntimeError("File Path is covered by a dialog; stopped before typing")
    replace_import_field(desk, folder)
    desk.keyboard.press("Enter")
    # Never type a filename while the path modal or its error is still open.
    def accepted(text):
        if path_error(text):
            raise RuntimeError(f"Tally rejected folder {folder}; filename was NOT entered")
        return not path_dialog(text) and exact_path_visible(text, folder)
    wait_screen(desk, accepted, 20)


def select_import_file(desk, folder, name):
    if on_file_to_import(desk):                         # on File to Import (its file list open) → type the exact name
        remote_type(desk, name)
        _safe(lambda: wait_screen(desk, lambda t: name.casefold() in t.casefold(), 10))
        desk.keyboard.press("Enter"); time.sleep(1)
        return
    text, _ = read_screen(desk)
    if not file_picker_open(text):
        click_setting(desk, ["File to Import"], value_field=True)
        text, _ = read_screen(desk)
    if format_list_open(text) or path_error(text):
        raise RuntimeError("File to Import is covered by a dialog")
    if not path_dialog(text):
        if not file_picker_open(text):
            text, _ = wait_screen(desk, lambda t: file_picker_open(t) or path_dialog(t), 10)
        if file_picker_open(text):                      # the folder was confirmed at upload; OCR can misread the long path
            remote_type(desk, name)                     # Tally filters the List of Files as you type
            _safe(lambda: wait_screen(desk, lambda t: name.casefold() in t.casefold(), 10))
            desk.keyboard.press("Enter"); time.sleep(1)
            return
        if not path_dialog(text):
            click_setting(desk, ["Specify Path", "Specty Path"], activate=False, ocr_mode=11)
            text, _ = read_screen(desk)
            if file_picker_open(text):
                desk.keyboard.press("Enter")
            wait_screen(desk, path_dialog, 10)
    replace_import_field(desk, folder + "\\" + name, file_dialog=True)
    desk.keyboard.press("Enter")


def file_tail(name):
    """The part of the file name Tally keeps visible even when it shortens a long name: end date + job, e.g.
    "16122026job103xml". Matching only the full name lets an OLD file name (kept by Tally) look fine."""
    m = re.search(r"to_(\d{2}-\d{2}-\d{4})(_job\d+)?\.xml$", name, re.I)
    return compact(m.group(0)) if m else compact(name)


def right_file(text, name):
    return name.casefold() in text.casefold() or file_tail(name) in compact(text)


def yesno_popup(text):
    v = compact(text)
    return "yes/no" in text.lower().replace(" ", "") or ("yesno" in v and "backup" in v)


def clear_backup_typing(desk, n=60):
    """Text typed into "Backup Company Data before Import" opens its Yes/No list — delete just those characters.
    (No Escape: in Tally that leaves the form. No extra Backspace: on an empty field it moves back a field.)"""
    for _ in range(n):
        desk.keyboard.press("Backspace")
    time.sleep(1)


def back_to_file_row(desk):
    """From "Backup Company Data" go back ONE field with the keyboard (a mouse click does not move Tally's focus over
    the remote desktop — #104). True when File to Import is the active row or its List of Files is open."""
    for key in ("Shift+Tab", "Backspace", "Shift+Tab"):
        if on_file_to_import(desk):
            return True
        text, _ = read_screen(desk)
        desk.keyboard.press(key); time.sleep(1.2)
    return on_file_to_import(desk)


def type_file_name(desk, name):
    remote_type(desk, name); time.sleep(1.5)                      # Tally narrows the List of Files to this file
    _safe(lambda: wait_screen(desk, lambda t: right_file(t, name), 6))
    desk.keyboard.press("Enter"); time.sleep(1.5)                 # → Backup Company Data (stop here)


def fill_import_form(desk, folder, name, force_path=False):
    """The same short key sequence every day (owner, 06 Nov): Enter on File Format (XML stays) → File Path: keep it when
    Tally already shows this month's folder, otherwise type the folder (also into "Specify File Path" if it opens) →
    File to Import: type the exact file name in the list → Enter. The owner checks the photo before anything is
    imported, so no step stops half-way on an unreadable screen."""
    month = PureWindowsPath(folder).name                          # e.g. "NOV 2026"
    desk.keyboard.press("Enter"); time.sleep(1.5)                 # File Format → File Path
    text, _ = read_screen(desk)
    if format_list_open(text):                                    # the format list opened instead: choose XML
        remote_type(desk, "XML"); time.sleep(0.5); desk.keyboard.press("Enter"); time.sleep(1.5)
        text, _ = read_screen(desk)
    if force_path or compact(month) not in compact(text) or path_error(text):   # another month (or retry) → set it
        if not (path_dialog(text) or "specifyfilepath" in compact(text)):
            remote_type(desk, folder); time.sleep(1)
            text, _ = read_screen(desk)
        if path_dialog(text) or "specifyfilepath" in compact(text):
            for _ in range(140):
                desk.keyboard.press("Backspace")
            remote_type(desk, folder); time.sleep(1)
    desk.keyboard.press("Enter"); time.sleep(2)                   # File Path → File to Import (its list opens)
    text, _ = read_screen(desk)
    if path_dialog(text) or "specifyfilepath" in compact(text):   # the path box is still open: confirm it
        desk.keyboard.press("Enter"); time.sleep(2)
        text, _ = read_screen(desk)
    # Type the name ONLY when File to Import is the active row / its list is open — never into another field.
    # (17 Dec #103/#104: Tally kept the old file, focus went on to Backup.)
    if not on_file_to_import(desk) and not back_to_file_row(desk):
        raise RuntimeError("Could not get back to File to Import; nothing was typed or imported")
    type_file_name(desk, name)
    text, _ = read_screen(desk)
    if yesno_popup(text):                                         # the name still landed in Backup: delete exactly it
        clear_backup_typing(desk, len(name))
        text, _ = read_screen(desk)
    if not right_file(text, name):                                # still the old name → go back once more and retype
        if back_to_file_row(desk):
            type_file_name(desk, name)


def import_xml(desk, uploaded, company, expected):
    folder, name = str(uploaded.parent), uploaded.name
    if uploaded.parent != PureWindowsPath(IMPORT_ROOT, import_month(name)):
        raise RuntimeError("Upload folder does not match requested file date")
    if not _tally_on_screen(desk):
        raise RuntimeError("Tally is not on the screen — nothing was imported")
    desk.keyboard.press("Alt+O"); time.sleep(1)
    desk.keyboard.press("t")
    wait_screen(desk, lambda t: "importtransactions" in compact(t))
    fill_import_form(desk, folder, name)
    first_try = True
    def filled(text):
        value = compact(text)
        return (name.casefold() in text.casefold() and exact_path_visible(text, folder)
                and compact(company) in value and not format_list_open(text)
                and not file_picker_open(text) and "listoffiles" not in value
                and not path_dialog(text) and not path_error(text))
    # OCR can split long Windows paths. Let the owner inspect the actual filled
    # rows, and bind manual approval to their pixels so it cannot approve a later edit.
    def form_rows(png):
        from PIL import Image
        frame = Image.open(io.BytesIO(base64.b64decode(png))).convert("RGB")
        panel = import_form_geometry(frame)
        if panel:
            x, y, w, h = panel
            # Compare only the three value rows. A blinking cursor on Backup
            # and remote desktop colour changes elsewhere are irrelevant.
            rows = []
            for top, bottom in ((.19, .245), (.245, .30), (.30, .35)):
                field = frame.crop((x+round(.46*w), y+round(top*h),
                                    x+round(.99*w), y+round(bottom*h)))
                ink = field.convert("L").point(lambda level: 255 if level < 115 else 0)
                bounds = ink.getbbox()
                if not bounds:
                    return None
                glyphs = ink.crop(bounds)
                rows.append((glyphs.size, glyphs.tobytes()))
            return tuple(rows)

    def reviewable(t):
        v = compact(t)
        return (filled(t) or ("importtransactions" in v and "backup" in v and right_file(t, name)
                and not yesno_popup(t) and compact(company) in v and not format_list_open(t) and "listof" not in v
                and not path_dialog(t) and not path_error(t) and "error" not in v))

    got = _safe(lambda: wait_screen(desk, reviewable, 15), None)
    if got is None and first_try:                       # 2nd try: back to the Gateway, fresh form, folder set explicitly
        _safe(lambda: return_to_gateway(desk, company))
        desk.keyboard.press("Alt+O"); time.sleep(1)
        desk.keyboard.press("t"); time.sleep(3)
        fill_import_form(desk, folder, name, force_path=True)
        got = _safe(lambda: wait_screen(desk, reviewable, 15), None)
    if got is None:                                     # still not right: import nothing, hand over the last 4 key presses
        text, png = read_screen(desk)
        step("manual", f"I could not fill the import form reliably — nothing was imported. The file is uploaded; to finish "
             f"in Tally: Alt+O → Transactions → File Path: {folder} → File to Import: {name} → Enter (Backup: Yes) → A: Accept.",
             png=png, failed=True)
        return
    text, png = got
    step("awaiting_import", f"Check the screenshot: {company}, folder {folder}, file {name}, {expected} vouchers. "
         "Reply IMPORT to import, or STOP.", png=png)
    if wait_answer("import") != "IMPORT":
        raise RuntimeError("Import cancelled before submission")
    text, png = read_screen(desk)
    if "importtransactions" not in compact(text):          # the form must still be open
        raise RuntimeError("The Import Transactions form is no longer on the screen; nothing submitted")
    if not right_file(text, name) or yesno_popup(text):     # never import another (old) file
        raise RuntimeError(f"File to Import does not show {name}; nothing submitted")
    step("submitting", f"Submitting {name}; check Day Book before any retry.")
    desk.keyboard.press("Enter")
    observed_progress = False
    remaining_form_enters = 1
    accepted = False

    def finished(t):
        nonlocal observed_progress, remaining_form_enters, accepted
        v = compact(t)
        if result_counts(t) is not None:
            return True
        if any(word in v for word in ("spellingerror", "incorrectfile", "importfailed")):
            raise RuntimeError("Tally reported an import error")
        if "pressanykey" in v:
            return "import" in v or observed_progress
        if "import" in v and ("%" in t or "importing" in v):
            observed_progress = True
            return False
        if observed_progress and gateway_menu_visible(t) and compact(company) in v:
            return True
        if not observed_progress and not accepted:
            if re.search(r'\baccept\s*\?', t, re.I) and "yes" in v and "no" in v:
                accepted = True
                desk.keyboard.press("Enter")
            elif remaining_form_enters and reviewable(t):
                remaining_form_enters -= 1
                desk.keyboard.press("Enter")
        return False

    time.sleep(0.6)
    text, png = wait_screen(desk, finished, 180)
    counts = result_counts(text)
    from datetime import datetime
    dates = re.findall(r"\d{2}-\d{2}-\d{4}", name)
    d1, d2 = [datetime.strptime(v, "%d-%m-%Y").date() for v in dates]
    if "pressanykey" in compact(text):
        desk.keyboard.press("Enter")                         # "press any key to continue"
        time.sleep(2)
        text, png = read_screen(desk)
        counts = result_counts(text) or counts
    step("import_result", f"Tally finished importing {name} — confirmation screen"
         + (f": created {counts['created']}, altered {counts['altered']}, errors {counts['errors']}" if counts else ""), png=png)
    if counts is not None:
        desk.keyboard.press("Escape")  # close the import statistics
    if not daybook_check(desk, company, d1, d2, done=False):
        step("review_required", "Import statistics were returned, but Day Book shows no entries. Check filters and vouchers before retrying.", desk)
        return
    if not counts or counts["errors"] or counts["ignored"] or counts["created"] + counts["altered"] != expected:
        step("review_required", f"Day Book shows entries for {d1} to {d2}. Full import of {expected} "
             f"vouchers is unconfirmed. Tally statistics: {counts or 'unavailable'}.", desk)
        return
    step("import_verified", f"Tally result for {name}: created {counts['created']}, "
         f"altered {counts['altered']}, errors 0, ignored 0. Expected {expected} vouchers.",
         png=png, done=True, evidence={"counts": counts, "filename": name})


def date_visible(text, value):
    tokens = re.findall(r"\b(\d{1,2})[-/ .]([A-Za-z]{3,9}|\d{1,2})[-/ .](\d{2}|\d{4})\b", text)
    for d, m, y in tokens:
        month = int(m) if m.isdigit() else next((i+1 for i, name in enumerate(MON) if name.lower() == m[:3].lower()), 0)
        year = int(y) + (2000 if len(y) == 2 else 0)
        if (int(d), month, year) == (value.day, value.month, value.year):
            return True
    return False


def set_period(desk, d1, d2):
    desk.keyboard.press("Alt+F2")
    wait_screen(desk, lambda t: "period" in t.lower() and "from" in t.lower() and "to" in t.lower())
    replace_field(desk, d1.strftime("%d-%m-%Y")); desk.keyboard.press("Enter")
    replace_field(desk, d2.strftime("%d-%m-%Y")); desk.keyboard.press("Enter")


def gateway(desk, company):
    previous = None
    for _ in range(8):
        text, _ = read_screen(desk)
        if quit_dialog(text):
            text, _ = dismiss_quit(desk)
        low = text.lower()
        if gateway_menu_visible(text):
            if compact(company) not in compact(text):
                raise RuntimeError("Gateway is visible but company could not be verified; stopped without pressing Esc")
            return
        fingerprint = compact(text)
        if fingerprint == previous:
            raise RuntimeError("Screen did not change after Esc; stopped before sending another Esc")
        previous = fingerprint
        desk.keyboard.press("Escape"); time.sleep(0.5)
    raise RuntimeError("Could not verify company Gateway before report shortcuts")


def return_to_gateway(desk, company=None):
    close_side_panel(desk)
    if company:
        gateway(desk, company)
    else:
        recover_tally_screen(desk)


def open_report(desk, report, company, d1, d2, ledger=None):
    gateway(desk, company)
    if ledger:
        desk.keyboard.press("d")
        wait_screen(desk, lambda t: "accountbooks" in compact(t) and not account_books_menu(t))
        desk.keyboard.press("a")
        wait_screen(desk, account_books_menu)
        desk.keyboard.press("l")
        wait_screen(desk, lambda t: any(label in compact(t) for label in
                    ("listofledgers", "nameofledger", "selectledger")) and not account_books_menu(t))
        remote_type(desk, ledger); desk.keyboard.press("Enter")
    else:
        desk.keyboard.press("k")
    wait_screen(desk, lambda t: compact(report) in compact(t) and compact(company) in compact(t))
    if report == "Day Book" and d1 == d2:
        desk.keyboard.press("F2")
        wait_screen(desk, lambda t: "date" in t.lower())
        replace_field(desk, d1.strftime("%d-%m-%Y")); desk.keyboard.press("Enter")
    else:
        set_period(desk, d1, d2)
    def verified(text):
        return (compact(report) in compact(text) and compact(company) in compact(text)
                and date_visible(text, d1) and date_visible(text, d2)
                and "change period" not in text.lower()
                and (not ledger or compact(ledger) in compact(text)))
    return wait_screen(desk, verified)


def daybook_check(desk, company, d1, d2, done=True):
    text, png = open_report(desk, "Day Book", company, d1, d2)
    # Owner-requested quick check: inspect the dated report once, without opening
    # a voucher filter or paging through unrelated entries. Absence is view-scoped.
    if (not png or "day book" not in text.lower() or compact(company) not in compact(text)
            or not date_visible(text, d1) or not date_visible(text, d2)
            or any(label in text.lower() for label in
                   ("change voucher type", "name of voucher type", "voucher types", "change period", "change date"))):
        raise RuntimeError("Day Book is obscured or its date/company is unreadable; check the screenshot")
    found = bool(re.search(r"\b(?:HSD|MS)\b", text, re.I))
    if found:
        observation = "YES — HSD/MS data found in Day Book."
    else:
        observation = "NO DATA FOUND — no HSD/MS entries visible in this Day Book view."
    step("daybook_checked" if done else "daybook_evidence", f"{company}: {d1:%d/%m/%Y}–{d2:%d/%m/%Y}. " + observation,
         png=png, done=done)
    return found


def import_form_geometry(image):
    """Locate the connected white import panel independently of OCR word grouping."""
    from PIL import ImageChops, ImageDraw
    width, height = image.size
    mask = image.convert("L").point(lambda p: 255 if p >= 244 else 0)
    seed = (width // 2, int(height * 0.62))
    if mask.getpixel(seed) != 255:
        return None
    before = mask.copy()
    ImageDraw.floodfill(mask, seed, 80)
    bounds = ImageChops.difference(mask, before).getbbox()
    if not bounds:
        return None
    left, top, right, bottom = bounds
    w, h = right - left, bottom - top
    if not (2.19 < w / h < 2.42 and 0.38 * width < w < 0.66 * width):
        return None
    return left, top, w, h


def import_active_row(image, panel):
    from statistics import median
    left, top, w, h = panel
    scores = []
    for fraction in (0.217, 0.272, 0.325):
        y = round(top + fraction * h)
        counts = []
        radius = max(2, round(0.018*h))
        for yy in range(y-radius, y+radius+1):
            pixels = [image.getpixel((xx, yy)) for xx in
                      range(round(left+0.48*w), round(left+0.74*w))]
            counts.append(sum(r > 170 and g > 135 and r > b+22 and g > b+12
                              for r,g,b in pixels) / len(pixels))
        scores.append(max(median(counts[i:i+3]) for i in range(len(counts)-2)))
    hits = [i+1 for i, score in enumerate(scores) if score > 0.38]
    return hits[0] if len(hits) == 1 else None


def click_setting(desk, labels, value_field=False, activate=True, ocr_mode=6):
    """Locate the visible setting, rather than typing through guessed export fields."""
    from PIL import Image
    image = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
    if value_field and labels in (["File Path"], ["File to Import"]):
        target = 2 if labels == ["File Path"] else 3
        panel = import_form_geometry(image)
        current = import_active_row(image, panel) if panel else None
        if current == target:
            return
        if current == target - 1:
            text, _ = read_screen(desk)
            if format_list_open(text) or path_dialog(text) or path_error(text):
                raise RuntimeError("Close the open import dialog before moving fields")
            desk.keyboard.press("Enter")
            for _ in range(12):
                time.sleep(0.2)
                frame = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
                if import_form_geometry(frame) == panel and import_active_row(frame, panel) == target:
                    return
            text, _ = read_screen(desk)
            frame = Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")
            if file_picker_open(text) or (panel and import_active_row(frame, panel) == target + 1) or (
                    not format_list_open(text) and list_popup_open(desk)):
                return                                  # Tally kept the last folder and moved on to File to Import
            raise RuntimeError("Tally did not highlight " + labels[0] + " after advancing one field")
    image = image.resize((image.width * 2, image.height * 2))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "settings.png"; image.save(path)
        result = subprocess.run(["tesseract", str(path), "stdout", "--psm", str(ocr_mode), "tsv"],
                                capture_output=True, text=True, timeout=15, check=True)
    rows = {}
    for word in csv.DictReader(io.StringIO(result.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        if not word.get("text", "").strip():
            continue
        key = tuple(word[k] for k in ("block_num", "par_num", "line_num"))
        rows.setdefault(key, []).append(word)
    matches = []
    format_centres = []
    for words in rows.values():
        row_text = " ".join(w["text"] for w in words)
        if re.match(r"^file format\b", row_text, re.I) and re.search(r"\bxml\b", row_text, re.I):
            format_centres.append((int(words[0]["top"]) + int(words[0]["height"]) / 2) / 2)
        for label in labels:
            parts = label.lower().split()
            for i in range(len(words) - len(parts) + 1):
                if value_field and i != 0:
                    continue
                group = words[i:i+len(parts)]
                if [compact(w["text"]) for w in group] == [compact(t) for t in parts]:
                    target = group[0]
                    if value_field:
                        values = [w for w in words[i+len(parts):] if w["text"].strip() not in (":", ";", "=")]
                        if not values:
                            continue
                        target = values[0]
                    matches.append((int(target["left"])/2, (int(group[0]["top"])+int(group[0]["height"])/2)/2))
    if len(set(matches)) != 1:
        raise RuntimeError("Could not uniquely locate setting: " + "/".join(labels))
    x, y = matches[0]
    desk.mouse.click(x+4, y)
    if value_field:
        def row_highlighted(frame, centre):
            for yy in range(int(centre)-1, int(centre)+2):
                if not 0 <= yy < frame.height:
                    return False
                yellow = 0
                for xx in range(max(0, int(x)), min(frame.width, int(x)+90)):
                    r, g, b = frame.getpixel((xx, yy))
                    yellow += r > 170 and g > 130 and b < g * 0.88
                if yellow < 40:
                    return False
            return True

        def capture_focus():
            time.sleep(0.3)
            return Image.open(io.BytesIO(desk.screenshot(type="png"))).convert("RGB")

        focused = capture_focus()
        if row_highlighted(focused, y):
            return
        # A remote click can leave the caret in the default XML selector.
        # Tab once only from that verified row, then inspect the new highlight.
        if (labels == ["File Path"] and len(format_centres) == 1
                and format_centres[0] + 3 < y
                and row_highlighted(focused, format_centres[0])):
            text, _ = read_screen(desk)
            if not format_list_open(text) and not path_dialog(text) and not path_error(text):
                desk.keyboard.press("Tab")
                focused = capture_focus()
        if not row_highlighted(focused, y):
            raise RuntimeError("Requested import field is not visibly focused; stopped before typing: " + labels[0])
    elif activate:
        desk.keyboard.press("Enter"); time.sleep(0.5)


def print_current_ledger(desk, pdf_name):
    desk.keyboard.press("Control+p")
    wait_screen(desk, lambda t: all(word in compact(t) for word in ("preview", "print", "configure")))
    downloads, responses = [], []
    context = desk.context
    def on_download(download):                  # a real function: Playwright cannot unregister a builtin like list.append
        downloads.append(download)
    def watch(page):
        page.on("download", on_download)
    def response_seen(response):
        if "application/pdf" in response.headers.get("content-type", "").lower():
            responses.append(response)
    pages = list(context.pages)
    for page in pages:
        watch(page)
    context.on("page", watch)
    context.on("response", response_seen)
    try:
        check_active(force=True)
        # Owner: no printer settings — just Print. Close "Print Configuration" if it is open, then press Print.
        text, _ = read_screen(desk)
        if "printconfiguration" in compact(text) or "listofconfigurations" in compact(text):
            desk.keyboard.press("Escape"); time.sleep(1)
        desk.keyboard.press("p"); time.sleep(3)
        text, _ = read_screen(desk)
        if "printconfiguration" in compact(text) or "listofconfigurations" in compact(text):
            desk.keyboard.press("Escape"); time.sleep(1)
            desk.mouse.click(855, 619)                       # the "P: Print" button (measured on the print box)
        for _ in range(120):
            desk.wait_for_timeout(500)
            check_active()
            if downloads:
                return Path(downloads[0].path()).read_bytes()
            if responses:
                data = responses.pop(0).body()
                if data.startswith(b"%PDF-"):
                    return data
            for page in context.pages:
                if page not in pages and page.url.startswith("blob:"):
                    encoded = page.evaluate("""async () => {
                        const blob = await (await fetch(location.href)).blob();
                        return await new Promise(resolve => {
                            const reader = new FileReader();
                            reader.onload = () => resolve(reader.result.split(',')[1]);
                            reader.readAsDataURL(blob);
                        });
                    }""")
                    return base64.b64decode(encoded)
        raise RuntimeError("Print was requested once. The web session did not return a PDF.")
    finally:                                    # cleanup must never hide the PDF (or the real error)
        _safe(lambda: context.remove_listener("response", response_seen))
        _safe(lambda: context.remove_listener("page", watch))
        for page in list(context.pages):
            _safe(lambda: page.remove_listener("download", on_download))


def verify_pdf(data, ledger, company, d1, d2, screen_text=""):
    """Owner (06 Nov): send the printed PDF. Blocked only when it is not a PDF, or when its text is readable and shows
    a different ledger. A different printed period, or a PDF without readable text, is sent with a note."""
    if not data.startswith(b"%PDF-"):
        raise RuntimeError("Downloaded file is not a PDF")
    notes = []
    try:
        if importlib.util.find_spec("pypdf") is None:
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "pypdf==5.1.0"], check=False)
        from pypdf import PdfReader
        text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    except Exception:
        text = ""
    if not compact(text):
        return ["the PDF has no readable text, so it was sent as Tally printed it"]
    if compact(ledger) not in compact(text):
        # Web_Printer PDFs often carry scrambled text (embedded fonts) — then the ledger is confirmed on Tally's
        # screen, read just before Print was pressed.
        if compact(ledger) in compact(screen_text):
            return ["the PDF's text is not readable by machine; the ledger was confirmed on Tally's screen before printing"]
        raise RuntimeError(f"Neither the PDF nor Tally's screen shows the ledger {ledger}; it was not sent")
    if not (date_visible(text, d1) and date_visible(text, d2)):
        notes.append("the printed period differs from the one asked (Tally printed its own period) — see the PDF")
    return notes


def ledger_pdf(desk, ledger, d1, d2, company):
    open_report(desk, "Ledger Vouchers", company, d1, d2, ledger=ledger)
    pdf_name = f"{re.sub(r'[^A-Za-z0-9_-]', '_', ledger)}_{d1:%d-%m-%Y}_to_{d2:%d-%m-%Y}_job{JOB}.pdf"
    screen_text, _ = read_screen(desk)                          # the ledger as Tally shows it, right before Print
    data = print_current_ledger(desk, pdf_name)
    notes = verify_pdf(data, ledger, company, d1, d2, screen_text)
    response = api("/file", method="POST", files={"file": (pdf_name, data, "application/pdf")}).json()
    if not response.get("ok"):
        raise RuntimeError("WhatsApp rejected the PDF; delivery is not confirmed")
    step("pdf", f"Ledger PDF sent: {pdf_name}" + (" — note: " + "; ".join(notes) if notes else ""), None, done=True)



# ------------------------------------------------------------------ live session (owner, 20 Nov)
LIVE_LIMIT = 18 * 60
KEYS = {"enter": "Enter", "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "Space", "backspace": "Backspace",
        "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight", "page up": "PageUp",
        "pageup": "PageUp", "page down": "PageDown", "pagedown": "PageDown", "home": "Home", "end": "End"}
MODS = {"alt": "Alt", "ctrl": "Control", "shift": "Shift"}


def live_step(desk, line):
    """One step of the owner's instruction: keys, typing, selecting words seen on the screen, Go To."""
    s_ = line.strip(); low = s_.lower()
    m = re.fullmatch(r"(up|down|left|right|tab|enter|esc|backspace)\s+(\d{1,2})", low)
    if m:
        for _ in range(int(m.group(2))):
            desk.keyboard.press(KEYS[m.group(1)]); time.sleep(0.25)
        return
    if low in KEYS:
        desk.keyboard.press(KEYS[low]); return
    if re.fullmatch(r"f\d{1,2}", low):
        desk.keyboard.press(low.upper()); return
    m = re.fullmatch(r"(alt|ctrl|shift)\+(\S+)", low)
    if m:
        key = m.group(2)
        key = key.upper() if re.fullmatch(r"f\d{1,2}", key) else (KEYS.get(key) or key)
        desk.keyboard.press(f"{MODS[m.group(1)]}+{key}"); return
    if low.startswith("type "):
        remote_type(desk, s_[5:]); return
    if low.startswith("click "):
        label = s_[6:].strip()
        try:
            click_setting(desk, [label], ocr_mode=11)
        except Exception:
            click_setting(desk, [label], ocr_mode=6)
        return
    if low.startswith("go to "):
        desk.keyboard.press("Alt+G"); time.sleep(1.2)
        remote_type(desk, s_[6:].strip()); time.sleep(1.2)
        desk.keyboard.press("Enter"); return
    if low.startswith("pick "):                          # owner: select these words on the screen — a click, nothing more
        words = s_[5:].strip()
        for mode in (11, 6):
            try:
                click_setting(desk, [words], activate=False, ocr_mode=mode)
                return f"selected “{words}”"
            except Exception:
                continue
        raise RuntimeError(f"not found on the screen — nothing done. To type it, send: type {words}")
    if low == "save":
        desk.keyboard.press("Control+a"); return
    if low == "cancel":
        desk.keyboard.press("Escape"); return
    if low in ("screenshot", "show"):
        return
    raise RuntimeError("I do not know that step")


def live_session(desk, company):
    start = time.time()
    step("live", f"Tally is open ({company}). What next? One step per message, e.g. create · ledger · enter · "
                 "esc · down 3 · type 5000 · save as <name> · run <name> · stop", desk)
    while time.time() - start < LIVE_LIMIT:
        cmd = wait_answer("command", minutes=10)
        if cmd.strip().lower() == "stop":
            step("live_end", "Live session closed.", desk, done=True)
            return
        notes, done_ = [], []
        for line in [x for x in cmd.split("\n") if x.strip()]:
            try:
                did = live_step(desk, line)
                done_.append(did or line)
                time.sleep(0.8)
            except Exception as e:
                notes.append(f"“{line}”: {str(e)[:80]}")
        time.sleep(1.2)
        left = max(0, int((LIVE_LIMIT - (time.time() - start)) / 60))
        step("live", ("⚠️ " + "; ".join(notes) + " — " if notes else "✅ " + "; ".join(done_) + ". ")
             + f"What next? ({left} min left)", desk)
    step("live_end", "Session time is up (about 20 minutes) — closed. Send *tally live* to start again.", desk, done=True)

def ensure_runtime():
    """Support the existing Actions workflow without requiring workflow-write permission."""
    if importlib.util.find_spec("PIL") is None:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "pillow==11.0.0"], check=True)
    if not shutil.which("tesseract"):
        if os.environ.get("GITHUB_ACTIONS") != "true" or not shutil.which("sudo"):
            raise RuntimeError("Tesseract OCR is required. Install tesseract-ocr before running the agent.")
        subprocess.run(["sudo", "apt-get", "update", "-qq"], check=True, timeout=180)
        subprocess.run(["sudo", "apt-get", "install", "-y", "tesseract-ocr"], check=True, timeout=180)
    if not shutil.which("tesseract"):
        raise RuntimeError("Tesseract OCR installation did not complete")


def main():
    global MONITOR_STOP
    MONITOR_STOP = True
    try:
        run_jobs()
    finally:
        MONITOR_STOP = False


def run_jobs():
    global JOB
    started = time.monotonic()
    if os.environ["JOB_ID"].endswith(":retry-login"):
        job = api("/retry-login", method="POST").json()["job"]
        JOB = job["id"]
    job = api("").json().get("job")
    if job and job["state"] != "starting":
        sys.exit("job already started or finished; refusing to replay it")
    if not job:
        sys.exit("job not found")
    if not api("/claim", method="POST").json().get("ok"):
        sys.exit("job could not be claimed")
    p = job["params"]
    try:
        ensure_runtime()
    except Exception:
        step("error", "Robot setup failed before login. No import was attempted.", failed=True)
        raise
    with sync_playwright() as pw:
        browser = None
        page = desk = None
        company = None
        try:
            browser = pw.chromium.launch()
            ctx = browser.new_context(accept_downloads=True)
            page = login(ctx)
            desk = connect(page)
            if job["kind"] == "live":                        # owner drives Tally step by step from WhatsApp
                company = open_tally(desk)
                live_session(desk, company)
            elif job["kind"] == "import":
                r = api("/xml")
                if r.status_code != 200:
                    step("xml", "XML blocked: " + "; ".join(r.json().get("errors", [])[:5]), failed=True); return
                uploaded = upload_xml(desk, p["name"], r.text)
                company = open_tally(desk)
                import_xml(desk, uploaded, company, p["vouchers"])
            else:
                company = open_tally(desk)
                d1, d2 = date.fromisoformat(p["from"]), date.fromisoformat(p["to"])
                if p.get("report") == "daybook":
                    daybook_check(desk, company, d1, d2)
                else:
                    ledger_pdf(desk, p["ledger"], d1, d2, company)
            return_to_gateway(desk, company)
            # Reuse the authenticated desktop for read-only follow-up reports.
            # Leave room inside the existing 25-minute Actions timeout.
            while time.monotonic() - started < 19 * 60:
                anchor = JOB
                idle_until = min(time.monotonic() + 5 * 60, started + 19 * 60)
                follow = None
                while time.monotonic() < idle_until:
                    response = api("/session", method="POST", json={}).json()
                    if not response.get("ok"):
                        break
                    follow = response.get("job")
                    if follow:
                        break
                    time.sleep(3)
                if not follow:
                    api("/session", method="POST", json={"close": True})
                    break
                JOB = follow["id"]
                p = follow["params"]
                close_side_panel(desk)
                step("reuse", f"Using the existing session for {company}; no login repeated.")
                if follow.get("kind") == "import":              # a queued import runs in the same session
                    r = api("/xml")
                    if r.status_code != 200:
                        step("xml", "XML blocked: " + "; ".join(r.json().get("errors", [])[:5]), failed=True)
                        continue
                    uploaded = upload_xml(desk, p["name"], r.text)
                    close_side_panel(desk)
                    import_xml(desk, uploaded, company, p["vouchers"])
                    return_to_gateway(desk, company)
                    continue
                d1, d2 = date.fromisoformat(p["from"]), date.fromisoformat(p["to"])
                if p.get("report") == "daybook":
                    daybook_check(desk, company, d1, d2)
                else:
                    ledger_pdf(desk, p["ledger"], d1, d2, company)
                _safe(lambda: return_to_gateway(desk, company))
        except Exception as e:
            try:
                step("error", f"Stopped: {type(e).__name__}: {str(e)[:200]}", desk or LAST_DESK, failed=True)
            except Exception:
                print("Failure status could not be delivered (or job already expired); see tally status.", flush=True)
            # Hand the queue over even when this job had already finished (its queued jobs start on their own).
            _safe(lambda: api("/session", method="POST", json={"close": True}))
            raise
        finally:
            # Capture/deliver any failure screenshot above before leaving that screen.
            if desk is not None:
                try:
                    return_to_gateway(desk, company)
                except Exception:
                    print("Could not verify Gateway during cleanup; no further keys sent.", flush=True)
            if browser is not None:
                browser.close()


if __name__ == "__main__":
    main()
