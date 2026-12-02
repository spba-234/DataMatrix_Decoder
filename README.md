# DataMatrix Decoder

## Project Purpose
Decode SBS-format racks of Data Matrix tubes (6, 12, 24, 48, 96 and 384 wells) from a scanner photo and export the codes to CSV.

## Running it
```
pip install -r requirements.txt
python TkinterUI.py
```
Drop one or more rack photos (or a whole folder) on the window, or press **Ctrl+O**. Each photo is scanned in the background. You can also run it without the window:
```
python DataMatrix_Decode.py photo1.jpg photo2.jpg
```
This writes `photo1.csv` and `photo1_found.png` next to each photo.

## What the app shows
- **Rack map**: every well, colour-coded:
  - Read
  - Manual: typed or hand-scanned
  - No read: a tube is there but its code could not be decoded
  - Duplicate: the same code appears in more than one well
  - Check: the code doesn't look like the rest of the rack
  - Empty

  Click any well to type or hand-scan its code.
- **Photo**: the scan with each detected code outlined.
- **Table**: the CSV that will be exported.

## Settings
- **Rack format**: 96 by default.
- **Orientation**: set "Rotated 180°" if the rack was scanned upside down (A1 bottom-right).
- **Accuracy vs speed**: how long to keep trying hard-to-read codes. Fast allows up to 3 s per photo, Balanced 8 s and Thorough 15 s. A scan never runs longer than this, even when codes are unreadable.

## Export
- **Grid**: rack shape, rows A–H and columns 1–12.
- **List A1→A12**: one line per well (Position, Barcode, Status), row by row.
- **List A1→H1**: the same list, column by column.

Use **Copy** to paste straight into Excel, or **Export all…** to save one CSV per scanned photo. If the photo contains a linear barcode, such as a rack ID label, it is shown next to the file name and used to name the CSV.

## How decoding works
1. One pass over the whole photo reads every code it can, both white-on-black (laser-etched or dot-peened) and black-on-white labels.
2. The well grid is fitted to the decoded codes, using the rack's own spacing. This works for sparse racks and slightly rotated or scaled scans.
3. Each unread well is checked for a code-like patch, so a tube whose code couldn't be read is reported as **No read** instead of **Empty**.
4. Only the No-read wells are retried. Each one is cropped and run through a series of clean-ups: contrast, thresholds, dot-joining and upscaling. Each well and each photo has a time limit.
5. The results are checked for duplicate codes and for codes in an unusual format.
