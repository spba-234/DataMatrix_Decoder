import cv2 as cv      # OpenCV — used here just to load the image from disk
import zxingcpp        # the barcode-decoding library that does the actual heavy lifting

img = cv.imread('testphotos/TESTIMAGE4.jpg', cv.IMREAD_GRAYSCALE)  # load the test photo as greyscale (zxing works on single-channel images)

assert img is not None, "file could not be read, check with os.path.exists()"  # crash with a helpful message rather than a confusing NoneType error later

results = zxingcpp.read_barcodes(img)  # scan the whole image for any barcode, any format — returns a list of hits

for r in results:                       # loop over every barcode that was found
    print(f"Text:     {r.text}")        # the decoded string content (what's printed under a 1D barcode)
    print(f"Format:   {r.format}")      # the barcode type, e.g. DataMatrix, QR Code, Code128
    print(f"Position: {r.position}")    # the four corner coordinates where the code sits in the image
