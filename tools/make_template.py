"""Rebuild report_templates/repair-worksheet.xlsx, the sheet used for spreadsheet exports.

The cell positions must match _repair_spreadsheet_file in webapp.py.
"""
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

TARGET = Path(__file__).resolve().parents[1] / "report_templates" / "repair-worksheet.xlsx"
WIDTHS = (19, 11, 11, 11, 23, 11, 11, 11)
HEIGHTS = {1: 30, 7: 24, 9: 76, 10: 73, 11: 72, 12: 26, 13: 24, 20: 22}
LABELS = {
    "A1": "REPAIR WORKSHEET", "A2": "Customer:", "E2": "Work order:", "A3": "Received:",
    "E3": "Parts ordered:", "A4": "Machine:", "A5": "Serial number:", "A6": "Reported problem:",
    "A7": "WORK PERFORMED", "A8": "Charger included?", "E8": "Squeegee included?",
    "A9": "Diagnosis:", "A10": "Recommendations:", "A11": "Repairs performed:", "A20": "PARTS",
    "A21": "Part number", "C21": "Description", "F21": "Quantity", "G21": "Unit cost", "H21": "Unit price",
}


def main():
    book = Workbook()
    book.properties.creator = "BenchSlip"
    sheet = book.active
    sheet.title = "Worksheet"
    line = Side(style="thin", color="FF8AA39D")
    box = Border(left=line, right=line, top=line, bottom=line)
    heading = PatternFill("solid", fgColor="FFD7EBE6")
    for letter, width in zip("ABCDEFGH", WIDTHS):
        sheet.column_dimensions[letter].width = width
    for number in range(1, 34):
        sheet.row_dimensions[number].height = HEIGHTS.get(number, 18)
        for cell in sheet[f"A{number}:H{number}"][0]:
            cell.font = Font(name="Arial", size=9)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if not 14 <= number <= 19:
                cell.border = box
            if number in (1, 7, 20, 21):
                cell.fill = heading
                cell.font = Font(name="Arial", size=14 if number == 1 else 9, bold=True)
            if number in (9, 10, 11):
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            if number >= 21:
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        if number >= 22:
            sheet.cell(number, 7).number_format = sheet.cell(number, 8).number_format = '"$"#,##0.00'
    for cell in sheet["A12:H12"][0]:
        cell.fill = PatternFill("solid", fgColor="FFFFF0C9")
        cell.font = Font(name="Arial", size=12, bold=True)
    for address, text in LABELS.items():
        sheet[address] = text
        if address not in ("A1",):
            sheet[address].font = Font(name="Arial", size=9, bold=True)
    for area in ("A1:H1", "B2:D2", "F2:H2", "B3:D3", "F3:H3", "B4:H4", "B5:H5", "B6:H6", "A7:H7",
                 "A8:C8", "E8:G8", "A9:H9", "A10:H10", "A11:H11", "A12:H12", "A13:H13", "A20:H20"):
        sheet.merge_cells(area)
    for number in range(21, 34):
        sheet.merge_cells(f"A{number}:B{number}")
        sheet.merge_cells(f"C{number}:E{number}")
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    book.save(TARGET)


if __name__ == "__main__":
    main()
