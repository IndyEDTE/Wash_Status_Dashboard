import json
import os
import sys
import ctypes
import queue
import traceback
from pathlib import Path
import threading
import urllib.request
import urllib.parse
import urllib.error
import re
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None
import tkinter as tk
from tkinter import ttk, messagebox, font as tkfont

API_BASE = "https://api.smartsheet.com/2.0"
AUTO_REFRESH_MS = 1 * 60 * 1000
WATCHDOG_CHECK_MS = 1 * 60 * 1000
QUEUE_POLL_MS = 500
STALE_RESTART_MINUTES = 30
OVERDUE_MINUTES = 90
LOG_FILE_NAME = "wash_open_status_board.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 3

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def keep_awake():
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        )
    except Exception:
        pass


def clear_awake():
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass


def app_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def log_path():
    return app_base_dir() / LOG_FILE_NAME


def rotate_log_if_needed():
    try:
        path = log_path()
        if not path.exists() or path.stat().st_size < LOG_MAX_BYTES:
            return

        oldest = app_base_dir() / f"{LOG_FILE_NAME}.{LOG_BACKUP_COUNT}"
        if oldest.exists():
            oldest.unlink()

        for index in range(LOG_BACKUP_COUNT - 1, 0, -1):
            src_path = app_base_dir() / f"{LOG_FILE_NAME}.{index}"
            dst_path = app_base_dir() / f"{LOG_FILE_NAME}.{index + 1}"
            if src_path.exists():
                src_path.rename(dst_path)

        path.rename(app_base_dir() / f"{LOG_FILE_NAME}.1")
    except Exception:
        pass


def log_event(message):
    try:
        rotate_log_if_needed()
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path(), "a", encoding="utf-8") as log_file:
            log_file.write(f"[{timestamp}] {message}\n")
    except Exception:
        pass

# Uses the same validated Wash sheet and config.json pattern as the original base dashboard.
WASH_SHEET = {
    "sheet_id": 8594546254368644,
    "name": "2024 Wash Grid",
    "bag_columns": ["Bag"],
    "submitted_columns": ["SubmittedTime"],
    "complete_columns": ["Complete"],
    "result_columns": ["Result"],
    "requestor_columns": ["Requestor"],
    "wash_type_columns": ["MFG Wash Type"],
}

TIMEZONE_ALIASES = {
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
    "US/Arizona": "America/Phoenix",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
}


