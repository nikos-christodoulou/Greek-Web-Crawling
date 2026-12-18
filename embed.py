"""Dense representation of the usable domains (Assignment II, Step 2.2).

Model: intfloat/multilingual-e5-base (768 dimensions, supports Greek).
Each saved page of a domain is embedded on its own (its first 512 tokens). A domain's vector is the mean of its
page vectors, scaled to length 1. Domains flagged `duplicate_of` in the notebook get the vector of the domain they copy.

    python embed.py --test 5      # 5-minute test: speed and peak memory, saves nothing
    python embed.py               # the full run; stop it with Ctrl+C, run it again to resume
    python embed.py --status      # how much is done

Reads  data/domains.parquet (with its `text` column) and data/rep_domains.parquet, written by the notebook;
       data/texts.parquet instead of the `text` column if that file exists (an earlier layout of the notebook).
Writes data/emb_e5base/part_XXX.npz (one per row group of the text file: the page vectors),
       data/emb_e5base.npy (one row per usable domain, same order as rep_domains.parquet).
"""
import argparse, ctypes, gc, hashlib, json, os, time
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

MODEL, DIM, MAX_TOKENS = "intfloat/multilingual-e5-base", 768, 512
PREFIX = "query: "     # the model's authors recommend this prefix for similarity and clustering
DATA = "data"
PARTS, OUT = f"{DATA}/emb_e5base", f"{DATA}/emb_e5base.npy"
TEXTS = f"{DATA}/texts.parquet" if os.path.exists(f"{DATA}/texts.parquet") else f"{DATA}/domains.parquet"
CHUNK = 256            # pages between two memory checks


def footprint_gb():
    """Memory of this process as Activity Monitor counts it, GPU memory included (macOS only)."""
    buf = (ctypes.c_uint64 * 64)()
    try:
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(os.getpid(), 0, ctypes.byref(buf)) == 0:
            return buf[9] / 1e9          # rusage_info_v0.ri_phys_footprint (after the 16-byte uuid)
    except OSError:
        pass
    return float("nan")


def load_index():
    df = pd.read_parquet(f"{DATA}/domains.parquet", columns=["domain", "usable", "duplicate_of"])
    rep = pd.read_parquet(f"{DATA}/rep_domains.parquet")["domain"]
    assert df.loc[df["usable"], "domain"].tolist() == rep.tolist(), "re-run the notebook: its files do not match"
    df["embed"] = df["usable"] & df["duplicate_of"].isna()
    return df


def signature(df):
    """Identifies the input, so parts from an older domain list are never mixed with new ones."""
    key = "\n".join(df.loc[df["embed"], "domain"]) + f"|{MODEL}|{MAX_TOKENS}|{PREFIX}"
    return hashlib.md5(key.encode()).hexdigest()


class Embedder:
    def __init__(self, batch, max_gb):
        import torch
        from sentence_transformers import SentenceTransformer
        self.torch, self.batch, self.max_gb, self.peak = torch, batch, max_gb, 0.0
        self.device = "mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float32 if self.device == "cpu" else torch.float16
        self.model = SentenceTransformer(MODEL, device=self.device, model_kwargs={"torch_dtype": dtype})
        self.model.max_seq_length = MAX_TOKENS

    def free(self):
        gc.collect()
        if self.device == "mps":
            self.torch.mps.empty_cache()

    def __call__(self, pages):
        v = self.model.encode([PREFIX + p for p in pages], batch_size=self.batch, normalize_embeddings=True,
                              show_progress_bar=False).astype(np.float32)
        assert np.isfinite(v).all(), "the model returned invalid numbers"
        used = footprint_gb()
        self.peak = max(self.peak, used) if used == used else self.peak
        if used > 0.85 * self.max_gb:
            self.free()
            if footprint_gb() > 0.85 * self.max_gb and self.batch > 4:
                self.batch //= 2
                print(f"  memory {used:.1f} GB, close to the limit: batch size is now {self.batch}", flush=True)
        return v


def group_pages(texts, df, g, start, size):
    """Pages of the domains to embed in row group g, and the df row each page belongs to."""
    flags = df["embed"].to_numpy()[start:start + size]
    col = texts.read_row_group(g, columns=["text"])["text"]
    pages, owner = [], []
    for k in np.flatnonzero(flags):
        for p in col[int(k)].as_py().split("\n\n"):      # the notebook joins a domain's pages with a blank line
            if p.strip():
                pages.append(" ".join(p.split()[:MAX_TOKENS]))   # a word is at least one token
                owner.append(start + k)
    return pages, np.array(owner, dtype=np.int32)


