"""Step 4: one annotation workbook per team member, from annotation/sample_200.parquet.

Run from the project folder:  python annotation/make_sheets.py
It never overwrites a workbook, so finished annotations cannot be lost: delete the file first to rebuild it.
"""
import os
import re
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

ANNOTATORS = ["Thanos", "Nikos"]
SHOWN, MORE = 1_200, 4_000        # characters of text in the main column and in "more text"

LABELS = [
    ("Shop", "Sells products to consumers, online or in a physical store",
     "Clothes, books, furniture, electrical goods, car parts"),
    ("Tourism & travel", "Places to stay, travel and leisure services for visitors",
     "Hotels, rooms to let, car or boat rental, tours, airport taxi, area guides"),
    ("Food & drink", "Eating out, or producing food and drink",
     "Restaurants, cafes, bakeries, olive oil, wineries, catering"),
    ("Health & beauty", "Care of body or mind",
     "Doctors, dentists, clinics, psychologists, pharmacies, beauty salons, dieticians"),
    ("Construction & industry", "Building, repairing, manufacturing, technical trades, farming equipment",
     "Builders, aluminium frames, plumbers, locksmiths, garages, machinery, printing works"),
    ("Business & professional services", "Office-based services for people or companies",
     "Lawyers, accountants, estate agents, banks, insurance, IT, web design, marketing, shipping agents"),
    ("Education & research", "Teaching, training or research",
     "Schools, tutoring centres, language schools, universities, research projects"),
    ("News, media & blogs", "Publishes articles or other content as its main purpose",
     "News sites, magazines, radio, personal blogs, film or game information"),
    ("Culture, community & politics", "Non-commercial groups, arts, the state and politics",
     "Associations, charities, churches, museums, artists, choirs, municipalities, ministries, parties"),
    ("Sport & fitness", "Playing, teaching or following a sport",
     "Sports clubs and teams, federations, gyms, pilates or yoga studios, martial arts schools, sports news"),
    ("Gambling & adult", "Betting, casinos or adult content, including sites that only review or promote them",
     "Online casinos, betting guides, escort sites"),
    ("Other / unclear", "Fits no label, or the text does not show what the site is",
     "Broken or empty text, spam, fortune tellers, a name with no description"),
]
RULES = [
    "Work alone. Do not discuss any site, or look at the other workbook, until you have both finished all 200.",
    "Agree on the labels and these rules before starting. If you change a label, change it in both workbooks first.",
    "Label the text in the sheet, not the live website. The clustering only sees this text, and the site may have changed.",
    "Give exactly one label: the site's main purpose. Ask: what is this site for?",
    "If two labels fit, choose what the site mainly offers. A hotel with a restaurant is Tourism & travel.",
    "Ignore the domain name when it disagrees with the text. A casino page on a school's old domain is Gambling & adult.",
    "A shop with a blog is Shop. An optician or a pharmacy selling online is Shop if the text is mostly products, otherwise Health & beauty.",
    "A maker that sells mainly its own food or drink is Food & drink. A maker or installer of anything else "
    "(furniture, jewellery, aluminium frames) is Construction & industry, unless the text is mostly a product "
    "catalogue with prices or a cart.",
    "Work done on the customer's place or things is Construction & industry: car garages, cleaning, removals and "
    "transport, alarms and cameras, solar panels, pest control. A site selling car parts is Shop.",
    "Animals: a pet shop is Shop, a vet is Health & beauty, an animal rescue group is Culture, community & politics.",
    "Weddings and events: favours, invitations and decorations are Shop, catering is Food & drink, event planners "
    "and photographers are Business & professional services.",
    "A publisher is News, media & blogs, unless the text is mostly a catalogue with prices or a cart (then Shop).",
    "A professional association (for example a medical association) is Culture, community & politics.",
    "Anything mainly about a sport or exercise is Sport & fitness, not Health & beauty: gyms, pilates, yoga, "
    "dance and martial arts studios, personal trainers, a sports news site, a football club's shop. "
    "A physiotherapist, dietician or massage therapist is Health & beauty.",
    "Read 'more text' if the first part is only a menu. If it is still not clear after about a minute, use Other / unclear.",
    "Set 'unsure' to yes when you hesitated, and say why in the notes. It helps when you resolve disagreements.",
]
HEAD, WRAP = PatternFill("solid", fgColor="2A6FBB"), Alignment(wrap_text=True, vertical="top")
INPUT = PatternFill("solid", fgColor="FFF7E0")


