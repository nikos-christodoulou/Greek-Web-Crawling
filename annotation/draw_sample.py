"""Step 4: draw the 200 domains that both team members annotate.

Simple random sample, without replacement, from all usable domains (the data we cluster), seed 42.
Run from the project folder:  python annotation/draw_sample.py
"""
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

SEED, N, BATCH = 42, 200, 2_500
df = pd.read_parquet("data/domains.parquet")
rows = np.flatnonzero(df["usable"].to_numpy())
pick = np.random.default_rng(SEED).choice(rows, N, replace=False)      # in random order

texts_file, texts = pq.ParquetFile("data/texts.parquet"), {}
for g in sorted(set(pick // BATCH)):
    t = texts_file.read_row_group(int(g))
    for i in pick[pick // BATCH == g]:
        assert t["domain"][int(i % BATCH)].as_py() == df["domain"][i]
        texts[i] = t["text"][int(i % BATCH)].as_py()

sample = df.loc[pick, ["domain", "landing_url", "title", "n_pages", "words", "duplicate_of"]].reset_index(drop=True)
sample.insert(0, "id", range(1, N + 1))
sample["text"] = [texts[i] for i in pick]
sample.to_parquet("annotation/sample_200.parquet", index=False)
print(f"{N} of {len(rows):,} usable domains, {sample['duplicate_of'].notna().sum()} are copies of another text")
