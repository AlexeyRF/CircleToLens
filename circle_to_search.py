import ctypes
import io
import json
import os
import subprocess
import sys
import threading
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

import mss
from PIL import Image, ImageDraw, ImageEnhance, ImageTk
from pynput import keyboard
import pystray


if sys.platform == "win32":
    import winreg


def is_russian_ui() -> bool:
    """Return True if the system UI language is Russian."""
    if sys.platform == "win32":
        try:
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return (lang_id & 0x3FF) == 0x19  # LANG_RUSSIAN
        except Exception:
            pass
    lang = (os.environ.get("LANG") or "").lower()
    return lang.startswith("ru")


STRINGS = (
    {
        "hint": "Обведите объект на экране  •  Esc — отмена",
        "placeholder": "Вопрос или подпись...",
        "tray_title": "Обвести и найти (Menu)",
        "exit": "Выход",
    }
    if is_russian_ui()
    else {
        "hint": "Circle anything on screen  •  Esc to cancel",
        "placeholder": "Ask a question or caption...",
        "tray_title": "Circle to Search (Menu)",
        "exit": "Exit",
    }
)


def ensure_autostart() -> None:
    """Register the app in Windows startup (HKCU Run) if not already registered."""
    if sys.platform != "win32":
        return
    try:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        app_name = "CircleToSearchPC"
        if getattr(sys, "frozen", False):
            cmd = f'"{sys.executable}"'
        else:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            exe = str(pythonw) if pythonw.exists() else sys.executable
            cmd = f'"{exe}" "{Path(__file__).resolve()}"'

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                existing, _ = winreg.QueryValueEx(key, app_name)
                if existing == cmd:
                    return
            except FileNotFoundError:
                pass
            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
    except Exception:
        pass