def tidy(s, a, b):
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\ufffe\uffff]", " ", s if isinstance(s, str) else "")
    return s.replace("\n\n", " ¶ ")[a:b]          # ¶ marks where the next page of the site starts


def put(ws, r, c, v, **kw):
    cell = ws.cell(r, c)
    cell.value = v
    if isinstance(v, str):
        cell.data_type = "s"                      # scraped text is never read as a formula
    cell.alignment = WRAP
    for k, x in kw.items():
        setattr(cell, k, x)


def build(name, sample):
    wb = Workbook()
    g = wb.active
    g.title = "Guide"
    g.merge_cells("A1:D1"); g.merge_cells("A2:D2")
    put(g, 1, 1, "How to label the 200 sites", font=Font(bold=True, size=14))
    for c, x in enumerate(("No.", "Label", "Use it when the site…", "Examples"), 1):
        put(g, 3, c, x, font=Font(bold=True, color="FFFFFF"), fill=HEAD)
    for i, row in enumerate(LABELS, 4):
        for c, x in enumerate((i - 3, *row), 1):
            put(g, i, c, x, font=Font(bold=c <= 2))
        g.row_dimensions[i].height = 32
    r = 5 + len(LABELS)
    g.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
    put(g, r, 1, "Rules", font=Font(bold=True, size=12))
    for i, x in enumerate(RULES, 1):
        g.merge_cells(start_row=r + i, start_column=1, end_row=r + i, end_column=4)
        put(g, r + i, 1, f"{i}. {x}")
        g.row_dimensions[r + i].height = 32
    for col, w in zip("ABCD", (6, 32, 52, 62)):
        g.column_dimensions[col].width = w

    ws = wb.create_sheet("Annotate")
    heads = ["id", "domain", "title", "text", "label no.", "label", "unsure", "notes", "more text"]
    for c, x in enumerate(heads, 1):
        put(ws, 1, c, x, font=Font(bold=True, color="FFFFFF"), fill=HEAD)
    for i, s in enumerate(sample.itertuples(), 2):
        for c, v in enumerate((s.id, s.domain, tidy(s.title, 0, 200), tidy(s.text, 0, SHOWN)), 1):
            put(ws, i, c, v)
        for c in (5, 7, 8):
            put(ws, i, c, None, fill=INPUT)
        ws.cell(i, 5).font = Font(bold=True, size=14)
        ws.cell(i, 6, f'=IF(E{i}="","",INDEX(Guide!$B$4:$B${3 + len(LABELS)},E{i}))').alignment = WRAP
        put(ws, i, 9, tidy(s.text, SHOWN, SHOWN + MORE))
        ws.row_dimensions[i].height = 190
    for col, w in zip("ABCDEFGHI", (5, 24, 28, 85, 9, 26, 9, 30, 90)):
        ws.column_dimensions[col].width = w
    last = len(sample) + 1
    # Type a number; the label's name appears next to it. The key pops up beside the selected cell.
    key = "\n".join(f"{i} {x[0]}" for i, x in enumerate(LABELS, 1))
    key = key.replace("Business & professional services", "Business services")
    assert len(key) <= 255, "Excel allows 255 characters here"
    dv = DataValidation(type="whole", operator="between", formula1="1", formula2=str(len(LABELS)), allow_blank=True,
                        showErrorMessage=True, errorTitle="Unknown label", error=f"Type a number from 1 to {len(LABELS)}.",
                        showInputMessage=True, promptTitle="Label number", prompt=key)
    yn = DataValidation(type="list", formula1='"yes"', allow_blank=True, showErrorMessage=True)
    ws.add_data_validation(dv); ws.add_data_validation(yn)
    dv.add(f"E2:E{last}"); yn.add(f"G2:G{last}")
    ws.freeze_panes = "C2"
    g["A2"] = f'="Annotator: {name}.  Labelled so far: "&COUNTA(Annotate!E2:E{last})&" of {len(sample)}"'
    path = f"annotation/annotations_{name}_new.xlsx"     # the revised labels; the first draft is annotations_{name}.xlsx
    if os.path.exists(path):
        print(f"{path} already exists, not touched")
        return
    wb.save(path)
    print(f"wrote {path}")


if __name__ == "__main__":
    sample = pd.read_parquet("annotation/sample_200.parquet")
    for name in ANNOTATORS:
        build(name, sample)
