"""
SBS format Data-Matrix Decoder
"""
from math import sqrt

import cv2 as cv #image detection
import zxingcpp #decoding
from matplotlib import pyplot as plt #for comparing photos
import numpy as np #math
#Python Packages Installed

#####################################################################

img = cv.imread('testphotos/TESTIMAGE.jpg', cv.IMREAD_GRAYSCALE)
#reads the image and applies grayscale

assert img is not None, "file could not be read, check with os.path.exists()"
#message if image isn't found

img = cv.pyrUp(img,5)
#OpenCV upscaling

ret,threshold = cv.threshold(img,130,255,cv.THRESH_BINARY)
#Apply binary threshold to make image either black or white
#num1 is the cut-off, num2 makes the rest black

######################################################################
#Below just plots picture for testing
#removable

titles = ['Original Image', 'Edited Image']
images = [img, threshold]

for i in range(2):
    plt.subplot(2, 1, i + 1), plt.imshow(images[i], 'gray', vmin=0, vmax=255)
    plt.title(titles[i])
    plt.xticks([]), plt.yticks([])

plt.show()

########################################################################
#makes the red boxes around the codes

results = (zxingcpp.read_barcodes(
threshold, formats = zxingcpp.BarcodeFormat.DataMatrix))
#zxing decodes the data matrix barcodes in C++ and saves results as an array

color = cv.cvtColor(img, cv.COLOR_GRAY2BGR)
#convert the grayscale image back to color to draw the red boxes

###################################################################################
#find position of each code

codes = []
#list to store (x, y, text) for each code

for r in results:

    position = r.position
    #updates position in for loop

    pts = np.array([(c.x, c.y) for c in (position.top_left, position.top_right, position.bottom_right, position.bottom_left)], np.int32)
    #gets position of each corner

    cv.polylines(color, [pts], True, (0, 0, 255), 2)
    #connects the points of each corner

    cx = (position.top_left.x + position.bottom_right.x) / 2
    cy = (position.top_left.y + position.bottom_right.y) / 2
    #find the average position of each code using two corners to find center

    codes.append((cx, cy, r.text))
    #saves the position and text together

cv.imwrite("Found_Codes.png", color)
#makes new file called "Found_Codes"

###############################################################################
#determine columns and rows and where missing values are

#coordinate_list = (sorted(coordinates))
#sorts coordinates array by smallest x first

########################################################################
#sort codes into rows, then find missing codes

item = sorted(codes, key=lambda i: i[1])
#sort once, smallest y coordinate first

grid = []
#list of rows, each row is a list of codes

x = 0
#position marker for item[x]

rows = 0
#row counter

while x < len(item):
    rows += 1
    #add one to row count

    gap = item[x][1] + 100
    #anything with y up to this value is in the same row

    row = []
    #codes in this row

    while x < len(item) and item[x][1] <= gap:
        row.append(item[x])
        x += 1
        #move to next item

    row.sort(key=lambda i: i[0])
    #sort this row left to right by x

    grid.append(row)
    #save the finished row

    print("row:", rows)
    for c in row:
        print(f"  X: {c[0]} Y: {c[1]} text: {c[2]}")
    #print each code in reading order


ref = max(grid, key=len)
#the row with the most codes, used as the "full" row

col_x = [c[0] for c in ref]
#the x position of each column

tolerance = 100
#how far a code's x can be from a column and still count

for n, r in enumerate(grid, 1):
    #n is the row number, r is that row's list of codes

    for col, cx in enumerate(col_x, 1):
        #col is the column number (1 = leftmost), cx is that column's x

        found = any(abs(c[0] - cx) <= tolerance for c in r)
        #True if some code in this row is near that column

        if not found:
            print(f"\nMissing code!\nrow:{n} column:{col}")

text_grid = []
#list of rows, each row is a list of decoded text

for r in grid:
    text_row = []
    #decoded text for this row

    for cx in col_x:
        match = [c for c in r if abs(c[0] - cx) <= tolerance]
        #codes in this row near this column

        if match:
            text_row.append(match[0][2])
            #the decoded text
        else:
            text_row.append(np.nan)
            #NaN for a missing code

    text_grid.append(text_row)

########################################################################

print("\nFound:", len(results))
#Counts the items in the list and returns the amount and saves as results

#if __name__ == "__main__":
#anything inside this statement isn't passed through when imported