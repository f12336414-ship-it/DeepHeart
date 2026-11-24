"""Native raster-only client, copied into an isolated DeepHeart display session."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_SCALES = ((1, 2), (3, 4), (1, 1), (5, 4), (3, 2), (2, 1))


def display_pages(root, directory: Path, first: int, pages: list[str], timeout_ms: int) -> None:
    import tkinter as tk
    from tkinter import ttk

    root.title("DeepHeart PDF")
    root.geometry("1100x758+0+0")
    root.minsize(520, 350)
    toolbar = ttk.Frame(root, padding=8)
    toolbar.pack(fill="x")
    body = ttk.Frame(root)
    body.pack(fill="both", expand=True)
    body.rowconfigure(0, weight=1)
    body.columnconfigure(0, weight=1)
    canvas = tk.Canvas(body, background="#333333", highlightthickness=0)
    vertical = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
    horizontal = ttk.Scrollbar(body, orient="horizontal", command=canvas.xview)
    canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    canvas.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    label = ttk.Label(toolbar)
    page = 0
    scale = 1
    picture = None
    image = canvas.create_image(0, 0, anchor="nw")

    def show() -> None:
        nonlocal picture
        source = tk.PhotoImage(master=root, file=str(directory / pages[page]), format="png")
        numerator, denominator = _SCALES[scale]
        if numerator == denominator:
            picture = source
        else:
            picture = tk.PhotoImage(master=root)
            # A single Tk photo copy avoids allocating a large intermediate
            # bitmap before reducing it to the selected zoom.
            picture.tk.call(picture.name, "copy", source.name, "-zoom", numerator, numerator,
                            "-subsample", denominator, denominator)
        canvas.itemconfigure(image, image=picture)
        canvas.configure(scrollregion=(0, 0, picture.width(), picture.height()))
        canvas.xview_moveto(0)
        canvas.yview_moveto(0)
        label.configure(text=f"Page {first + page} of {first + len(pages) - 1} shown · {100 * numerator // denominator}%")
        previous.configure(state="normal" if page else "disabled")
        following.configure(state="normal" if page + 1 < len(pages) else "disabled")
        smaller.configure(state="normal" if scale else "disabled")
        larger.configure(state="normal" if scale + 1 < len(_SCALES) else "disabled")

    def turn(step: int) -> None:
        nonlocal page
        target = page + step
        if 0 <= target < len(pages):
            page = target
            show()

    def zoom(step: int) -> None:
        nonlocal scale
        target = scale + step
        if 0 <= target < len(_SCALES):
            scale = target
            show()

    def close(status: str) -> None:
        print(f"deepheart-document-view:{status}", flush=True)
        root.destroy()

    previous = ttk.Button(toolbar, text="Previous page", command=lambda: turn(-1))
    following = ttk.Button(toolbar, text="Next page", command=lambda: turn(1))
    smaller = ttk.Button(toolbar, text="Zoom out", command=lambda: zoom(-1))
    larger = ttk.Button(toolbar, text="Zoom in", command=lambda: zoom(1))
    for widget in (previous, following, smaller, larger, label):
        widget.pack(side="left", padx=3)
    ttk.Button(toolbar, text="Return to DeepHeart", command=lambda: close("returned")).pack(side="right", padx=3)
    ttk.Button(toolbar, text="Close", command=lambda: close("closed")).pack(side="right", padx=3)

    root.bind("<Prior>", lambda _: turn(-1))
    root.bind("<Next>", lambda _: turn(1))
    root.bind("<Escape>", lambda _: close("closed"))
    canvas.bind("<Button-4>", lambda _: canvas.yview_scroll(-3, "units"))
    canvas.bind("<Button-5>", lambda _: canvas.yview_scroll(3, "units"))
    root.protocol("WM_DELETE_WINDOW", lambda: close("closed"))
    root.after(timeout_ms, lambda: close("timed_out"))
    show()


def main() -> None:
    if runtime := os.getenv("DEEPHEART_TK_PYTHON"):
        sys.path[:0] = [runtime, f"{runtime}/lib-dynload"]
    import tkinter as tk

    first, timeout_ms, *pages = sys.argv[1:]
    root = tk.Tk()
    display_pages(root, Path("/inputs"), int(first), pages, int(timeout_ms))
    root.mainloop()


if __name__ == "__main__":
    main()
