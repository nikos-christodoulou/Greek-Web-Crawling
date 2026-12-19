"""Step 4: the sites the two annotators labelled differently, in one workbook to resolve together.

Run from the project folder, after both annotation workbooks are complete:  python annotation/make_resolved.py
It writes annotation/resolved.xlsx, which Section 4.4 of the notebook reads: fill in 'final label no.' (1 to 12)
for every row. It never overwrites the file, so resolved labels cannot be lost: delete it first to rebuild it.
"""
import os
import sys

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.datavalidation import DataValidation

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_sheets import HEAD, INPUT, LABELS, MORE, RULES, SHOWN, put, tidy   # same labels, rules and look

ANNOTATORS = ["Nikos", "Thanos"]
PATH = "annotation/resolved.xlsx"


def read(name, sample):
    w = pd.read_excel(f"annotation/annotations_{name}.xlsx", sheet_name="Annotate")
    assert w["id"].tolist() == sample["id"].tolist(), f"the workbook of {name} is not the 200-site sample"
    assert w["label no."].notna().all(), f"{name} has not labelled all {len(sample)} sites yet"
    return w


def build(sample):
    a, b = (read(n, sample) for n in ANNOTATORS)
    differ = (a["label no."] != b["label no."]).to_numpy()
    name = dict(enumerate((x[0] for x in LABELS), 1))

    wb = Workbook()
    ws = wb.active                       # the first sheet: the notebook reads 'id' and 'final label no.' from it
    ws.title = "Resolve"
    heads = ["id", "domain", "title", "Nikos no.", "Nikos", "unsure Nikos", "notes Nikos", "Thanos no.", "Thanos",
             "unsure Thanos", "notes Thanos", "final label no.", "final label", "why", "text", "more text"]
    for c, x in enumerate(heads, 1):
        put(ws, 1, c, x, font=Font(bold=True, color="FFFFFF"), fill=HEAD)
    rows = sample[differ].reset_index(drop=True)
    for i, s in enumerate(rows.itertuples(), 2):
        ra, rb = a[a["id"] == s.id].iloc[0], b[b["id"] == s.id].iloc[0]
        values = [s.id, s.domain, tidy(s.title, 0, 200)]
        for r in (ra, rb):
            values += [int(r["label no."]), name[int(r["label no."])],
                       "yes" if str(r["unsure"]).strip().lower() == "yes" else "",
                       r["notes"] if isinstance(r["notes"], str) else ""]
        for c, v in enumerate(values, 1):
            put(ws, i, c, v)
        for c in (4, 8):
            ws.cell(i, c).font = Font(bold=True)
        put(ws, i, 12, None, fill=INPUT)
        ws.cell(i, 12).font = Font(bold=True, size=14)
        ws.cell(i, 13, f'=IF(L{i}="","",INDEX(Guide!$B$4:$B${3 + len(LABELS)},L{i}))')
        put(ws, i, 14, None, fill=INPUT)
        put(ws, i, 15, tidy(s.text, 0, SHOWN))
        put(ws, i, 16, tidy(s.text, SHOWN, SHOWN + MORE))
        ws.row_dimensions[i].height = 190
    for col, w in zip("ABCDEFGHIJKLMNOP", (5, 22, 26, 7, 20, 8, 24, 7, 20, 8, 24, 9, 22, 28, 85, 90)):
        ws.column_dimensions[col].width = w
    last = len(rows) + 1
    key = "\n".join(f"{i} {x[0]}" for i, x in enumerate(LABELS, 1))
    key = key.replace("Business & professional services", "Business services")
    dv = DataValidation(type="whole", operator="between", formula1="1", formula2=str(len(LABELS)), allow_blank=True,
                        showErrorMessage=True, errorTitle="Unknown label", error=f"Type a number from 1 to {len(LABELS)}.",
                        showInputMessage=True, promptTitle="Final label number", prompt=key)
    ws.add_data_validation(dv)
    dv.add(f"L2:L{last}")
    ws.freeze_panes = "D2"
    ws.auto_filter.ref = f"A1:P{last}"

    g = wb.create_sheet("Guide")         # the same labels and rules as the annotation workbooks
    g.merge_cells("A1:D1"); g.merge_cells("A2:D2")
    put(g, 1, 1, "Resolving the disagreements", font=Font(bold=True, size=14))
    g["A2"] = (f'="{len(rows)} of {len(sample)} sites labelled differently. Resolved so far: "'
               f'&COUNT(Resolve!L2:L{last})&" of {len(rows)}"')
    for c, x in enumerate(("No.", "Label", "Use it when the site…", "Examples"), 1):
        put(g, 3, c, x, font=Font(bold=True, color="FFFFFF"), fill=HEAD)
    for i, row in enumerate(LABELS, 4):
        for c, x in enumerate((i - 3, *row), 1):
            put(g, i, c, x, font=Font(bold=c <= 2))
        g.row_dimensions[i].height = 32
    r = 5 + len(LABELS)
    g.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
    put(g, r, 1, "How to resolve", font=Font(bold=True, size=12))
    steps = ["Go through the rows together. Read the text in the sheet (not the live website), and both labels and notes.",
             "Decide by the rules below, the same ones we labelled with. Type the agreed number in 'final label no.'; "
             "it may be a third label if neither of ours fits.",
             "Write in 'why' which rule decided it, or what we had missed. Do not change the annotation workbooks: "
             "Cohen's kappa is computed on the two independent labellings."]
    for i, x in enumerate(steps, 1):
        g.merge_cells(start_row=r + i, start_column=1, end_row=r + i, end_column=4)
        put(g, r + i, 1, f"{i}. {x}")
        g.row_dimensions[r + i].height = 32
    r += len(steps) + 2
    g.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
    put(g, r, 1, "Rules", font=Font(bold=True, size=12))
    for i, x in enumerate(RULES, 1):
        g.merge_cells(start_row=r + i, start_column=1, end_row=r + i, end_column=4)
        put(g, r + i, 1, f"{i}. {x}")
        g.row_dimensions[r + i].height = 32
    for col, w in zip("ABCD", (6, 32, 52, 62)):
        g.column_dimensions[col].width = w

    if os.path.exists(PATH):
        print(f"{PATH} already exists, not touched")
        return
    wb.save(PATH)
    print(f"wrote {PATH}: {len(rows)} of {len(sample)} sites to resolve")


if __name__ == "__main__":
    build(pd.read_parquet("annotation/sample_200.parquet"))