def embed_pages(emb, pages, stop_at=None):
    order = np.argsort([-len(p) for p in pages], kind="stable")     # similar lengths together: less padding
    if stop_at:                                                    # a test needs a fair mix, not the longest first
        order = np.random.default_rng(42).permutation(len(pages))
    out, done = np.zeros((len(pages), DIM), dtype=np.float16), 0
    for i in range(0, len(order), CHUNK):
        idx = order[i:i + CHUNK]
        out[idx] = emb([pages[j] for j in idx])
        done += len(idx)
        if stop_at and time.time() > stop_at:
            break
    return out, done


def combine(df, n_groups):
    """Mean of each domain's page vectors, scaled to length 1; copies take the vector of the domain they copy."""
    sums = np.zeros((len(df), DIM), dtype=np.float32)
    for g in range(n_groups):
        with np.load(f"{PARTS}/part_{g:03d}.npz") as z:
            np.add.at(sums, z["owner"], z["vectors"].astype(np.float32))
    row = pd.Series(np.arange(len(df)), index=df["domain"])
    source = np.arange(len(df))
    copies = df["duplicate_of"].notna().to_numpy()
    source[copies] = row[df.loc[copies, "duplicate_of"]].to_numpy()
    X = sums[source[df["usable"].to_numpy()]]
    norm = np.linalg.norm(X, axis=1, keepdims=True)
    assert (norm > 0).all(), f"{(norm == 0).sum()} domains have no vector"
    np.save(OUT, X / norm)
    print(f"saved {OUT}: {X.shape[0]:,} domains x {X.shape[1]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", type=float, metavar="MIN", help="only measure speed and memory for MIN minutes")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--max-gb", type=float, default=4.0)
    a = ap.parse_args()

    df, texts = load_index(), pq.ParquetFile(TEXTS)
    sizes = [texts.metadata.row_group(g).num_rows for g in range(texts.num_row_groups)]
    starts = np.cumsum([0] + sizes[:-1])
    n_groups = len(sizes)
    assert sum(sizes) == len(df)
    done = [g for g in range(n_groups) if os.path.exists(f"{PARTS}/part_{g:03d}.npz")]
    if a.status:
        print(f"{len(done)} of {n_groups} parts done; final file {'exists' if os.path.exists(OUT) else 'not built yet'}")
        return

    if a.test:
        emb = Embedder(a.batch, a.max_gb)
        groups = np.linspace(0, n_groups - 1, 4).astype(int)
        # count all the pages first, for the estimate (a page break is a blank line)
        total = 0
        for g in range(n_groups):
            flags = df["embed"].to_numpy()[starts[g]:starts[g] + sizes[g]]
            col = texts.read_row_group(g, columns=["text"])["text"]
            total += sum(col[int(k)].as_py().count("\n\n") + 1 for k in np.flatnonzero(flags))
        n = secs = 0
        for g in groups:
            pages, _ = group_pages(texts, df, g, starts[g], sizes[g])
            t = time.time()
            n += embed_pages(emb, pages, stop_at=t + a.test * 60 / len(groups))[1]
            secs += time.time() - t
            print(f"  {n:,} pages, {n / secs:.1f} pages/s, peak memory {emb.peak:.2f} GB", flush=True)
        print(f"{emb.device}, batch {emb.batch}: {total:,} pages in all -> about {total / (n / secs) / 3600:.1f} hours; "
              f"peak memory {emb.peak:.2f} GB")
        return

    os.makedirs(PARTS, exist_ok=True)
    sig_file, sig = f"{PARTS}/input.json", signature(df)
    if os.path.exists(sig_file):
        assert json.load(open(sig_file))["signature"] == sig, f"{PARTS} is from a different domain list: move it away"
    else:
        json.dump({"signature": sig, "model": MODEL, "max_tokens": MAX_TOKENS}, open(sig_file, "w"))
    todo = [g for g in range(n_groups) if g not in done]
    print(f"{len(done)} of {n_groups} parts already done", flush=True)
    if todo:
        emb, t0 = Embedder(a.batch, a.max_gb), time.time()
        for k, g in enumerate(todo, 1):
            pages, owner = group_pages(texts, df, g, starts[g], sizes[g])
            vectors, _ = embed_pages(emb, pages)
            tmp = f"{PARTS}/tmp.npz"
            np.savez(tmp, vectors=vectors, owner=owner)
            os.replace(tmp, f"{PARTS}/part_{g:03d}.npz")      # a part is either complete or absent
            left = (time.time() - t0) / k * (len(todo) - k) / 3600
            print(f"{time.strftime('%H:%M')} part {g + 1}/{n_groups}: {len(pages):,} pages, "
                  f"peak memory {emb.peak:.2f} GB, about {left:.1f} h left", flush=True)
            del pages, owner, vectors
            emb.free()
    combine(df, n_groups)


if __name__ == "__main__":
    main()
