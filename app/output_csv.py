"""CSV writers that neutralize spreadsheet formulas at the final output boundary."""

import csv

from app.output_safety import csv_needs_quotes, csv_safe_cell

# Readers keep the standard library contract.
reader = csv.reader
DictReader = csv.DictReader
Error = csv.Error
QUOTE_ALL = csv.QUOTE_ALL
QUOTE_MINIMAL = csv.QUOTE_MINIMAL


class _Writer:
    def __init__(self, *args, **kwargs):
        self.raw = csv.writer(*args, **kwargs)
        self.fh = args[0] if args else kwargs.get("csvfile")
        self.quoted = None

    def writerow(self, row):
        row = [csv_safe_cell(value) for value in row]
        if self.fh is not None and any(csv_needs_quotes(value) for value in row):
            # #1421: this row with every field quoted, so a spreadsheet whose list separator
            # differs from the delimiter does not split a field into a formula
            if self.quoted is None:
                self.quoted = csv.writer(self.fh, self.raw.dialect, quoting=csv.QUOTE_ALL)
            return self.quoted.writerow(row)
        return self.raw.writerow(row)

    def writerows(self, rows):
        for row in rows:
            self.writerow(row)


def writer(*args, **kwargs):
    return _Writer(*args, **kwargs)


class DictWriter(csv.DictWriter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        guarded = object.__new__(_Writer)
        guarded.raw = self.writer
        guarded.fh = args[0] if args else kwargs.get("f")
        guarded.quoted = None
        self.writer = guarded
