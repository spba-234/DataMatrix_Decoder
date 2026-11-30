import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog
from tkinterdnd2 import DND_FILES, TkinterDnD
from PIL import Image
import pandas as pd
import datetime
#for the current date and time

import runpy
#runs the decoder file as a script and gives back its variables


class DndWindow(ctk.CTk, TkinterDnD.DnDWrapper):
    """CustomTkinter window with tkinterdnd2 drop support mixed in."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.TkdndVersion = TkinterDnD._require(self)


THEME_BG = "#2b2b2b"
THEME_FG = "#e8e8e8"
THEME_ACCENT = "#4a9eff"
THEME_ACCENT_FG = "#ffffff"
THEME_FIELD_BG = "#3c3c3c"
THEME_FONT_FAMILY = "Segoe UI"
THEME_FONT_SIZE = 10


def apply_theme(root):
    root.configure(fg_color=THEME_BG)


class Application:
    def __init__(self, root):
        self.root = root
        root.title("Main")
        root.geometry("620x440")
        apply_theme(root)

        self.image_path = None
        #path of the photo to decode

        self.text_grid = None
        #decoded result, filled by Capture

        font = ctk.CTkFont(family=THEME_FONT_FAMILY, size=THEME_FONT_SIZE)

        self.label1 = ctk.CTkLabel(root, text="DM-Decoder_V.1", text_color=THEME_FG, font=font, width=130, height=30)
        self.label1.grid(row=0, column=0, rowspan=2, columnspan=2, sticky="w", padx=4, pady=4)

        self.Capture = ctk.CTkButton(root, text="Capture", command=self.on_Capture, fg_color=THEME_ACCENT, text_color=THEME_ACCENT_FG, font=font, width=96, height=32)
        self.Capture.grid(row=3, column=1, columnspan=2, sticky="w", padx=4, pady=4)

        self.status = ctk.CTkLabel(root, text="Drop a photo, then press Capture", text_color=THEME_FG, font=font, wraplength=220, justify="left")
        self.status.grid(row=4, column=0, columnspan=4, sticky="nw", padx=4, pady=4)
        #shows messages: found count, missing codes, errors

        self.Export = ctk.CTkButton(root, text="Export as CSV", command=self.on_Export, fg_color=THEME_ACCENT, text_color=THEME_ACCENT_FG, font=font, width=96, height=32)
        self.Export.grid(row=7, column=1, columnspan=2, sticky="w", padx=4, pady=4)

        # ---- photo box ----
        self.Photo = ctk.CTkFrame(root, border_width=2, fg_color=THEME_BG, width=240, height=160)
        self.Photo_caption = ctk.CTkLabel(self.Photo, text="photo", text_color=THEME_FG, font=font)
        self.Photo_caption.place(x=10, y=4)
        self.Photo_image = ctk.CTkLabel(self.Photo, text="")
        self.Photo_image.place(relx=0.5, rely=0.55, anchor="center")
        #label that will show the picture
        self.Photo.grid(row=1, column=5, rowspan=4, columnspan=2, sticky="nsew", padx=4, pady=4)
        self.Photo.drop_target_register(DND_FILES)
        self.Photo.dnd_bind("<<Drop>>", self.on_Photo_drop)

        # ---- CSV preview box ----
        self.CSV_preview = ctk.CTkFrame(root, border_width=2, fg_color=THEME_BG, width=340, height=190)
        self.CSV_preview_caption = ctk.CTkLabel(self.CSV_preview, text="CSV preview", text_color=THEME_FG, font=font)
        self.CSV_preview_caption.place(x=10, y=4)
        self.CSV_text = ctk.CTkTextbox(self.CSV_preview, fg_color=THEME_FIELD_BG, text_color=THEME_FG, wrap="none")
        self.CSV_text.place(relx=0.01, y=30, relwidth=0.98, relheight=0.82)
        #text area that shows the decoded grid
        self.CSV_preview.grid(row=6, column=4, rowspan=3, columnspan=3, sticky="nsew", padx=4, pady=4)
        self.CSV_preview.drop_target_register(DND_FILES)
        self.CSV_preview.dnd_bind("<<Drop>>", self.on_CSV_preview_drop)

        self.separator1 = ctk.CTkFrame(root, corner_radius=0, fg_color="gray70", width=520, height=2)
        self.separator1.grid(row=5, column=0, columnspan=8, sticky="ew", padx=4, pady=4)

        root.columnconfigure(0, minsize=58, weight=1)
        root.columnconfigure(1, minsize=88, weight=1)
        root.columnconfigure(2, minsize=24, weight=1)
        root.columnconfigure(3, minsize=52, weight=1)
        root.columnconfigure(4, minsize=58, weight=1)
        root.columnconfigure(5, minsize=208, weight=1)
        root.columnconfigure(6, minsize=58, weight=1)
        root.columnconfigure(7, minsize=38, weight=1)
        root.rowconfigure(0, minsize=28)
        root.rowconfigure(1, minsize=18, weight=1)
        root.rowconfigure(2, minsize=52, weight=1)
        root.rowconfigure(3, minsize=40, weight=1)
        root.rowconfigure(4, minsize=62, weight=1)
        root.rowconfigure(5, minsize=28)
        root.rowconfigure(6, minsize=87, weight=1)
        root.rowconfigure(7, minsize=40, weight=1)
        root.rowconfigure(8, minsize=87, weight=1)

    # ---------- helpers ----------

    def show_picture(self, pil_img):
        """Shrinks a PIL image to fit the photo box and displays it."""
        pil_img = pil_img.copy()
        pil_img.thumbnail((220, 120))
        #keeps the shape, max 220x120
        pic = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=pil_img.size)
        self.Photo_image.configure(image=pic)
        self.Photo_image._pic = pic
        #keep a reference so Tk doesn't delete the picture

    def show_grid(self, text_grid):
        """Writes the decoded grid into the preview box, one code per line."""
        self.CSV_text.delete("1.0", "end")
        for n, row in enumerate(text_grid, 1):
            for col, t in enumerate(row, 1):
                text = "NaN" if isinstance(t, float) else t
                #missing codes are floats (NaN), show them as NaN
                self.CSV_text.insert("end", f"{n}-{col}: {text}\n")
                #e.g. "1-1: NUAW519800"
            self.CSV_text.insert("end", "\n")
            #blank line between rows

    def load_photo(self, path):
        """Remember the path and show the original photo."""
        self.image_path = path
        self.show_picture(Image.open(path))
        self.status.configure(text="Photo loaded. Press Capture.")

    # ---------- buttons ----------

    def on_Capture(self):
        if self.image_path is None:
            path = filedialog.askopenfilename(
                filetypes=[("Images", "*.jpg *.jpeg *.png *.bmp")])
            #no photo dropped yet, so ask for one
            if not path:
                return
            self.load_photo(path)

        self.status.configure(text="Decoding...")
        self.root.update_idletasks()
        #redraw so the message shows before decoding starts

        try:
            ns = runpy.run_path("DataMatrix_Decode.py")
            #runs the decoder file fresh and returns all its variables
        except Exception as e:
            self.status.configure(text="Error: " + str(e))
            return

        text_grid = ns["text_grid"]
        #the grid with NaN for missing codes

        found = len(ns["results"])
        #number of codes decoded

        missing = []
        for n, r in enumerate(text_grid, 1):
            for col, t in enumerate(r, 1):
                if isinstance(t, float):
                    missing.append((n, col))
        #NaN entries are the missing codes

        self.text_grid = text_grid
        self.show_picture(Image.open("Found_Codes.png"))
        #the decoder saves the red-box image to this file
        self.show_grid(text_grid)

        msg = f"Found: {found}"
        for n, col in missing:
            msg += f"\nMissing code! row:{n} column:{col}"
        self.status.configure(text=msg)

    def on_Export(self):
        if not self.text_grid:
            self.status.configure(text="Nothing to export. Press Capture first.")
            return

        now = datetime.datetime.now()
        #the current date and time

        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            initialfile=now.strftime("%Y-%m-%d_%H-%M-%S"),
            filetypes=[("CSV", "*.csv")])

        df = pd.DataFrame(self.text_grid)
        df.index = df.index + 1
        df.columns = df.columns + 1
        df.to_csv(path)
        self.status.configure(text="Saved: " + path)

    # ---------- drag and drop ----------

    def on_Photo_drop(self, event):
        """Photo dropped on the photo box."""
        paths = self.root.tk.splitlist(event.data)
        self.load_photo(paths[0])

    def on_CSV_preview_drop(self, event):
        """CSV dropped on the preview box: show its contents."""
        paths = self.root.tk.splitlist(event.data)
        with open(paths[0], encoding="utf-8") as f:
            self.CSV_text.delete("1.0", "end")
            self.CSV_text.insert("end", f.read())


if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    root = DndWindow()
    app = Application(root)
    root.mainloop()