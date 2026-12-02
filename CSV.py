"""
CSV export for decoded racks.

Two layouts:
  grid - rack shape, rows A..H, columns 1..12 (matches the old export)
  list - one line per well: Position, Barcode, Status (row by row: A1, A2, ...)
"""
import csv

from DataMatrix_Decode import ROW_LETTERS, EMPTY

STATUS_TEXT = {
    "ok": "OK", "manual": "Manual", "noread": "No read", "empty": "Empty",
    "duplicate": "Duplicate", "check": "Check",
}


def rows_for(res, layout="grid", order="row"):
    """Returns the CSV content as a list of rows (lists of strings)."""
    if layout == "grid":
        out = [[""] + [str(c + 1) for c in range(res.cols)]]
        for r in range(res.rows):
            out.append([ROW_LETTERS[r]] +
                       [res.well(r, c).text or "" for c in range(res.cols)])
        return out

    out = [["Position", "Barcode", "Status"]]
    if order == "row":
        cells = [(r, c) for r in range(res.rows) for c in range(res.cols)]
    else:  # column by column: A1, B1, C1, ...
        cells = [(r, c) for c in range(res.cols) for r in range(res.rows)]
    for r, c in cells:
        w = res.well(r, c)
        out.append([w.label, w.text or "", STATUS_TEXT[w.status]])
    return out


def save_csv(res, path, layout="grid", order="row", skip_empty=False):
    data = rows_for(res, layout, order)
    if skip_empty and layout == "list":
        data = [data[0]] + [d for d in data[1:] if d[2] != STATUS_TEXT[EMPTY]]
    # utf-8-sig so Excel opens it cleanly
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(data)
    return path


def to_text(res, layout="grid", order="row", sep="\t"):
    """Tab-separated text, for copy/paste straight into Excel."""
    return "\n".join(sep.join(r) for r in rows_for(res, layout, order))
