"""
CSV export for decoded racks.

Two layouts:
  grid - rack shape, rows A..H, columns 1..12 (matches the old export)
  list - one line per well: Position, Barcode, Status (row by row: A1, A2, ...)
"""
import csv  # built-in module for reading and writing CSV files

from DataMatrix_Decode import ROW_LETTERS, EMPTY  # row letter list and the "empty" status constant

# Human-readable labels for every possible well status — these go into the CSV "Status" column
STATUS_TEXT = {
    "ok": "OK",               # successfully decoded
    "manual": "Manual",       # user typed the code in by hand
    "noread": "No read",      # a code is there but couldn't be decoded
    "empty": "Empty",         # well appears to have no tube in it
    "duplicate": "Duplicate", # same barcode appears more than once in the rack
    "check": "Check",         # code looks unusual compared to the rest of the rack
}


def rows_for(res, layout="grid", order="row"):
    """Returns the CSV content as a list of rows (lists of strings)."""
    if layout == "grid":
        # First row is the column header: blank top-left corner, then 1, 2, 3, ...
        out = [[""] + [str(c + 1) for c in range(res.cols)]]
        for r in range(res.rows):
            # Each data row starts with its letter (A, B, C...) then each well's text
            out.append([ROW_LETTERS[r]] +
                       [res.well(r, c).text or "" for c in range(res.cols)])
        return out  # returns a grid that looks just like the physical rack layout

    # List layout: one well per line with Position, Barcode, Status columns
    out = [["Position", "Barcode", "Status"]]  # the header row for the list
    if order == "row":
        # Row-major: A1, A2, A3 ... A12, B1, B2 ... (across each row first)
        cells = [(r, c) for r in range(res.rows) for c in range(res.cols)]
    else:
        # Column-major: A1, B1, C1 ... H1, A2, B2 ... (down each column first)
        cells = [(r, c) for c in range(res.cols) for r in range(res.rows)]
    for r, c in cells:
        w = res.well(r, c)  # grab the Well object so we can read its data
        out.append([w.label, w.text or "", STATUS_TEXT[w.status]])  # one row per well
    return out  # finished list of rows ready to hand to csv.writer


def save_csv(res, path, layout="grid", order="row", skip_empty=False):
    data = rows_for(res, layout, order)  # build the full table first
    if skip_empty and layout == "list":
        # Drop every row whose status is "Empty" — only makes sense in list mode
        data = [data[0]] + [d for d in data[1:] if d[2] != STATUS_TEXT[EMPTY]]
    # utf-8-sig adds a byte-order mark so Excel auto-detects UTF-8 on Windows
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(data)  # write every row to disk in one shot
    return path  # hand the path back so the caller can display it in a status bar


def to_text(res, layout="grid", order="row", sep="\t"):
    """Tab-separated text, for copy/paste straight into Excel."""
    # Join each cell with a tab, then join all rows with newlines
    return "\n".join(sep.join(r) for r in rows_for(res, layout, order))
