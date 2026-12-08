"""High-DPI sizing, auto-fit window centering, dynamic wrapping, and scrolling helpers for Tkinter UI.

Prevents button clipping and text truncation on Windows 10/11 laptops with
125%, 150%, 175%, or 200% display scaling when per-monitor DPI awareness is active.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Iterable, Optional, Tuple


def get_dpi_scale(widget: tk.Misc) -> float:
    """Returns the effective DPI scale factor relative to 96 DPI (1.0 .. 2.5)."""
    try:
        tk_scaling = float(widget.tk.call("tk", "scaling"))
        # Standard 96 DPI corresponds to 96 / 72 = 1.333333 pixels per point.
        scale = tk_scaling / (96.0 / 72.0)
        if scale < 1.0:
            return 1.0
        if scale > 2.5:
            return 2.5
        return scale
    except Exception:
        return 1.0


def scale_px(widget: tk.Misc, logical_px: int) -> int:
    """Scales a 96-DPI logical pixel dimension to the current display DPI."""
    return max(1, int(round(logical_px * get_dpi_scale(widget))))


def fit_and_center_window(
    win: tk.Wm,
    base_w: int,
    base_h: int,
    *,
    min_w: Optional[int] = None,
    min_h: Optional[int] = None,
    resizable: bool = True,
    parent: Optional[tk.Misc] = None,
    max_screen_ratio: float = 0.90,
    preserve_position: bool = False,
) -> Tuple[int, int]:
    """Sizes a Tk/Toplevel window for the current DPI + content size and centers it safely on screen.

    - Scales base_w/base_h by current DPI so 125%/150%/175%/200% displays never clip content.
    - Expands automatically if actual rendered widgets require more height/width.
    - Clamps to `max_screen_ratio` of physical screen dimensions so windows never extend off-screen
      or hide action buttons behind the Windows taskbar.
    """
    scale = get_dpi_scale(win)  # type: ignore[arg-type]

    try:
        win.update_idletasks()  # type: ignore[attr-defined]
    except Exception:
        pass

    try:
        screen_w = int(win.winfo_screenwidth())  # type: ignore[attr-defined]
        screen_h = int(win.winfo_screenheight())  # type: ignore[attr-defined]
    except Exception:
        screen_w, screen_h = 1920, 1080

    # Reserve taskbar headroom vertically (at least 72 logical px or 1 - max_screen_ratio)
    max_w = max(420, int(screen_w * max_screen_ratio))
    max_h = max(360, min(int(screen_h * max_screen_ratio), screen_h - int(64 * scale)))

    scaled_w = int(round(base_w * scale))
    scaled_h = int(round(base_h * scale))

    try:
        req_w = int(win.winfo_reqwidth())  # type: ignore[attr-defined]
        req_h = int(win.winfo_reqheight())  # type: ignore[attr-defined]
    except Exception:
        req_w, req_h = scaled_w, scaled_h

    pad = int(round(16 * scale))
    final_w = min(max_w, max(scaled_w, req_w + pad))
    final_h = min(max_h, max(scaled_h, req_h + pad))

    eff_min_w = min(final_w, max(320, int(round((min_w or int(base_w * 0.78)) * scale))))
    eff_min_h = min(final_h, max(240, int(round((min_h or int(base_h * 0.75)) * scale))))

    try:
        win.minsize(eff_min_w, eff_min_h)
        win.resizable(bool(resizable), bool(resizable))
    except Exception:
        pass

    x = max(16, (screen_w - final_w) // 2)
    y = max(16, (screen_h - final_h) // 2)

    if preserve_position:
        try:
            cur_x = int(win.winfo_x())  # type: ignore[attr-defined]
            cur_y = int(win.winfo_y())  # type: ignore[attr-defined]
            if cur_x > 0 and cur_y > 0:
                x = max(16, min(cur_x, screen_w - final_w - 16))
                y = max(16, min(cur_y, screen_h - final_h - 48))
        except Exception:
            pass
    elif parent is not None:
        try:
            parent.update_idletasks()
            pw = int(parent.winfo_width())
            ph = int(parent.winfo_height())
            px = int(parent.winfo_rootx())
            py = int(parent.winfo_rooty())
            if pw > 100 and ph > 100:
                x = max(16, min(px + (pw - final_w) // 2, screen_w - final_w - 16))
                y = max(16, min(py + (ph - final_h) // 2, screen_h - final_h - 48))
        except Exception:
            pass

    try:
        win.geometry(f"{final_w}x{final_h}+{x}+{y}")
    except Exception:
        pass

    return final_w, final_h


def bind_dynamic_wraplength(
    container: tk.Misc,
    labels: Iterable[tk.Label],
    *,
    pad: int = 36,
    min_wrap: int = 200,
) -> None:
    """Keeps label wraplength synchronized with container width so text never clips horizontally."""
    label_list = [lbl for lbl in labels if lbl is not None]
    if not label_list:
        return

    def _on_resize(event):
        try:
            w = int(getattr(event, "width", 0) or 0)
            if w <= 20:
                return
            wrap = max(min_wrap, w - pad)
            for lbl in label_list:
                try:
                    if lbl.winfo_exists():
                        lbl.configure(wraplength=wrap)
                except Exception:
                    pass
        except Exception:
            pass

    container.bind("<Configure>", _on_resize, add="+")


def make_scrollable_frame(
    parent: tk.Misc,
    bg: str,
    *,
    pad_x: int = 0,
    pad_y: int = 0,
) -> Tuple[tk.Frame, tk.Canvas, tk.Frame]:
    """Creates a clean vertically scrollable frame with auto-hiding scrollbar and mousewheel support.

    Returns (outer_wrapper, canvas, inner_frame).
    """
    wrapper = tk.Frame(parent, bg=bg)
    canvas = tk.Canvas(wrapper, bg=bg, highlightthickness=0, bd=0)
    scrollbar = ttk.Scrollbar(wrapper, orient="vertical", command=canvas.yview)
    inner = tk.Frame(canvas, bg=bg, padx=pad_x, pady=pad_y)

    inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)

    scrollbar_visible = {"shown": False}

    def _update_scroll_region(_event=None):
        try:
            if not canvas.winfo_exists() or not inner.winfo_exists():
                return
            bbox = canvas.bbox("all")
            if bbox:
                canvas.configure(scrollregion=bbox)
            content_h = inner.winfo_reqheight()
            view_h = canvas.winfo_height()
            needs_scroll = view_h > 10 and content_h > (view_h + 2)
            if needs_scroll and not scrollbar_visible["shown"]:
                scrollbar.pack(side="right", fill="y")
                scrollbar_visible["shown"] = True
            elif not needs_scroll and scrollbar_visible["shown"]:
                scrollbar.pack_forget()
                canvas.yview_moveto(0.0)
                scrollbar_visible["shown"] = False
        except Exception:
            pass

    def _on_canvas_configure(event):
        try:
            if canvas.winfo_exists():
                canvas.itemconfigure(inner_id, width=max(100, int(event.width)))
            _update_scroll_region()
        except Exception:
            pass

    inner.bind("<Configure>", _update_scroll_region)
    canvas.bind("<Configure>", _on_canvas_configure)
    canvas.pack(side="left", fill="both", expand=True)

    def _on_wheel(event):
        try:
            if not canvas.winfo_exists() or not scrollbar_visible["shown"]:
                return
            delta = int(-1 * (event.delta / 120)) if getattr(event, "delta", 0) else 0
            if delta:
                canvas.yview_scroll(delta, "units")
        except Exception:
            pass

    def _on_enter(_event):
        try:
            canvas.bind_all("<MouseWheel>", _on_wheel)
        except Exception:
            pass

    def _on_leave(_event):
        try:
            canvas.unbind_all("<MouseWheel>")
        except Exception:
            pass

    wrapper.bind("<Enter>", _on_enter)
    wrapper.bind("<Leave>", _on_leave)
    wrapper.bind("<Destroy>", _on_leave)

    return wrapper, canvas, inner