class RoundedPanel(tk.Canvas):
    def __init__(
        self,
        master,
        *,
        fill,
        outline,
        corner_radius=24,
        padding=16,
        background=None,
        fit_height_to_content=False,
        **kwargs,
    ):
        background = background or master.cget("bg")
        super().__init__(master, bg=background, bd=0, highlightthickness=0, relief="flat", **kwargs)
        self.fill = fill
        self.outline = outline
        self.corner_radius = corner_radius
        self.padding = padding
        self.fit_height_to_content = fit_height_to_content
        self.inner = tk.Frame(self, bg=self.fill, bd=0, highlightthickness=0)
        self.inner_window = self.create_window((self.padding, self.padding), window=self.inner, anchor="nw")
        self.bind("<Configure>", self._redraw)
        self.inner.bind("<Configure>", self._on_inner_configure)

    def _rounded_points(self, width, height, radius):
        return [
            radius, 0, radius, 0,
            width - radius, 0, width - radius, 0,
            width, 0, width, radius,
            width, radius, width, height - radius,
            width, height - radius, width, height,
            width - radius, height, width - radius, height,
            radius, height, radius, height,
            0, height, 0, height - radius,
            0, height - radius, 0, radius,
            0, radius, 0, 0,
        ]

    def _on_inner_configure(self, _event=None):
        if self.fit_height_to_content:
            needed_height = self.inner.winfo_reqheight() + (self.padding * 2)
            current = self.winfo_height()
            if needed_height > 0 and abs(current - needed_height) > 2:
                self.configure(height=needed_height)
        self._redraw()

    def _redraw(self, _event=None):
        self.delete("shape")
        width = max(2, self.winfo_width() - 1)
        height = max(2, self.winfo_height() - 1)
        radius = min(self.corner_radius, max(4, min(width, height) // 2))
        self.create_polygon(
            self._rounded_points(width, height, radius),
            smooth=True,
            splinesteps=36,
            fill=self.fill,
            outline=self.outline,
            width=1,
            tags="shape",
        )
        self.tag_lower("shape")
        self.coords(self.inner_window, self.padding, self.padding)

        inner_width = max(10, width - (self.padding * 2))
        if self.fit_height_to_content:
            self.itemconfigure(self.inner_window, width=inner_width)
        else:
            inner_height = max(10, height - (self.padding * 2))
            self.itemconfigure(self.inner_window, width=inner_width, height=inner_height)


class SmartsheetClient:
    def __init__(self, token: str):
        self.token = token.strip()

    def _request_json(self, url: str):
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=90) as response:
            return json.loads(response.read().decode("utf-8"))

    def fetch_sheet_rows(self, sheet_id: int):
        params = urllib.parse.urlencode({"level": 2})
        url = f"{API_BASE}/sheets/{sheet_id}?{params}"
        data = self._request_json(url)
        return data.get("columns", []), data.get("rows", [])

    def fetch_current_user(self):
        url = f"{API_BASE}/users/me"
        return self._request_json(url)


def parse_date(value, target_tz=None):
    if value in (None, "", False):
        return None

    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is not None:
            try:
                return dt.astimezone(target_tz or datetime.now().astimezone().tzinfo).replace(tzinfo=None)
            except Exception:
                return dt.astimezone().replace(tzinfo=None)
        return dt.replace(tzinfo=None)

    if isinstance(value, (int, float)):
        if value > 20000:
            try:
                return datetime(1899, 12, 30) + timedelta(days=float(value))
            except Exception:
                return None
        return None

    text = str(value).strip()
    if not text:
        return None

    # Normalize am/pm formatting for display strings like "Apr 16, 2026 10:23am"
    if len(text) >= 2 and text[-2:].lower() in {"am", "pm"} and " " not in text[-3:]:
        text = f"{text[:-2]} {text[-2:].upper()}"
    else:
        text = text.replace(" am", " AM").replace(" pm", " PM")

    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is not None:
            try:
                return dt.astimezone(target_tz or datetime.now().astimezone().tzinfo).replace(tzinfo=None)
            except Exception:
                return dt.astimezone().replace(tzinfo=None)
        return dt.replace(tzinfo=None)
    except ValueError:
        pass

    candidates = [
        "%Y-%m-%d",
        "%b %d, %Y %I:%M %p",
        "%b %d, %Y %I:%M:%S %p",
        "%B %d, %Y %I:%M %p",
        "%B %d, %Y %I:%M:%S %p",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M:%S %p",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%y %H:%M:%S",
        "%m/%d/%y %H:%M",
        "%m/%d/%y %I:%M:%S %p",
        "%m/%d/%y %I:%M %p",
        "%Y/%m/%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d %I:%M:%S %p",
        "%Y/%m/%d %I:%M %p",
    ]
    for fmt in candidates:
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is not None:
                try:
                    return dt.astimezone(target_tz or datetime.now().astimezone().tzinfo).replace(tzinfo=None)
                except Exception:
                    return dt.astimezone().replace(tzinfo=None)
            return dt
        except ValueError:
            continue
    return None


def row_to_dict(columns, row):
    id_to_title = {col["id"]: col.get("title", f"Column {col['id']}") for col in columns}
    row_dict = {}
    for cell in row.get("cells", []):
        title = id_to_title.get(cell.get("columnId"))
        if not title:
            continue
        row_dict[title] = cell.get("value")
        row_dict[f"{title}__display"] = cell.get("displayValue")
    return row_dict


def get_first_value(row_dict, columns):
    for column in columns:
        value = row_dict.get(column)
        display = row_dict.get(f"{column}__display")
        if value not in (None, "", False):
            return value
        if display not in (None, "", False):
            return display
    return None


def get_first_display_or_value(row_dict, columns):
    for column in columns:
        display = row_dict.get(f"{column}__display")
        value = row_dict.get(column)
        if display not in (None, "", False):
            return display
        if value not in (None, "", False):
            return value
    return None


def normalize_text(value):
    if value in (None, "", False):
        return ""
    return str(value).strip().lower()


def is_checked(value):
    if value is True:
        return True
    if value in (None, "", False):
        return False
    text = normalize_text(value)
    return text in {"true", "checked", "yes", "1"}


def format_bag_value(value):
    if value in (None, "", False):
        return "—"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    text = str(value).strip()
    if not text:
        return "—"
    if re.fullmatch(r"-?\d+(?:\.0+)?", text):
        return str(int(float(text)))
    return text



def resolve_display_timezone(timezone_name):
    local_tz = datetime.now().astimezone().tzinfo
    if not timezone_name:
        return local_tz, "Local System"

    if ZoneInfo is None:
        return local_tz, timezone_name

    candidates = [timezone_name]
    alias = TIMEZONE_ALIASES.get(timezone_name)
    if alias and alias not in candidates:
        candidates.append(alias)

    for candidate in candidates:
        try:
            return ZoneInfo(candidate), candidate
        except Exception:
            continue

    return local_tz, timezone_name


class WashOpenStatusBoard(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Wash Open Status Board")
        self.geometry("1600x980")
        self.minsize(1280, 820)
        self.configure(bg="#071427")
        self.is_fullscreen = True
        self.attributes("-fullscreen", True)
        self.bind("<Escape>", self.exit_fullscreen)
        self.bind("<F11>", self.toggle_fullscreen)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        keep_awake()

        self.config_data = self.load_config()
        self.client = SmartsheetClient(self.config_data["api_token"])

        self.last_refresh_var = tk.StringVar(value="Not refreshed yet")
        self.status_var = tk.StringVar(value="Loading data...")
        self.loading_var = tk.StringVar(value="Loading data...")
        self.open_count_var = tk.StringVar(value="—")

        self.open_washes_cache = []
        self.display_timezone = datetime.now().astimezone().tzinfo
        self.display_timezone_name = "Local System"
        self.auto_refresh_job = None
        self.watchdog_job = None
        self.result_queue = queue.Queue()
        self.refresh_in_progress = False
        self.restart_in_progress = False
        self.shutting_down = False
        self.app_start_dt = datetime.now()
        self.last_successful_refresh_dt = None
        self.last_refresh_attempt_dt = None
        self.refresh_started_dt = None

        self._apply_theme()
        self._build_ui()
        self.schedule_result_poll()
        self.schedule_watchdog_check()
        log_event("Dashboard started.")
        self.after(100, self.refresh_data)

    def toggle_fullscreen(self, _event=None):
        self.is_fullscreen = not bool(self.attributes("-fullscreen"))
        self.attributes("-fullscreen", self.is_fullscreen)

    def exit_fullscreen(self, _event=None):
        self.is_fullscreen = False
        self.attributes("-fullscreen", False)

    def on_close(self):
        self.shutting_down = True
        for job_name in ("auto_refresh_job", "watchdog_job"):
            job = getattr(self, job_name, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                setattr(self, job_name, None)
        log_event("Dashboard closing.")
        clear_awake()
        self.destroy()

    def schedule_result_poll(self):
        if self.shutting_down or self.restart_in_progress:
            return
        self.after(QUEUE_POLL_MS, self.process_result_queue)

    def process_result_queue(self):
        try:
            while True:
                event_type, payload = self.result_queue.get_nowait()
                if event_type == "success":
                    self.apply_results(payload)
                elif event_type == "error":
                    self._handle_error(payload)
                else:
                    log_event(f"Unknown queue event ignored: {event_type}")
        except queue.Empty:
            pass
        except Exception as e:
            log_event(f"Result queue processing error: {e}\n{traceback.format_exc()}")
            self.status_var.set(f"Dashboard queue error. Retrying in 1 minute. {e}")
            if hasattr(self, "last_refresh_label"):
                self.last_refresh_label.configure(fg="#FF5A5F")
            self.refresh_in_progress = False
            self.schedule_next_refresh()
        finally:
            self.schedule_result_poll()

    def schedule_watchdog_check(self):
        if self.shutting_down or self.restart_in_progress:
            return
        if self.watchdog_job is not None:
            try:
                self.after_cancel(self.watchdog_job)
            except Exception:
                pass
        self.watchdog_job = self.after(WATCHDOG_CHECK_MS, self.watchdog_check)

    def watchdog_check(self):
        if self.shutting_down or self.restart_in_progress:
            return

        now = datetime.now()
        comparison_dt = self.last_successful_refresh_dt or self.app_start_dt
        minutes_stale = (now - comparison_dt).total_seconds() / 60.0

        if minutes_stale >= STALE_RESTART_MINUTES:
            self.restart_in_progress = True
            message = f"No successful refresh for {int(minutes_stale)} minutes. Restarting dashboard."
            log_event(message)
            self.status_var.set(message)
            if hasattr(self, "last_refresh_label"):
                self.last_refresh_label.configure(fg="#FF5A5F")
            self.after(500, self.restart_program)
            return

        self.schedule_watchdog_check()

    def restart_program(self):
        log_event("Restarting dashboard process.")
        try:
            clear_awake()
        except Exception:
            pass

        try:
            if getattr(sys, "frozen", False):
                os.execv(sys.executable, [sys.executable] + sys.argv[1:])
            else:
                os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            self.restart_in_progress = False
            log_event(f"Automatic restart failed: {e}\n{traceback.format_exc()}")
            self.status_var.set(f"Automatic restart failed. {e}")
            self.schedule_watchdog_check()

    def load_config(self):
        script_dir = Path(__file__).resolve().parent
        config_path = script_dir / "config.json"
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
        except FileNotFoundError:
            messagebox.showerror("Missing config.json", "Create config.json in the same folder as this script.")
            raise SystemExit(1)

        token = str(config.get("api_token", "")).strip()
        if not token:
            messagebox.showerror("Missing API Token", "config.json must contain api_token.")
            raise SystemExit(1)
        return config

    def ensure_display_timezone(self):
        if getattr(self, "_timezone_loaded", False):
            return
        try:
            user_data = self.client.fetch_current_user()
            user_tz_name = user_data.get("timeZone")
            resolved_tz, resolved_name = resolve_display_timezone(user_tz_name)
            self.display_timezone = resolved_tz
            self.display_timezone_name = resolved_name
        except Exception:
            self.display_timezone = datetime.now().astimezone().tzinfo
            self.display_timezone_name = "Local System"
        finally:
            self._timezone_loaded = True

    def _apply_theme(self):
        self.palette = {
            "bg": "#071427",
            "surface": "#0A1A31",
            "surface_2": "#0D213D",
            "card": "#0B1C36",
            "border": "#1E314D",
            "text": "#F4F7FB",
            "muted": "#AAB6CC",
            "purple": "#8B5CF6",
            "purple_2": "#A855F7",
            "gold": "#F4C95D",
            "gold_2": "#D9A93A",
        }
        self.option_add("*Font", "TkDefaultFont")
        self.fonts = {
            "caption_bold": tkfont.Font(family="Segoe UI", size=9, weight="bold"),
            "header": tkfont.Font(family="Segoe UI", size=30, weight="bold"),
            "body": tkfont.Font(family="Segoe UI", size=10),
            "body_bold": tkfont.Font(family="Segoe UI", size=10, weight="bold"),
            "subheader": tkfont.Font(family="Segoe UI", size=10),
            "card_title": tkfont.Font(family="Segoe UI", size=11, weight="bold"),
            "card_value_lg": tkfont.Font(family="Segoe UI", size=30, weight="bold"),
            "card_value_md": tkfont.Font(family="Segoe UI", size=24, weight="bold"),
            "card_sub": tkfont.Font(family="Segoe UI", size=9),
            "section_title": tkfont.Font(family="Segoe UI", size=15, weight="bold"),
            "small": tkfont.Font(family="Segoe UI", size=8, weight="bold"),
            "tiny": tkfont.Font(family="Segoe UI", size=8),
        }
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Treeview",
            background=self.palette["surface_2"],
            fieldbackground=self.palette["surface_2"],
            foreground=self.palette["text"],
            bordercolor=self.palette["border"],
            rowheight=68,
            relief="flat",
            font=("Segoe UI", 18),
        )
        style.configure(
            "Treeview.Heading",
            background="#102540",
            foreground=self.palette["muted"],
            relief="flat",
            font=("Segoe UI", 14, "bold"),
        )
        style.map("Treeview", background=[("selected", "#16345C")])

    def _build_ui(self):
        root = tk.Frame(self, bg=self.palette["bg"], padx=18, pady=18)
        root.pack(fill="both", expand=True)

        header = RoundedPanel(
            root,
            fill=self.palette["surface"],
            outline=self.palette["border"],
            corner_radius=28,
            padding=0,
            background=self.palette["bg"],
            fit_height_to_content=True,
        )
        header.pack(fill="x", pady=(0, 16))

        accent = tk.Frame(header.inner, bg=self.palette["purple"], height=4)
        accent.pack(fill="x", side="top")

        header_body = tk.Frame(header.inner, bg=self.palette["surface"], padx=18, pady=16)
        header_body.pack(fill="x")

        header_left = tk.Frame(header_body, bg=self.palette["surface"])
        header_left.pack(side="left", fill="x", expand=True)

        tk.Label(
            header_left,
            text="Internal Operations Dashboard",
            bg=self.palette["surface"],
            fg="#BFA9FF",
            font=self.fonts["caption_bold"],
        ).pack(anchor="w")
        tk.Label(
            header_left,
            text="Wash Open Status Board",
            bg=self.palette["surface"],
            fg=self.palette["text"],
            font=self.fonts["header"],
        ).pack(anchor="w", pady=(4, 4))
        tk.Label(
            header_left,
            text="Current open wash testing queue for lab technicians.",
            bg=self.palette["surface"],
            fg=self.palette["muted"],
            font=self.fonts["subheader"],
            wraplength=780,
            justify="left",
        ).pack(anchor="w")

        header_right = tk.Frame(header_body, bg=self.palette["surface"])
        header_right.pack(side="right", anchor="n")

        open_card = RoundedPanel(
            header_right,
            fill=self.palette["card"],
            outline=self.palette["border"],
            corner_radius=22,
            padding=18,
            background=self.palette["surface"],
            width=280,
            height=152,
        )
        open_card.pack(anchor="e")

        tk.Label(
            open_card.inner,
            text="Open Washes",
            bg=self.palette["card"],
            fg=self.palette["muted"],
            font=self.fonts["card_title"],
            justify="center",
        ).pack(anchor="center")
        tk.Label(
            open_card.inner,
            textvariable=self.open_count_var,
            bg=self.palette["card"],
            fg=self.palette["gold"],
            font=self.fonts["card_value_lg"],
            justify="center",
        ).pack(anchor="center", pady=(12, 0))

        list_section = RoundedPanel(
            root,
            fill=self.palette["surface"],
            outline=self.palette["border"],
            corner_radius=28,
            padding=0,
            background=self.palette["bg"],
        )
        list_section.pack(fill="both", expand=True)

        list_header = tk.Frame(list_section.inner, bg=self.palette["surface"], padx=18, pady=16)
        list_header.pack(fill="x")
        left = tk.Frame(list_header, bg=self.palette["surface"])
        left.pack(side="left")
        tk.Label(
            left,
            text="Open Wash Testing",
            bg=self.palette["surface"],
            fg=self.palette["text"],
            font=self.fonts["section_title"],
        ).pack(anchor="w")
        tk.Label(
            left,
            text="Only rows where Complete is not checked.",
            bg=self.palette["surface"],
            fg=self.palette["muted"],
            font=self.fonts["subheader"],
        ).pack(anchor="w", pady=(2, 0))

        tag = RoundedPanel(
            list_header,
            fill="#1c2133",
            outline="#524520",
            corner_radius=14,
            padding=8,
            background=self.palette["surface"],
            width=170,
            height=30,
        )
        tag.pack(side="right")
        tk.Label(
            tag.inner,
            text="Live Smartsheet view",
            bg="#1c2133",
            fg=self.palette["gold"],
            font=self.fonts["small"],
        ).pack(anchor="center")

        list_body = tk.Frame(list_section.inner, bg=self.palette["surface"], padx=18, pady=0)
        list_body.pack(fill="both", expand=True, pady=(0, 18))

        table_frame = tk.Frame(list_body, bg=self.palette["surface"])
        table_frame.pack(fill="both", expand=True)

        self.open_tree = ttk.Treeview(
            table_frame,
            columns=("bag", "submitted", "requestor", "wash_type"),
            show="headings",
        )
        self.open_tree.heading("bag", text="Bag Number", anchor="center")
        self.open_tree.heading("submitted", text="Submitted Time", anchor="center")
        self.open_tree.heading("requestor", text="Requestor", anchor="center")
        self.open_tree.heading("wash_type", text="Wash Type", anchor="center")

        self.open_tree.column("bag", anchor="center", width=180, minwidth=140)
        self.open_tree.column("submitted", anchor="center", width=280, minwidth=220)
        self.open_tree.column("requestor", anchor="center", width=220, minwidth=180)
        self.open_tree.column("wash_type", anchor="center", width=260, minwidth=200)

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.open_tree.yview)
        self.open_tree.configure(yscrollcommand=scrollbar.set)

        self.open_tree.tag_configure("aged_90", background=self.palette["gold"], foreground="#071427")

        self.open_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        footer = tk.Frame(root, bg=self.palette["bg"])
        footer.pack(fill="x", pady=(10, 0))

        footer_left = tk.Frame(footer, bg=self.palette["bg"])
        footer_left.pack(side="left", fill="x", expand=True)
        tk.Label(
            footer_left,
            textvariable=self.status_var,
            bg=self.palette["bg"],
            fg=self.palette["muted"],
            font=self.fonts["card_sub"],
        ).pack(anchor="w")

        footer_right = tk.Frame(footer, bg=self.palette["bg"])
        footer_right.pack(side="right")
        self.last_refresh_label = tk.Label(
            footer_right,
            textvariable=self.last_refresh_var,
            bg=self.palette["bg"],
            fg=self.palette["muted"],
            font=self.fonts["card_sub"],
        )
        self.last_refresh_label.pack(anchor="e")

    def show_loading(self, message="Loading data..."):
        self.loading_var.set(message)
        self.status_var.set(message)

    def hide_loading(self, message="Dashboard refreshed successfully."):
        self.loading_var.set("")
        self.status_var.set(message)

    def schedule_next_refresh(self):
        if self.shutting_down or self.restart_in_progress:
            return
        if self.auto_refresh_job is not None:
            try:
                self.after_cancel(self.auto_refresh_job)
            except Exception:
                pass
        self.auto_refresh_job = self.after(AUTO_REFRESH_MS, self.refresh_data)

    def refresh_data(self):
        if self.shutting_down or self.restart_in_progress:
            return
        if self.refresh_in_progress:
            log_event("Refresh skipped because a previous refresh is still in progress.")
            return

        self.refresh_in_progress = True
        self.last_refresh_attempt_dt = datetime.now()
        self.refresh_started_dt = self.last_refresh_attempt_dt
        self.show_loading("Loading open wash tests...")

        try:
            worker = threading.Thread(target=self._refresh_worker, daemon=True)
            worker.start()
        except Exception as e:
            log_event(f"Could not start refresh worker: {e}\n{traceback.format_exc()}")
            self._handle_error(f"Could not start refresh worker. {e}")

    def _refresh_worker(self):
        try:
            self.ensure_display_timezone()
            columns, rows = self.client.fetch_sheet_rows(WASH_SHEET["sheet_id"])
            row_dicts = [row_to_dict(columns, row) for row in rows]
            processed = self.process_rows(row_dicts)
            self.result_queue.put(("success", processed))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            self.result_queue.put(("error", f"HTTP {e.code} - {body or e.reason}"))
        except urllib.error.URLError as e:
            self.result_queue.put(("error", f"Network error - {e.reason}"))
        except Exception as e:
            self.result_queue.put(("error", f"{e}"))
            log_event(f"Refresh worker error: {e}\n{traceback.format_exc()}")

    def process_rows(self, rows):
        open_washes = []
        for row in rows:
            complete_value = get_first_value(row, WASH_SHEET["complete_columns"])
            result_value = normalize_text(get_first_value(row, WASH_SHEET["result_columns"]))

            if is_checked(complete_value):
                continue
            if result_value in {"canceled", "cancelled"}:
                continue

            bag = format_bag_value(get_first_value(row, WASH_SHEET["bag_columns"]))
            submitted_raw = get_first_value(row, WASH_SHEET["submitted_columns"])
            requestor = get_first_value(row, WASH_SHEET["requestor_columns"]) or "—"
            wash_type = get_first_value(row, WASH_SHEET["wash_type_columns"]) or "—"

            submitted_dt = parse_date(submitted_raw, self.display_timezone)
            now_local = datetime.now(self.display_timezone).replace(tzinfo=None)

            if submitted_dt:
                submitted_display = submitted_dt.strftime("%b %d, %Y %I:%M %p")
                sort_key = submitted_dt
                is_overdue = (now_local - submitted_dt).total_seconds() >= (OVERDUE_MINUTES * 60)
            else:
                submitted_display = str(submitted_raw) if submitted_raw not in (None, "", False) else "—"
                sort_key = datetime.max
                is_overdue = False

            open_washes.append(
                {
                    "bag": str(bag),
                    "submitted": submitted_display,
                    "requestor": str(requestor),
                    "wash_type": str(wash_type),
                    "sort_key": sort_key,
                    "is_overdue": is_overdue,
                }
            )

        open_washes.sort(key=lambda x: (x["sort_key"], x["bag"].lower()))
        return open_washes

    def apply_results(self, open_washes):
        try:
            for item in self.open_tree.get_children():
                self.open_tree.delete(item)

            for wash in open_washes:
                item_tags = ("aged_90",) if wash.get("is_overdue") else ()
                self.open_tree.insert(
                    "",
                    "end",
                    values=(wash["bag"], wash["submitted"], wash["requestor"], wash["wash_type"]),
                    tags=item_tags,
                )

            self.open_washes_cache = open_washes
            self.open_count_var.set(f"{len(open_washes):,}")
            self.last_successful_refresh_dt = datetime.now()
            self.last_refresh_var.set(
                f'Last Refresh  {self.last_successful_refresh_dt.strftime("%b %d, %Y  %I:%M %p")}'
            )
            if hasattr(self, "last_refresh_label"):
                self.last_refresh_label.configure(fg=self.palette["muted"])
            self.hide_loading("Open wash tests loaded successfully. Auto-refresh every 1 minute.")
            log_event(f"Refresh successful. Open washes: {len(open_washes)}.")
        except Exception as e:
            log_event(f"Apply results error: {e}\n{traceback.format_exc()}")
            self.loading_var.set("")
            self.status_var.set(f"Refresh display update failed. Retrying in 1 minute. {e}")
            if hasattr(self, "last_refresh_label"):
                self.last_refresh_label.configure(fg="#FF5A5F")
        finally:
            self.refresh_in_progress = False
            self.refresh_started_dt = None
            self.schedule_next_refresh()

    def _handle_error(self, message):
        try:
            self.loading_var.set("")
            self.status_var.set(f"Refresh failed. Retrying in 1 minute. {message}")
            if hasattr(self, "last_refresh_label"):
                self.last_refresh_label.configure(fg="#FF5A5F")
            log_event(f"Refresh failed: {message}")
        finally:
            self.refresh_in_progress = False
            self.refresh_started_dt = None
            self.schedule_next_refresh()


if __name__ == "__main__":
    app = WashOpenStatusBoard()
    app.mainloop()