def set_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows so coordinates match pixels."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def copy_image_to_clipboard(image: Image.Image) -> None:
    """Copy a PIL Image to the Windows clipboard via PowerShell."""
    if sys.platform != "win32":
        return
    temp_path = Path(os.environ.get("TEMP", ".")) / "circle_to_search_clip.png"
    image.save(temp_path, format="PNG")
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        f"$img = [System.Drawing.Image]::FromFile('{temp_path}'); "
        "[System.Windows.Forms.Clipboard]::SetImage($img); "
        "$img.Dispose()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def upload_to_google_lens(image: Image.Image, query: str = "") -> str | None:
    """Upload image and return a Google Lens search URL (with optional text query), or None on failure."""
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    req = urllib.request.Request(
        "https://yandex.ru/images-apphost/image-download?cbird=111&images_avatars_size=preview&images_avatars_namespace=images-cbir",
        data=buf.getvalue(),
        headers={
            "Content-Type": "image/png",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            img_url = data.get("url")
            if img_url:
                encoded = urllib.parse.quote(img_url, safe="")
                lens_url = f"https://lens.google.com/uploadbyurl?url={encoded}"
                if query.strip():
                    lens_url += f"&q={urllib.parse.quote(query.strip())}"
                return lens_url
    except Exception:
        pass
    return None


class CircleToSearchOverlay:
    """Fullscreen overlay that lets the user circle any region on screen."""

    def __init__(self, on_close_callback=None) -> None:
        self.on_close_callback = on_close_callback
        self.points: list[tuple[int, int]] = []
        self.crop_box: tuple[int, int, int, int] | None = None
        self.cropped_image: Image.Image | None = None
        self.toolbar_frame: tk.Frame | None = None
        self.status_label: tk.Label | None = None

        with mss.mss() as sct:
            # monitors[0] covers the entire virtual screen across all monitors
            monitor = sct.monitors[0]
            raw = sct.grab(monitor)
            self.screen_width = monitor["width"]
            self.screen_height = monitor["height"]
            self.left = monitor["left"]
            self.top = monitor["top"]
            self.original_image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        self.dimmed_image = ImageEnhance.Brightness(self.original_image).enhance(0.45)

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.geometry(
            f"{self.screen_width}x{self.screen_height}+{self.left}+{self.top}"
        )
        self.root.configure(cursor="crosshair")

        self.canvas = tk.Canvas(
            self.root,
            width=self.screen_width,
            height=self.screen_height,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.dimmed_tk = ImageTk.PhotoImage(self.dimmed_image, master=self.root)
        self.bg_item = self.canvas.create_image(0, 0, anchor=tk.NW, image=self.dimmed_tk)
        self.crop_tk = None
        self.crop_item = None

        self._create_hint_pill()

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.root.bind("<Escape>", lambda _e: self.close())
        self.root.focus_force()

    def _create_hint_pill(self) -> None:
        hint = tk.Label(
            self.root,
            text=STRINGS["hint"],
            font=("Segoe UI", 11, "bold"),
            bg="#1f1f1f",
            fg="#ffffff",
            padx=18,
            pady=8,
        )
        hint.place(relx=0.5, y=24, anchor=tk.N)

    def _on_press(self, event: tk.Event) -> None:
        self._clear_selection()
        self.points = [(event.x, event.y)]

    def _on_drag(self, event: tk.Event) -> None:
        if not self.points:
            return
        last_x, last_y = self.points[-1]
        self.points.append((event.x, event.y))
        self.canvas.create_line(
            last_x,
            last_y,
            event.x,
            event.y,
            fill="#4285F4",
            width=5,
            capstyle=tk.ROUND,
            smooth=True,
            tags="lasso",
        )
        self.canvas.create_line(
            last_x,
            last_y,
            event.x,
            event.y,
            fill="#8AB4F8",
            width=2,
            capstyle=tk.ROUND,
            smooth=True,
            tags="lasso",
        )

    def _on_release(self, _event: tk.Event) -> None:
        if len(self.points) < 3:
            self._clear_selection()
            return

        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        pad = 6
        x1 = max(0, min(xs) - pad)
        y1 = max(0, min(ys) - pad)
        x2 = min(self.screen_width, max(xs) + pad)
        y2 = min(self.screen_height, max(ys) + pad)

        if (x2 - x1) < 16 or (y2 - y1) < 16:
            self._clear_selection()
            return

        self.crop_box = (x1, y1, x2, y2)
        self.cropped_image = self.original_image.crop(self.crop_box)

        self.crop_tk = ImageTk.PhotoImage(self.cropped_image, master=self.root)
        self.crop_item = self.canvas.create_image(x1, y1, anchor=tk.NW, image=self.crop_tk)
        self.canvas.create_rectangle(
            x1, y1, x2, y2, outline="#4285F4", width=2, tags="selection_box"
        )
        self.canvas.tag_raise("lasso")
        self._show_toolbar(x1, y1, x2, y2)

    def _clear_selection(self) -> None:
        self.points.clear()
        self.crop_box = None
        self.cropped_image = None
        self.canvas.delete("lasso")
        self.canvas.delete("selection_box")
        if self.crop_item is not None:
            self.canvas.delete(self.crop_item)
            self.crop_item = None
        if self.toolbar_frame is not None:
            self.toolbar_frame.destroy()
            self.toolbar_frame = None

    def _show_toolbar(self, x1: int, y1: int, x2: int, y2: int) -> None:
        if self.toolbar_frame is not None:
            self.toolbar_frame.destroy()

        self.toolbar_frame = tk.Frame(
            self.root, bg="#202124", padx=8, pady=6, highlightbackground="#3c4043", highlightthickness=1
        )

        btn_style = {
            "font": ("Segoe UI", 10, "bold"),
            "bg": "#303134",
            "fg": "#e8eaed",
            "activebackground": "#3c4043",
            "activeforeground": "#ffffff",
            "relief": tk.FLAT,
            "padx": 12,
            "pady": 6,
            "cursor": "hand2",
        }

        self.query_entry = tk.Entry(
            self.toolbar_frame,
            font=("Segoe UI", 10),
            bg="#303134",
            fg="#9aa0a6",
            insertbackground="#ffffff",
            relief=tk.FLAT,
            width=22,
        )
        placeholder = STRINGS["placeholder"]
        self.query_entry.insert(0, placeholder)

        def _on_focus_in(_e: tk.Event) -> None:
            if self.query_entry.get() == placeholder:
                self.query_entry.delete(0, tk.END)
                self.query_entry.config(fg="#e8eaed")

        def _on_focus_out(_e: tk.Event) -> None:
            if not self.query_entry.get().strip():
                self.query_entry.delete(0, tk.END)
                self.query_entry.insert(0, placeholder)
                self.query_entry.config(fg="#9aa0a6")

        self.query_entry.bind("<FocusIn>", _on_focus_in)
        self.query_entry.bind("<FocusOut>", _on_focus_out)
        self.query_entry.bind("<Return>", lambda _e: self._search_google_lens())
        self.query_entry.pack(side=tk.LEFT, padx=(3, 6), ipady=5)

        tk.Button(
            self.toolbar_frame,
            text="🔍 Google Lens",
            command=self._search_google_lens,
            **btn_style,
        ).pack(side=tk.LEFT, padx=3)

        tk.Button(
            self.toolbar_frame,
            text="✕",
            command=self.close,
            font=("Segoe UI", 10, "bold"),
            bg="#3c4043",
            fg="#f28b82",
            activebackground="#5f6368",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=3)

        self.toolbar_frame.update_idletasks()
        tb_w = self.toolbar_frame.winfo_reqwidth()
        tb_h = self.toolbar_frame.winfo_reqheight()

        center_x = (x1 + x2) // 2 - tb_w // 2
        pos_x = max(12, min(self.screen_width - tb_w - 12, center_x))
        pos_y = y2 + 12
        if pos_y + tb_h > self.screen_height - 12:
            pos_y = max(12, y1 - tb_h - 12)

        self.toolbar_frame.place(x=pos_x, y=pos_y)

    def _search_google_lens(self) -> None:
        if self.cropped_image is None:
            return
        query = ""
        if hasattr(self, "query_entry") and self.query_entry.winfo_exists():
            raw_text = self.query_entry.get().strip()
            if raw_text and raw_text != STRINGS["placeholder"]:
                query = raw_text

        img = self.cropped_image.copy()
        copy_image_to_clipboard(img)
        self.close()

        def _upload_and_open() -> None:
            url = upload_to_google_lens(img, query=query) or "https://lens.google.com/"
            webbrowser.open(url)

        threading.Thread(target=_upload_and_open, daemon=True).start()

    def _copy_only(self) -> None:
        if self.cropped_image is None:
            return
        copy_image_to_clipboard(self.cropped_image)
        self.close()

    def _save_image(self) -> None:
        if self.cropped_image is None:
            return
        default_name = f"circle_search_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        path = filedialog.asksaveasfilename(
            parent=self.root,
            defaultextension=".png",
            initialfile=default_name,
            filetypes=[("PNG Image", "*.png"), ("JPEG Image", "*.jpg")],
        )
        if path:
            self.cropped_image.save(path)
            self.close()

    def run(self) -> None:
        self.root.mainloop()

    def close(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass
        if self.on_close_callback:
            self.on_close_callback()


class CircleToSearchApp:
    """Background tray application with global hotkey Ctrl+Shift+Space."""

    def __init__(self) -> None:
        self._overlay_active = False
        self._lock = threading.Lock()
        self.tray_icon: pystray.Icon | None = None
        self.hotkey_listener: keyboard.GlobalHotKeys | None = None

    def _create_tray_image(self) -> Image.Image:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((6, 6, 58, 58), fill="#4285F4")
        draw.ellipse((16, 16, 48, 48), outline="#FFFFFF", width=4)
        draw.line((44, 44, 56, 56), fill="#FFFFFF", width=5)
        return img

    def trigger_overlay(self) -> None:
        with self._lock:
            if self._overlay_active:
                return
            self._overlay_active = True

        def _run() -> None:
            try:
                overlay = CircleToSearchOverlay(on_close_callback=self._on_overlay_closed)
                overlay.run()
            except Exception:
                self._on_overlay_closed()

        threading.Thread(target=_run, daemon=True).start()

    def _on_overlay_closed(self) -> None:
        with self._lock:
            self._overlay_active = False

    def quit(self) -> None:
        if self.hotkey_listener:
            self.hotkey_listener.stop()
        if self.tray_icon:
            self.tray_icon.stop()

    def run(self) -> None:
        self.hotkey_listener = keyboard.GlobalHotKeys(
            {"<menu>": self.trigger_overlay}
        )
        self.hotkey_listener.start()

        menu = pystray.Menu(
            pystray.MenuItem(
                STRINGS["tray_title"],
                lambda _icon, _item: self.trigger_overlay(),
                default=True,
            ),
            pystray.MenuItem(STRINGS["exit"], lambda _icon, _item: self.quit()),
        )
        self.tray_icon = pystray.Icon(
            "CircleToSearchPC",
            self._create_tray_image(),
            STRINGS["tray_title"],
            menu,
        )
        self.tray_icon.run()


if __name__ == "__main__":
    set_dpi_awareness()
    ensure_autostart()
    app = CircleToSearchApp()
    app.run()
