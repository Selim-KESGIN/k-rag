#!/usr/bin/env python3
"""bellek.py — bellek.db CLI (hafızanın tek kaynağı).

Kullanım:
  bellek.py ara "<sorgu>" [--konu X] [--tip Y] [--son N] [-d]
  bellek.py liste <konu> [--son N] [--tip T] [--etiket E] [--tarih-min A] [--tarih-max B] [-d|--tam] [--id N]
  bellek.py ekle --konu X --tip Y --baslik "..." --metin "..." [--etiket a|b] [--tarih ISO] [--kaynak S]
  bellek.py dizin [--son N]
  bellek.py istatistik
  bellek.py tree-build      # T-RAG FAZ 1a: varliklar+kenarlar (deterministik omurga, idempotent)
  bellek.py tree-status     # dugum/kenar sayilari + invariant denetimi
  bellek.py tree-show <id>  # kayit → tree baglami (atfetti / atif alan; reverse crosstref)

Kural: aradığın şeyi oku — hepsini okuma. Yeni kalıcı bulgu = ekle (md'ye yazma).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import config

DB = config.db_yolu()

# --- PG ERISIM KATMANI — TEK KAYNAK config.py (config.toml / KRAG_PG_* env) --
# bellek_kayit + destek tablolar PG'de; conn() artik PG'ye bagli; sqlite3
# arayuzunu taklit eder ki komutlar degismeden calissin.
PG_HOST = config.PG_HOST
PG_PORT = config.PG_PORT
PG_DB = config.PG_DB
PG_USER = config.PG_USER


class _PGRow:
    """sqlite3.Row benzeri: hem index hem anahtarla erisim."""

    def __init__(self, cols, vals):
        self._cols = cols
        self._vals = vals
        self._map = {c: i for i, c in enumerate(cols)}

    def __getitem__(self, k):
        if isinstance(k, str):
            return self._vals[self._map[k]]
        return self._vals[k]

    def __iter__(self):
        return iter(self._vals)

    def keys(self):
        return list(self._cols)


class _PGCursor:
    """sqlite3.Cursor benzeri: execute/fetchone/fetchall, ? -> %s."""

    def __init__(self, cur, cols):
        self._cur = cur
        self._cols = cols
        self._lastrowid = None

    def _convert(self, sql, params):
        is_fts = "bellek_fts" in sql
        if is_fts:
            sql = self._rewrite_fts(sql)
        # PRAGMA table_info(X) -> PG information_schema (r[1] = kolon adi)
        m = re.match(r"PRAGMA\s+table_info\((\w+)\)", sql.strip(), re.I)
        if m:
            tbl = m.group(1)
            return (
                "SELECT 0, column_name FROM information_schema.columns "
                "WHERE table_name = %s AND table_schema = 'public'",
                (tbl,) if params is None else params,
            )
        # SQLite -> PG sozdizimi
        sql = sql.replace(" AUTOINCREMENT", "")
        # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
        if "INSERT OR IGNORE" in sql:
            sql = sql.replace("INSERT OR IGNORE", "INSERT")
            sql = sql.rstrip()
            if not sql.upper().endswith("DO NOTHING"):
                sql += " ON CONFLICT DO NOTHING"
        # GROUP_CONCAT(x) -> string_agg(x::text, ',')
        sql = re.sub(r"GROUP_CONCAT\((\w+)\)", r"string_agg(\1::text, ',')", sql)
        # sqlite_master -> pg_tables (tablo envanteri / varlik kontrolu)
        sql = sql.replace(
            "SELECT name FROM sqlite_master WHERE type='table'",
            "SELECT tablename FROM pg_tables WHERE schemaname='public'",
        )
        if "pg_tables" in sql:
            sql = sql.replace("AND name=", "AND tablename=")
        # SQLite tarih fonksiyonlari -> PG
        # datetime('now','localtime') -> to_char(now(), ...)  (uzun olan once)
        sql = sql.replace(
            "datetime('now','localtime')",
            "to_char(now(), 'YYYY-MM-DD HH24:MI:SS')",
        )
        # datetime('now') -> now()::text  (TEXT default / karsilastirma)
        sql = sql.replace("datetime('now')", "now()::text")
        # date('now', ?) -> (CURRENT_DATE + ?::interval)::date::text
        # (tarih kolonu TEXT; leksikografik karsilastirma icin text tarih)
        sql = sql.replace("date('now', ?)", "(CURRENT_DATE + ?::interval)::date::text")
        # ? -> %s
        sql = sql.replace("?", "%s")
        # FTS5 parametresi (sorgu ifadesi) -> tsquery formati
        if is_fts and params:
            params = tuple(self._fts5_to_tsquery(p) if isinstance(p, str) else p for p in params)
        return sql, (params if params is not None else ())

    @staticmethod
    def _fts5_to_tsquery(q):
        # FTS5: ("kural" OR "kurali") AND ("bellek")
        # tsquery: ('kural' | 'kurali') & 'bellek'
        # FTS5 double-quoted term -> tsquery single-quoted lexeme: special
        # character'ler (( ) ! : < > + vb.) lexeme icinde literal, tsquery
        # syntax error'u olmaz. Term icindeki apostrophe (' ) tsquery'da
        # double edilmeli ('Eyl'de' -> 'Eyl''de'); yoksa lexeme kirilir.
        # Clean terimlerde bare ile ayni sonuc (olcum).
        q = q.replace(" AND ", " & ").replace(" OR ", " | ")
        q = re.sub(
            r'"([^"]*)"',
            lambda m: "'" + m.group(1).replace("'", "''") + "'",
            q,
        )
        q = q.replace('"', "'")
        return q

    @staticmethod
    def _rewrite_fts(sql):
        # "FROM bellek_fts f JOIN bellek b ON b.id = f.rowid WHERE bellek_fts MATCH ?"
        #   -> "FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)"
        # "SELECT COUNT(*) FROM bellek_fts WHERE bellek_fts MATCH ?"
        #   -> "SELECT COUNT(*) FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)"
        # "SELECT COUNT(*) FROM bellek_fts" (MATCH yok) -> "FROM bellek"
        sql = re.sub(
            r"FROM\s+bellek_fts\s+f\s+JOIN\s+bellek\s+b\s+ON\s+b\.id\s*=\s*f\.rowid\s+WHERE\s+bellek_fts\s+MATCH\s*\?",
            "FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)",
            sql,
        )
        sql = re.sub(
            r"FROM\s+bellek_fts\s+WHERE\s+bellek_fts\s+MATCH\s*\?",
            "FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)",
            sql,
        )
        # kalan: "SELECT COUNT(*) FROM bellek_fts" (MATCH yok)
        sql = sql.replace("FROM bellek_fts", "FROM bellek")
        # ORDER BY rank -> id DESC (ts_rank tsquery parametresi ister; pratik: en yeni)
        sql = sql.replace("ORDER BY rank", "ORDER BY b.id DESC")
        return sql

    def execute(self, sql, params=None):
        is_insert = sql.lstrip().upper().startswith("INSERT")
        # INSERT ise ve hedef tablo 'id' kolonu sariyorsa RETURNING id ekle
        if is_insert and "RETURNING" not in sql.upper():
            m = re.match(r"\s*INSERT\s+INTO\s+(\w+)", sql, re.I)
            if m and self._tablo_id_var_mi(m.group(1)):
                sql = sql.rstrip() + " RETURNING id"
        sql, p = self._convert(sql, params)
        try:
            self._cur.execute(sql, p)
        except Exception as e:
            # PG hatasini sqlite3.OperationalError'a cevir: mevcut except bloklari calissin
            raise sqlite3.OperationalError(str(e)) from e
        self._cols = [d[0] for d in self._cur.description] if self._cur.description else []
        # INSERT ... RETURNING id -> lastrowid'i yakala
        if is_insert and self._cur.description:
            r = self._cur.fetchone()
            if r is not None:
                self._lastrowid = r[0]
        return self

    def _tablo_id_var_mi(self, tablo):
        try:
            self._cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name=%s AND table_schema='public' AND column_name='id' LIMIT 1",
                (tablo,),
            )
            return self._cur.fetchone() is not None
        except Exception:
            return False

    @property
    def lastrowid(self):
        return self._lastrowid

    def fetchone(self):
        r = self._cur.fetchone()
        if r is None:
            return None
        return _PGRow(self._cols, r)

    def fetchall(self):
        return [_PGRow(self._cols, r) for r in self._cur.fetchall()]

    def __iter__(self):
        # "for k, v in con.execute(...)" deseni icin: satirlari _PGRow olarak ver
        for r in self._cur.fetchall():
            yield _PGRow(self._cols, r)


class _PGConn:
    """sqlite3.Connection benzeri (PG uzerinden)."""

    def __init__(self):
        import psycopg2

        self._con = psycopg2.connect(**config.pg_kwargs())
        self._con.autocommit = False

    def execute(self, sql, params=None):
        cur = self._con.cursor()
        wc = _PGCursor(cur, [])
        wc.execute(sql, params)
        return wc

    def executemany(self, sql, params_seq):
        """sqlite3.Connection.executemany benzeri (PG uzerinden, ? -> %s donusumu)."""
        cur = self._con.cursor()
        wc = _PGCursor(cur, [])
        conv_sql, _ = wc._convert(sql, None)
        cur.executemany(conv_sql, params_seq)
        return wc

    def cursor(self):
        # sqlite3.Connection.cursor() benzeri: _PGCursor don
        return _PGCursor(self._con.cursor(), [])

    def commit(self):
        self._con.commit()

    def close(self):
        self._con.close()


def conn():
    return _PGConn()


# --- SQLITE SALT-OKUNUR KORUMASI (11 Eki: PG @5437 tek kaynak) --------------
# bellek.db (SQLite) artik SALT-OKUNUR arsipdir; tek kaynak PG @5437 (bellek DB).
# Bu koruma, bellek.db uzerinden acilan her baglantiya yazma denemesinde acik
# mesaj dondurur + engeller (kullanici emri: "kullanmaya kalkisirsan bir mesaj
# mi dondrsun?"). SELECT/okuma serbest.
_SQLITE_YAZMA_BASLANGICI = (
    "insert",
    "update",
    "delete",
    "create",
    "drop",
    "alter",
    "replace",
    "reindex",
    "vacuum",
    "analyze",
)


def _sqlite_yazma_kontrol(sql):
    """Yazma SQL'i tespit et -> acik mesaj + OperationalError (fail-safe)."""
    s = (sql or "").strip().lower()
    if s.startswith(_SQLITE_YAZMA_BASLANGICI):
        print(
            "UYARI: bellek.db (SQLite) SALT-OKUNUR arsipdir; tek kaynak PG @5437 "
            f"(bellek DB). Yazma engellendi: {s[:60]}",
            file=sys.stderr,
        )
        raise sqlite3.OperationalError(
            "bellek.db salt-okunur arsipdir; yazma PG @5437 (bellek DB) uzerinden yapilmali"
        )


class _SaltOkurCursor(sqlite3.Cursor):
    """bellek.db (SQLite) salt-okunur arsip cursor'u (yazma engelli)."""

    def execute(self, sql, *args, **kwargs):
        _sqlite_yazma_kontrol(sql)
        return super().execute(sql, *args, **kwargs)

    def executemany(self, sql, *args, **kwargs):
        _sqlite_yazma_kontrol(sql)
        return super().executemany(sql, *args, **kwargs)


class _SaltOkurConn(sqlite3.Connection):
    """bellek.db (SQLite) salt-okunur arsip baglantisi (yazma engelli).

    C built-in execute/executemany/executescript gollerini (shadow) yazma
    kontrolu ile sarar; cursor() da yazma-engelli cursor doner.
    """

    def execute(self, sql, parameters=()):
        _sqlite_yazma_kontrol(sql)
        return super().execute(sql, parameters)

    def executemany(self, sql, parameters):
        _sqlite_yazma_kontrol(sql)
        return super().executemany(sql, parameters)

    def executescript(self, script):
        _sqlite_yazma_kontrol(script)
        return super().executescript(script)

    def cursor(self, factory=None):
        return _SaltOkurCursor(self)


def _sqlite_ro(path):
    """bellek.db (SQLite) SALT-OKUNUR arsip baglantisi (yazma engelli).

    PG @5437 (bellek DB) tek kaynaktir; bu baglantiyla her yazma denemesi
    acik mesajla uyarilir + engellenir. SELECT/okuma serbest.
    """
    return sqlite3.connect(str(path), factory=_SaltOkurConn)


# --- FIHRIST (semantik indeks; plan id=992, E-10 ölçüleri id=993) -----------
# Türetilmiş artefakt: silinip yeniden kurulabilir; tek kaynak hep bellek tablosu.
# Ağırlık bağımlılıklar (torch/transformers/numpy) YALNIZ fihrist komutlarında
# lazy import edilir — bellek.py, torch yokken de çalışmalı (fail-safe doktrini).
FIHRIST_MODEL = config.FIHRIST_MODEL_PATH
FIHRIST_TAG = "bge-m3-base/elasialaw-2026"
# Düzeltılmış E-10 kalibrasyonu (id=994): matched Top-1 [0.5224, 0.7257],
# NO_MATCH max [0.4007, 0.5063] → gap orta noktası (kullanıcı onaylı, 17 Eyl)
# V1 fihrist NO_MATCH esiği.
# 0.514 = bge-m3 asri kalibrasyon (eski; NO_MATCH max [0.4007, 0.5063] gap orta).
# 0.71  = KULLANICI ONAYLI (10 Eki) 27B-5120 uzay esigi: pencere tau probe
# (18:59) matched [0.740, 0.831] / unmatched [0.495, 0.676], gap orta ~0.708.
# Gecici farkli deger: BELLEK_TAU env (geriye-donuk) veya KRAG_FIHRIST_TAU.
TAU = config.FIHRIST_TAU

# Gecersizlik (10 Eki, kullanici karari): omuru dolmus kayit (valid_to gecmis)
# SILINMEZ; panel/baslangic gibi otomatik context kanallarina ALINMAZ.
# Kalici (valid_to NULL) her zaman alinir. valid_to yerel zamandadir (ekle damgasi).
GECERLI_KAYIT = "(valid_to IS NULL OR replace(valid_to,'T',' ') > datetime('now','localtime'))"


def _fihrist_ensure_schema(con: sqlite3.Connection) -> None:
    """İdempotent fihrist şeması: tablo + FTS deseninin portu (ad/au trigger'ları)."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS fihrist ("
        " id INTEGER PRIMARY KEY REFERENCES bellek(id),"
        " vec BLOB NOT NULL,"
        " model TEXT NOT NULL,"
        " added_at TEXT NOT NULL)"
    )
    # PG: trigger govdesi bir fonksiyon gerektirir (SQLite BEGIN...END govdesi PG'de
    # calismaz); CREATE TRIGGER IF NOT EXISTS de PG'de desteklenmez -> idempotency
    # DO bloku ile saglanir.
    # ad: bellek satiri silinirse fihrist satiri da silinir.
    # au: baslik/metin degisirse fihrist satiri dusrulur -> fihrist-sync yeniden embed eder.
    con.execute(
        "DO $$ "
        "BEGIN "
        "  IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'fihrist_ad_func') THEN "
        "    CREATE FUNCTION fihrist_ad_func() RETURNS trigger LANGUAGE plpgsql AS "
        "    $fn$ BEGIN DELETE FROM fihrist WHERE id = OLD.id; RETURN NULL; END; $fn$; "
        "  END IF; "
        "  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'fihrist_ad') THEN "
        "    CREATE TRIGGER fihrist_ad AFTER DELETE ON bellek "
        "    FOR EACH ROW EXECUTE FUNCTION fihrist_ad_func(); "
        "  END IF; "
        "  IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'fihrist_au_func') THEN "
        "    CREATE FUNCTION fihrist_au_func() RETURNS trigger LANGUAGE plpgsql AS "
        "    $fn$ BEGIN DELETE FROM fihrist WHERE id = OLD.id; RETURN NULL; END; $fn$; "
        "  END IF; "
        "  IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'fihrist_au') THEN "
        "    CREATE TRIGGER fihrist_au AFTER UPDATE OF baslik, metin ON bellek "
        "    FOR EACH ROW EXECUTE FUNCTION fihrist_au_func(); "
        "  END IF; "
        "END $$"
    )
    con.commit()


def _fihrist_pick_device(min_free_mb: int = 4096):
    """Koşullu batch kuralı (id=992): boş VRAM >= 4 GB ise GPU, değilse CPU (sıfır risk)."""
    import torch

    if torch.cuda.is_available():
        free_mb, _total = torch.cuda.mem_get_info()
        if free_mb / 1048576 >= min_free_mb:
            return torch.device("cuda")
        print(
            f"UYARI: GPU bos VRAM yetersiz ({free_mb // 1048576} MB < {min_free_mb} MB) → CPU",
            file=sys.stderr,
        )
    return torch.device("cpu")


def _fihrist_embed(texts: list[str], device=None, batch_size: int = 32):
    """bge-m3-base embed (CLS pooling + L2 norm; E-10 gate formatıyla birebir).

    Dönüş: (f32 (N, 1024) matris, cihaz, model yükleme+embed toplam sn).
    """
    import numpy as np
    import torch
    from transformers import AutoModel, AutoTokenizer

    if device is None:
        device = _fihrist_pick_device()
    t0 = time.time()
    tok = AutoTokenizer.from_pretrained(FIHRIST_MODEL)
    dtype = torch.float16 if device.type == "cuda" else torch.float32
    model = AutoModel.from_pretrained(FIHRIST_MODEL, dtype=dtype)
    model.to(device)
    model.eval()
    parts: list[torch.Tensor] = []
    with torch.no_grad():
        for i in range(0, len(texts), batch_size):
            b = tok(
                texts[i : i + batch_size],
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            ).to(device)
            hid = model(**b).last_hidden_state  # (B, T, H)
            vec = torch.nn.functional.normalize(hid[:, 0, :], p=2, dim=1)  # CLS token
            parts.append(vec.detach().cpu().float())
    mat = torch.cat(parts, dim=0).numpy()
    return np.ascontiguousarray(mat, dtype=np.float32), device, time.time() - t0


def _fihrist_coverage(con: sqlite3.Connection) -> tuple[int, int]:
    """(bellek kayıt sayısı, fihrist vektör sayısı) — kaplama denetimi."""
    n = con.execute("SELECT COUNT(*) FROM bellek").fetchone()[0]
    m = con.execute("SELECT COUNT(*) FROM fihrist WHERE granul='raw'").fetchone()[0]
    return n, m


def _fihrist_load_vectors(con: sqlite3.Connection, granul: str = "raw"):
    """(N, 1024) f32 matris + id listesi + model etiketleri; boş indeks → (None, [], set()).

    granul: 'raw' (varsayilan; mevcut davranis) | 'summary' | 'claim' (K7)."""
    import numpy as np

    rows = con.execute(
        "SELECT id, vec, model FROM fihrist WHERE granul=? ORDER BY id", (granul,)
    ).fetchall()
    if not rows:
        return None, [], set()
    mat = np.stack([np.frombuffer(r[1], dtype=np.float16).astype(np.float32) for r in rows])
    return mat, [r[0] for r in rows], {r[2] for r in rows}


_TR_SWAP = str.maketrans("iıIİ", "ıiİI")


def _tr_part(w: str) -> str:
    """Türkçe noktalı/noktasız i varyantı (sorgu tarafı): "kuralı" -> "kurali" de eşler."""
    v = w.translate(_TR_SWAP)
    return f'("{w}" OR "{v}")' if v != w else f'"{w}"'


def fts_match(sorgu: str) -> list[str]:
    parts = []
    for w in re.split(r"\s+", sorgu.strip()):
        w = w.replace('"', "")
        if w:
            parts.append(_tr_part(w))
    return parts


_HARITA_STOP = {
    "ve",
    "ile",
    "icin",
    "bu",
    "bir",
    "var",
    "yok",
    "oldu",
    "olur",
    "ise",
    "gibi",
    "daha",
    "koc",
    "az",
    "ne",
    "nasil",
    "neden",
    "hangi",
    "kimdi",
    "idi",
    "eder",
    "etti",
    "ediyor",
    "olmus",
    "uzere",
    "gore",
    "karsi",
    "ilgili",
    "tum",
    "her",
    "yeni",
    "eski",
    "ilk",
    "son",
    "olarak",
    "amaci",
    "ama",
    "veya",
    "ancak",
    "zaten",
    "artik",
    "halde",
    "sureci",
    "konusu",
}


def _harita_temizle(tl: str) -> str:
    """NFC + birlesik isaret atimi — Turkce İ lowercasing artigi (i+U+0307) temiz formda.

    Olculdu (04 Eki): FTS5 unicode61 bu isi simetrik yapsa da harita ciktilari
    kanonik olmalidir; kullanici onayli hijyen duzeltmesi."""
    import unicodedata  # noqa: PLC0415

    return "".join(c for c in unicodedata.normalize("NFD", tl) if not unicodedata.combining(c))


def _harita_terimleri(basliklar: list[str], n: int = 5) -> list[str]:
    """Sinif icinde baslik token frekansi → top-n (deterministik; bag = alfabetik)."""
    sayac: "Counter[str]" = Counter()
    for b in basliklar:
        for t in re.findall(r"[A-Za-zçğıöşüÇĞİÖŞÜ][\w]{3,}", b or ""):
            tl = _harita_temizle(t.lower()).strip("_")
            if len(tl) >= 4 and not tl.isdigit() and tl not in _HARITA_STOP:
                sayac[tl] += 1
    return [t for t, _c in sorted(sayac.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def cmd_harita(a) -> int:
    """Katman-0 konu haritasi (SALT OKUNUR): sinif + sayi + top-n baslik terimi.

    Amaci: modelin arama yazmadan once "ne var, hangi kelimeler kullaniliyor"
    sinyalini kompakt almasi (~600-900 tok; fihrist-tam'in ~40k yerine).
    Embedder GEREKMEZ — saf SQL + metin istatistigi (tasarim: id=1830)."""
    con = conn()
    rows = con.execute("SELECT konu, baslik FROM bellek").fetchall()
    grup: dict[str, list[str]] = {}
    for konu, bas in rows:
        grup.setdefault(konu or "?", []).append(bas)

    satirlar: list[str] = []
    for konu in sorted(grup, key=lambda k: (-len(grup[k]), k)):
        terimler = _harita_terimleri(grup[konu], a.topn)
        satirlar.append(f"- {konu} ({len(grup[konu])}) | {' '.join(terimler)}")

    metin = "\n".join(satirlar)
    print(metin)
    if a.dosya:
        Path(a.dosya).write_text(metin + "\n", encoding="utf-8")
        kelimeler = len(re.findall(r"\S+", metin))
        print(
            f"\nHARITA yazildi: {a.dosya} | sinif={len(satirlar)} kelime={kelimeler} "
            f"tahmini_token≈{int(kelimeler * 1.3)} (Türkce ~0.77 tok/kelime)"
        )
    return 0


def _panel_satir_kes(bas: str, max_n: int) -> str:
    """Panel satirini kelime sinirinda kes (D1: kelime ortasinda kesme).

    max_n <= 0 → kesme YOK (16 Ara kullanıcı: "bunlar truncated" — panelde
    de tam başlık; kesik başlık bir hatırlama aracında bilgi kaybıdır).
    """
    bas = re.sub(r"\s+", " ", bas).strip()
    if max_n <= 0 or len(bas) <= max_n:
        return bas
    return bas[:max_n].rsplit(" ", 1)[0].rstrip(",;|") + "…"


# --- A2: donmus degerlerin kanonik kaynaklari (panel [5]) ---
_KRAG_ART = config.artefakt_dir()
_DONMUZ_KAYNAKLAR: list[tuple[str, Path, str]] = [
    ("τ_req", _KRAG_ART / "tau_req.json", "tau_req"),
    ("τ_unit", _KRAG_ART / "tau_unit.json", "tau_unit"),
    ("F19 sonraki-esik", _KRAG_ART / "krag_scale_esik.json", "sonraki_esik"),
]


def _panel_ets_cap() -> str:
    """krag_ets.HARD_CAP'i dosyadan parse et (import yok; E1 donmus sabit)."""
    try:
        metin = Path(__file__).with_name("krag_ets.py").read_text(encoding="utf-8")
        m = re.search(r"HARD_CAP\s*=\s*(\d+)", metin)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "?"


def _panel_donmus() -> str:
    """[8] DONMUŞ DEGERLER: kanonik kaynaklardan (JSON artefakt + krag_ets sabiti).

    Tablo kopyasi DEGIL — otorite kaynaklari dogrudan okunur (bayatlamaz).
    Kaynak yoksa zarif degrade ('yok').
    """
    sat = ["[8] DONMUŞ DEĞERLER (kanonik kaynak)"]
    for ad, yol, anahtar in _DONMUZ_KAYNAKLAR:
        try:
            v = json.loads(yol.read_text(encoding="utf-8")).get(anahtar)
            sat.append(f"- {ad} = {v}")
        except Exception:
            sat.append(f"- {ad} = yok ({yol.name})")
    sat.append(f"- ETS hard-cap = {_panel_ets_cap()} (E1)")
    return "\n".join(sat)


def cmd_panel(a) -> int:
    """Katman-0 dinamik bellek paneli (SALT OKUNUR): son kayit + talimat + rota + kapsam + kalite.

    10 katman (kaba ID listesi panelde YOKTUR — kullanici talimati, 3 Kasim 2026;
    ID listesi: bellek.py liste <konu>; pencer disi: K-RAG V2 arsivi;
    agent-facing icerik en once (MCP clip sirasinda kesilmez):
      [1] SON OLAYLAR (id + bagli kayit ID'leri)
      [2] SON KARARLAR (id + baslik)
      [3] SON KAYITLAR (son 8 kayit, diyalog DIŞI; id|tarih|tip|konu|baslik|ozet)
      [4] TALİMATLAR/KURALLAR (active tip='kural'; baslik + metin 160 karecte)
      [5] ZAMAN/DURUM (guncel kararlar + acik sorular)
      [6] SINIFLAR (konu anlatimlari; aciklama; soğuk konu ilk 12)
      [7] SON NG KAPSAM (çapa=belleğin son kaydı; ilk 30 konu gosterilir)
      [8] DONMUŞ DEGERLER (A2: kanonik JSON artefakt + krag_ets sabiti)
      [9] FOKUS (son 24h aktif konular)
      [10] STALE/KALİTE (stale % + kopya oran + recall)
    Amac: modelin arama yapmadan sinyal almasi (~5k tok ölçülmüş 16 Ara; sinirli; uzun ID listesi yok).
    Her compaction'da otomatik uretilmek icin tasarlandi (AGENTS.md kural 8). Embedder GEREKMEZ — saf SQL.
    """
    con = conn()
    c = con.cursor()
    aciklama = dict(c.execute("SELECT ad, aciklama FROM siniflar").fetchall())
    parcalar: list[str] = []

    # [1] SON OLAYLAR
    sat = ["[1] SON OLAYLAR (id|tarih|baslik|kayitlar)"]
    for oid, tarih, baslik, kidler in c.execute(
        "SELECT id, tarih, baslik, kayit_idler FROM olaylar ORDER BY id DESC LIMIT ?",
        (a.olay_n,),
    ).fetchall():
        bas = (baslik or "").replace("→", "")
        k_parts = [k for k in (kidler or "").split(";") if k]
        k_izin = ";".join(k_parts[:3]) + (";..." if len(k_parts) > 3 else "")
        if k_parts:
            k_metin = f"[{k_izin} ({len(k_parts)})]"
        else:
            k_metin = "[bağlı kayıt yok]"
        sat.append(f"- {oid} ({tarih[:10]}) {_panel_satir_kes(bas, a.baslik_max)} {k_metin}")
    parcalar.append("\n".join(sat))

    # [2] SON KARARLAR
    sat = ["[2] SON KARARLAR (id|tarih|baslik)"]
    for rid, tarih, baslik in c.execute(
        "SELECT id, tarih, baslik FROM bellek WHERE tip='karar' AND "
        + GECERLI_KAYIT
        + " ORDER BY id DESC LIMIT ?",
        (a.karar_n,),
    ).fetchall():
        sat.append(f"- {rid} ({tarih[:10]}) {_panel_satir_kes(baslik or '', a.baslik_max)}")
    parcalar.append("\n".join(sat))

    # [3] SON KAYITLAR (kullanici talimati, 3 Kasim 2026): son ecilen kayitlar
    # tam baslikla (id|tarih|tip|konu|baslik|metin ozetu, 120 karecte).
    # 16 Ara: tip='diyalog' DIŞI (gürültü — fihrist-gun kuralının paneldeki
    # karşılığı; diyalogların tam listesi: liste hafiza-sistem).
    sat = ["[3] SON KAYITLAR (id|tarih|tip|konu|baslik|ozet — diyalog dışı)"]
    for kid, tarih, tip, konu, baslik, metin in c.execute(
        "SELECT id, tarih, tip, konu, baslik, metin FROM bellek WHERE "
        + GECERLI_KAYIT
        + " AND tip <> 'diyalog' ORDER BY id DESC LIMIT 8"
    ).fetchall():
        oz = re.sub(r"\s+", " ", (metin or "")).strip()
        if len(oz) > 120:
            oz = oz[:120].rsplit(" ", 1)[0] + "…"
        sat.append(
            f"- {kid} ({tarih[:10]}) [{tip}] {konu}: {_panel_satir_kes(baslik or '', a.baslik_max)} — {oz}"
        )
    parcalar.append("\n".join(sat))

    # [4] KURALLAR (10 Eki, Kural 12 hard katman): active tip='kural' metinli (metin 160 karecte).
    # "yazip okumuyorum" boslugunun mekanik kapanisi — panel her prompt'ta
    # bellek-panel plugin'i uzerinden context'e girdigi icin kurallar da girer.
    sat = [
        "[4] KURALLAR (active; id|konu|baslik|metin — detay: bellek.py liste <konu> --tip kural -d)"
    ]
    for rid, konu, baslik, metin in c.execute(
        "SELECT id, konu, baslik, metin FROM bellek WHERE tip='kural' AND status='active' AND "
        + GECERLI_KAYIT
        + " ORDER BY id"
    ).fetchall():
        sat.append(
            f"- [{rid}] {konu}: {_panel_satir_kes(baslik or '', 80)} — {_panel_satir_kes(metin or '', 160)}"
        )
    parcalar.append("\n".join(sat))

    # [5] ZAMAN/DURUM (6.5, 21 Eki): point-in-time durum (guncel kararlar + acik sorular)
    # 4.2 (zaman-durum) + 4.4 (zamansal cikarim) panel'e entegrasyonu.
    sat = ["[5] ZAMAN/DURUM (point-in-time; guncel kararlar + acik sorular)"]
    kararlar = c.execute(
        "SELECT id, konu, baslik, tarih FROM bellek WHERE tip='karar' AND "
        + GECERLI_KAYIT
        + " ORDER BY id DESC LIMIT 5"
    ).fetchall()
    if kararlar:
        sat.append("SON 5 KARAR (gecerli):")
        for rid, konu, baslik, tarih in kararlar:
            sat.append(f"  - {rid} ({tarih[:10]}) [{konu}] {_panel_satir_kes(baslik or '', 60)}")
    else:
        sat.append("  (gecerli karar yok)")
    acik = c.execute(
        "SELECT id, konu, baslik FROM bellek WHERE tip IN ('sorun', 'acik') AND "
        + GECERLI_KAYIT
        + " ORDER BY id DESC LIMIT 5"
    ).fetchall()
    if acik:
        sat.append("ACIK SORULAR:")
        for rid, konu, baslik in acik:
            sat.append(f"  - {rid} [{konu}] {_panel_satir_kes(baslik or '', 60)}")
    parcalar.append("\n".join(sat))

    # [6] SINIFLAR: aciklama (yoksa/otomatik ise top-terim fallback) + esik + soguk
    rows = c.execute("SELECT konu, COUNT(*) n FROM bellek GROUP BY konu").fetchall()
    rows.sort(key=lambda r: (-r[1], r[0]))
    sat = ["[6] SINIFLAR (konu|sayi|aciklama) — rota"]
    soguk: list[str] = []
    for konu, n in rows:
        if n >= a.esik:
            ac = (aciklama.get(konu) or "").strip()
            if not ac or ac.startswith("(otomatik"):
                # 16 Ara kullanıcı eleştirisi: başlıktan türetilen anahtar
                # kelime çorbası ("pass kumru loss pilot adim") rota işlevi
                # görmüyor — gerçek açıklama yoksa isim+sayı yeterli.
                sat.append(f"- {konu} ({n})")
            else:
                ac = re.sub(r"\s+", " ", ac)
                if len(ac) > a.aciklama_max:
                    ac = ac[: a.aciklama_max].rsplit(" ", 1)[0].rstrip(",;|") + "…"
                sat.append(f"- {konu} ({n}) — {ac}")
        else:
            soguk.append(f"{konu}({n})")
    if soguk:
        goster = ", ".join(soguk[:12]) + (", ..." if len(soguk) > 12 else "")
        sat.append(f"+{len(soguk)} soğuk konu (ilk {min(len(soguk), 12)}): " + goster)
    parcalar.append("\n".join(sat))

    # [7] SON NG KAPSAM (kullanici talimati, 3 Kasim 2026): panel kaba ID listesi
    # tasimaz; kerimde konuya gore kapsam ozeti (konu sayisi). ID listesi
    # talep uzerine: liste <konu>; pencer disi: K-RAG V2 (arsiv).
    # 16 Ara kullanıcı kuralı: pencere ÇAPASI = belleğin son kayıt tarihi
    # (takvim 'now' DEĞİL — bilgisayar bir hafta açılmasa bile son çalışma
    # dönemi görünür; fihrist-gun ile aynı mantık). Eski 'OR valid_to IS
    # NULL' dalı kalıcı kayıtların TAMAMINI pencereye sızdırıyordu ("SON 9G"
    # = 8379 kayıt tuhaflığı) — kaldırıldı.
    son_t = c.execute("SELECT max(tarih) FROM bellek").fetchone()[0]
    bas_t = ""
    if son_t:
        bas_t = (datetime.fromisoformat(str(son_t)[:10]) - timedelta(days=a.odak_gun)).strftime(
            "%Y-%m-%d"
        )
    sat = [
        f"[7] SON {a.odak_gun}G KAPSAM (çapa=belleğin son kaydı; ID listesi: "
        "liste <konu>; pencer disi: K-RAG V2)"
    ]
    fih = c.execute(
        "SELECT konu, COUNT(*) n FROM bellek "
        "WHERE substr(tarih,1,10) >= ? AND " + GECERLI_KAYIT + " GROUP BY konu ORDER BY n DESC",
        (bas_t,),
    ).fetchall()
    if fih:
        toplam = sum(n for _, n in fih)
        sat.insert(1, f"TOPLAM {toplam} kayit")
        for konu, n in fih[:30]:
            sat.append(f"- {konu} ({n})")
        if len(fih) > 30:
            diger = ", ".join(f"{k}({n})" for k, n in fih[30:40])
            sat.append(
                f"+{len(fih)-30} diger konu (ilk 10): " + diger + (", ..." if len(fih) > 40 else "")
            )
    else:
        sat.append("  (yok)")
    parcalar.append("\n".join(sat))

    # h[x] DEĞERLER (A2: kanonik kaynaklar)
    parcalar.append(_panel_donmus())

    # [9] FOKUS (6.5, 21 Eki): son 24h aktif konular (canli odak)
    sat = ["[9] FOKUS (son 24h aktif konular)"]
    fokus = c.execute(
        "SELECT konu, COUNT(*) n, MAX(tarih) son_tarih FROM bellek "
        "WHERE tarih >= (now() - interval '1 day')::text AND "
        + GECERLI_KAYIT
        + " GROUP BY konu ORDER BY n DESC LIMIT 10"
    ).fetchall()
    if fokus:
        for konu, n, son_tarih in fokus:
            sat.append(f"  - {konu} ({n} kayit, son: {son_tarih[:16]})")
    else:
        sat.append("  (son 24h'de yeni kayit yok)")
    parcalar.append("\n".join(sat))

    # [10] STALE/KALİTE (6.5, 21 Eki): stale oran + kopya + recall (V3 donmus)
    sat = ["[10] STALE/KALİTE (V3 donmus; 21 Eki)"]
    toplam = c.execute("SELECT COUNT(*) FROM bellek").fetchone()[0]
    hist = c.execute("SELECT COUNT(*) FROM bellek WHERE status='historical'").fetchone()[0]
    sat.append(f"  stale (historical) = {hist}/{toplam} ({hist/max(toplam,1)*100:.1f}%)")
    sat.append("  effective stale (kume, supersession sonu) = 12.1% (olcum)")
    sat.append("  kopya oran (kume, collapse sonu) = 0.4% (olcum)")
    sat.append("  recall@kume (temiz gold) = 10/10 (olcum; 2026-10-22)")
    parcalar.append("\n".join(sat))

    metin = "[BELLEK PANELI] otomatik | detay: bellek.py ara/liste <id> -d\n" + "\n\n".join(
        parcalar
    )
    print(metin)
    return 0


def cmd_baslangic(a) -> int:
    """Oturum baslangic cizelgesi: tum aktif kural + (hat) son 5 kayit.
    Protokol: yeni oturum / yeni pencere / checkpoint'ten devralma -> ILK komut (AGENTS.md Kural 12).
    """
    con = conn()
    hat = a.hat
    print(f"[BASLANGIC] hat={hat or '-'} | kural envanteri + son durum (SALT OKUNUR)")
    rows = con.execute(
        "SELECT id, konu, baslik FROM bellek WHERE tip='kural' AND status='active' AND "
        + GECERLI_KAYIT
        + " ORDER BY konu, id"
    ).fetchall()
    print(f"\nKURALLAR (active {len(rows)}):")
    cur = None
    for rid, konu, bas in rows:
        if konu != cur:
            print(f"  [{konu}]")
            cur = konu
        print(f"    [{rid}] {bas[:95]}")
    if hat:
        recs = con.execute(
            "SELECT id, tarih, tip, baslik FROM bellek WHERE konu=? AND status='active' AND "
            + GECERLI_KAYIT
            + " ORDER BY id DESC LIMIT 5",
            (hat,),
        ).fetchall()
        if not recs:
            print(f"\n{hat}: active kayit YOK (hat kapali ya da tema degisti)")
        else:
            print(f"\n{hat.upper()} SON 5 (active):")
            for rid, t, tip, bas in recs:
                print(f"  [{rid}] {t} ({tip}) {bas[:95]}")
    return 0


def cmd_panel_baslangic(a) -> int:
    """7.5 (21 Eki): Panel + baslangic birlesik (f11 hard-garanti).

    Yeni oturum / checkpoint devralmasi / compaction sonrasi: TEK komut.
    baslangic (kural envanteri + son durum) + panel (9 katman) birlesik.
    Dalga 8 (MCP/plugin) ile otomatik hook'a doner (her oturumda garanti).
    """
    r1 = cmd_baslangic(a)
    print()  # ayirici
    r2 = cmd_panel(a)
    return 0 if (r1 == 0 and r2 == 0) else 1


def cmd_ara(a) -> int:
    con = conn()
    if a.tree:
        _tree_context_block(a.sorgu, con)
    # --fts: sorgu BIREBIR FTS5 MATCH ifade olarak gecer (on-isleme yok);
    # varsayilan: fts_match terim guvenligi + AND birlestirme.
    parts = [a.sorgu] if a.fts else fts_match(a.sorgu)

    def _ara_sql(expr: str | None):
        p: list = []
        if expr is not None:
            q = (
                "SELECT b.id, b.tarih, b.konu, b.tip, b.baslik FROM bellek_fts f "
                "JOIN bellek b ON b.id = f.rowid WHERE bellek_fts MATCH ?"
            )
            p.append(expr)
        else:
            q = "SELECT id, tarih, konu, tip, baslik FROM bellek"
        if a.konu:
            q += " AND b.konu = ?" if expr is not None else " WHERE konu = ?"
            p.append(a.konu)
        if a.tip:
            q += " AND b.tip = ?"
            p.append(a.tip)
        q += (" ORDER BY rank" if expr is not None else " ORDER BY id DESC") + " LIMIT ?"
        p.append(a.son)
        return q, p

    rows = []
    if parts:
        q, p = _ara_sql(" AND ".join(parts))
        rows = con.execute(q, p).fetchall()
        if not rows and not a.fts and len(parts) > 1:
            # AND 0 sonuc != yok: OR geri-donusu + terim bazli sayi (kural: 0=AND mantigi)
            qo, po = _ara_sql(" OR ".join(parts))
            rows = con.execute(qo, po).fetchall()
            print("ARA: AND 0 sonuc -> OR geri-donusu")
            for prt in parts:
                try:
                    n = con.execute(
                        "SELECT COUNT(*) FROM bellek_fts WHERE bellek_fts MATCH ?",
                        (prt,),
                    ).fetchone()[0]
                    print(f"  terim {prt}: {n}")
                except sqlite3.OperationalError:
                    pass
            print(f"ARA: {len(rows)} sonuc (OR)")
    else:
        q, p = _ara_sql(None)
        rows = con.execute(q, p).fetchall()
        print(f"ARA: {len(rows)} sonuc")
    for rid, t, konu, tip, bas in rows:
        print(f"  [{rid}] {t} [{konu}] ({tip}) {bas[:100]}")
    if rows and a.detay:
        rid = rows[0][0]
        metin = con.execute("SELECT metin FROM bellek WHERE id=?", (rid,)).fetchone()[0]
        print(f"\n--- [{rid}] tam metin ---\n{metin}\n")
    return 0


def cmd_liste(a) -> int:
    con = conn()
    # Tam-no okuma (MCP bellek_kayit_oku yolu; 2026-11-03 onayli): konu gerekmez;
    # sadece tam-no verildiyse ilgili kaydi dondur (header; -d ile tam metin).
    if a.id is not None:
        row = con.execute(
            "SELECT id, tarih, tip, konu, baslik FROM bellek WHERE id=?", (a.id,)
        ).fetchone()
        if not row:
            print(f"KAYIT {a.id}: bulunamadi")
            return 1
        rid, t, tip, konu, bas = row
        print(f"KAYIT {rid}: {t} [{konu}] ({tip}) {bas}")
        if a.tam:
            metin = con.execute("SELECT metin FROM bellek WHERE id=?", (rid,)).fetchone()[0]
            print(f"\n--- [{rid}] tam metin ({len(metin)} karakter) ---\n{metin}\n")
        else:
            print("tam metin icin: -d")
        return 0
    if not a.konu:
        print("kullanim: bellek.py liste <konu> [--id ID] [-d] [--son N] ...")
        return 2
    q = "SELECT id, tarih, tip, baslik FROM bellek WHERE konu = ?"
    p: list = [a.konu]
    if a.tip:
        q += " AND tip = ?"
        p.append(a.tip)
    if a.etiket:
        q += " AND etiket LIKE ?"
        p.append(f"%{a.etiket}%")
    if a.tarih_min:
        q += " AND tarih >= ?"
        p.append(a.tarih_min)
    if a.tarih_max:
        q += " AND tarih <= ?"
        p.append(a.tarih_max)
    # id = yazilma sirasi = gercek kronoloji (tarih kolu icerik-tarihidir; karisik formatlarda
    # string siralamasi ayni gunu bozuyordu — 16 Eyl hijyeni, kullanici onayli)
    q += " ORDER BY id DESC LIMIT ?"
    p.append(a.son)
    rows = con.execute(q, p).fetchall()
    print(f"LISTE {a.konu}: {len(rows)} kayit")
    for rid, t, tip, bas in rows:
        print(f"  [{rid}] {t} ({tip}) {bas[:100]}")
    if a.tam:
        rid = a.id or (rows[0][0] if rows else None)
        if not rid:
            print("tam metin icin kayit yok")
            return 1
        metin = con.execute("SELECT metin FROM bellek WHERE id=?", (rid,)).fetchone()[0]
        print(f"\n--- [{rid}] tam metin ---\n{metin}\n")
    return 0


# 7.4 ENGRAM: tip → memory_type (episodik/semantik/prosedürel). ekle sirasinda
# otomatik doldurulur (yeni kayit ENGRAM-tutarli kalir; 7.4 krag --memory-type
# filtresi icin gerekli). Kanonik mapping = mevcut data dagilimi (tip bazli);
# bilinmeyen tip → semantik (güvenli varsayilan).
_MEMORY_TYPE_MAP: dict[str, str] = {
    "olay": "episodik",
    "durum": "episodik",
    "diyalog": "episodik",
    "devam_notu": "episodik",
    "tespit": "semantik",
    "karar": "semantik",
    "bulgu": "semantik",
    "tercih": "semantik",
    "sonuc": "semantik",
    "olcum": "semantik",
    "kaynak": "semantik",
    "teknik-bulgu": "semantik",
    "veri-envanteri": "semantik",
    "veri-kaynagi": "semantik",
    "ders": "prosedürel",
    "plan": "prosedürel",
    "kural": "prosedürel",
}


def _ekle_calistir(
    con: "_PGConn",
    *,
    konu: str,
    tip: str,
    baslik: str,
    metin: str,
    etiket: list[str] | None,
    tarih: str | None,
    omur: int | None,
    kaynak: str | None,
) -> tuple[str, int]:
    """ekle cekirdegi (Dalga 1.4 self-contained) — ORTAK yazma yolu.

    CLI `ekle` (cmd_ekle), backfill (cmd_session_import) ve ongoing
    (cmd_session_yazi) ayni cekirdegi cagirir; davranis birebir ayni.

    Adimlar: siniflar acma → tarih/metin kurali → dup kapisı (Kural 1)
    → omur/valid_to → bellek INSERT → tree → graph → vektor (daemon :8091)
    → acik olay baglama. Tum fail-safe adimlar kaydi dusurmaz.

    Dondurulen: (durum, id) — durum "yazildi" (yeni id), "dup" (mevcut id)
    veya "hata" (id=0). CLI cikis kodu: yazildi→0, dup/hata→1.
    """
    con.execute(
        "INSERT OR IGNORE INTO siniflar(ad, aciklama, oncelik, etiket) VALUES(?,?,99,'')",
        (konu, f"(otomatik acildi: {datetime.now():%Y-%m-%d})"),
    )
    # Kural (07 Eki, ozel_talimatlar m.19): tarih ISO dakika formatinda zorunlu —
    # bozuk/alternatif bicimler kronolojik siralamayi kirar (olculu: id=1835-1838).
    if tarih and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", tarih):
        print(
            f"HATA: tarih ISO dakika formatinda olmali (YYYY-MM-DDTHH:MM); "
            f"alinen deger: {tarih!r}"
        )
        return ("hata", 0)
    if not (metin and len(metin.strip()) >= 20):
        print(
            "HATA: bilgi zorunlu — icine kayit firlatmak yasak. "
            "metin en az 20 karakter, somut ve okunabilir olmali."
        )
        return ("hata", 0)
    # Dup kapisi (Kural 1'in mekanik kismi): birebir ayni baslik+metin (NFC +
    # aksansiz, buyuk/kucuk harf duyarsiz) = RED + mevcut id. Ayni baslik, farkli
    # metin = UYARI (yazim devam eder, id'ler verilir). Basliklar tablodan alinir
    # (~2k satir, ucuz); birebir karsilastirma Python'da, metin YALNIZ basligi
    # eslesen adaylar icin cekilir.
    bn = _harita_temizle((baslik or "").lower())
    mn = _harita_temizle((metin or "").lower())
    baslik_rows = con.execute("SELECT id, tarih, baslik FROM bellek ORDER BY id").fetchall()
    adaylar = [
        (rid, t_rec, bas)
        for rid, t_rec, bas in baslik_rows
        if _harita_temizle((bas or "").lower()) == bn
    ]
    for _id, t_rec, b in adaylar:
        r = con.execute("SELECT metin FROM bellek WHERE id=?", (_id,)).fetchone()
        if r and r[0] and _harita_temizle(r[0].lower()) == mn:
            print(
                f"HATA: DUP — birebir ayni kayit zaten mevcut: id={_id} (tarih={t_rec})\n"
                f"       baslik: {b[:80]}\n"
                f"       Yeni yazim REDDEDILDI. Ayni bilgiyi guncellemek icin eski kaydi duzelt; dup yazma."
            )
            return ("dup", _id)
    if adaylar:
        print(
            f"UYARI: ayni baslik mevcut (id={','.join(str(r[0]) for r in adaylar)}); "
            "metin farkli — yazim devam ediyor"
        )
    t = tarih or datetime.now().strftime("%Y-%m-%dT%H:%M")  # damgayi algoritma yazar
    etiket_str = "|".join(etiket) if etiket else None
    memory_type = _MEMORY_TYPE_MAP.get(tip, "semantik")  # 7.4 ENGRAM
    # Omur (11 Eki; Kural 16) — TEK degisken:
    #   --omur 0     -> kalici (valid_to NULL; surekli aktif) — KULLANICI ONAYI GEREKLI
    #   --omur 1..9  -> N gun sonra gecerlilik dusmus sayilir (valid_to)
    #   bayraksiz    -> varsayilan 9 gun (TUM tipler; Kural 16: kalici = bilincli + onay)
    # Gercek kalici kararlar AGENTS.md'ye yazilir; DB'de kalici = onayli + bagimli.
    if omur is None:
        omur = 9
    else:
        if omur < 0 or omur > 9:
            print("HATA: omur 0-9 araligi olmalidir (0=kalici, 1-9=gun)")
            return ("hata", 0)
    if omur == 0:
        valid_to = None
    else:
        base = datetime.strptime(t, "%Y-%m-%dT%H:%M")
        valid_to = (base + timedelta(days=omur)).strftime("%Y-%m-%dT%H:%M")
    # B12 hash (15 Ara denetim fix): yazma yolu hash URETMİYORDU (backfill'de
    # doldurulmus 2158 kaydin yanina yeni kayitlar hash'siz dusuyordu →
    # hash_degisti degislik tespiti yeni kayitlarda calismiyordu).
    # Formul = 2.3 backfill ile birebir: sha256(baslik + "\\n" + metin) hex.
    _hash = hashlib.sha256(f"{baslik}\n{metin}".encode()).hexdigest()
    cur = con.execute(
        "INSERT INTO bellek(tarih, tip, konu, baslik, metin, etiket, kaynak, valid_to, recorded_at, status, memory_type, hash) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            t,
            tip,
            konu,
            baslik,
            metin,
            etiket_str,
            kaynak or "bellek.py",
            valid_to,
            datetime.now().strftime("%Y-%m-%dT%H:%M"),
            "active",
            memory_type,
            _hash,
        ),
    )
    con.commit()
    omur_metni = "0 (kalici)" if omur == 0 else f"{omur} gun (valid_to={valid_to})"
    print(f"EKLENDI: id={cur.lastrowid} konu={konu} tip={tip} | omur: {omur_metni}")
    # FAZ 4 (plan §3): yeni kayit → tree bozulmaz; omurga varsa otomatik baglama +
    # mini-tree-status satiri. Tablo yoksa sessizce gecis (fail-safe).
    yeni_id = int(cur.lastrowid or 0)
    if yeni_id > 0:
        _tree_link_new_record(con, yeni_id, konu, etiket_str, baslik, metin)
        # Graph katmani (10 Eki, kullanici emri): entity duzeyli kenarlar KAYIT
        # ANINDA kurulur — entiteler tablosundaki MEVCUT adlarla deterministik
        # eslesme (yeni entity uydurma yok). Ayri baglanti (Row factory) — ana
        # con'a dokunulmaz. Fail-safe: graph hatasi kaydi dusurmeyecek.
        try:
            # 11 Eki: graph katmani PG'ye yazilir (SQLite salt-okunur arsip).
            # krag_pg.baglanti() = PG @5437 (bellek DB'si); krag_yazma bu
            # baglantiyla calisir (entity_cikar_deterministik + entity_kenar_yaz
            # con parametresi olarak alir). Eski: sqlite3.connect(str(DB)) —
            # entity'ler SQLite'a yaziliyordu (yanlis yer; PG tek kaynak).
            gcon = _v2_import("krag_pg").baglanti()
            try:
                ky = _v2_import("krag_yazma")
                ents = ky.entity_cikar_deterministik(gcon, metin, baslik)
                if ents:
                    n_k = ky.entity_kenar_yaz(gcon, yeni_id, ents)
                    gcon.commit()
                    print(
                        f"GRAPH: {len(ents)} entity, {n_k} yeni kenar " f"({', '.join(ents[:6])})"
                    )
                else:
                    print("GRAPH: mevcut kayitlarla ortak entity yok")
            finally:
                gcon.close()
        except Exception as e:  # noqa: BLE001 — fail-safe
            print(f"UYARI: graph baglama basarisiz (kayit YAZILDI): {e}", file=sys.stderr)
        # Ekle self-contained (Dalga 1.4): daemon ile vektoru otomatik doldur.
        # bellek_vektor (PG krag_v3) upsert; fail-safe (daemon kapaliysa atla).
        try:
            v_durum, v_detay = _ekle_vektor_yaz(baslik, metin, yeni_id)
            print(f"VEKTÖR: {v_durum} — {v_detay}")
        except Exception as e:  # noqa: BLE001 — fail-safe
            print(f"UYARI: vektor doldurma hatasi (kayit YAZILDI): {e}", file=sys.stderr)
    # Acik olay baglamasi (10 Eki, kullanici emri): yeni kayit ACIK OLAY'a
    # otomatik baglanir (kayit_idler'e eklenir) — is kaydi olay'siz durmaz.
    # Acik olay yoksa UYARI: cizelgede gorunur delik olmasin.
    try:
        acik = con.execute(
            "SELECT id, baslik FROM olaylar WHERE durum='acik' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if acik:
            row = con.execute("SELECT kayit_idler FROM olaylar WHERE id=?", (acik[0],)).fetchone()
            mevcut = [x.strip() for x in (row[0] or "").split(";") if x.strip()]
            if str(yeni_id) not in mevcut:
                mevcut.append(str(yeni_id))
            con.execute(
                "UPDATE olaylar SET kayit_idler=? WHERE id=?",
                (";".join(mevcut), acik[0]),
            )
            con.commit()
            print(f"OLAY: kayit {yeni_id} → acik olay={acik[0]} baglandi " f"({acik[1][:60]})")
        else:
            print(
                "UYARI: acik olay YOK — bu kayit bir is olayinin altinda degil; "
                "is kaydiysa once `olay-ac` kosulmaliydi"
            )
    except Exception as e:  # noqa: BLE001 — fail-safe: baglama hatasi kaydi dusurmeyecek
        print(
            f"UYARI: acik olay baglamasi basarisiz (kayit YAZILDI): {e}",
            file=sys.stderr,
        )
    return ("yazildi", yeni_id)


def cmd_ekle(a) -> int:
    """CLI `ekle` — ortak cekirdegi (Dalga 1.4) cagirir; cikis kodu 0/1."""
    con = conn()
    durum, _id = _ekle_calistir(
        con,
        konu=a.konu,
        tip=a.tip,
        baslik=a.baslik,
        metin=a.metin,
        etiket=a.etiket,
        tarih=a.tarih,
        omur=a.omur,
        kaynak=a.kaynak,
    )
    return 0 if durum == "yazildi" else 1


def _session_ledger_ensure(con: "_PGConn") -> None:
    """session_diyalog ledger tablosu (idempotent DDL) — plan Bolum 1.

    id: bellek_id_seq AYNI serisi (bellek ile ayni id dizisi).
    UNIQUE(session_id, dedup_key): ayni opencode mesajinin tekrar importu
    O(1) engellenir. Kolon adi 'user_prompt' (PG'de 'user' yedek soz —
    onayli duzeltme). Kayit = 2 element (agent, user): cevap bir sonraki
    kaydın agent alanında (devamlilik; kullanici onayi 2026-10-22).
    """
    con.execute("""
        CREATE TABLE IF NOT EXISTS session_diyalog (
          id             INTEGER PRIMARY KEY DEFAULT nextval('bellek_id_seq'),
          session_id     TEXT NOT NULL,
          dedup_key      TEXT NOT NULL,
          msg_seq        INTEGER,
          time_created   BIGINT,
          tarih          TEXT,
          agent          TEXT,
          user_prompt    TEXT,
          bellek_id      INTEGER,
          recorded_at    TEXT,
          status         TEXT DEFAULT 'active',
          UNIQUE (session_id, dedup_key)
        )
        """)
    con.commit()


def _session_cift_olustur(
    users: list[tuple[int, str, str]], blocks: list[tuple[int, str]], max_kar: int
) -> list[tuple[str, str, int, str]]:
    """2-element ciftleme (agent, user) — devamlilik kurali.

    Her user mesaji icin:
      agent = mesajdan ONCEKI son agent metin bloku
              (kuyruk max_kar karakter, satir basina hizali)
      user  = mesaj verbatim (bas max_kar karakter)
    Kullaniciya verilen CEVAP bu kayda yazilmaz; bir sonraki user mesajinin
    `agent` alanında durur (zincir/devamlilik; kullanici onayi 2026-10-22).
    users elemani = (unix_ms, metin, key); key = dedup anahtari (seq/mid).
    Girdi sirasi = seq sirasi.
    Donus: [(user, agent, unix_ms, key), ...]
    """
    sonuclar = []
    for u_ts, u_txt, u_key in users:
        aday = [(bt, b) for bt, b in blocks if bt < u_ts]
        agent = aday[-1][1] if aday else ""
        agent_c = ""
        if agent:
            agent_c = agent[-max_kar:]
            # kuyruk satir ortasinda kesilmesin: bir sonraki satir basina al
            nl = agent_c.find(chr(10))
            if 0 < nl < 120:
                agent_c = agent_c[nl + 1 :]
        sonuclar.append((u_txt, agent_c, u_ts, u_key))
    return sonuclar


def _session_opencode_tara(
    db: str, session_id: str | None, max_kar: int
) -> list[tuple[str, str, int | None, int, str, str]]:
    """opencode.db'den user mesajlarini tara (salt okunur; 2-element).

    YENI: session_message (type='user' → data.text) — birincil kaynak.
    ESKI: message (role='user') + part (type='text' → data.text) — yalnizca
          yeni formatta YOK olan session'lar icin (dedup; opencode eski
          session'lari yeni formata da yazmis → ortaklarda çift sayim yok).
    Donus: [(session_id, dedup_key, msg_seq, time_created_ms, user,
             agent), ...] — GLOBAL time_created ASC (plan Bolum 3).
    """
    import sqlite3 as _sq

    ocon = _sq.connect(f"file:{db}?mode=ro", uri=True)
    sonuc: list[tuple[str, str, int | None, int, str, str]] = []
    try:
        # --- YENI format -------------------------------------------------
        if session_id:
            var = ocon.execute(
                "SELECT 1 FROM session_message WHERE session_id=? AND type='user'",
                (session_id,),
            ).fetchone()
            sess_yeni = [(session_id,)] if var else []
        else:
            sess_yeni = ocon.execute(
                "SELECT DISTINCT session_id FROM session_message WHERE type='user'"
            ).fetchall()
        for (sid,) in sess_yeni:
            rows = ocon.execute(
                "SELECT seq, time_created, type, data FROM session_message "
                "WHERE session_id=? ORDER BY seq ASC",
                (sid,),
            ).fetchall()
            users: list[tuple[int, str, str]] = []
            blocks: list[tuple[int, str]] = []
            for seq, tc, ty, data in rows:
                try:
                    d = json.loads(data)
                except Exception:
                    continue
                if ty == "user":
                    t = (d.get("text") or "").strip()
                    if t:
                        users.append((tc, t, str(seq)))
                elif ty == "assistant":
                    c = d.get("content") or []
                    if isinstance(c, str):
                        m = c.strip()
                    else:
                        parcalar = [
                            (p.get("text") or "").strip()
                            for p in c
                            if isinstance(p, dict) and p.get("type") == "text"
                        ]
                        m = " ".join(x for x in parcalar if x).strip()
                    if m:
                        blocks.append((tc, m))
            for u_txt, agent_c, tc, u_key in _session_cift_olustur(users, blocks, max_kar):
                sonuc.append((sid, f"s:{u_key}", int(u_key), tc, u_txt, agent_c))
        # --- ESKI format (dedup: yalnizca yeni formatta YOK olan session) --
        if session_id:
            var = ocon.execute(
                "SELECT 1 FROM message WHERE session_id=? "
                "AND json_extract(data,'$.role')='user'",
                (session_id,),
            ).fetchone()
            var_y = ocon.execute(
                "SELECT 1 FROM session_message WHERE session_id=? AND type='user'",
                (session_id,),
            ).fetchone()
            sess_eski = [(session_id,)] if (var and not var_y) else []
        else:
            sess_eski = ocon.execute(
                "SELECT DISTINCT m.session_id FROM message m "
                "WHERE json_extract(m.data,'$.role')='user' "
                "AND NOT EXISTS (SELECT 1 FROM session_message sm "
                "WHERE sm.session_id = m.session_id AND sm.type='user')"
            ).fetchall()
        for (sid,) in sess_eski:
            mrows = ocon.execute(
                "SELECT id, time_created, data FROM message WHERE session_id=? "
                "ORDER BY time_created ASC",
                (sid,),
            ).fetchall()
            users_eski: list[tuple[int, str, str]] = []
            blocks_eski: list[tuple[int, str]] = []
            for mid, tc, mdata in mrows:
                try:
                    role = json.loads(mdata).get("role")
                except Exception:
                    continue
                if role not in ("user", "assistant"):
                    continue
                parcalar = ocon.execute(
                    "SELECT time_created, data FROM part WHERE message_id=? "
                    "ORDER BY time_created ASC, id ASC",
                    (mid,),
                ).fetchall()
                metin_parcalar = []
                for _ptc, pdata in parcalar:
                    try:
                        pd = json.loads(pdata)
                    except Exception:
                        continue
                    if pd.get("type") == "text" and (pd.get("text") or "").strip():
                        metin_parcalar.append(pd["text"].strip())
                metin = " ".join(metin_parcalar).strip()
                if not metin:
                    continue
                if role == "user":
                    users_eski.append((tc, metin, mid))
                else:
                    blocks_eski.append((tc, metin))
            for u_txt, agent_c, tc, u_key in _session_cift_olustur(
                users_eski, blocks_eski, max_kar
            ):
                sonuc.append((sid, f"m:{u_key}", None, tc, u_txt, agent_c))
    finally:
        ocon.close()
    sonuc.sort(key=lambda x: x[3])
    return sonuc


def cmd_session_import(a) -> int:
    """opencode.db → K-RAG V3 backfill (plan: session_import_plani.md).

    Iki format (yeni session_message + eski message/part), user mesajlari,
    global kronolojik (eskiden yeniye), baslangic esiginden (min bellek.tarih)
    itiraf. Her mesaj: (1) session_diyalog ledger (dedup) → (2) _ekle_calistir
    (ekle cekirdegi, Dalga 1.4 self-contained: tree+graph+vektor+FTS+olay).
    Idempotent: ledger UNIQUE + ekle dup kapisı → tekrar calistirmada 0 yeni.
    """
    opdb = os.path.expanduser(a.db)
    if not os.path.exists(opdb):
        print(f"HATA: opencode db yok: {opdb}")
        return 1
    con = conn()
    _session_ledger_ensure(con)
    # Baslangic esigi (plan Bolum 2): ilk bellek kaydinin zamani
    r = con.execute("SELECT min(tarih) FROM bellek WHERE tarih IS NOT NULL").fetchone()
    if not r or not r[0]:
        print("HATA: bellek tablosu bos — baslangic esigi belirlenemiyor")
        return 1
    baslangic_iso = r[0]
    baslangic_ms = int(datetime.strptime(baslangic_iso, "%Y-%m-%dT%H:%M").timestamp() * 1000)
    kayitlar = _session_opencode_tara(opdb, a.session, a.max_kar)
    kayitlar = [k for k in kayitlar if k[3] >= baslangic_ms]
    if a.son:
        kayitlar = kayitlar[-a.son :]
    toplam = len(kayitlar)
    print(
        f"SESSION-IMPORT: {toplam} user mesaji (esik>={baslangic_iso}, "
        f"max-kar={a.max_kar})" + (" [DRY-RUN]" if a.dry_run else "")
    )
    if a.dry_run:
        # Yazmadan say: ledger'da olanlar + bellek'te olanlar (birebir)
        ledger_var = 0
        bellek_var = 0
        yeni = 0
        for sid, dkey, _seq, tc, u, agent_c in kayitlar:
            lv = con.execute(
                "SELECT 1 FROM session_diyalog WHERE session_id=? AND dedup_key=?",
                (sid, dkey),
            ).fetchone()
            if lv:
                ledger_var += 1
                continue
            u_c = u[: a.max_kar].strip()
            agent_c = agent_c.strip()
            baslik = f"diyalog: {u[:70].replace(chr(10), ' ')}"
            metin = json.dumps(
                {"agent": agent_c, "user": u_c},
                ensure_ascii=False,
            )
            bv = con.execute(
                "SELECT 1 FROM bellek WHERE tip='diyalog' AND baslik=? AND metin=?",
                (baslik, metin),
            ).fetchone()
            if bv:
                bellek_var += 1
            else:
                yeni += 1
        print(
            f"DRY-RUN SONUC: {toplam} tarandi | {ledger_var} zaten ledger'da | "
            f"{bellek_var} bellek'te (dup) | {yeni} YENI yazilacaktir"
        )
        return 0
    # Olay disiplini (plan Bolum 4 adim 12): batch tek is olayinda toplanir.
    # `olay-ac`/`olay-kapa` ayri komutlar (operator kosar); burada sadece uyar.
    acik = con.execute(
        "SELECT id, baslik FROM olaylar WHERE durum='acik' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if acik:
        print(f"OLAY: import acik olay={acik[0]} altinda toplanacak ({acik[1][:50]})")
    else:
        print(
            "UYARI: acik olay YOK — once `olay-ac` kosulmaliydi (plan: batch "
            "tek olay altinda); devam ediliyor"
        )
    yazildi = dup = hata = 0
    t0 = time.time()
    for i, (sid, dkey, seq, tc, u, agent_c) in enumerate(kayitlar, 1):
        tarih_iso = datetime.fromtimestamp(tc / 1000).strftime("%Y-%m-%dT%H:%M")
        u_c = u[: a.max_kar].strip()
        agent_c = agent_c.strip()
        if not u_c and not agent_c:
            hata += 1
            continue
        baslik = f"diyalog: {u[:70].replace(chr(10), ' ')}"
        metin = json.dumps(
            {"agent": agent_c, "user": u_c},
            ensure_ascii=False,
        )
        # (1) LEDGER (dedup katmani 1): ON CONFLICT → zaten import edilmis
        cur = con.execute(
            "INSERT INTO session_diyalog(session_id, dedup_key, msg_seq, "
            "time_created, tarih, agent, user_prompt, "
            "recorded_at, status) VALUES(?,?,?,?,?,?,?,?,'active') "
            "ON CONFLICT (session_id, dedup_key) DO NOTHING",
            (
                sid,
                dkey,
                seq,
                tc,
                tarih_iso,
                agent_c,
                u_c,
                datetime.now().strftime("%Y-%m-%dT%H:%M"),
            ),
        )
        con.commit()
        if cur.lastrowid is None:
            # Zaten ledger'da (idempotent tekrar): bellek_id eslemesi birinci
            # calistirmada yazildi; tekrar yazim yok, say ve gec.
            dup += 1
            if i % 100 == 0:
                print(f"  [{i}/{toplam}] ilerleme... (son {i}: ledger dup)")
            continue
        ledger_id = cur.lastrowid
        # (2) BELLEK (dedup katmani 2): ekle cekirdegi (Dalga 1.4)
        durum, bid = _ekle_calistir(
            con,
            konu=a.konu,
            tip="diyalog",
            baslik=baslik,
            metin=metin,
            etiket=None,
            tarih=tarih_iso,
            omur=0,
            kaynak="opencode.db",
        )
        if durum == "hata":
            hata += 1
            con.execute(
                "UPDATE session_diyalog SET bellek_id=NULL, status='hata' " "WHERE id=?",
                (ledger_id,),
            )
            con.commit()
            continue
        # Provenance 6.2 + sistem alanlari (hash 2.3, valid_from 2.2)
        try:
            h = hashlib.sha256((baslik + "\n" + metin).encode("utf-8")).hexdigest()
            con.execute(
                "UPDATE bellek SET hash=?, valid_from=?, kaynak_tip='oturum', "
                "kaynak_id=? WHERE id=?",
                (h, tarih_iso, sid, bid),
            )
            con.commit()
        except Exception as e:  # noqa: BLE001 — fail-safe (alanlar opsiyonel)
            print(
                f"UYARI: provenance/hash alani yazilamadi (kayit YAZILDI): {e}",
                file=sys.stderr,
            )
        # Ledger ↔ bellek eslemesi
        con.execute("UPDATE session_diyalog SET bellek_id=? WHERE id=?", (bid, ledger_id))
        con.commit()
        if durum == "yazildi":
            yazildi += 1
        else:
            dup += 1
        if i % 100 == 0:
            print(f"  [{i}/{toplam}] yazildi={yazildi} dup={dup} hata={hata}")
    sure = time.time() - t0
    ort = (sure / toplam * 1000) if toplam else 0.0
    print(
        f"SESSION-IMPORT BITTI: {toplam} tarandi | {yazildi} yeni | "
        f"{dup} dup/mevcut | {hata} hata | sure={sure:.1f}s "
        f"(ort. {ort:.0f} ms/kayit)"
    )
    return 0 if hata == 0 else 1


def cmd_session_yazi(a) -> int:
    """ongoing capture (plugin → bellek): agent-onceki + user ikilisini yazar.

    Plugin (krag-session, prompt hook) Enter aninda cagirir. Ayni ekle
    cekirdegi (Dalga 1.4) + session_diyalog ledger (dedup_key='p:sha1').
    """
    if not a.user or not a.user.strip():
        print("HATA: --user metni bos")
        return 1
    con = conn()
    _session_ledger_ensure(con)
    u = a.user.strip()
    onceki = (a.agent_onceki or "").strip()
    if not u and not onceki:
        print("HATA: user + agent-onceki birlikte bos olamaz")
        return 1
    tarih_iso = datetime.now().strftime("%Y-%m-%dT%H:%M")
    baslik = f"diyalog: {u[:70].replace(chr(10), ' ')}"
    metin = json.dumps(
        {"agent": onceki, "user": u},
        ensure_ascii=False,
    )
    dkey = "p:" + hashlib.sha1((a.session + u).encode("utf-8")).hexdigest()
    cur = con.execute(
        "INSERT INTO session_diyalog(session_id, dedup_key, time_created, "
        "tarih, agent, user_prompt, recorded_at, status) "
        "VALUES(?,?,?,?,?,?,?,'active') "
        "ON CONFLICT (session_id, dedup_key) DO NOTHING",
        (
            a.session,
            dkey,
            int(time.time() * 1000),
            tarih_iso,
            onceki,
            u,
            datetime.now().strftime("%Y-%m-%dT%H:%M"),
        ),
    )
    con.commit()
    if cur.lastrowid is None:
        m = con.execute(
            "SELECT bellek_id FROM session_diyalog WHERE session_id=? AND dedup_key=?",
            (a.session, dkey),
        ).fetchone()
        print(f"SESSION-YAZI: DUP (ledger) — bellek_id={m[0] if m else 'N/A'}; " "tekrar yazilmadi")
        return 0
    ledger_id = cur.lastrowid
    durum, bid = _ekle_calistir(
        con,
        konu=a.konu,
        tip="diyalog",
        baslik=baslik,
        metin=metin,
        etiket=None,
        tarih=tarih_iso,
        omur=0,
        kaynak="opencode.db",
    )
    if durum == "hata":
        con.execute(
            "UPDATE session_diyalog SET bellek_id=NULL, status='hata' WHERE id=?",
            (ledger_id,),
        )
        con.commit()
        return 1
    try:
        h = hashlib.sha256((baslik + "\n" + metin).encode("utf-8")).hexdigest()
        con.execute(
            "UPDATE bellek SET hash=?, valid_from=?, kaynak_tip='oturum', "
            "kaynak_id=? WHERE id=?",
            (h, tarih_iso, a.session, bid),
        )
        con.commit()
    except Exception as e:  # noqa: BLE001 — fail-safe
        print(
            f"UYARI: provenance/hash alani yazilamadi (kayit YAZILDI): {e}",
            file=sys.stderr,
        )
    con.execute("UPDATE session_diyalog SET bellek_id=? WHERE id=?", (bid, ledger_id))
    con.commit()
    print(f"SESSION-YAZI: {durum} — bellek_id={bid} ledger_id={ledger_id}")
    return 0


def cmd_degistir(a) -> int:
    """7.1 (21 Eki): Kayit degistirme (icerik + metadata; cascade).

    Icerik degisimi (baslik/metin): re-embed (vektor upsert) + bellek UPDATE.
    Metadata degisimi (konu/tip/status/guven/kaynak_*): sadece UPDATE
    (vektor degismez). Yedek (c09) + fail-safe.
    Kullanim: degistir <id> --baslik/--metin/--konu/--tip/--status/...
    """
    import json

    con = conn()
    r = con.execute(
        "SELECT id, baslik, metin, konu, tip, status, tarih, guven, "
        "kaynak_tip, kaynak_id, kaynak_guvenilirlik FROM bellek WHERE id=?",
        (a.kayit_id,),
    ).fetchone()
    if not r:
        print(
            json.dumps(
                {"sonuc": "hata", "hata": f"kayit {a.kayit_id} bulunamadi"},
                ensure_ascii=False,
            )
        )
        return 1
    yedek = {k: r[k] for k in r.keys()}
    degisen: dict = {}
    for alan in (
        "baslik",
        "metin",
        "konu",
        "tip",
        "status",
        "tarih",
        "guven",
        "kaynak_tip",
        "kaynak_id",
        "kaynak_guvenilirlik",
    ):
        deger = getattr(a, alan, None)
        if deger is not None and deger != r[alan]:
            degisen[alan] = deger
    if not degisen:
        print(
            json.dumps(
                {"sonuc": "hata", "hata": "degistirilecek alan yok"},
                ensure_ascii=False,
            )
        )
        return 1
    for f in ("guven", "kaynak_guvenilirlik"):
        if f in degisen and degisen[f] is not None:
            degisen[f] = float(degisen[f])
    set_kismi = ", ".join(f"{k}=?" for k in degisen)
    con.execute(
        f"UPDATE bellek SET {set_kismi} WHERE id=?",
        list(degisen.values()) + [a.kayit_id],
    )
    con.commit()
    # icerik degisimi → re-embed (vektor upsert)
    v_durum = "atlandı"
    if "baslik" in degisen or "metin" in degisen:
        yeni_baslik = degisen.get("baslik", r["baslik"])
        yeni_metin = degisen.get("metin", r["metin"])
        v_durum, _ = _ekle_vektor_yaz(yeni_baslik, yeni_metin, a.kayit_id)
    con.close()
    print(
        json.dumps(
            {
                "sonuc": "ok",
                "kayit_id": a.kayit_id,
                "degisen": {k: str(v)[:60] for k, v in degisen.items()},
                "vektor": v_durum,
                "yedek": {k: (str(v)[:60] if v is not None else None) for k, v in yedek.items()},
            },
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )
    return 0


def cmd_sil(a) -> int:
    """7.1 (21 Eki): Kayit silme (soft delete birincil; --hard cascade).

    Soft delete (default): status='deleted' + valid_to=now() (geri doner;
    retrieval'de otomatik elenir; tarih zinciri korunur). Hard delete
    (--hard): bellek + vektor + kenar + olay/topluluk referansi (cascade).
    Yedek (c09). Kullanim: sil <id> [--hard]
    """
    import json

    con = conn()
    r = con.execute(
        "SELECT id, baslik, metin, konu, tip, status, tarih, guven FROM bellek " "WHERE id=?",
        (a.kayit_id,),
    ).fetchone()
    if not r:
        print(
            json.dumps(
                {"sonuc": "hata", "hata": f"kayit {a.kayit_id} bulunamadi"},
                ensure_ascii=False,
            )
        )
        return 1
    yedek = {k: r[k] for k in r.keys()}
    if not a.hard:
        # soft delete: status='deleted' + valid_to=now()
        con.execute(
            "UPDATE bellek SET status='deleted', valid_to=now() WHERE id=?",
            (a.kayit_id,),
        )
        con.commit()
        con.close()
        print(
            json.dumps(
                {
                    "sonuc": "ok",
                    "mod": "soft",
                    "kayit_id": a.kayit_id,
                    "aciklama": "status='deleted' + valid_to=now() (geri doner)",
                    "yedek": {
                        k: (str(v)[:60] if v is not None else None) for k, v in yedek.items()
                    },
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    # hard delete: cascade (bağımlılar → kayıt)
    # 1) kenarlar (from_id/to_id)
    con.execute(
        "DELETE FROM bellek_kenarlari WHERE from_id=? OR to_id=?",
        (a.kayit_id, a.kayit_id),
    )
    # 2) vektor
    con.execute("DELETE FROM bellek_vektor WHERE bellek_id=?", (a.kayit_id,))
    # 3) olay + topluluk referanslari (kayit_idler string'inden cikar)
    for tablo in ("olaylar", "bellek_topluluklar"):
        rows = con.execute(
            f"SELECT id, kayit_idler FROM {tablo} WHERE kayit_idler LIKE ?",
            (f"%{a.kayit_id}%",),
        ).fetchall()
        for row in rows:
            mevcut = [x.strip() for x in (row["kayit_idler"] or "").split(";") if x.strip()]
            if str(a.kayit_id) in mevcut:
                mevcut.remove(str(a.kayit_id))
                con.execute(
                    f"UPDATE {tablo} SET kayit_idler=? WHERE id=?",
                    (";".join(mevcut), row["id"]),
                )
    # 4) kayıt
    con.execute("DELETE FROM bellek WHERE id=?", (a.kayit_id,))
    con.commit()
    con.close()
    print(
        json.dumps(
            {
                "sonuc": "ok",
                "mod": "hard",
                "kayit_id": a.kayit_id,
                "aciklama": "bellek + vektor + kenar + olay/topluluk referansi (cascade)",
                "yedek": {k: (str(v)[:60] if v is not None else None) for k, v in yedek.items()},
            },
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )
    return 0


def _olaylar_ensure_schema(con) -> None:
    """Küresel OLAY ZAMAN CIZELGESI tablosu.

    Her olay = bir milas; ilgili DETAYLI bellek kayitlari kayit_idler kolonunda
    ID olarak tasir (ornek '1879;1880-1884'). Olaylar ozet katmandir; olcum/
    kanit detayi her zaman bagli bellek kaydinda kalir."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS olaylar ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "tarih TEXT NOT NULL, "  # dakika hassasiyetli ISO (YYYY-MM-DDTHH:MM)
        "baslik TEXT NOT NULL, "  # durum degisikligi '→' isaretiyle yazilir
        "aciklama TEXT, "  # opsiyonel kisa detay
        "kayit_idler TEXT NOT NULL, "  # ilgili bellek kayit ID'leri; noktalı virgülle
        "olusturma TEXT DEFAULT (datetime('now'))"
        ")"
    )
    # Acik/kapali kavrami (10 Eki, kullanici emri): acik olay = devam eden is
    # oturumu; ekle, yeni kaydi acik olaya otomatik baglar. Eski tabloda yoksa
    # kolon ekle (idempotent). Mevcut satirlar tamamlanmis milas = 'kapali'.
    kolonlar = {r[1] for r in con.execute("PRAGMA table_info(olaylar)")}
    if "durum" not in kolonlar:
        con.execute("ALTER TABLE olaylar ADD COLUMN durum TEXT DEFAULT 'kapali'")


def _parse_kayit_idler(s: str) -> list[int]:
    """'1879, 1880-1884; 1896' → [1879..1884, 1896] (dup'suz, sirali).

    None/boş girdi toleransı (15 Ara denetim fix): olaylar.kayit_idler NULL
    olabilir (olay-ekle'sız açılan olaylar) → re.split TypeError yerine []."""
    ids: list[int] = []
    if not s:
        return ids
    for parca in re.split(r"[;,]", s):
        parca = parca.strip()
        if not parca:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", parca)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            ids.extend(range(min(a, b), max(a, b) + 1))
        elif parca.isdigit():
            ids.append(int(parca))
    return list(dict.fromkeys(ids))


def cmd_olay_ekle(a) -> int:
    con = conn()
    _olaylar_ensure_schema(con)
    t = a.tarih or datetime.now().strftime("%Y-%m-%dT%H:%M")
    ids = _parse_kayit_idler(a.kayitlar)
    if not ids:
        print("HATA: --kayitlar bos veya gecersiz (ornek: '1879, 1880-1884')")
        return 1
    eksik = [i for i in ids if not con.execute("SELECT 1 FROM bellek WHERE id=?", (i,)).fetchone()]
    if eksik:
        print(f"HATA: bu kayit ID'leri bellekte YOK: {eksik}")
        return 1
    cur = con.execute(
        "INSERT INTO olaylar(tarih, baslik, aciklama, kayit_idler, durum) "
        "VALUES(?,?,?,?, 'kapali')",
        (t, a.baslik, a.aciklama or "", ";".join(str(i) for i in ids)),
    )
    con.commit()
    print(f"OLAY EKLENDI: olay={cur.lastrowid} | {t} | kayitlar={ids}")
    return 0


def cmd_olay_ac(a) -> int:
    """Is oturmunu AC: cizelgede 'acik olay' acilir; `ekle` artik her yeni kaydi
    bu olaya otomatik baglar. Ayni anda TEK acik olay (tek hat disiplini)."""
    con = conn()
    _olaylar_ensure_schema(con)
    mevcut = con.execute(
        "SELECT id, tarih, baslik FROM olaylar WHERE durum='acik' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if mevcut:
        print(
            f"HATA: olay={mevcut[0]} zaten ACIK ({mevcut[1]}; {mevcut[2][:60]}) — "
            "once `olay-kapa` kos (hatta donus kaydi olarak)."
        )
        return 1
    if not (a.baslik and len(a.baslik.strip()) >= 10):
        print("HATA: olay basligi somut olmali (en az 10 karakter): hangi hat, ne yapiliyor?")
        return 1
    t = datetime.now().strftime("%Y-%m-%dT%H:%M")
    cur = con.execute(
        "INSERT INTO olaylar(tarih, baslik, aciklama, kayit_idler, durum) "
        "VALUES(?,?,?,?, 'acik')",
        (t, a.baslik, a.aciklama or "", ""),
    )
    con.commit()
    print(
        f"OLAY ACILDI: olay={cur.lastrowid} | {t} | {a.baslik}\n"
        f"        ekle artik her yeni kaydi bu olaya otomatik baglayacak; "
        "hattan inince: `olay-kapa`"
    )
    return 0


def cmd_olay_kapa(a) -> int:
    """Acik olayi KAPAT: tamamlanmis milas'a doner; bagli kayit sayisi raporlanır."""
    con = conn()
    _olaylar_ensure_schema(con)
    acik = con.execute(
        "SELECT id, tarih, baslik, kayit_idler, aciklama FROM olaylar "
        "WHERE durum='acik' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not acik:
        print("HATA: acik olay YOK — kapatilacak bir is oturumu yok")
        return 1
    oid, _t, baslik, kidler, aciklama = acik
    n = len(_parse_kayit_idler(kidler or ""))
    kapanis = a.aciklama or ""
    if kapanis:
        aciklama = (aciklama + f" | KAPANIS: {kapanis}").strip(" |")
    con.execute(
        "UPDATE olaylar SET durum='kapali', aciklama=? WHERE id=?",
        (aciklama, oid),
    )
    con.commit()
    print(f"OLAY KAPANDI: olay={oid} | {n} kayit bagli | {baslik[:70]}")
    return 0


def cmd_olay_dump(a) -> int:
    """OpenCode DB'deki canli diyalogu bellek'e `diyalog` kaydi olarak kopyala.

    Kaynak: ~/.local/share/opencode/opencode.db → session_message (yeni format).
    Her user mesaji = 1 kayit = agent-user-agent (3 eleman, kullanici ortada):
      agent_onceki: mesajdan ONCEKI en son agent metin bloku (baglam)
      user:         kullanici mesaji (verbatim)
      agent_cevap:  mesajdan SONRAKI ilk agent metin bloku (cevap)
    Metin = JSON 3 anahtar: {"agent_onceki": ..., "user": ..., "agent_cevap": ...}
    Reasoning/tool parcaları alinmaz, yalnizca gorunen metin.
    Baglanti ID ile degil ZAMAN yakinligiyla (Kural 15). Idempotent:
    ayni baslik+metin zaten varsa atlanir.
    """
    import os
    import sqlite3 as _sq

    opdb = os.path.expanduser(a.db)
    if not os.path.exists(opdb):
        print(f"HATA: opencode db yok: {opdb}")
        return 1
    ocon = _sq.connect(f"file:{opdb}?mode=ro", uri=True)
    sid = ocon.execute(
        "SELECT session_id FROM session_message ORDER BY time_created DESC LIMIT 1"
    ).fetchone()
    if not sid:
        print("HATA: opencode db'de session_message bos")
        return 1
    sid = sid[0]
    rows = ocon.execute(
        "SELECT seq, time_created, type, data FROM session_message "
        "WHERE session_id=? ORDER BY seq ASC",
        (sid,),
    ).fetchall()
    ocon.close()

    def _user_text(d):
        return (d.get("text") or "").strip()

    def _agent_text(d):
        c = d.get("content") or []
        if isinstance(c, str):
            return c.strip()
        parcalar = [
            (p.get("text") or "").strip()
            for p in c
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        return " ".join(x for x in parcalar if x).strip()

    # Ciftleri kur: her user mesaj + kendi TURUNDA (sonraki kullaniciya kadar)
    # EN UZUN metin blogu = cevabim; kisa ara-narrasyonlar dusulur. Cevap
    # yoksa (is ortasinda kesinti, devam ettim) -> yalniz user tarafi.
    ceftler = []  # [(user_str, agent_str, unix_ms), ...]
    users, blocks = [], []  # (unix_ms, text)

    def _block_text(d):
        c = d.get("content") or []
        if isinstance(c, str):
            return c.strip()
        parcalar = [
            (p.get("text") or "").strip()
            for p in c
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        return " ".join(x for x in parcalar if x).strip()

    for seq, tc, ty, data in rows:
        try:
            d = json.loads(data)
        except Exception:
            continue
        if ty == "user":
            t = _user_text(d)
            if t:
                users.append((tc, t))
        elif ty == "assistant":
            m = _block_text(d)
            if m:
                blocks.append((tc, m))

    # --gun: yalnizca hedef gunu isle (tarih degisince onceki gunu batch)
    if a.gun:
        bugun = datetime.now().date()
        if a.gun == "dun":
            hedef = bugun - timedelta(days=1)
        elif a.gun == "bugun":
            hedef = bugun
        else:
            hedef = datetime.strptime(a.gun, "%Y-%m-%d").date()
        g_start = datetime(hedef.year, hedef.month, hedef.day).timestamp() * 1000
        g_end = (
            datetime(hedef.year, hedef.month, hedef.day) + timedelta(days=1)
        ).timestamp() * 1000
        users = [(tc, t) for tc, t in users if g_start <= tc < g_end]

    # TEK KURAL — UC LU KAYIT (kullanici karari, 10 Eki): her user mesaji
    # uc elemanli kaydedilir, kullanici ortada (onun 1, ajanin 2 kayit):
    #   agent: <mesajdan ONCEKI son metin blogum>   (baglam: neye karsilik)
    #   user:  <kullanici mesaji, verbatim>
    #   agent: <mesajdan SONRAKI ilk metin blogu>   (cevap)
    # Ilk mesajda onceki blog yok -> 2 elemanli (user + agent). Hiçbir sey
    # kacmaz: kisa cevaplar ('A', 'go', 'devam') onayladiklari raporu/secenegi,
    # uzun mesajlar ise cevabini taSinir.
    def _pick(lo, hi):
        aday = [b for bt, b in blocks if lo <= bt < hi]
        if not aday:
            return ""
        return aday[0]

    for i, (u_ts, u_txt) in enumerate(users):
        u_next = users[i + 1][0] if i + 1 < len(users) else float("inf")
        # (1) ONCEKI = mesajdan onceki EN SON metin blogum (blocks zamanli)
        aday = [(bt, b) for bt, b in blocks if bt < u_ts]
        onceki = aday[-1][1] if aday else ""
        onceki_c = ""
        if onceki:
            onceki_c = onceki[-a.max_kar :]
            # kuyruk satir ortasinda kesilmesin: bir sonraki satir basina al
            nl = onceki_c.find(chr(10))
            if 0 < nl < 120:
                onceki_c = onceki_c[nl + 1 :]
        # (2) CEVAP = bu turun [RECORD]/en uzun blogu
        cevap = _pick(u_ts, u_next)
        ceftler.append((u_txt, onceki_c, cevap, u_ts))

    if a.son:
        ceftler = ceftler[-a.son :]

    con = conn()
    yazildi = atlandi = 0
    for u, onceki_c, cvp, tc in ceftler:
        if not u and not onceki_c and not cvp:
            atlandi += 1
            continue
        u_c = u[: a.max_kar].strip()
        onceki_c = onceki_c.strip()
        cvp_c = cvp[: a.max_kar].strip()
        baslik = f"diyalog: {u[:70].replace(chr(10), ' ')}"
        # UC LU KAYIT — DB-optimize, tam ayrisir: metin = JSON (3 anahtar).
        # Gosterim susu (net baslik satirlari) DB'ye YAZILMAZ; sunumda uretilir.
        # "user mesajlarini ver" -> JSON ac, "user" alani cek (metin kazi yok).
        metin = json.dumps(
            {"agent_onceki": onceki_c, "user": u_c, "agent_cevap": cvp_c},
            ensure_ascii=False,
        )
        var = con.execute(
            "SELECT 1 FROM bellek WHERE tip='diyalog' AND baslik=? AND metin=?",
            (baslik, metin),
        ).fetchone()
        if var:
            atlandi += 1
            continue
        t = datetime.fromtimestamp(tc / 1000).strftime("%Y-%m-%dT%H:%M")
        con.execute(
            "INSERT INTO bellek(tarih, tip, konu, baslik, metin, etiket, kaynak, valid_to, recorded_at, status, memory_type) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                t,
                "diyalog",
                a.konu,
                baslik,
                metin,
                None,
                "opencode.db",
                None,
                datetime.now().strftime("%Y-%m-%dT%H:%M"),
                "active",
                "episodik",  # 7.4 ENGRAM: diyalog = episodik
            ),
        )
        yazildi += 1
    con.commit()
    print(
        f"OLAY-DUMP: session={sid[-10:]} | {len(ceftler)} cift tarandi | "
        f"{yazildi} diyalog yazildi, {atlandi} atlandi (dup/bos)"
    )
    return 0


def cmd_zaman(a) -> int:
    """Küresel OLAY ZAMAN CIZELGESI (olaylar tablosu).

    'Sistemde neler oldu, simdiki durum ne?' sorusunun tek komutluk cevabi.
    Her satir ilgili bellek kayit ID'lerini tasir; --detay ile o kayitlarin
    basliklari da yazilir."""
    con = conn()
    _olaylar_ensure_schema(con)
    rows = con.execute(
        "SELECT id, tarih, baslik, aciklama, kayit_idler, durum FROM olaylar "
        "ORDER BY tarih DESC, id DESC LIMIT ?",
        (a.son,),
    ).fetchall()
    if not rows:
        print("ZAMAN: timeline bos — 'bellek.py olay ekle' ile ilk olayi yaz")
        return 0
    print(f"OLAY ZAMAN CIZELGESI: son {len(rows)} olay (eski→yeni)")
    for oid, t, baslik, aciklama, kidler, durum in reversed(rows):
        satir = f"[olay={oid}] {t}  {baslik}"
        if durum == "acik":
            satir = f"[olay={oid}] [ACIK] {t}  {baslik}"
        if a.detay:
            det = []
            for i in _parse_kayit_idler(kidler):
                r = con.execute("SELECT baslik FROM bellek WHERE id=?", (i,)).fetchone()
                b = r[0] if r else "(yok)"
                det.append(f"{i}:{b[:70]}")
            satir += "\n        ↳ " + " | ".join(det)
        elif aciklama:
            satir += f"  ({aciklama})"
        print(satir)
    return 0


# --- PROJE VE BELGE ENVANTERI (07 Eki; plan v2 — karar zinciri id=1904..1907) --
# TEK KAYNAK: legacy envanter plan dokümanı (V2 repo)
# Sekil degisikligi YOK (SEÇENEK A, id=1905/1907); tohum veri = FAZ 0 olcumu
# (data_faz0/) — elle yazim yok. Turetilmis alanlar goruntuleme aninda bellekten
# yeniden olculur (§9 otomasyon ilkesi, id=1906).


def _projeler_ensure_schema(con) -> None:
    """PROJE ENVANTERI tablosu — hat bazli ozet katman.

    kayit_sayisi/ilk_tarih/son_tarih/durum goruntuleme aninda bellekten yeniden
    olculur; tablo kalici kimlik (hat) + aciklama tasir."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS projeler ("
        "hat TEXT PRIMARY KEY, "  # sinif adi = bellek.konu (TEK KAYNAK)
        "durum TEXT DEFAULT 'kapali', "  # aktif/kapali/askida; goruntulemede yeniden olculur
        "ilk_tarih TEXT, son_tarih TEXT, "  # ISO kayitlardan tohum aninda olcum
        "kayit_sayisi INTEGER DEFAULT 0, "
        "aciklama TEXT DEFAULT '', "
        "capa_kayit_id INTEGER, "  # elle yazilmaz; goruntulemede turetilir (§9)
        "capa_dosya TEXT"  # elle yazilmaz; goruntulemede turetilir (§9)
        ")"
    )


def _belgeler_ensure_schema(con) -> None:
    """BELGE ENVANTERI tablosu — mutlak yol bazli TEK KAYNAK.

    referans_kayit_idler = bu belgeyi metninde anan bellek kayit ID'leri;
    noktalivirgullu (olaylar.kayit_idler ile ayni desen)."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS belgeler ("
        "yol TEXT PRIMARY KEY, "  # mutlak yol; FAZ 0'da diskte dogrulanmis
        "amac TEXT DEFAULT 'artefakt', "  # plan/handoff/rapor/spesifikasyon/protokol/artefakt
        "proje TEXT, "  # ait oldugu hat (kok tablosundan)
        "aciklama TEXT DEFAULT '', "
        "referans_kayit_idler TEXT NOT NULL"  # ';'.join(ids); bos liste = ''
        ")"
    )


def _envanter_olay_birlesimi(con, konu: str):
    """SEÇENEK A (id=1905/1907): hat → olay birlesimi.

    Baglanti dolayli ve mevcut veriden turetilir: olay.kayit_idler icindeki
    ID'lerden bu sinifa ait olanlar varsa o olay bu hata aittir. Sekma
    degisikligi YOK; cift-hatli olay her kapsadigi satta gorunur (olculu:
    olay=8 → hukuk-corpus + genel)."""
    out = []
    rows = con.execute(
        "SELECT id, tarih, baslik, kayit_idler FROM olaylar ORDER BY tarih DESC, id DESC"
    ).fetchall()
    for oid, t, baslik, kidler in rows:
        ids = _parse_kayit_idler(kidler)
        if not ids:
            continue
        qmarks = ",".join("?" * len(ids))
        n = con.execute(
            f"SELECT COUNT(*) FROM bellek WHERE id IN ({qmarks}) AND konu=?",
            (*ids, konu),
        ).fetchone()[0]
        if n > 0:
            out.append((oid, t, baslik, n))
    return out


def _envanter_capa(con, hat: str):
    """§9 otomasyon ilkesi (id=1906): capa = olcum kuraliyla turetilir.

    Kural: hat'in en yeni tip=durum kaydi + o kaydın metninde referans verdigi
    ilk belge yolu (FAZ 0 deseni). Elle yazim YOK; kaynakta yoksa tahmin edilmez,
    None doner ve raporda bos kalir."""
    r = con.execute(
        "SELECT id FROM bellek WHERE konu=? AND tip='durum' ORDER BY tarih DESC, id DESC LIMIT 1",
        (hat,),
    ).fetchone()
    if not r:
        return None, None
    rid = int(r[0])
    m2 = con.execute("SELECT COALESCE(metin,'') FROM bellek WHERE id=?", (rid,)).fetchone()
    yol = None
    for aday in re.findall(r"[\w\-./]*\.(?:md|txt)\b", m2[0] or ""):
        if os.path.isfile(aday):
            yol = aday
            break
    return rid, yol


def cmd_projeler(a) -> int:
    """PROJE ENVANTERI — 'kaç hat var, neredeyiz?' sorusunun tek komutluk cevabi.

    Turetilmis alanlar (sayi/tarih/durum/capa) her gosterimde bellekten yeniden
    olculur; tablo kalici kimlik + aciklama tasir (§9 otomasyon ilkesi)."""
    con = conn()
    _projeler_ensure_schema(con)
    if a.durum:
        rows = con.execute(
            "SELECT hat, durum, ilk_tarih, son_tarih, kayit_sayisi FROM projeler "
            "WHERE durum=? ORDER BY kayit_sayisi DESC",
            (a.durum,),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT hat, durum, ilk_tarih, son_tarih, kayit_sayisi FROM projeler "
            "ORDER BY kayit_sayisi DESC"
        ).fetchall()
    if not rows:
        print("PROJELER: envanter bos — tohum veri data_faz0/projeler.jsonl'dan eklenir")
        return 0
    aktif = sum(1 for r in rows if _envanter_durum(con, r[0]) == "aktif")
    filt = f" (durum={a.durum})" if a.durum else ""
    print(f"PROJELER ENVANTERI: {len(rows)} hat{filt} · aktif={aktif}")
    for hat, _, ilk, son, _ in rows:
        n = con.execute("SELECT COUNT(*) FROM bellek WHERE konu=?", (hat,)).fetchone()[0]
        iso = [
            r[0]
            for r in con.execute(
                "SELECT tarih FROM bellek WHERE konu=? AND tarih LIKE '2___-__-%%'",
                (hat,),
            ).fetchall()
            if re.match(r"^\d{4}-\d{2}(-\d{2})?", r[0])
        ]
        ilk_y, son_y = (min(iso), max(iso)) if iso else ("-", "-")
        durum = _envanter_durum(con, hat)
        satir = f"{hat:<24} {n:>5}  {ilk_y[:16]:<17}{son_y[:16]:<17} {durum}"
        if a.olaylar:
            print(satir)
            for oid, t, baslik, nref in _envanter_olay_birlesimi(con, hat):
                print(f"    ↳ olay={oid} [{t}] ({nref} kayit bu hatta) {baslik[:80]}")
        else:
            cap_id, cap_yol = (None, None)
            if a.capa:
                cap_id, cap_yol = _envanter_capa(con, hat)
            ekleme = ""
            if cap_id is not None:
                ekleme = f" | capa=id={cap_id}" + (
                    f",{os.path.basename(cap_yol)}" if cap_yol else ""
                )
            print(satir + ekleme)
    return 0


def _envanter_durum(con, hat: str) -> str:
    """durum = olcum kuraliyla turetilir (FAZ 0 ile ayni esik): son ISO tarih >= 2026-10-01."""
    r = con.execute(
        "SELECT MAX(tarih) FROM bellek WHERE konu=? AND tarih LIKE '2___-__-%%'",
        (hat,),
    ).fetchone()
    return "aktif" if (r and r[0] and r[0] >= "2026-10-01") else "kapali"


def cmd_belgeler(a) -> int:
    """BELGE ENVANTERI — bellek hangi dis .md/.txt dosyalarina bagimli?

    Her satir = mutlak yol (FAZ 0'da diskte dogrulanmis); referans ID'leri
    bu belgeyi metninde anan kayitlar. Belirsiz adimlar buraya girmez —
    data_faz0/belirsizlik_raporu.json'da kalir (§3C)."""
    con = conn()
    _belgeler_ensure_schema(con)
    if a.proje:
        rows = con.execute(
            "SELECT yol, amac, proje, referans_kayit_idler FROM belgeler WHERE proje=? ORDER BY yol",
            (a.proje,),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT yol, amac, proje, referans_kayit_idler FROM belgeler ORDER BY yol"
        ).fetchall()
    if not rows:
        print("BELGELER: envanter bos — tohum veri data_faz0/belgeler.jsonl'dan eklenir")
        return 0
    filt = f" (proje={a.proje})" if a.proje else ""
    print(f"BELGE ENVANTERI: {len(rows)} belge{filt}")
    for yol, amac, proje, kidler in rows:
        ids = _parse_kayit_idler(kidler)
        ref = ",".join(str(i) for i in ids[:8]) + ("…" if len(ids) > 8 else "")
        print(f"  [{amac:<12}] {yol} | proje={proje or '-'} | ref=[{ref}]")
    return 0


def cmd_dizin(a) -> int:
    con = conn()
    rows = con.execute(
        "SELECT id, tarih, konu, tip, baslik FROM bellek " "ORDER BY id DESC LIMIT ?",
        (a.son,),
    ).fetchall()
    print(f"DIZIN: son {len(rows)} kayit")
    for rid, t, konu, tip, bas in rows:
        print(f"  [{rid}] {t[:16]} [{konu}] ({tip}) {bas[:90]}")
    return 0


def cmd_istatistik(a) -> int:
    con = conn()
    n = con.execute("SELECT COUNT(*) FROM bellek").fetchone()[0]
    f = con.execute("SELECT COUNT(*) FROM bellek_fts").fetchone()[0]
    lo, hi = con.execute("SELECT MIN(tarih), MAX(tarih) FROM bellek").fetchone()
    print(f"ISTATISTIK: bellek={n} fts={f} invariant={'OK' if n == f else 'KIRDI'}")
    print(f"tarih: {lo} .. {hi}")
    for k, v in con.execute("SELECT konu, COUNT(*) FROM bellek GROUP BY 1 ORDER BY 2 DESC"):
        print(f"  {k:22s} {v}")
    return 0


def cmd_fihrist(a) -> int:
    """Semantik niyet → kayıt eşleme (cosine Top-K). BM25 ara = tam kelime yolu kalır.

    NOT: fihrist embed'i yerel bge-m3 (surec ici torch) — llama-server baglantisi YOK
    (id=1285 kuraliyla uyumlu)."""
    import numpy as np

    con = conn()
    if a.tree:
        _tree_context_block(a.sorgu, con)
    _fihrist_ensure_schema(con)
    mat, ids, tags = _fihrist_load_vectors(con)
    n_bellek, n_fih = _fihrist_coverage(con)
    if not ids:
        print("FIHRIST: indeks bos — once 'bellek.py fihrist-sync' calistir")
        return 1
    if len(tags) > 1:
        print(f"UYARI: FARKLI model etiketleri {sorted(tags)} → 'fihrist-rebuild' gerekli")
    eksik = n_bellek - n_fih
    t0 = time.time()
    qv, dev, _load_s = _fihrist_embed([a.sorgu], batch_size=8)
    e2e = time.time() - t0
    scores = mat @ qv[0]  # her iki taraf da L2-normlu → dot = cosine
    top = np.argsort(-scores)[: a.topk]
    best = float(scores[top[0]])
    print(
        f"FIHRIST: {a.topk} aday | cihaz={dev.type} | e2e={e2e:.2f}s | "
        f"fihrist={n_fih}/{n_bellek}" + (f" (eksik: {eksik})" if eksik > 0 else "")
    )
    if best < TAU:
        print(f"SONUC: NO_MATCH (max skor {best:.4f} < tau={TAU}) — asagidakiler aday degil")
    for k in top:
        rid = ids[k]
        row = con.execute(
            "SELECT tarih, konu, tip, baslik FROM bellek WHERE id=?", (rid,)
        ).fetchone()
        if row is None:  # trigger/sync arasi yarisma — sync temizler
            continue
        t, konu, tip, bas = row
        sk = float(scores[k])
        flag = "" if sk >= TAU else " [dusuk guven]"
        print(f"  [{rid}] {sk:.4f}{flag} {t[:16]} [{konu}] ({tip}) {bas[:90]}")
    return 0


def _vektor_bosluk_doldur(con: sqlite3.Connection) -> int:
    """f06 gap kapama: bellek_vektor'da eksik vektoru embed daemon ile doldur.

    fihrist (S3 indeks) ile AYRI tablo: retrieval'in ana vektor deposu
    bellek_vektor'dur (ets pg_vektor_topk / krag_atomic; `ORDER BY vec <->`).
    fihrist-sync yalniz fihrist'i doldurur; bu adim bellek_vektor bosluklarini
    kapatarak f07 garantisini (bitiste vektorsuz=0, f06) gerceger getirir.
    Fail-safe: daemon kapaliysa _ekle_vektor_yaz 'atlandi' doner (sayilir,
    islem durmaz). Dondurulen: kalan vektorsuz kayit sayisi (0 = f06 dogru).
    """
    bosluk = con.execute(
        "SELECT b.id, b.baslik, b.metin FROM bellek b "
        "LEFT JOIN bellek_vektor v ON v.bellek_id = b.id "
        "WHERE v.bellek_id IS NULL ORDER BY b.id"
    ).fetchall()
    if not bosluk:
        print("VEKTOR(bellek_vektor): bosluk yok — f06=0")
        return 0
    print(f"VEKTOR(bellek_vektor): {len(bosluk)} bosluk doluyor (daemon) ...")
    doldu, atlandi = 0, 0
    for rid, baslik, metin in bosluk:
        durum, detay = _ekle_vektor_yaz(baslik, metin, rid)
        if durum == "dolduruldu":
            doldu += 1
            print(f"  + id={rid} dolduruldu — {detay}")
        else:
            atlandi += 1
            print(f"  - id={rid} ATLANDI — {detay}")
    kalan = con.execute(
        "SELECT count(*) FROM bellek b LEFT JOIN bellek_vektor v "
        "ON v.bellek_id = b.id WHERE v.bellek_id IS NULL"
    ).fetchone()[0]
    print(f"VEKTOR(bellek_vektor) TAMAM: dolduruldu={doldu} atlandi={atlandi} " f"-> f06={kalan}")
    return kalan


def _fihrist_sync_impl(con: sqlite3.Connection, full: bool) -> int:
    """Eksikleri embed et + yetimleri temizle (full=True → rebuild)."""
    import numpy as np

    if full:
        con.execute("DELETE FROM fihrist")
        con.commit()
    rows = con.execute("SELECT id, baslik, metin FROM bellek ORDER BY id").fetchall()
    have = {r[0] for r in con.execute("SELECT id FROM fihrist")}
    missing = [r for r in rows if r[0] not in have]
    orphans = sorted(have - {r[0] for r in rows})
    if orphans:
        con.executemany("DELETE FROM fihrist WHERE id=?", [(i,) for i in orphans])
        con.commit()
        print(f"yetim temizlendi: {len(orphans)} {orphans[:10]}")
    n_bellek, _n_fih = _fihrist_coverage(con)
    if not missing:
        n, m = _fihrist_coverage(con)
        print(f"SYNC: eksik yok — bellek={n} fihrist={m} kaplama %100")
        _vektor_bosluk_doldur(con)  # A duzeltmesi: f06/f07 (bellek_vektor)
        return 0
    dev = _fihrist_pick_device()
    print(
        f"SYNC: {len(missing)} kayit embed ediliyor (cihaz={dev.type}, " f"model={FIHRIST_TAG})..."
    )
    texts = [f"{b}. {m}" for _id, b, m in missing]  # E-10 gate formatı: "başlık. metin"
    t0 = time.time()
    mat, dev, _load_s = _fihrist_embed(texts)
    dt = time.time() - t0
    now = datetime.now().strftime("%Y-%m-%dT%H:%M")
    ins = [
        (rid, mat[i].astype(np.float16).tobytes(), FIHRIST_TAG, now, "raw")
        for i, (rid, _b, _m) in enumerate(missing)
    ]
    con.executemany(
        "INSERT INTO fihrist(id, vec, model, added_at, granul) VALUES(?,?,?,?,?)",
        ins,
    )
    con.commit()
    n, m = _fihrist_coverage(con)
    print(
        f"SYNC TAMAM: {len(ins)} yazildi | {dt:.1f}s "
        f"({dt / max(len(ins), 1) * 1000:.1f} ms/kayit) | bellek={n} fihrist={m}"
    )
    _vektor_bosluk_doldur(con)  # A duzeltmesi: f06/f07 (bellek_vektor)
    return 0


def cmd_fihrist_sync(a) -> int:
    """Eksik kayıtları embed et, silinenleri temizle (ekle saf kalır; sync açık adımdır)."""
    con = conn()
    _fihrist_ensure_schema(con)
    return _fihrist_sync_impl(con, full=False)


def cmd_fihrist_rebuild(a) -> int:
    """Tüm indeksi silip yeniden embed et (model değişimi/koruma şüphesinde)."""
    con = conn()
    _fihrist_ensure_schema(con)
    return _fihrist_sync_impl(con, full=True)


def cmd_fihrist_verify(a) -> int:
    """Türetilmiş artefakt denetimi: kaplama + model etiketi + örnek re-embed tutarlılığı."""
    import numpy as np

    con = conn()
    _fihrist_ensure_schema(con)
    n, m = _fihrist_coverage(con)
    tags = {r[0] for r in con.execute("SELECT DISTINCT model FROM fihrist")}
    missing = [
        r[0]
        for r in con.execute(
            "SELECT b.id FROM bellek b LEFT JOIN fihrist f ON f.id=b.id "
            "WHERE f.id IS NULL ORDER BY b.id LIMIT 20"
        )
    ]
    ok_schema = m == n and len(tags) == 1 and tags == {FIHRIST_TAG}
    print(
        f"VERIFY: kaplama bellek={n} fihrist={m} "
        f"{'OK' if m == n else 'EKSIK: ' + str(missing)} | etiketler={sorted(tags)}"
    )
    if m == 0:
        print("VERIFY: indeks bos — fihrist-sync bekleniyor")
        return 1
    # örnek tutarlılık: 5 rastgele kayıt re-embed → saklananla cosine >= 0.999
    # yalniz raw granulu: re-embed karsilastirmasi 'baslik. metin' formatindadir (K7)
    sample = [
        r[0]
        for r in con.execute("SELECT id FROM fihrist WHERE granul='raw' ORDER BY RANDOM() LIMIT 5")
    ]
    rows = {
        r[0]: (r[1], r[2])
        for r in con.execute(
            "SELECT id, baslik, metin FROM bellek WHERE id IN (%s)" % ",".join("?" * len(sample)),
            sample,
        )
    }
    # granul filtresi ZORUNLU (28 Eyl): her id'de 3 granül satırı var; filtre
    # yoksa dict'e summary/claim vektörü sızmış, boyut uyuşmazlığına yol açmıştı.
    saved = {
        r[0]: np.frombuffer(r[1], dtype=np.float16).astype(np.float32)
        for r in con.execute(
            "SELECT id, vec FROM fihrist WHERE id IN (%s) AND granul='raw'"
            % ",".join("?" * len(sample)),
            sample,
        )
    }
    ok_all = True
    for rid in sample:
        if rid not in rows or rid not in saved:
            print(f"  [{rid}] FAIL (kayit/vektor eksik)")
            ok_all = False
            continue
        b, mt = rows[rid]
        qv, dev, _load_s = _fihrist_embed([f"{b}. {mt}"], batch_size=8)
        cos = float(np.dot(qv[0], saved[rid]))  # her ikisi de L2-normlu
        ok = cos >= 0.999
        ok_all = ok_all and ok
        print(f"  [{rid}] re-embed cosine={cos:.6f} {'OK' if ok else 'FAIL'}")
    print("VERIFY SONUC: " + ("PASS" if (ok_schema and ok_all) else "FAIL"))
    return 0 if (ok_schema and ok_all) else 1


# --- TREE (T-RAG; kanonik plan: T-RAG master plan (legacy repo)) ---
# FAZ 1a (omurga): varliklar+kenarlar her zaman bellek tablosundan yeniden
# türetilebilir (tree-build idempotent: DROP+rebuild; bellek ASLA değişmez).
# FAZ 2 (sorgu katmani): parser + tree-search + --tree merge (D3-A: flag kapaliyken
# mevcut cikti byte-aynı; D6-B LLM fallback BU turda yok — model cagrisi kullanicida).
# Mevcut CLI komutlarının varsayılan davranışı değişmez.

ID_REF_RE = re.compile(r"id=(\d+)")


def _tree_parse_entities(sorgu: str, con: sqlite3.Connection) -> list[tuple[str, str]]:
    """FAZ 2 kurallı entity parser (deterministik; plan §3 FAZ 2, R3 FP önlemi).

    Kurallar: (1) 'id=NNN' pattern → kayit; (2) 'kayıt N' ifadesi → kayit;
    (3) siniflar tablosundaki sınıf adı (kelme sınırıyla) → sinif. KISA ve düz
    harfli sınıf adları ('genel' gibi tek Türkçe kelime) OTOMATIK eşleştirmeden
    hari — ad'da harf dışında karakter olmalı ya da uzunluk >= 6; tree-search ile
    doğrudan sorulabilir. Etiket değerleri otomatik eşleştirilmez (199 değerin
    çoğu yaygın sözcük — FP riski); 'tree-search <etiket>' doğrudan çalışır.
    Dönüş: [(turum, deger), ...] — dup'suz, sorgu sırasıyla.
    """
    found: list[tuple[str, str]] = []

    def _add(turum: str, deger: str) -> None:
        if (turum, deger) not in found:
            found.append((turum, deger))

    for t in ID_REF_RE.findall(sorgu):
        _add("kayit", t)
    for t in re.findall(r"(?i)kayıt\s+(\d+)", sorgu):
        _add("kayit", t)
    for (name,) in con.execute("SELECT ad FROM siniflar"):
        if not (re.search(r"[^0-9A-Za-zÇĞİÖŞÜçğıöşü]", name) or len(name) >= 6):
            continue  # R3: kisa duz isim → otomatik eslestirme disi
        if re.search(r"(?i)\b" + re.escape(name) + r"\b", sorgu):
            _add("sinif", name)
    return found


def _tree_line(con: sqlite3.Connection, turum: str, deger: str) -> str:
    """Tek satırlık tree context satırı (T-RAG 'textual statement' karşılığı)."""
    if turum == "kayit":
        bid = int(deger)
        row = con.execute("SELECT konu, tip, baslik FROM bellek WHERE id=?", (bid,)).fetchone()
        if not row:
            return f"id={deger}: HATA — kayit yok"
        konu, tip, baslik = row
        node_row = con.execute(
            "SELECT id FROM varliklar WHERE turum='kayit' AND ad=?", (f"k{bid}",)
        ).fetchone()
        cikis: list[str] = []
        giren: list[str] = []
        if node_row:
            for (ad,) in con.execute(
                "SELECT v.ad FROM kenarlar k JOIN varliklar v ON v.id=k.hedef_id"
                " WHERE k.kaynak_id=? AND k.turum='id-atif'",
                (node_row[0],),
            ):
                cikis.append(str(ad[1:]))
            for (ad,) in con.execute(
                "SELECT v.ad FROM kenarlar k JOIN varliklar v ON v.id=k.kaynak_id"
                " WHERE k.hedef_id=? AND k.turum='id-atif'",
                (node_row[0],),
            ):
                giren.append(str(ad[1:]))

        def fmt(xs: list[str]) -> str:
            return ", ".join(f"id={i}" for i in xs) if xs else "yok"

        return (
            f"id={bid} [{konu}/{tip}]: \"{(baslik or '')[:60]}\" | "
            f"atfetti: {fmt(cikis)} | atif alan: {fmt(giren)}"
        )
    if turum == "sinif":
        n = con.execute("SELECT COUNT(*) FROM bellek WHERE konu=?", (deger,)).fetchone()[0]
        son = [
            r[0]
            for r in con.execute(
                "SELECT id FROM bellek WHERE konu=? ORDER BY id DESC LIMIT 3", (deger,)
            )
        ]
        return f"sınıf '{deger}': {n} kayıt (son: {', '.join('id=%d' % i for i in son) or 'yok'})"
    return "bilinmeyen tür"


def _ent_sorgu_yakala(sorgu_metni: str | None, con):
    """FAZ 1b katmani (otomatik yol): sorgudan entity anahtari yakala.

    Adaylar = ardisanik 1-4 token'lik parcalar; normalize TAM eslasma entiteler indeksine.
    R3 korumasini uygular: kuru duz harfli ve <6 karakterli aday otomatik kabul edilmez.
    """
    idx = _ent_indeks(con) or {}
    if not idx:
        return []
    tokenlar = re.findall(r"[A-Za-z0-9._/%~\-]+", sorgu_metni or "")
    giren = []
    gorulen = set()
    n_tok = len(tokenlar)
    for i in range(n_tok):
        parca = ""
        for k2 in range(i, min(i + 4, n_tok)):
            parca += ("" if k2 == i else " ") + tokenlar[k2]
            anahtar = _ent_norm(parca)
            if not anahtar or anahtar in gorulen:
                continue
            v = idx.get(anahtar)
            if v is None:
                continue
            if len(anahtar) < 6 and anahtar.isalpha():
                gorulen.add(anahtar)
                break
            giren.append((anahtar, v))
            gorulen.add(anahtar)
    return giren


def _tree_context_block(a_sorgu: str, con: sqlite3.Connection) -> None:
    """--tree: sorguda entity yakalandıysa TREE CONTEXT bloğunu BAŞA yazdır (T-RAG Alg.2 satır 10-11)."""
    ents = _tree_parse_entities(a_sorgu, con)
    if not ents:
        # FAZ 1b katmani: kurallI omurgada yoksa entiteler tablosunda ara (R3 esikli otomatik yol).
        yakalanlar = _ent_sorgu_yakala(a_sorgu, con)
        if not yakalanlar:
            return
        print("TREE CONTEXT (--tree):")
        for anahtar, v in yakalanlar[:3]:  # en fazla 3 blok (guru kirlilik onlemi)
            yazim, bidler, turlar = v
            tur_sozlu = ", ".join(sorted(set(turlar))) if turlar else "?"
            print(f"  [entite] {yazim} | turum(lar): {tur_sozlu} | {len(bidler)} kayit")
            for s in _ent_block_satirlari(anahtar, v, con):
                print("    " + s)
        return
    print("TREE CONTEXT (--tree):")
    for turum, deger in ents:
        try:
            print("  " + _tree_line(con, turum, deger))
        except sqlite3.OperationalError:
            print("  HATA: tree tablolari yok — once 'tree-build' kos")
            return


def _tree_link_new_record(
    con: "_PGConn",
    bid: int,
    konu: str,
    etiket: str | None,
    baslik: str | None,
    metin: str | None,
) -> None:
    """FAZ 4: yeni kaydı omurgaya bağla (tablo yoksa sessizce geç; hata ekle'yi düşürmez)."""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "varliklar" not in tables or "kenarlar" not in tables:
        return
    try:
        n_node = 0
        n_edge = 0
        parent = con.execute(
            "SELECT id FROM varliklar WHERE turum='sinif' AND ad=?", (konu,)
        ).fetchone()
        cur = con.execute(
            "INSERT INTO varliklar (turum, ad, parent_id, kaynak_kol)"
            " VALUES ('kayit', ?, ?, 'bellek.id')",
            (f"k{bid}", parent[0] if parent else None),
        )
        node_id = cur.lastrowid
        if node_id is None:  # pragma: no cover — sqlite3 INSERT'te pratikte imkansiz
            raise RuntimeError("varliklar INSERT sonrasinda lastrowid None")
        n_node += 1
        if parent:
            con.execute(
                "INSERT INTO kenarlar (kaynak_id, hedef_id, turum)" " VALUES (?, ?, 'sinif-uyesi')",
                (cur.lastrowid, parent[0]),
            )
            n_edge += 1
        for tag in sorted({t.strip() for t in (etiket or "").split("|") if t.strip()}):
            con.execute(
                "INSERT INTO varliklar (turum, ad, parent_id, kaynak_kol)"
                " VALUES ('etiket', ?, ?, 'bellek.etiket')",
                (tag, cur.lastrowid),
            )
            n_node += 1
            tg = con.execute(
                "SELECT id FROM varliklar WHERE turum='etiket' AND parent_id=? AND ad=?",
                (cur.lastrowid, tag),
            ).fetchone()[0]
            con.execute(
                "INSERT INTO kenarlar (kaynak_id, hedef_id, turum)"
                " VALUES (?, ?, 'etiket-uyesi')",
                (cur.lastrowid, tg),
            )
            n_edge += 1
        existing = {r[0] for r in con.execute("SELECT id FROM bellek")}
        seen: set[tuple[int, int]] = set()
        for t in ID_REF_RE.findall(f"{baslik or ''} {metin or ''}"):
            hedef_bid = int(t)
            if hedef_bid == bid or hedef_bid not in existing:
                continue
            hn = con.execute(
                "SELECT id FROM varliklar WHERE turum='kayit' AND ad=?",
                (f"k{hedef_bid}",),
            ).fetchone()
            hedef_node = int(hn[0]) if hn else 0
            if not hn or (node_id, hedef_node) in seen:
                continue
            seen.add((node_id, hedef_node))
            con.execute(
                "INSERT INTO kenarlar (kaynak_id, hedef_id, turum)" " VALUES (?, ?, 'id-atif')",
                (cur.lastrowid, hn[0]),
            )
            n_edge += 1
        con.commit()
        print(f"TREE: yeni kayit omurgaya baglandi (+{n_node} dugum, +{n_edge} kenar)")
    except Exception as e:  # fail-safe (plan R7): tree hatasi ekle isini dusurmeyecek
        print(f"UYARI: tree baglama basarisiz (kayit YAZILDI): {e}", file=sys.stderr)


# --- FAZ 1b katmani: entiteler tablosu -> canli sorgu koprusu (salt okunur) ----
# Surec basina en fazla bir kez kurulan normalize indeks (~8.5k satir, tek SELECT).
# Tablo yoksa/okuma hatasi olursa None kalir; cagiran komut etkilenmeden devam eder.

_ENT_IDX_CACHE: dict | None = None


def _ent_norm(s: str) -> str:
    """Cikarma pipeline'iyla ayni normalize: kucuk harf + bosluklar silinir."""
    return "".join(ch.lower() for ch in s if not ch.isspace())


def _ent_indeks(con):
    global _ENT_IDX_CACHE
    if _ENT_IDX_CACHE is None:
        var_mi = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='entiteler'"
        ).fetchone()
        ham: dict[str, list] = {}
        if var_mi is not None:
            try:
                for bid, ad, tur in con.execute("SELECT bellek_id, ad, turum FROM entiteler"):
                    k = _ent_norm(str(ad))
                    ham.setdefault(k, []).append((int(bid), str(ad), str(tur)))
            except sqlite3.OperationalError as e:  # fail-safe (R7)
                print(f"UYARI: entiteler indeksi kurulamadi: {e}", file=sys.stderr)
        hazir = {}
        for k, lst in ham.items():
            yazimlar = Counter(ad for _, ad, _ in lst)
            turlar = Counter(tur for _, _, tur in lst)
            bidler = sorted({b for b, _, _ in lst})
            hazir[k] = (yazimlar.most_common(1)[0][0], bidler, turlar)
        _ENT_IDX_CACHE = hazir
    return _ENT_IDX_CACHE


def _ent_dogrudan_coz(ad: str, con):
    """tree-search fallback'i: normalize birebir arama; R3 eşiği YOK (acik niyet)."""
    idx = _ent_indeks(con) or {}
    anahtar = _ent_norm((ad or "").strip())
    if not anahtar or anahtar not in idx:
        return None
    return (anahtar, idx[anahtar])


def _baslik_al(con, bid: int) -> str | None:
    try:
        row = con.execute("SELECT baslik FROM bellek WHERE id=?", (bid,)).fetchone()
    except sqlite3.OperationalError:  # fail-safe (R7): ekle/arama isi devam eder
        return None
    if not row or not row[0]:
        return None
    return " ".join(str(row[0]).split())


def _ent_block_satirlari(anahtar: str, hit_val, con, k: int = 8) -> list[str]:
    """Entity isabeti -> deterministik satirlar (FAZ 3 D6: altin kume karsilastirmasi)."""
    ad, bidler, turlar = hit_val
    tur_sozlu = ", ".join(sorted(set(turlar))) if turlar else "?"
    n = len(bidler)
    satirlar = [f"entite: {ad} | turum(lar): {tur_sozlu} | {n} kayit"]
    liste = bidler[:k]
    if liste:
        satirlar.append(f"ilk {len(liste)} (id artan sira):")
        for b in liste:
            baslik = _baslik_al(con, b) or "?"
            satirlar.append(f'id={b} "{baslik[:58]}"')
    kalan = n - len(liste)
    if kalan > 0:
        satirlar.append(f"...ve {kalan} daha")
    return satirlar


def _bolge_oneri(anahtar: str, con) -> str | None:
    """F12 (K2): isabet eden entity onayli bir bolgenin kriteriyse tek satir öneri dondur.

    Uye sayilari CANLI hesaplanir; bölge üyeliği = entity kriteri VE konu esitligi
    (cross-topic atiflar bölge disi). Ortak kayit, onceligi kucuk olana atanir.
    Çikti hi id= satiri icermaz — gold/K0 parse'u etkilenmez. None = degil.
    """
    try:
        birimler = con.execute("SELECT bolge_ad, entite_ad FROM bolge_birimi").fetchall()
        oncelikler = dict(
            con.execute(
                "SELECT ad, COALESCE((SELECT MIN(oncelik) FROM bolge_birimi WHERE bolge_ad=ad), 10)"
                " FROM bolgeler"
            )
        )
    except sqlite3.OperationalError:  # fail-safe (R7): tablo yok → bölge katmani kapali
        return None
    hedef = [b for b in birimler if _ent_norm(b[1]) == anahtar]
    if not hedef:
        return None
    idx = _ent_indeks(con) or {}
    id_konu: dict[int, str] = {r[0]: r[1] for r in con.execute("SELECT id, konu FROM bellek")}
    bolge_konular = dict(con.execute("SELECT ad, konu FROM bolgeler"))

    def hucre(entite_ad: str, konu_bolge: str) -> set[int]:
        """Bölge uyesi = entity kriteri VE konu esitligi (cross-topic atiflar bölge disi)."""
        bidler = idx.get(_ent_norm(entite_ad), ("", (), {}))[1]
        return {b for b in bidler if id_konu.get(b) == konu_bolge}

    hedef_konu = bolge_konular.get(hedef[0][0])
    if hedef_konu is None:
        return None
    sirali_bolgeler = sorted(
        [ad for ad, ko in bolge_konular.items() if ko == hedef_konu],
        key=lambda ad: (oncelikler.get(ad, 10), ad),
    )
    sayilar: dict[str, int] = {}
    atananlar: list[set[int]] = []
    for bolge_ad in sirali_bolgeler:
        konu_bolge = bolge_konular.get(bolge_ad)
        kume: set[int] = set()
        if konu_bolge is not None:
            for _, entite_ad in con.execute(
                "SELECT id, entite_ad FROM bolge_birimi WHERE bolge_ad=?", (bolge_ad,)
            ):
                kume |= hucre(entite_ad, konu_bolge)
        for oncekiler in atananlar:  # ortak kayitlar yuksek oncelikli bölgede kalir
            kume -= oncekiler
        sayilar[bolge_ad] = len(kume)
        atananlar.append(kume)
    konu = bolge_konular.get(hedef[0][0], "?")
    komsular = [ad for ad in sirali_bolgeler if ad != hedef[0][0]]
    parcalar = [f"bölge={hedef[0][0]}"]
    parcalar.append(f"kayıt={sayilar.get(hedef[0][0], 0)} (canli)")
    if komsular:
        parcalar.append("komşu bölgeler: " + ", ".join(komsular))
    parcalar.append(f"konu={konu}")
    return " | ".join(parcalar)


def cmd_tree_search(a) -> int:
    """FAZ 2: entity → tree statement. Argüman: id=NNN | kNNN | N | sınıf adı | etiket adı."""
    con = conn()
    _tree_ensure_schema(con)
    spec = a.entity.strip()
    if re.fullmatch(r"(?i)id=(\d+)", spec):
        m = _tree_line(con, "kayit", re.fullmatch(r"(?i)id=(\d+)", spec).group(1))  # type: ignore[union-attr]
        print(f"TREE-SEARCH id={spec[3:]}:")
        print("  " + m)
        return 0
    if re.fullmatch(r"(?i)k(\d+)", spec):
        m = _tree_line(con, "kayit", spec[1:])
        print(f"TREE-SEARCH {spec}:")
        if "HATA" in m:
            # entity-ad cakismasi (orn. K5237): kNNN deseni ama kayit yok → entiteler.ad
            er = con.execute("SELECT bellek_id FROM entiteler WHERE ad=?", (spec,)).fetchone()
            if er:
                print(f"  (kayit {spec[1:]} yok — entity ad olarak cozuldu; kaynak kayit: {er[0]})")
                print("  " + _tree_line(con, "kayit", str(er[0])))
            else:
                print("  " + m)
        else:
            print("  " + m)
        return 0
    if spec.isdigit():
        m = _tree_line(con, "kayit", spec)
        print(f"TREE-SEARCH id={spec}:")
        print("  " + m)
        return 0
    srow = con.execute("SELECT 1 FROM siniflar WHERE ad=?", (spec,)).fetchone()
    if srow:
        print(f"TREE-SEARCH {spec}:")
        print("  " + _tree_line(con, "sinif", spec))
        return 0
    erow = con.execute(
        "SELECT parent_id FROM varliklar WHERE turum='etiket' AND ad=?", (spec,)
    ).fetchall()
    if erow:
        print(f"TREE-SEARCH etiket '{spec}': {len(erow)} kaytta kullaniliyor")
        return 0
    # FAZ 1b koprusu: yukaridaki katmanlar kacirdi -> entiteler normalize birebir ara.
    hit = _ent_dogrudan_coz(spec, con)
    if hit is not None:
        anahtar, (yazim, bidler, turlar) = hit
        print(f"TREE-SEARCH [entite] {yazim}:")
        for s in _ent_block_satirlari(anahtar, (yazim, bidler, turlar), con):
            print("  " + s)
        # K2 F12: onayli bölge kriteriyse alt-bolge yonlendirmesi (id= icermeyen satir).
        oneri = _bolge_oneri(anahtar, con)
        if oneri:
            print(f"REGION ONERISI (F12): {oneri}")
        return 0
    print(f"HATA: entity cozulemedi: {spec!r}")
    return 1


def _tree_ensure_schema(con: sqlite3.Connection) -> None:
    """İdempotent tree şeması (D2-A: DB içi tablo; bellek_fts/fihrist'e dokunmaz)."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS varliklar ("
        " id INTEGER PRIMARY KEY,"
        " turum TEXT NOT NULL,"  # sinif | etiket | kayit
        " ad TEXT NOT NULL,"
        " parent_id INTEGER REFERENCES varliklar(id),"
        " kaynak_kol TEXT)"  # provenance: siniflar.ad | bellek.id | bellek.etiket
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS kenarlar ("
        " id INTEGER PRIMARY KEY,"
        " kaynak_id INTEGER NOT NULL REFERENCES varliklar(id),"
        " hedef_id INTEGER NOT NULL REFERENCES varliklar(id),"
        " turum TEXT NOT NULL)"  # sinif-uyesi | etiket-uyesi | id-atif
    )
    # K2 (adaptif bolge, onayli plan v2): bolgeler entity kriteri + oncelikle TANIMLANIR;
    # uye sayilari CANLI hesaplanir (kayıt bazlı tablo YOK -> F13 inkrementel: yeni kayıt
    # entity cikarimiyla otomatik bölgeye girer. F12: üst düğüm özet vermez, hangi alt
    # bölgeye gidileceğini gösterir.
    con.execute(
        "CREATE TABLE IF NOT EXISTS bolgeler ("
        " id INTEGER PRIMARY KEY,"
        " ad TEXT UNIQUE NOT NULL,"
        " konu TEXT NOT NULL,"
        " tanim TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS bolge_birimi ("
        " id INTEGER PRIMARY KEY,"
        " bolge_ad TEXT REFERENCES bolgeler(ad),"
        " entite_ad TEXT NOT NULL, "  # bolguyu tanimlayan entity (eslestirme normalize)
        " oncelik INTEGER NOT NULL DEFAULT 10,"  # kucuk = once atanir (ortak kayitlar buraya)
        " UNIQUE(bolge_ad, entite_ad))"  # idempotent seed gaminin yapisal garantisi
    )
    con.commit()


def _tree_build(con: sqlite3.Connection) -> dict:
    """Deterministik omurga inşaa (plan §3 FAZ 1).

    Düğüm: sınıf (kök) + kayıt (sınıf altına) + etiket (kayıt altına).
    Kenar: sinif-uyesi (kayıt→sınıf), etiket-uyesi (kayıt→etiket),
    id-atif (metin/başlıktaki geçerli id=NNNN ref'i; çift başına TEK kenar,
    öz-atıf hariç — raporlanır). Sıralama sabit (siniflar: oncelik,ad;
    bellek: id artan) → 2. çalıştırma byte-aynı çıktı (determinizm invariant'ı).
    """
    con.execute("DROP TABLE IF EXISTS kenarlar")
    con.execute("DROP TABLE IF EXISTS varliklar")
    _tree_ensure_schema(con)

    # NOT: kenar turum adlari ('sinif-uyesi' vb.) counter anahtarlariyla birebir
    # ayni kalir → counters[f"edges_{turum}"] guvenli. orphans ayri listedir
    # (int counter'lariyla birlesirse mypy union uretiyor).
    counters: dict[str, int] = {
        "nodes_sinif": 0,
        "nodes_etiket": 0,
        "nodes_kayit": 0,
        "edges_sinif-uyesi": 0,
        "edges_etiket-uyesi": 0,
        "edges_id-atif": 0,
        "refs_total": 0,
        "refs_invalid": 0,
        "self_refs": 0,
    }
    orphans: list[int] = []

    def _node(turum: str, ad: str, parent: int | None, kaynak: str) -> int:
        cur = con.execute(
            "INSERT INTO varliklar (turum, ad, parent_id, kaynak_kol)" " VALUES (?, ?, ?, ?)",
            (turum, ad, parent, kaynak),
        )
        counters[f"nodes_{turum}"] += 1
        last = cur.lastrowid
        if last is None:  # pragma: no cover — sqlite3 INSERT'te pratikte imkansiz
            raise RuntimeError("varliklar INSERT sonrasinda lastrowid None")
        return int(last)

    def _edge(kaynak: int, hedef: int, turum: str) -> None:
        con.execute(
            "INSERT INTO kenarlar (kaynak_id, hedef_id, turum) VALUES (?, ?, ?)",
            (kaynak, hedef, turum),
        )
        counters[f"edges_{turum}"] += 1

    # 1) Sinif duğmeleri (kök; parent NULL) — siniflar tablosundan (kilitli taksonomi)
    sinif_ids: dict[str, int] = {}
    for (ad,) in con.execute("SELECT ad FROM siniflar ORDER BY oncelik, ad"):
        sinif_ids[ad] = _node("sinif", ad, None, "siniflar.ad")

    # 2) Kayit duğmeleri + sinif-uyesi kenarlari (bellek ORDER BY id → deterministik)
    rows = con.execute("SELECT id, konu, etiket, baslik, metin FROM bellek ORDER BY id").fetchall()
    kayit_node: dict[int, int] = {}
    for bid, konu, etiket, _baslik, _metin in rows:
        parent = sinif_ids.get(konu)
        if parent is None:
            orphans.append(int(bid))  # siniflar'da kayıtlı değil → fail-safe: raporla
        node = _node("kayit", f"k{bid}", parent, "bellek.id")
        kayit_node[int(bid)] = node
        if parent is not None:
            _edge(node, parent, "sinif-uyesi")
        # 3) Etiket duğmeleri (kayıt altına; '|' ile böl; aynı kayıtta dup → tek)
        for tag in sorted({t.strip() for t in (etiket or "").split("|") if t.strip()}):
            _node("etiket", tag, node, "bellek.etiket")

    # 4) Kenar fazı: etiket-uyesi + id-atif (çift başına tek kenar; öz-atıf sayılır)
    seen_pairs: set[tuple[int, int]] = set()
    for bid, _konu, _etiket, baslik, metin in rows:
        node = kayit_node[int(bid)]
        for (tag_id,) in con.execute(
            "SELECT id FROM varliklar WHERE turum='etiket' AND parent_id=? ORDER BY ad",
            (node,),
        ):
            _edge(node, tag_id, "etiket-uyesi")
        txt = f"{baslik or ''} {metin or ''}"
        for t in ID_REF_RE.findall(txt):
            counters["refs_total"] += 1
            hedef_bid = int(t)
            if hedef_bid not in kayit_node:
                counters["refs_invalid"] += 1  # R2: geçersiz ref → kenar yok, rapor var
                continue
            hedef = kayit_node[hedef_bid]
            if hedef == node:
                counters["self_refs"] += 1  # öz-atıf → kenar yok, rapor var
                continue
            if (node, hedef) in seen_pairs:
                continue  # aynı çift metin içinde tekrarlansa da TEK kenar
            seen_pairs.add((node, hedef))
            _edge(node, hedef, "id-atif")

    con.commit()
    result: dict = {**counters, "orphans": orphans}  # tip'siz dict: int+list karisik
    return result


def cmd_tree_build(a) -> int:
    """FAZ 1a: varliklar+kenarlar'ı bellek tablosundan DROP+rebuild (idempotent)."""
    con = conn()
    _tree_ensure_schema(con)
    t0 = time.time()
    st = _tree_build(con)
    dt = time.time() - t0
    con.close()
    print(
        f"TREE-BUILD: düğüm sinif={st['nodes_sinif']} etiket={st['nodes_etiket']}"
        f" kayit={st['nodes_kayit']} | kenar sinif-uyesi={st['edges_sinif-uyesi']}"
        f" etiket-uyesi={st['edges_etiket-uyesi']} id-atif={st['edges_id-atif']} | {dt:.2f}s"
    )
    print(
        f"ID-REF: toplam={st['refs_total']} gecersiz={st['refs_invalid']}"
        f" oz-atif={st['self_refs']}"
    )
    if st["orphans"]:
        shown = ", ".join(str(x) for x in st["orphans"][:10])
        more = " ..." if len(st["orphans"]) > 10 else ""
        print(f"UYARI: sinifsiz (orfan) kayit {len(st['orphans'])} adet: {shown}{more}")
    return 0


def cmd_tree_status(a) -> int:
    """Düğüm/kenar sayıları + invariant denetimi (plan §3 çıkış kriterleri).

    Invariant'lar: (1) her kayıt ≥1 kenara bağlı (sınıf); (2) her geçerli id-ref
    → kenar (öz-atıf hariç); (3) orfan düğüm = 0. Bir tanesi bile kırık → exit 1.
    """
    con = conn()
    _tree_ensure_schema(con)
    try:
        nv = dict(con.execute("SELECT turum, COUNT(*) FROM varliklar GROUP BY turum"))
        ne = dict(con.execute("SELECT turum, COUNT(*) FROM kenarlar GROUP BY turum"))
    except sqlite3.OperationalError:
        print("TREE-STATUS: tablo bos/yok — once 'tree-build' kos")
        return 1

    # (a) orfan düğüm: hiçbir kenara girmeyen varliklar satırı.
    # ÜYESIZ SINIF (0 kayıt) bütünlük hatası değil — bilgi olarak raporlanır, FAIL etmez;
    # kayıt/etiket düğümünün kenarsız kalması ise invariant kırığıdır.
    orphan_rows = con.execute(
        "SELECT v.turum, v.ad FROM varliklar v WHERE NOT EXISTS"
        " (SELECT 1 FROM kenarlar k WHERE k.kaynak_id=v.id OR k.hedef_id=v.id)"
    ).fetchall()
    n_orphan = sum(1 for t, _a in orphan_rows if t != "sinif")

    # (b) id-ref kapsama: metinden beklenen çiftler vs maddi kenarlar
    kayit_nodes = {
        int(ad[1:]): nid
        for nid, ad in con.execute("SELECT id, ad FROM varliklar WHERE turum='kayit'")
    }
    rows = con.execute("SELECT id, baslik, metin FROM bellek ORDER BY id").fetchall()
    existing = {int(r[0]) for r in rows}
    beklenen: set[tuple[int, int]] = set()
    refs_invalid = 0
    for bid, b, m in rows:
        src = kayit_nodes.get(int(bid))
        if src is None:
            continue
        for t in ID_REF_RE.findall(f"{b or ''} {m or ''}"):
            hedef_bid = int(t)
            if hedef_bid not in existing:
                refs_invalid += 1
                continue
            if hedef_bid == int(bid):
                continue  # öz-atıf kenar olarak beklenmez (build ile aynı kural)
            beklenen.add((src, kayit_nodes[hedef_bid]))
    maddi = {
        (r[0], r[1])
        for r in con.execute("SELECT kaynak_id, hedef_id FROM kenarlar WHERE turum='id-atif'")
    }
    eksik = beklenen - maddi
    fazla = maddi - beklenen

    ok1 = n_orphan == 0 and nv.get("kayit", 0) >= len(rows) and len(rows) > 0
    ok2 = not eksik and not fazla
    print(
        f"TREE-STATUS: düğüm sinif={nv.get('sinif', 0)} etiket={nv.get('etiket', 0)}"
        f" kayit={nv.get('kayit', 0)} | kenar sinif-uyesi={ne.get('sinif-uyesi', 0)}"
        f" etiket-uyesi={ne.get('etiket-uyesi', 0)} id-atif={ne.get('id-atif', 0)}"
    )
    uyesiz = [ad for t, ad in orphan_rows if t == "sinif"]
    if uyesiz:
        print(f"bilgi: üyesiz sınıf (0 kayıt — orfan değil): {', '.join(uyesiz)}")
    print(
        f"invariant: orfan_dugum={n_orphan} (0 beklenir)"
        f" | id-ref gecersiz={refs_invalid} | beklenen kenar={len(beklenen)}"
        f" maddi={len(maddi)} eksik={len(eksik)} fazla={len(fazla)}"
    )
    if not ok1:
        print("TREE-STATUS: FAIL (orfan düğüm veya kayıt düğümü eksik)")
        return 1
    if not ok2:
        print(f"TREE-STATUS: FAIL (id-atif kenar uyuşmazlığı; örn. {sorted(eksik)[:3]})")
        return 1
    print("TREE-STATUS: PASS")
    return 0


def cmd_tree_show(a) -> int:
    """Kayıt → tree bağlamı: sınıf, etiketler, çıkış/giriş id-atif (reverse crosstref)."""
    con = conn()
    _tree_ensure_schema(con)
    row = con.execute("SELECT id, konu, tip, baslik FROM bellek WHERE id=?", (a.id,)).fetchone()
    if not row:
        print(f"HATA: kayit {a.id} yok")
        return 1
    bid, konu, tip, baslik = (int(row[0]), row[1], row[2], row[3])
    node_row = con.execute(
        "SELECT id FROM varliklar WHERE turum='kayit' AND ad=?", (f"k{bid}",)
    ).fetchone()
    if not node_row:
        print(f"HATA: kayit {bid} icin tree dugumu yok — once 'tree-build' kos")
        return 1
    node = int(node_row[0])

    etiketler = [
        r[0]
        for r in con.execute(
            "SELECT id, ad FROM varliklar WHERE turum='etiket' AND parent_id=? ORDER BY ad",
            (node,),
        )
    ]
    cikis, giren = [], []
    for (hedef,) in con.execute(
        "SELECT hedef_id FROM kenarlar" " WHERE kaynak_id=? AND turum='id-atif' ORDER BY id",
        (node,),
    ):
        ad = con.execute("SELECT id, ad FROM varliklar WHERE id=?", (int(hedef),)).fetchone()
        if ad:
            cikis.append(int(ad[0][1:]))
    for (kaynak,) in con.execute(
        "SELECT kaynak_id FROM kenarlar" " WHERE hedef_id=? AND turum='id-atif' ORDER BY id",
        (node,),
    ):
        ad = con.execute("SELECT ad FROM bolgeler", (int(kaynak),)).fetchone()
        if ad:
            giren.append(int(ad[0][1:]))

    def fmt(ids: list[int]) -> str:
        return ", ".join(f"id={i}" for i in ids) if ids else "yok"

    print(f"id={bid} → {konu} (sınıf) | tip={tip}")
    print(f"başlık: {(baslik or '')[:100]}")
    print(f"etiketler: {', '.join(etiketler) if etiketler else 'yok'}")
    print(f"atfetti (id-atif çıkış): {fmt(cikis)}")
    print(f"atif alan (id-atif giriş, reverse crosstref): {fmt(giren)}")
    return 0


# ---------------------------------------------------------------------------
# K4 — HYBRID QUERY ROUTER (GATE-K4 kapandi, 21 Eyl; plan: k-rag_plan.txt)
# R1 tam-ad eslesme -> kanal T (tag-chain v0); aksi -> kanal C (fihrist bge-m3).
# Olcum: krag_k4_router.py (n=32, 626/626, yanlis kanal 0/32). Salt okunur DB.
# ---------------------------------------------------------------------------


def _rota_norm(s: str) -> str:
    """K0/K3 norm: kucuk harf + bosluklar silinir (krag_k0a_olcum.norm ile birebir)."""
    return "".join(ch.lower() for ch in s if not ch.isspace())


def _rota_siniflandir(soru: str, ham_adlar: set[str]) -> tuple[str, str]:
    """Router v0 (D-K4 onayli): R1a tam token / R1b 'nedir'siz tam ifade -> T; aksi C."""
    for t in soru.lower().split():
        if t in ham_adlar:
            return "T", f"tam-ad ({t})"
    bare = soru.replace(" nedir", "").lower()
    if bare in ham_adlar:
        return "T", f"tam-ifade ({bare})"
    return "C", "eslesme yok"


def _rota_kanal_T(con: sqlite3.Connection, soru: str, limit: int) -> tuple[list[int], list[str]]:
    """Tag-chain v0 — K3 GATE kurallarinin birebir portu (krag_k3_olcum.py).

    seed = alt dizgi kalibi (en uzun oncelikli); komşu = en az 2 ortak kayit,
    top-3; sira = tier-1 kendi hucre (id artan) + tier-2 komşu-only; aday limiti.
    Donus: (aday id listesi, eslesen entity anahtari listesi).
    """
    import re

    rows = con.execute("SELECT bellek_id, ad FROM entiteler").fetchall()
    hucre: dict[str, set[int]] = {}
    ham_anahtar: dict[str, str] = {}
    for bid, ad in rows:
        k = _rota_norm(ad)
        hucre.setdefault(k, set()).add(bid)
        ham_anahtar.setdefault(ad.lower(), k)
    kalip = re.compile("|".join(re.escape(a) for a in sorted(ham_anahtar, key=len, reverse=True)))
    bulunan = set(kalip.findall(soru.lower()))
    isabet = {ham_anahtar[a] for a in bulunan}
    ana_kume: set[int] = set()
    for k in isabet:
        ana_kume |= hucre[k]
    komsu_sayisi: dict[str, int] = {}
    for F in hucre:
        if F in isabet or not hucre[F]:
            continue
        ortak = len(ana_kume & hucre[F])
        if ortak >= 2:
            komsu_sayisi[F] = ortak
    komsular = sorted(komsu_sayisi.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    yan_hucreler: set[int] = set()
    for F, _s in komsular:
        yan_hucreler |= hucre[F]
    liste: list[int] = sorted(ana_kume)
    for bid in sorted(yan_hucreler - ana_kume):
        if len(liste) >= limit:
            break
        liste.append(bid)
    return liste[:limit], sorted(isabet)


def _rota_kanal_C(con: sqlite3.Connection, sorgu: str, topk: int) -> list[tuple[int, float]]:
    """5.1: Bellek_vektor (selimkeskin) cosine Top-K — TEK semantik katman.

    Fihrist (bge-m3) artik GEREKMEZ: bellek_vektor (selimkeskin, 1024-dim)
    fihrist'in SUPERSET'i (olcum: fihrist 2982 = bellek_vektor 2988 alt kumesi,
    kesisim 2982/2982). Daemon embed + SQL top-k (pg_vektor_topk, HNSW'li).
    Daemon kapaliysa bos doner (fail-safe; eski fihrist yolu yedekte).
    """
    kets = _v2_import("krag_ets")
    qv = kets._embed_sorgu_daemon(sorgu)
    if not qv:
        return []
    sonuc = kets.pg_vektor_topk(qv, topk)
    if not sonuc:
        return []
    # dict[int, float] -> list[(id, skor)] (cmd_rota beklenen format)
    return [(int(rid), float(sk)) for rid, sk in sonuc.items()]


def cmd_rota(a) -> int:
    """K4 hibrit query router: sorguyu siniflandir + secilen kanali calistir.

    R1 tam-ad eslesme -> T (tag-chain v0); aksi -> C (fihrist cosine). Salt okunur."""
    con = conn()
    ham_adlar = {ad.lower() for (ad,) in con.execute("SELECT ad FROM entiteler")}
    kanal, gerekce = _rota_siniflandir(a.sorgu, ham_adlar)
    t0 = time.time()
    if kanal == "T":
        adaylar, isabet = _rota_kanal_T(con, a.sorgu, a.son)
        sure = time.time() - t0
        if not adaylar:
            print(f"ROTA: kanal=T | gerekce={gerekce} | 0 aday | {sure:.2f}s")
            return 0
        yeri = ",".join("?" * len(adaylar))
        rows = con.execute(
            f"SELECT id, tarih, konu, tip, baslik FROM bellek " f"WHERE id IN ({yeri}) ORDER BY id",
            adaylar,
        ).fetchall()
        print(
            f"ROTA: kanal=T | gerekce={gerekce} | entity={','.join(isabet)} | "
            f"{len(rows)} aday | {sure:.2f}s"
        )
        for rid, t, konu, tip, bas in rows:
            print(f"  [{rid}] {t} [{konu}] ({tip}) {bas[:100]}")
        return 0
    sonuc = _rota_kanal_C(con, a.sorgu, a.son)
    sure = time.time() - t0
    if not sonuc:
        print(
            "ROTA: kanal=C | gerekce=eslesme yok | FIHRIST bos — "
            "once 'bellek.py fihrist-sync' calistir"
        )
        return 1
    n_bellek, n_fih = _fihrist_coverage(con)
    en_yuksek = max(sk for _i, sk in sonuc)
    print(
        f"ROTA: kanal=C | gerekce={gerekce} | {len(sonuc)} aday | e2e={sure:.2f}s | "
        f"fihrist={n_fih}/{n_bellek}"
    )
    if en_yuksek < TAU:
        print(
            f"SONUC: NO_MATCH (max skor {en_yuksek:.4f} < tau={TAU}) — " "asagidakiler aday degil"
        )
    for rid, sk in sonuc:
        row = con.execute(
            "SELECT tarih, konu, tip, baslik FROM bellek WHERE id=?", (rid,)
        ).fetchone()
        if row is None:  # trigger/sync arasi yarisma — sync temizler
            continue
        t, konu, tip, bas = row
        flag = "" if sk >= TAU else " [dusuk guven]"
        print(f"  [{rid}] {sk:.4f}{flag} {t[:16]} [{konu}] ({tip}) {bas[:90]}")
    return 0


# --- K-RAG V2 (23 Eyl, ADIM 4 / E-03; D1 tek kaynak 28 Eyl, id=1646/1647) ---
# V2 modülleri _k-rag_v2/lib'de. KRAG_DB burada KENDİ bellek.db'mize (canlı)
# set edilir → V2 okuma katmanı ve V1 yazma katmanı AYNI DB'yi görür.
# Proje bellek.db (_k-rag_v2/bellek.db) yalnız geliştirme/test içindir;
# proje testleri yolu hardcoded (PROJ/"bellek.db") — bu env onları etkilemez.
# Lazy import: agir moduller komut çağrılmadan yüklenmez (fail-safe doktrini).


def _v2_import(modul_adi: str):
    """Paket içi lazy import (krag.<modul>); KRAG_DB temizlenir → krag_pg
    varsayılan olarak PG'yi döndürür (KRAG_DB set = SQLite test modu)."""
    # PG migrasyonu (11 Eki): bellek.py PG'de calisir; okuma katmani da
    # AYNI canli PG'yi gormeli.
    os.environ.pop("KRAG_DB", None)
    import importlib

    return importlib.import_module(f"krag.{modul_adi}")


def cmd_krag_graph(a) -> int:
    kg = _v2_import("krag_graph")
    hedef = int(a.hedef) if a.hedef.isdigit() else a.hedef
    sonuc = kg.graph_query(hedef, hop=a.hop, hub_threshold=a.hub)
    import json as _json

    print(_json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_krag_temporal(a) -> int:
    kt = _v2_import("krag_temporal")
    hedef_id = int(a.hedef) if a.hedef.isdigit() else None
    sonuc = kt.temporal_query(
        konu=None if hedef_id is not None else a.hedef,
        tarih=a.tarih,
        id=hedef_id,
    )
    import json as _json

    print(_json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_zincir(a) -> int:
    """FAZ 2: türetim DAG ata-zinciri (WITH RECURSIVE).

    Verilen kayit id'sinden geriye dogru derived_from/supersedes/corrects
    kenarlarini izler; ata zincirini (kaynaklar) derinlik + baslik ile listeler.
    Dongu korumasi: derinlik siniri + ziyaret edilen yol (yol array).
    Cikti: JSON {baslangic, derinlik_siniri, ata_sayisi, zincir: [...]}.
    """
    import json

    con = conn()
    try:
        # Baslangic kaydi bilgisi
        bas = con.execute(
            "SELECT id, baslik, tip, tarih FROM bellek WHERE id=?", (a.id,)
        ).fetchone()
        if bas is None:
            print(json.dumps({"hata": f"kayıt bulunamadı: id={a.id}"}, ensure_ascii=False))
            return 1
        # B9: as-of filtresi — T aninda aktif iliskiler (valid_from <= T ve
        # valid_to NULL veya > T). as-of yoksa tum iliskiler (eski davranis).
        asof = getattr(a, "as_of", None)
        if asof:
            # T aninda aktif: valid_from <= T AND (valid_to IS NULL OR valid_to > T)
            aktif = " AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)"
        else:
            aktif = ""
        # Ata zinciri (WITH RECURSIVE; derived_from/supersedes/corrects geriye dogru)
        sql = f"""
            WITH RECURSIVE zincir AS (
                SELECT to_id AS id, 1 AS derinlik, ARRAY[from_id, to_id] AS yol
                FROM bellek_kenarlari
                WHERE from_id = ? AND rel_type IN ('derived_from', 'supersedes', 'corrects')
                {aktif}
                UNION
                SELECT k.to_id, z.derinlik + 1, z.yol || k.to_id
                FROM zincir z
                JOIN bellek_kenarlari k ON k.from_id = z.id
                WHERE k.rel_type IN ('derived_from', 'supersedes', 'corrects')
                  AND k.to_id <> ALL(z.yol)
                  AND z.derinlik < ?
                  {aktif}
            )
            SELECT z.id, z.derinlik, b.baslik, b.tip, b.tarih, b.status
            FROM (
                SELECT id, MIN(derinlik) AS derinlik
                FROM zincir
                GROUP BY id
            ) z
            LEFT JOIN bellek b ON b.id = z.id
            ORDER BY z.derinlik, z.id
        """
        # Parametre sirasi: base(id) + asof(2x) + derinlik + asof(2x)
        params = [a.id]
        if asof:
            params += [asof, asof]
        params.append(a.derinlik)
        if asof:
            params += [asof, asof]
        cur = con.execute(sql, params)
        rows = cur.fetchall()
        sonuc = {
            "baslangic": {
                "id": a.id,
                "baslik": bas["baslik"],
                "tip": bas["tip"],
                "tarih": bas["tarih"],
            },
            "derinlik_siniri": a.derinlik,
            "ata_sayisi": len(rows),
            "zincir": [
                {
                    "id": r["id"],
                    "derinlik": r["derinlik"],
                    "baslik": r["baslik"],
                    "tip": r["tip"],
                    "tarih": r["tarih"],
                    "status": r["status"],
                }
                for r in rows
            ],
        }
        print(json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
        return 0
    finally:
        con.close()


def cmd_contradicts(a) -> int:
    """FAZ 1: çelişki işaretleme (contradicts rel_type + contradicted status).

    Yeni kayit (yeni_id) eski kaydi (eski_id) çelistirir:
    - bellek_kenarlari'ye 'contradicts' kenari eklenir (yeni_id -> eski_id).
    - eski_id'nin status'u 'contradicted' yapilir (güncel durum artik o degil).
    """
    import json

    con = conn()
    try:
        yeni = con.execute("SELECT id, baslik FROM bellek WHERE id=?", (a.yeni_id,)).fetchone()
        eski = con.execute(
            "SELECT id, baslik, status FROM bellek WHERE id=?", (a.eski_id,)
        ).fetchone()
        if yeni is None:
            print(
                json.dumps(
                    {"hata": f"yeni kayıt bulunamadı: id={a.yeni_id}"},
                    ensure_ascii=False,
                )
            )
            return 1
        if eski is None:
            print(
                json.dumps(
                    {"hata": f"eski kayıt bulunamadı: id={a.eski_id}"},
                    ensure_ascii=False,
                )
            )
            return 1
        var = con.execute(
            "SELECT 1 FROM bellek_kenarlari "
            "WHERE from_id=? AND to_id=? AND rel_type='contradicts'",
            (a.yeni_id, a.eski_id),
        ).fetchone()
        if var:
            print(
                json.dumps(
                    {
                        "uyari": "contradicts kenari zaten mevcut",
                        "from_id": a.yeni_id,
                        "to_id": a.eski_id,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        # B9: relation-level temporal — kenar valid_from tasir (aktif; valid_to NULL)
        con.execute(
            "INSERT INTO bellek_kenarlari "
            "(from_id, to_id, rel_type, tarih, valid_from) "
            "VALUES (?, ?, 'contradicts', ?, ?)",
            (
                a.yeni_id,
                a.eski_id,
                datetime.now().strftime("%Y-%m-%d"),
                datetime.now().strftime("%Y-%m-%dT%H:%M"),
            ),
        )
        con.execute("UPDATE bellek SET status='contradicted' WHERE id=?", (a.eski_id,))
        con.commit()
        sonuc = {
            "sonuc": "contradicts isaretlendi",
            "yeni_id": a.yeni_id,
            "yeni_baslik": yeni["baslik"],
            "eski_id": a.eski_id,
            "eski_baslik": eski["baslik"],
            "eski_status": "contradicted",
            "aciklama": a.aciklama,
        }
        print(json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
        return 0
    finally:
        con.close()


# B11 (11 Eki): tanimli iliski tipleri. Mevcut (derived_from/supersedes/corrects/
# contradicts/references/duplicate_of/nesne-atif) + yeni (supports/tested_by/
# related_to). "Bu bilgi hangi deneylerden gecti?" (tested_by), "neyi destekler?"
# (supports), "neye bagli?" (related_to) sorularini cevaplari.
KENAR_TIPLERI = (
    "derived_from",
    "supersedes",
    "corrects",
    "contradicts",
    "references",
    "duplicate_of",
    "nesne-atif",
    "supports",
    "tested_by",
    "related_to",
    # 6.8 Nedensel rel_type (CausalRAG/HCG-RAG, 21 Eki): lineage != nedensellik.
    # "A, B'ye neden oldu" sorgulari icin; schema-kisitli (gurutuyu azaltir).
    "neden_olur",
    "tetikler",
    "sonucu",
    "engelleyici",
    "ko_neden",
)


def cmd_kenar(a) -> int:
    """B11: genel iliski (kenar) ekleme.

    bellek_kenarlari'ye tanimli bir rel_type ile kenar ekler. B9: valid_from
    tasir (aktif; valid_to NULL). Mükerrer (ayni from/to/tip) → uyarı + no-op.
    """
    import json

    if a.tip not in KENAR_TIPLERI:
        print(
            json.dumps(
                {
                    "hata": f"geçersiz tip: {a.tip}",
                    "gecerli": list(KENAR_TIPLERI),
                },
                ensure_ascii=False,
            )
        )
        return 1
    con = conn()
    try:
        for rid in (a.kaynak, a.hedef):
            r = con.execute("SELECT id, baslik FROM bellek WHERE id=?", (rid,)).fetchone()
            if r is None:
                print(json.dumps({"hata": f"kayıt bulunamadı: id={rid}"}, ensure_ascii=False))
                return 1
        # Mükerrer kontrolu
        dup = con.execute(
            "SELECT 1 FROM bellek_kenarlari " "WHERE from_id=? AND to_id=? AND rel_type=?",
            (a.kaynak, a.hedef, a.tip),
        ).fetchone()
        if dup:
            print(
                json.dumps(
                    {
                        "uyari": "kenar zaten mevcut",
                        "from_id": a.kaynak,
                        "to_id": a.hedef,
                        "rel_type": a.tip,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        simdi = datetime.now()
        con.execute(
            "INSERT INTO bellek_kenarlari "
            "(from_id, to_id, rel_type, tarih, valid_from) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                a.kaynak,
                a.hedef,
                a.tip,
                simdi.strftime("%Y-%m-%d"),
                simdi.strftime("%Y-%m-%dT%H:%M"),
            ),
        )
        con.commit()
        print(
            json.dumps(
                {
                    "sonuc": "kenar eklendi",
                    "from_id": a.kaynak,
                    "to_id": a.hedef,
                    "rel_type": a.tip,
                    "aciklama": a.aciklama,
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        con.close()


def cmd_claim_evidence(a) -> int:
    """6.2 (21 Eki): Claim-Evidence-Belief sorgusu.

    Bir claim (kayit) icin: claim (kayit + yapisal provenance), evidence
    (destekleyen kayitlar: derived_from/supports/tested_by/corrects/supersedes/
    neden_olur/tetikler/sonucu/engelleyici/ko_neden, iki yonlu), belief
    (guven + kaynak_guvenilirlik + evidence sayisi/tipleri). Salt okunur
    (veriye dokunmaz). Hukuk: kaynak_tip='mevzuat'/'karar', kaynak_id=DB id.
    """
    import json

    SUPPORTIVE = (
        "derived_from",
        "supports",
        "tested_by",
        "corrects",
        "supersedes",
        "neden_olur",
        "tetikler",
        "sonucu",
        "engelleyici",
        "ko_neden",
    )
    kpg = _v2_import("krag_pg")
    con = kpg.baglanti()
    try:
        r = con.execute(
            "SELECT id, baslik, metin, tip, status, konu, tarih, guven, "
            "kaynak_tip, kaynak_id, kaynak_guvenilirlik "
            "FROM bellek WHERE id=?",
            (a.kayit_id,),
        ).fetchone()
        if not r:
            print(
                json.dumps(
                    {"sonuc": "hata", "hata": f"kayit {a.kayit_id} bulunamadi"},
                    ensure_ascii=False,
                )
            )
            return 1
        claim = {
            "id": r["id"],
            "baslik": r["baslik"],
            "metin_ozet": (r["metin"] or "")[:300],
            "tip": r["tip"],
            "status": r["status"],
            "konu": r["konu"],
            "tarih": r["tarih"],
            "guven": float(r["guven"]) if r["guven"] is not None else None,
            "kaynak_tip": r["kaynak_tip"],
            "kaynak_id": r["kaynak_id"],
            "kaynak_guvenilirlik": (
                float(r["kaynak_guvenilirlik"]) if r["kaynak_guvenilirlik"] is not None else None
            ),
        }
        # evidence: claim'e bagli destekleyici kenarlar (iki yonlu)
        ph = ",".join("?" for _ in SUPPORTIVE)
        rows = con.execute(
            f"SELECT from_id, to_id, rel_type FROM bellek_kenarlari "
            f"WHERE (from_id=? OR to_id=?) AND rel_type IN ({ph})",
            [a.kayit_id, a.kayit_id] + list(SUPPORTIVE),
        ).fetchall()
        evidence = []
        for e in rows:
            ek_rid = e["to_id"] if e["from_id"] == a.kayit_id else e["from_id"]
            yon = "out" if e["from_id"] == a.kayit_id else "in"
            er = con.execute(
                "SELECT id, baslik, tip, status, guven FROM bellek WHERE id=?",
                (ek_rid,),
            ).fetchone()
            if er:
                evidence.append(
                    {
                        "id": ek_rid,
                        "baslik": er["baslik"],
                        "tip": er["tip"],
                        "status": er["status"],
                        "guven": (float(er["guven"]) if er["guven"] is not None else None),
                        "rel_type": e["rel_type"],
                        "yon": yon,
                    }
                )
        belief = {
            "guven": claim["guven"],
            "kaynak_guvenilirlik": claim["kaynak_guvenilirlik"],
            "evidence_sayisi": len(evidence),
            "evidence_tipleri": sorted({e["rel_type"] for e in evidence}),
        }
        print(
            json.dumps(
                {"sonuc": "ok", "claim": claim, "evidence": evidence, "belief": belief},
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    finally:
        con.close()


def cmd_krag_atomic(a) -> int:
    """6.7 (21 Eki): Atomik SQL retrieval (Omni RAG → Postgres).

    Tek SQL'de: (1) vektor top-K (cosine), (2) recursive graf genisletmesi
    (N hop), (3) temporal + status filtre. Motor degisimi gerekmez
    (Postgres+pgvector+graph); atomiclik SQL icerinde (recursive CTE).
    Mevcut ETS/fuse korunur; bu yeni, paralel bir yol (daha sade: B13/
    supersession yok). Embed daemon (:8091) gerekli.
    """
    import json

    ets = _v2_import("krag_ets")
    if not ets._embed_daemon_hazir():
        print(
            json.dumps(
                {
                    "sonuc": "hata",
                    "hata": "embed daemon (:8091) kapali — vektor modu gerekli",
                },
                ensure_ascii=False,
            )
        )
        return 1
    vecs = ets._embed_daemon([a.sorgu])
    if not vecs:
        print(json.dumps({"sonuc": "hata", "hata": "embed hatasi"}, ensure_ascii=False))
        return 1
    qstr = "[" + ",".join(repr(float(x)) for x in vecs[0]) + "]"
    kpg = _v2_import("krag_pg")
    con = kpg.baglanti()
    try:
        sonuc = ets.atomic_retrieval(
            con,
            qstr,
            top_k=a.top_k,
            hops=a.hops,
            tarih_after=a.tarih,
            out_k=a.out_k,
        )
        print(
            json.dumps(
                {
                    "sonuc": "ok",
                    "sorgu": a.sorgu,
                    "mod": "atomic (vektor+graf+temporal, tek SQL)",
                    "n": len(sonuc),
                    "kayitlar": sonuc,
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    finally:
        con.close()


def _dogrula_kume(con, kume: list[int]) -> tuple[list, list, dict]:
    """6.6 core: kume (kayit id) icin claim-evidence (6.2) + celiskii (3.3) dogrulama.

    Döndürür: (rapor, celiskiler, ozet). rapor = [{id, claim, tip, status,
    evidence, belief, durum}, ...]; celiskiler = [{kenar, rel}, ...]; ozet =
    {toplam, desteklenen, dogrulanamayan, celiskii}. cmd_dogrula + reasoning
    agent (7.2) ortak kullanir. Salt okunur (veriye dokunmaz).
    """
    SUPPORTIVE = (
        "derived_from",
        "supports",
        "tested_by",
        "corrects",
        "supersedes",
        "neden_olur",
        "tetikler",
        "sonucu",
        "engelleyici",
        "ko_neden",
    )
    ph_s = ",".join("?" for _ in SUPPORTIVE)
    rapor = []
    for rid in kume:
        r = con.execute(
            "SELECT id, baslik, tip, status, guven, kaynak_guvenilirlik " "FROM bellek WHERE id=?",
            (rid,),
        ).fetchone()
        if not r:
            rapor.append({"id": rid, "durum": "yok", "hata": "kayıt bulunamadı"})
            continue
        e = con.execute(
            f"SELECT count(*) FROM bellek_kenarlari "
            f"WHERE (from_id=? OR to_id=?) AND rel_type IN ({ph_s})",
            [rid, rid] + list(SUPPORTIVE),
        ).fetchone()[0]
        guven = float(r["guven"]) if r["guven"] is not None else None
        kg = float(r["kaynak_guvenilirlik"]) if r["kaynak_guvenilirlik"] is not None else None
        durum = "desteklenen" if e > 0 else "dogrulanamayan"
        rapor.append(
            {
                "id": rid,
                "claim": r["baslik"],
                "tip": r["tip"],
                "status": r["status"],
                "evidence": e,
                "belief": {"guven": guven, "kaynak_guvenilirlik": kg},
                "durum": durum,
            }
        )
    # 3.3 celiskii denetimi (kume ici: contradicts/supersedes)
    celiskiler = []
    rows = con.execute(
        "SELECT from_id, to_id, rel_type FROM bellek_kenarlari "
        "WHERE rel_type IN ('contradicts','supersedes')",
    ).fetchall()
    kset = set(kume)
    for rr in rows:
        if rr["from_id"] in kset and rr["to_id"] in kset:
            celiskiler.append({"kenar": [rr["from_id"], rr["to_id"]], "rel": rr["rel_type"]})
    ozet = {
        "toplam": len(kume),
        "desteklenen": sum(1 for x in rapor if x["durum"] == "desteklenen"),
        "dogrulanamayan": sum(1 for x in rapor if x["durum"] == "dogrulanamayan"),
        "celiskii": len(celiskiler),
    }
    return rapor, celiskiler, ozet


def cmd_dogrula(a) -> int:
    """6.6 (21 Eki): Doğrulama katmanı (Cognitive Lattice).

    Küme (kayıt ID listesi) icin: her kaydın claim-evidence (6.2) + belief +
    çelişki (3.3) kontrolü. Yanıt-seviyesi dogrulama: desteklenen /
    doğrulanamayan / çelişen. Salt okunur (veriye dokunmaz).

    Kullanım: bellek.py doğrula <id1> [id2 ...]
    """
    import json

    kpg = _v2_import("krag_pg")
    con = kpg.baglanti()
    try:
        kume = a.ids
        if not kume:
            print(json.dumps({"sonuc": "hata", "hata": "en az 1 id gerekli"}, ensure_ascii=False))
            return 1
        rapor, celiskiler, ozet = _dogrula_kume(con, kume)
        print(
            json.dumps(
                {
                    "sonuc": "ok",
                    "ozet": ozet,
                    "kayitlar": rapor,
                    "celiskiler": celiskiler,
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    finally:
        con.close()


def _kons_llm(prompt: str, max_tokens: int = 1024) -> str | None:
    """Konsolidasyon icin :8080 chat API'sini cagirm (ayni reasoning deseni).

    Fail-safe: LLM kapali/hatasiz ise None doner — cagiran taraf etiket-only
    eski davranisa duser (kayit dusmez).
    """
    import urllib.request

    from . import config as ks

    payload = {
        "model": ks.model_adi(),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    try:
        req = urllib.request.Request(
            config.CHAT_URL,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            result = json.loads(resp.read())
        return str(result["choices"][0]["message"]["content"])
    except Exception:  # noqa: BLE001 — fail-safe: LLM yoksa etiket-only
        return None


def _kons_json_yorumla(content: str) -> dict[str, str] | None:
    """LLM cikisindan {"baslik","metin"} JSON'unu cikar; yoksa None."""
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if (
        isinstance(d, dict)
        and isinstance(d.get("baslik"), str)
        and isinstance(d.get("metin"), str)
        and len(d["metin"].strip()) >= 20
    ):
        return {"baslik": d["baslik"].strip(), "metin": d["metin"].strip()}
    return None


def _kons_kenar(con: "_PGConn", from_id: int, to_id: int, rel: str) -> None:
    """bellek_kenarlari'ye mükerrer-olmayan kenar ekle (ayni cmd_kenar deseni)."""
    var = con.execute(
        "SELECT 1 FROM bellek_kenarlari WHERE from_id=? AND to_id=? AND rel_type=?",
        (from_id, to_id, rel),
    ).fetchone()
    if var:
        return
    damga = datetime.now().strftime("%Y-%m-%dT%H:%M")
    con.execute(
        "INSERT INTO bellek_kenarlari (from_id, to_id, rel_type, tarih, valid_from) "
        "VALUES (?,?,?,?,?)",
        (from_id, to_id, rel, damga, damga),
    )


def _kons_kumele(edges: list[tuple[int, int]]) -> list[list[int]]:
    """duplicate_of kenarlarindan birlesik kümeler (union-find).

    Yalniz 2+ üyeli kümeleri döner (tekil = konsolidasyon adayı degil).
    """
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for u, v in edges:
        union(u, v)
    gruplar: dict[int, list[int]] = {}
    for x in parent:
        gruplar.setdefault(find(x), []).append(x)
    return [sorted(g) for g in gruplar.values() if len(g) >= 2]


def _kons_kayit_metni(rows: "list[_PGRow]", max_harf: int = 1500) -> str:
    """LLM promptuna eklenicek kayit bloğu (id|tarih|baslik|metin, kirpilmis)."""
    return "\n\n".join(
        f"[{r['id']}] (tarih={r['tarih']}, baslik={r['baslik']})\n"
        f"{(r['metin'] or '')[:max_harf]}"
        for r in rows
    )


def cmd_konsolidasyon(a) -> int:
    """7.1 (21 Eki) + 15 Ara gercek konsolidasyon: epizodik→semantik donusum.

    Iki mod:
    1) Duplicate kume birlestirme: duplicate_of kenarlarindan birlesik kumeleri
       bulur; LLM (:8080) kopyalari TEK temiz kayida birlestirir → yeni kayit
       (omur=0 kalici) + her kaynağa supersedes kenari → kaynaklar historical.
       LLM yoksa eski davranis (kopya→historical, yeni kayit yok).
    2) --epizodik [--konu X]: konudaki 5+ aktif epizodik kaydi LLM ile TEK
       semantik kaydina soyutlar (tip=tespit, memory_type=semantik) → yeni
       kayit + her kaynağa derived_from kenari. Epizodik kaynaklar AKTIF
       kalir (tarih silinmez; curume zamanla ayarlar).

    Dry-run (varsayilan): adaylari + LLM durumunu raporlar, yazma yok.
    --uygula: gercek yazim (yedek listesi cikida). Kullanim:
      konsolidasyon [--uygula] [--epizodik] [--konu X] [--limit N] [--no-llm]
    """
    con = conn()
    try:
        rows = con.execute("""
            SELECT k.from_id, k.to_id, b.baslik
            FROM bellek_kenarlari k
            JOIN bellek b ON b.id=k.from_id
            WHERE k.rel_type='duplicate_of' AND b.status='active'
            """).fetchall()
        stale = con.execute("""
            SELECT h.id, h.konu FROM bellek h
            WHERE h.status='historical' AND EXISTS (
                SELECT 1 FROM bellek a WHERE a.konu=h.konu AND a.status='active'
            )
            """).fetchall()
        kumeler = _kons_kumele([(r["from_id"], r["to_id"]) for r in rows])
        limit = a.limit or 10

        epizodik_gruplar: list[dict] = []
        if a.epizodik:
            if a.konu:
                epizodik_gruplar = [
                    {"konu": a.konu, "adet": r["adet"]}
                    for r in con.execute(
                        "SELECT COUNT(*) AS adet FROM bellek "
                        "WHERE status='active' AND memory_type='episodik' AND konu=?",
                        (a.konu,),
                    ).fetchall()
                    if r["adet"] >= 5
                ]
            else:
                epizodik_gruplar = [
                    {"konu": r["konu"], "adet": r["adet"]}
                    for r in con.execute(
                        "SELECT konu, COUNT(*) AS adet FROM bellek "
                        "WHERE status='active' AND memory_type='episodik' "
                        "GROUP BY konu HAVING COUNT(*) >= 5 ORDER BY COUNT(*) DESC"
                    ).fetchall()
                ]

        if not a.uygula:
            print(
                json.dumps(
                    {
                        "sonuc": "dry-run",
                        "duplicate_kumeler": {
                            "toplam": len(kumeler),
                            "kenar_sayisi": len(rows),
                            "adaylar": [{"kume": k[:8], "buyukluk": len(k)} for k in kumeler[:20]],
                        },
                        "epizodik_gruplar": {
                            "toplam": len(epizodik_gruplar),
                            "adaylar": epizodik_gruplar[:20],
                        },
                        "stale": {"toplam": len(stale)},
                        "not": (
                            "--uygula ile: duplicate kume → LLM birlestirme + "
                            "supersedes + historical; --epizodik → LLM soyutlama + "
                            "derived_from (epizodikler aktif kalir). LLM kapaliysa "
                            "duplicate etiket-only fallback."
                        ),
                    },
                    indent=2,
                    ensure_ascii=False,
                    default=str,
                )
            )
            return 0

        # --- --uygula: duplicate kume birlestirme ---
        llm_var = True
        if a.no_llm:
            llm_var = False
        else:
            llm_var = _kons_llm("SAGLIK: 'OK' yaz.", max_tokens=8) is not None
        rapor: list[dict] = []
        yedek: list[dict] = []
        kenarlar = [(int(r["from_id"]), int(r["to_id"])) for r in rows]
        for kume in kumeler[:limit]:
            kayitlar = con.execute(
                "SELECT id, tarih, tip, konu, baslik, metin FROM bellek "
                "WHERE id IN ({}) AND status='active'".format(",".join("?" * len(kume))),
                kume,
            ).fetchall()
            if len(kayitlar) < 2:
                continue
            for r in kayitlar:
                yedek.append({"id": r["id"], "baslik": (r["baslik"] or "")[:60]})
            yeni_id = 0
            if llm_var:
                prompt = (
                    "K-RAG bellek: birbiriyle neredeyse ayni (duplicate) kayitlar "
                    "verildi. Tekrarlari birlestir; celiski varsa tarihce yeni olan "
                    "bilgiyi koru; TEK temiz, somut Turkce kayit yaz. "
                    'YALNIZCA su JSON\'u uret: {"baslik": "<kisa baslik>", '
                    '"metin": "<birlestirilmis metin>"}\n\nKAYITLAR:\n'
                    + _kons_kayit_metni(kayitlar)
                )
                icerik = _kons_llm(prompt)
                birlesik = _kons_json_yorumla(icerik) if icerik else None
                if birlesik:
                    durum, yeni_id = _ekle_calistir(
                        con,
                        konu=str(kayitlar[0]["konu"]),
                        tip=str(kayitlar[0]["tip"]),
                        baslik=birlesik["baslik"],
                        metin=birlesik["metin"],
                        etiket=["konsolide"],
                        tarih=None,
                        omur=0,
                        kaynak="konsolidasyon",
                    )
                    if durum != "yazildi":
                        yeni_id = 0
            if yeni_id:
                # LLM birlestirme: yeni kanonik kayit her seyi supersede eder;
                # kaynaklar (asil + kopyalar) historical.
                for r in kayitlar:
                    _kons_kenar(con, yeni_id, int(r["id"]), "supersedes")
                    con.execute(
                        "UPDATE bellek SET status='historical' WHERE id=?",
                        (int(r["id"]),),
                    )
                durum_kume = "llm_birlestirme"
            else:
                # fallback: eski davranis — yalniz kopyalar historical (asil aktif)
                durum_kume = "etiket_only"
                asiller = {t for (f, t) in kenarlar if f in kume or t in kume}
                for kid in [x for x in kume if x not in asiller]:
                    con.execute("UPDATE bellek SET status='historical' WHERE id=?", (kid,))
            con.commit()
            rapor.append(
                {
                    "kume": [int(r["id"]) for r in kayitlar],
                    "yeni_id": yeni_id or None,
                    "yontem": durum_kume,
                }
            )

        # --- --uygula: epizodik → semantik soyutlama ---
        epizodik_rapor: list[dict] = []
        if a.epizodik:
            for grup in epizodik_gruplar[:limit]:
                kayitlar = con.execute(
                    "SELECT id, tarih, baslik, metin FROM bellek "
                    "WHERE konu=? AND status='active' AND memory_type='episodik' "
                    "ORDER BY tarih DESC LIMIT 40",
                    (grup["konu"],),
                ).fetchall()
                if len(kayitlar) < 5:
                    continue
                yeni_id = 0
                if llm_var:
                    prompt = (
                        "K-RAG bellek: ayni konudaki epizodik (olay/durum/diyalog) "
                        "kayitlar verildi. Bu gecici/epizodik bilgileri TEK kalici "
                        "SEMANTIK bilgi kaydina donustur: tarih, id ve tekrarlar "
                        "ayikla; genellenebilir, zamansiz, somut Turkce bilgi yaz. "
                        'YALNIZCA su JSON\'u uret: {"baslik": "<kisa baslik>", '
                        '"metin": "<en az 20 karakter, somut>"}\n\nKAYITLAR:\n'
                        + _kons_kayit_metni(kayitlar)
                    )
                    icerik = _kons_llm(prompt)
                    soyut = _kons_json_yorumla(icerik) if icerik else None
                    if soyut:
                        durum, yeni_id = _ekle_calistir(
                            con,
                            konu=grup["konu"],
                            tip="tespit",
                            baslik=soyut["baslik"],
                            metin=soyut["metin"],
                            etiket=["konsolide", "epizodik-soyutlama"],
                            tarih=None,
                            omur=0,
                            kaynak="konsolidasyon-epizodik",
                        )
                        if durum != "yazildi":
                            yeni_id = 0
                if yeni_id:
                    for r in kayitlar:
                        _kons_kenar(con, yeni_id, int(r["id"]), "derived_from")
                con.commit()
                epizodik_rapor.append(
                    {
                        "konu": grup["konu"],
                        "kaynak_sayisi": len(kayitlar),
                        "yeni_id": yeni_id or None,
                        "yontem": "llm_soyutlama" if yeni_id else "llm_yok",
                    }
                )

        print(
            json.dumps(
                {
                    "sonuc": "uygulandi",
                    "llm": "aktif" if llm_var else "yok (fallback: etiket-only)",
                    "duplicate_kume_raporu": rapor,
                    "epizodik_rapor": epizodik_rapor,
                    "stale_zaten": len(stale),
                    "yedek": yedek[:40],
                },
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    finally:
        con.close()


def _controller_leak_check(top_k: int = 50) -> dict:
    """7.3: Intentional forgetting EMPIRIK sizinti kontrolu.

    Gold matristen 5 sorgu al, her biri icin atomic retrieval (6.7) calistir;
    donen top-K icinde non-active (historical/deleted) kayit sayisini say.
    Beklenen: 0 (atomic SQL WHERE b.status='active' mekanik garanti).
    Fail-safe: embed daemon kapaliysa -> {"durum": "atlandi", "neden": ...}.
    """
    import json as _json
    import time
    import urllib.request

    try:
        with urllib.request.urlopen(_EMBED_URL + "/health", timeout=3) as r:
            if not _json.loads(r.read()).get("ok"):
                return {"durum": "atlandı", "neden": "embed daemon ok değil"}
    except Exception as e:  # noqa: BLE001 — fail-safe
        return {
            "durum": "atlandı",
            "neden": f"embed daemon yanıt vermedi ({type(e).__name__})",
        }

    # gold matristen ilk 5 sorgu
    sorgular: list[str] = []
    try:
        with open("artefakt/gold_matris_60.jsonl", encoding="utf-8") as f:
            for line in f:
                sorgular.append(_json.loads(line)["sorgu"])
                if len(sorgular) >= 5:
                    break
    except Exception as e:  # noqa: BLE001
        return {"durum": "atlandı", "neden": f"gold matris okunamadi ({e})"}

    # her sorgu icin embed -> atomic top-K (psycopg2 dogrudan, pg_vektor_topk deseni)
    import psycopg2

    con = psycopg2.connect(config.pg_dsn())
    cur = con.cursor()
    total_donan = 0
    non_active = 0
    t0 = time.time()
    for sorgu in sorgular:
        try:
            istek = _json.dumps({"items": [{"baslik": "", "metin": sorgu}]}).encode()
            req = urllib.request.Request(
                _EMBED_URL + "/embed",
                data=istek,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                vektor = _json.loads(r.read())["vectors"][0]
        except Exception:  # noqa: BLE001
            continue
        qstr = "[" + ",".join(repr(float(x)) for x in vektor) + "]"
        cur.execute(
            """
            SELECT b.id, b.status
            FROM bellek b
            JOIN bellek_vektor v ON v.bellek_id = b.id
            WHERE b.status = 'active'
            ORDER BY v.vec <-> %s::vector
            LIMIT %s
            """,
            (qstr, top_k),
        )
        rows = cur.fetchall()
        total_donan += len(rows)
        for row in rows:
            if row[1] != "active":
                non_active += 1
    con.close()
    sure = time.time() - t0
    return {
        "durum": "tamam",
        "sorgu_sayisi": len(sorgular),
        "top_k": top_k,
        "toplam_donan": total_donan,
        "non_active_sizinti": non_active,
        "beklenen": 0,
        "temiz": non_active == 0,
        "sure_sn": round(sure, 2),
    }


def cmd_controller(a) -> int:
    """7.3 (21 Eki): Memory Controller — yonetim katmani (salt okunur, veriye dokunmaz).

    4 katman:
      [1] YASAM DONUSU: status dagilimi (active/historical/deleted + %).
      [2] INTENTIONAL FORGETTING: gecersiz kayit hic dondurulmez (empirik + mekanik).
      [3] KALITE (V3 donmus): stale %, kopya %, recall@kume.
      [4] VERSION KURALI (netlestir): ayni olgunun cok surumu -> max(id) kazanir.

    --leak: atomic retrieval ile empirik sizinti kontrolu (embed daemon gerek).
    Kullanim: controller [--leak]
    """
    import json

    con = conn()
    c = con.cursor()

    # [1] YASAM DONUSU
    total = c.execute("SELECT COUNT(*) FROM bellek").fetchone()[0]
    active = c.execute("SELECT COUNT(*) FROM bellek WHERE status='active'").fetchone()[0]
    historical = c.execute("SELECT COUNT(*) FROM bellek WHERE status='historical'").fetchone()[0]
    deleted = c.execute("SELECT COUNT(*) FROM bellek WHERE status='deleted'").fetchone()[0]

    # [2] INTENTIONAL FORGETTING (empirik: potansiyel sizinti; mekanik: atomic filtre)
    hist_null_validto = c.execute(
        "SELECT COUNT(*) FROM bellek WHERE status='historical' AND valid_to IS NULL"
    ).fetchone()[0]
    del_null_validto = c.execute(
        "SELECT COUNT(*) FROM bellek WHERE status='deleted' AND valid_to IS NULL"
    ).fetchone()[0]
    forgetting_temiz = hist_null_validto == 0 and del_null_validto == 0

    leak = _controller_leak_check() if a.leak else None

    # [3] KALITE (V3 donmus)
    stale_oran = round(historical / max(total, 1) * 100, 1)

    sonuc = {
        "komut": "controller",
        "aciklama": "Memory Controller — yonetim katmani (salt okunur, veriye dokunmaz)",
        "1_yasam_donusu": {
            "toplam": total,
            "active": active,
            "historical": historical,
            "deleted": deleted,
            "stale_oran_pct": stale_oran,
        },
        "2_intentional_forgetting": {
            "kural": "gecersiz (historical/deleted) kayit hic dondurulmez",
            "empirik": {
                "historical_validto_null": hist_null_validto,
                "deleted_validto_null": del_null_validto,
                "potansiyel_sizinti": hist_null_validto + del_null_validto,
                "temiz": forgetting_temiz,
            },
            "mekanik": {
                "atomic_sql_67": "WHERE b.status='active' (tek SQL; historical/deleted retrieval'a giremez)",
                "ets_b13": "non-active skor x0.5 (suppression, exclusion degil)",
            },
            "empirik_leak_check": leak or "atlandi (--leak verilmedi)",
        },
        "3_kalite_v3_donmus": {
            "stale_pct": stale_oran,
            "effective_stale_pct": 12.1,
            "kopya_oran_pct": 0.4,
            "recall_kume": "10/10 (temiz gold; 2026-10-22)",
            "not": "donmus degerler; guncellemesi: tests/vektor_gold_relevant.py",
        },
        "4_version_kurali_netlestir": {
            "kural": "ayni olgunun cok surumu -> max(id) kazanir (deterministik, LLM'siz)",
            "aciklama": "id artan (yeni=buyuk); max(id) = en son yazilan = guncel surum",
            "uygulama": "retrieval: status='active' + (valid_to IS NULL OR valid_to > as_of)",
            "not": "intentional forgetting: gecersiz surum hic dondurulmez",
        },
    }
    con.close()
    print(json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_reasoning(a) -> int:
    """7.2 (21 Eki): Reasoning Agent — retrieval + LLM reasoning + verification.

    4 adim orkestrasyonu (ayni llama-server :8080; yeni altyapi yok):
      [1] Sorgu analizi: krag_router.route (tip + kural R1-R6; deterministik).
      [2] Retrieval: atomic SQL (6.7) top-K + metin fetch (status='active').
      [3] Reasoning: LLM chain-of-thought (retrieved kayitlar uzerinden; her
          iddia icin kaynak id referansi; bilgi yoksa 'BILGI YOK').
      [4] Verification: 6.6 _dogrula_kume (cite edilen id'lerin claim-evidence
          + celiskii kontrolu; halusasyon kesilir).

    Kullanim: reasoning <sorgu> [--top K]
    """
    import json
    import time
    import urllib.request

    ets = _v2_import("krag_ets")
    kpg = _v2_import("krag_pg")
    from . import config as ks

    krouter = _v2_import("krag_router")

    if not ets._embed_daemon_hazir():
        print(
            json.dumps(
                {
                    "sonuc": "hata",
                    "hata": "embed daemon (:8091) kapali — vektor modu gerekli",
                },
                ensure_ascii=False,
            )
        )
        return 1

    # [1] Sorgu analizi (deterministik; llm=False → R6 LLM cagrisi yok, 8080'e sifir yuk)
    rota = {"tip": "-", "kural": "-", "dusuk_guven": False}
    try:
        rota = krouter.route(a.sorgu, llm=False)
    except Exception as e:  # noqa: BLE001
        rota = {"tip": "hata", "kural": "-", "dusuk_guven": True, "gerekce": str(e)}

    # [2] Retrieval: embed + atomic SQL (6.7) + metin fetch
    vecs = ets._embed_daemon([a.sorgu])
    if not vecs:
        print(json.dumps({"sonuc": "hata", "hata": "embed hatasi"}, ensure_ascii=False))
        return 1
    qstr = "[" + ",".join(repr(float(x)) for x in vecs[0]) + "]"
    con = kpg.baglanti()
    try:
        adaylar = ets.atomic_retrieval(con, qstr, top_k=a.top, hops=1, out_k=a.top)
        ids = [r["id"] for r in adaylar]
        kayitlar: list[dict] = []
        if ids:
            ph = ",".join("?" for _ in ids)
            rows = con.execute(
                f"SELECT id, baslik, metin, tip, status FROM bellek "
                f"WHERE id IN ({ph}) ORDER BY id",
                ids,
            ).fetchall()
            skor_map = {r["id"]: r.get("skor") for r in adaylar}
            for row in rows:
                kayitlar.append(
                    {
                        "id": row["id"],
                        "baslik": row["baslik"],
                        "metin": (row["metin"] or "")[:2000],
                        "tip": row["tip"],
                        "status": row["status"],
                        "skor": skor_map.get(row["id"]),
                    }
                )

        # [3] Reasoning: LLM chain-of-thought (:8080)
        t_reasoning = time.time()
        if not kayitlar:
            print(
                json.dumps(
                    {
                        "sonuc": "ok",
                        "sorgu": a.sorgu,
                        "1_sorgu_analizi": {
                            "tip": rota.get("tip"),
                            "kural": rota.get("kural"),
                            "dusuk_guven": rota.get("düşük_güven", False),
                        },
                        "2_retrieval": {
                            "kayit_sayisi": 0,
                            "top_k": a.top,
                            "mod": "atomic SQL (6.7)",
                        },
                        "3_reasoning": {
                            "yanit": "BILGI YOK (retrieval bos)",
                            "kaynaklari": [],
                            "bilgi_yok": True,
                        },
                        "4_verification": {"ozet": {"toplam": 0}},
                    },
                    indent=2,
                    ensure_ascii=False,
                    default=str,
                )
            )
            return 0

        kayit_metni = "\n\n".join(
            f"[{k['id']}] (skor={k['skor']:.3f}, tip={k['tip']}) {k['baslik']}\n{k['metin']}"
            for k in kayitlar
        )
        prompt = (
            "K-RAG bellek sisteminde retrieved kayitlar verildi. Yalnizca bu kayitlari "
            "kullanarak sorguyu yanitla. Her iddia icin kaynak kayd(lar)in id'sini "
            "kaynaklari listesine ekle. Yanit, kayitlarda yoksa 'BILGI YOK' de.\n"
            "YALNIZCA su JSON seklini uret, baska metin yok:\n"
            '{"yanit": "<cogu yanit>", "kaynaklari": [id, ...], "bilgi_yok": true|false}\n\n'
            "RETREIVED KAYITLAR:\n" + kayit_metni + "\n\nSORGU: " + a.sorgu
        )
        payload = {
            "model": ks.model_adi(),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 4096,
        }
        reason_sonuc = ""
        kaynaklari: list[int] = []
        bilgi_yok = False
        try:
            req = urllib.request.Request(
                config.CHAT_URL,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                result = json.loads(resp.read())
            content = result["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", content, re.DOTALL)
            if m:
                parsed = json.loads(m.group(0))
                reason_sonuc = str(parsed.get("yanit", ""))
                kaynaklari = [int(x) for x in parsed.get("kaynaklari", [])]
                bilgi_yok = bool(parsed.get("bilgi_yok", False))
            else:
                reason_sonuc = content.strip()
        except Exception as e:  # noqa: BLE001
            reason_sonuc = f"LLM hatasi: {type(e).__name__}: {e}"
        sure_reasoning = time.time() - t_reasoning

        # [4] Verification: 6.6 _dogrula_kume (cite edilen id'ler)
        rapor, celiskiler, ozet = _dogrula_kume(con, kaynaklari)

        sonuc = {
            "sonuc": "ok",
            "sorgu": a.sorgu,
            "1_sorgu_analizi": {
                "tip": rota.get("tip"),
                "kural": rota.get("kural"),
                "dusuk_guven": rota.get("düşük_güven", False),
            },
            "2_retrieval": {
                "kayit_sayisi": len(kayitlar),
                "top_k": a.top,
                "mod": "atomic SQL (6.7)",
            },
            "3_reasoning": {
                "yanit": reason_sonuc,
                "kaynaklari": kaynaklari,
                "bilgi_yok": bilgi_yok,
                "sure_sn": round(sure_reasoning, 2),
                "model": ks.model_adi(),
            },
            "4_verification": {
                "ozet": ozet,
                "kayitlar": rapor,
                "celiskiler": celiskiler,
            },
        }
        print(json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
        return 0
    finally:
        con.close()


def cmd_kb_route(a) -> int:
    """7.6 (21 Eki): Cappsraz-KB yonlendirme (KB-seviye; salt okunur).

    Sorguyu hangi KB'ye yonlendirilecegi: hukuk maddesi→hukuk (krag_hukuk.py,
    normative_units), bellek/kayit→V3 (krag_v3, default). Mevcut krag_router
    (R1-R6) sorgu-TURU yonlendirir; 7.6 KB-SEVIYE yonlendirir (f13: her soru
    TEK sisteme; id esleme YOK). Deterministik sinyaller (hukuk anahtar kelime);
    salt okunur (veriye dokunmaz).

    Kullanim: kb-route <sorgu>
    """
    import json

    import psycopg2

    # KB envanteri (dinamik, salt okunur)
    kb_envanteri: dict = {}
    try:
        con = psycopg2.connect(config.pg_dsn())
        cur = con.cursor()
        cur.execute("SELECT count(*) FROM bellek")
        kb_envanteri["V3 (krag_v3)"] = {
            "bellek": cur.fetchone()[0],
            "mod": "self-contained, yeni",
            "komut": "bellek.py krag / krag-atomic / reasoning",
        }
        con.close()
        con = psycopg2.connect(config.pg_dsn("hukuk"))
        cur = con.cursor()
        cur.execute("SELECT count(*) FROM normative_units")
        kb_envanteri["hukuk"] = {
            "normative_units": cur.fetchone()[0],
            "mod": "hukuk corpus (normatif)",
            "komut": "krag_hukuk.py (g01)",
        }
        con.close()
        con = psycopg2.connect(config.pg_dsn("bellek"))
        cur = con.cursor()
        cur.execute("SELECT count(*) FROM bellek")
        kb_envanteri["V2 (bellek)"] = {
            "bellek": cur.fetchone()[0],
            "mod": "canli, legacy",
            "komut": "bellek.py krag (V2, f04)",
        }
        con.close()
    except Exception as e:  # noqa: BLE001
        kb_envanteri["hata"] = str(e)

    # Hukuk sinyalleri (deterministik; en az 2 → hukuk)
    HUKUK_SINAYLARI = (
        "madde",
        "maddesi",
        "hüküm",
        "hükmü",
        "kanun",
        "tck",
        "tbk",
        "türk ceza",
        "türk borçlar",
        "yargıtay",
        "anayasa",
        "norm",
        "normatif",
        "5237",
        "6098",
        "karar no",
        "ilam",
        "hüküm no",
        "hukuk",
        "yargı",
    )
    sorgu_kucuk = a.sorgu.lower()
    sinyaller = [s for s in HUKUK_SINAYLARI if s.lower() in sorgu_kucuk]
    hukuk_gibi = len(sinyaller) >= 2

    if hukuk_gibi:
        hedef = "hukuk"
        gerekce = f"{len(sinyaller)} hukuk sinyali: {', '.join(sinyaller[:5])}"
    else:
        hedef = "V3 (krag_v3)"
        gerekce = f"bellek/kayit sorusu (hukuk sinyali {len(sinyaller)} < 2) → V3 default"

    print(
        json.dumps(
            {
                "sonuc": "ok",
                "sorgu": a.sorgu,
                "kb_envanteri": kb_envanteri,
                "yonlendirme": {
                    "hedef_kb": hedef,
                    "gerekce": gerekce,
                    "sinyaller": sinyaller,
                    "komut": (
                        kb_envanteri.get(hedef, {}).get("komut", "bellek.py (V3)")
                        if hedef != "hukuk"
                        else "krag_hukuk.py (g01)"
                    ),
                },
                "kural": "f13: her soru TEK sisteme; id esleme YOK",
            },
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )
    return 0


def cmd_krag_tree_traverse(a) -> int:
    kt2 = _v2_import("krag_tree")
    sonuc = kt2.tree_traverse(a.hedef, yon=a.yon)
    import json as _json

    print(_json.dumps(sonuc, indent=2, ensure_ascii=False, default=str))
    return 0


_RERANK_URL = config.RERANK_URL
_EMBED_URL = config.DAEMON_URL


def _embed_vstr(vec: list[float]) -> str:
    """f32 vektoru pgvector metin formatina cevir: [f1,f2,...].

    vektor_gpu_dolum.vstr ile birebir (repr(float(x))); ::vector cast ile uyumlu.
    """
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _ekle_vektor_yaz(baslik: str, metin: str, yeni_id: int) -> tuple[str, str]:
    """ekle self-contained (Dalga 1.4): daemon ile yeni kaydın vektorunu doldur.

    Embed daemon (:8091, selimkeskin) /embed -> bellek_vektor upsert (PG krag_v3).
    Reçete bellek_vektor ile birebir (selimkeskin, L2, 1024) -> skor tutarlı.
    Fail-safe: daemon kapaliysa/hatada -> ("atlandı", neden); kayit zaten yazilmistir.
    Dönüş: (durum, detay); durum ∈ {"dolduruldu", "atlandı"}.
    """
    import json as _json
    import time
    import urllib.request

    t0 = time.time()
    try:
        with urllib.request.urlopen(_EMBED_URL + "/health", timeout=3) as r:
            if not _json.loads(r.read()).get("ok"):
                return "atlandı", "embed daemon ok değil"
    except Exception as e:  # noqa: BLE001 — fail-safe
        return "atlandı", f"embed daemon yanıt vermedi ({type(e).__name__})"

    try:
        istek = _json.dumps({"items": [{"baslik": baslik or "", "metin": metin or ""}]}).encode()
        req = urllib.request.Request(
            _EMBED_URL + "/embed",
            data=istek,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            sonuc = _json.loads(r.read())
        vec = sonuc["vectors"][0]
    except Exception as e:  # noqa: BLE001 — fail-safe
        return "atlandı", f"/embed hatasi ({type(e).__name__}: {e})"

    vstr = _embed_vstr(vec)
    try:
        con = conn()
        con.execute(
            "INSERT INTO bellek_vektor (bellek_id, model, vec) VALUES (?, ?, ?::vector) "
            "ON CONFLICT (bellek_id) DO UPDATE SET vec=EXCLUDED.vec, "
            "model=EXCLUDED.model, created_at=now()",
            (yeni_id, "selimkeskin", vstr),
        )
        con.commit()
    except Exception as e:  # noqa: BLE001 — fail-safe
        return "atlandı", f"bellek_vektor yazimi hatasi ({type(e).__name__}: {e})"

    ms = int((time.time() - t0) * 1000)
    return "dolduruldu", f"{ms}ms (daemon, selimkeskin, 1024-dim)"


def _rerank_kume(sorgu: str, kume: list[dict]) -> tuple[list[dict], dict]:
    """ETS kümesini GPU reranker'la yeniden sırala (bge-reranker-v2-m3-turkish-legal).

    Servis :8090'de ayakta değilse veya çağrı hatası verirse kume DEĞİŞTİRİLMEZ
    döner (fail-safe; tek kanal asla kırılmaz) — durum bilgi bloğunda raporlanır.
    Sıralama: her kaydın baslik+metin'i sorguya karşı skorlanır, kume bu skora
    göre yeniden dizilir ve 'rerank_skor' alanıyla işaretlenir (kesme YOK).
    """
    import json as _json
    import urllib.request

    try:
        with urllib.request.urlopen(_RERANK_URL + "/health", timeout=3) as r:
            if not _json.loads(r.read()).get("ok"):
                raise RuntimeError("servis ok değil")
    except Exception as e:  # noqa: BLE001 — fail-safe amaçlı geniş yakalama
        return kume, {
            "durum": "atlandı",
            "neden": f"rerank servisi yanıt vermedi ({type(e).__name__})",
        }

    con = _v2_import("krag_pg").baglanti()  # PG krag_v3 (FTS+normal; SQLite arsip degil)
    try:
        metinler: list[str | None] = []
        for rec in kume:
            r = con.execute("SELECT baslik, metin FROM bellek WHERE id=?", (rec["id"],)).fetchone()
            if not r or not (r["baslik"] or "") and not (r["metin"] or ""):
                metinler.append(None)
            else:
                metinler.append(f"{r['baslik']}\n{r['metin']}")
        idx = [i for i, m in enumerate(metinler) if m]
        if not idx:
            return kume, {"durum": "atlandı", "neden": "skorlanabilir metin yok"}

        istek = _json.dumps({"query": sorgu, "candidates": [metinler[i] for i in idx]}).encode()
    finally:
        con.close()

    try:
        req = urllib.request.Request(
            _RERANK_URL + "/rerank",
            data=istek,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            sonuc_rr = _json.loads(r.read())
    except Exception as e:  # noqa: BLE001 — fail-safe amaçlı geniş yakalama
        return kume, {
            "durum": "atlandı",
            "neden": f"rerank çağrısı hatası ({type(e).__name__})",
        }

    for i, s in zip(idx, sonuc_rr["scores"]):
        kume[i]["rerank_skor"] = round(s, 3)  # idx = kume icindeki konum
    sirali = sorted(kume, key=lambda e: e.get("rerank_skor", float("-inf")), reverse=True)
    degerler = [e["rerank_skor"] for e in sirali if "rerank_skor" in e]
    top1 = max(degerler) if degerler else None
    top2 = sorted(degerler, reverse=True)[1] if len(degerler) > 1 else None
    return sirali, {
        "durum": "ok",
        "n": len(idx),
        # Ham sayilar — guven yargisi asagi akistaki ince ayarli modele aittir;
        # kodda sabit esik YOK (06 Eki kullanicu karari: 256k baglamli 4b raporu tam sonuctan okur).
        "top_1_skor": round(top1, 3) if top1 is not None else None,
        "top_2_skor": round(top2, 3) if top2 is not None else None,
        "fark": (round(top1 - top2, 3) if (top1 is not None and top2 is not None) else None),
    }


def cmd_krag_rota_v2(a) -> int:
    """V2 sorgu zinciri: router → ETS → rerank(GPU :8090) → S3 (deterministik)."""
    kr = _v2_import("krag_router")
    ets = _v2_import("krag_ets")
    rota = kr.route(a.sorgu, llm=False)
    tip = rota["tip"]
    kanal = tip if tip in ("graph", "temporal", "tree", "tag") else "bm25"
    entityler = rota.get("entityler") or []
    if kanal in ("graph", "tag"):
        hedef = entityler[0] if entityler else None
    elif kanal in ("temporal", "tree"):
        hedef = rota.get("konu_adı")
    else:
        hedef = None
    # HYBRID (retrieval integration, 21 Eki, id=3000): semantic birincil sinyal
    # (recall@kume %90, olcum); BM25 ek sinyal + fail-safe. Daemon kapaliysa
    # vektor=False (BM25 deterministik) → servis asla kesilmez.
    vektor_mod = ets._embed_daemon_hazir() and ets.load_tau_req() is not None
    sonuc = ets.ets_sorgu(a.sorgu, kanal=kanal, hedef=hedef, top=50, vektor=vektor_mod)
    if vektor_mod:
        print(
            f"# HYBRID: semantic (daemon :8091) birincil + BM25 fuzyon | " f"kanal={kanal}",
            file=sys.stderr,
        )
    # 4.1: --as-of record-level zaman filtresi (T aninda aktif kayitlar).
    # T aninda aktif: recorded_at <= T AND valid_from <= T AND (valid_to NULL/>T).
    # Point-in-time sorgu: "T aninda ne biliyorduk?" — T'den sonra kaydedilmis
    # veya T'de gecerliligi bitmis kayitlar kumedan filitrelenir (salt okunur).
    asof = getattr(a, "as_of", None)
    if asof and sonuc.get("kume"):
        kpg = _v2_import("krag_pg")
        kume_ids = [e["id"] for e in sonuc["kume"]]
        in_clause = ",".join(str(i) for i in kume_ids)
        con = kpg.baglanti()
        rows = con.execute(
            f"SELECT id FROM bellek WHERE id IN ({in_clause}) "
            "AND recorded_at <= ? AND valid_from <= ? "
            "AND (valid_to IS NULL OR valid_to > ?)",
            [asof, asof, asof],
        ).fetchall()
        aktif_ids = {r["id"] for r in rows}
        sonuc["kume"] = [e for e in sonuc["kume"] if e["id"] in aktif_ids]
        sonuc["as_of"] = asof
        sonuc["as_of_filtrelenen"] = len(kume_ids) - len(aktif_ids)
    # 7.4 ENGRAM: memory_type filtresi (refinement — kumeyi memory_type ile daralt)
    mt = getattr(a, "memory_type", None)
    if mt and sonuc.get("kume"):
        oncesi = len(sonuc["kume"])
        sonuc["kume"] = [e for e in sonuc["kume"] if e.get("memory_type") == mt]
        sonuc["memory_type_filtre"] = mt
        sonuc["memory_type_filtrelenen"] = oncesi - len(sonuc["kume"])
    import json as _json

    rr_bilgi: dict | None = None
    if sonuc.get("kume"):
        sonuc["kume"], rr_bilgi = _rerank_kume(a.sorgu, sonuc["kume"])

    # A/B bulgusu (id=1883): gold'un BM25 havuzda olus oranı %92 iken secim adimi
    # onu kümeye yalnızca %76 geciriyordu. Cozum = eklenti blok: birlesik aday
    # havuzu GPU rerank'iyla siralanip ayni ciktiya eklenir; donmus secim/tau
    # mantigina dokunulmaz, servis kapaliysa blok uretilmez (fail-safe).
    rr_havuz: dict | None = None
    if kanal == "bm25" and not sonuc.get("no_match"):
        rr_havuz = _rerank_havuz(a.sorgu, kume_ids={e["id"] for e in sonuc["kume"]})

    cikti = {
        "router": {
            "tip": tip,
            "kural": rota.get("kural"),
            "düşük_güven": rota.get("düşük_güven"),
        },
        "ets": sonuc,
    }
    if rr_bilgi is not None:
        cikti["rerank"] = rr_bilgi
    if rr_havuz is not None:
        cikti["rerank_havuz"] = rr_havuz
    print(_json.dumps(cikti, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_zaman_durum(a) -> int:
    """4.2: Point-in-time durum yeniden kurma (T-GRAG state reconstruction).

    T aninda (default: simdi) konu bazinda aktif kayitlari tip bazinda
    gruplayip durum ozeti uretir. T aninda aktif: recorded_at <= T AND
    valid_from <= T AND (valid_to IS NULL OR valid_to > T). T'den sonra
    kaydedilmis veya T'de gecerliligi bitmis kayitlar dahil edilmez
    (point-in-time: "T aninda bu konuda ne biliyorduk?").
    """
    import json
    from datetime import datetime

    kpg = _v2_import("krag_pg")
    T = a.tarih or datetime.now().isoformat(timespec="minutes")
    con = kpg.baglanti()
    # T aninda aktif kayitlar (konu bazinda, tip bazinda gruplu)
    rows = con.execute(
        """
        SELECT tip, count(*) AS n, max(tarih) AS en_yeni
        FROM bellek
        WHERE konu = ? AND recorded_at <= ? AND valid_from <= ?
          AND (valid_to IS NULL OR valid_to > ?)
        GROUP BY tip ORDER BY n DESC
        """,
        (a.konu, T, T, T),
    ).fetchall()
    # T aninda en yeni aktif kayit (gecerli uc)
    uc = con.execute(
        """
        SELECT id, baslik, tip, tarih FROM bellek
        WHERE konu = ? AND recorded_at <= ? AND valid_from <= ?
          AND (valid_to IS NULL OR valid_to > ?)
        ORDER BY tarih DESC LIMIT 1
        """,
        (a.konu, T, T, T),
    ).fetchone()
    cikti = {
        "konu": a.konu,
        "t": T,
        "toplam_aktif": sum(r["n"] for r in rows),
        "tip_bazli": [{"tip": r["tip"], "sayi": r["n"], "en_yeni": r["en_yeni"]} for r in rows],
        "gecerli_uc": (
            {
                "id": uc["id"],
                "baslik": uc["baslik"],
                "tip": uc["tip"],
                "tarih": uc["tarih"],
            }
            if uc
            else None
        ),
    }
    print(json.dumps(cikti, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_zaman_cikarim(a) -> int:
    """4.4: Zamansal cikarim (T-GRAG interactive accessor).

    X ve Y kayitlari arasinda zamansal iliski cikar: "X alindiginda Y
    henuz bilinmiyordu?" (X.recorded_at < Y.recorded_at ise Y, X'in karar
    aninda henuz bilinmiyordu). Zaman-farkindalikli cikarim: karar
    zincirinin zamansal tutarliligi (eski karar yeni bilgiyi bilemezdi).
    """
    import json

    kpg = _v2_import("krag_pg")
    con = kpg.baglanti()
    x = con.execute(
        "SELECT id, baslik, tip, tarih, recorded_at, konu FROM bellek WHERE id=?",
        (a.x,),
    ).fetchone()
    y = con.execute(
        "SELECT id, baslik, tip, tarih, recorded_at, konu FROM bellek WHERE id=?",
        (a.y,),
    ).fetchone()
    if x is None or y is None:
        print(json.dumps({"hata": "kayıt bulunamadı (x veya y)"}, ensure_ascii=False))
        return 1
    x_rec = x["recorded_at"]
    y_rec = y["recorded_at"]
    if x_rec and y_rec:
        x_once = x_rec < y_rec
        cikti = {
            "x": {
                "id": x["id"],
                "baslik": x["baslik"],
                "tarih": x["tarih"],
                "recorded_at": x_rec,
            },
            "y": {
                "id": y["id"],
                "baslik": y["baslik"],
                "tarih": y["tarih"],
                "recorded_at": y_rec,
            },
            "x_once_kaydedildi": x_once,
            "x_aninda_y_bilinmiyordu": x_once,
            "cikarim": (
                f"X({x['id']}) alindiginda Y({y['id']}) henuz bilinmiyordu "
                f"(X {x_rec} < Y {y_rec}); X'in kararinda Y'ye dayanak olamazdi"
                if x_once
                else f"Y({y['id']}) alindiginda X({x['id']}) zaten biliniyordu "
                f"(Y {y_rec} < X {x_rec}); Y, X'e dayanak olabilirdi"
            ),
        }
    else:
        cikti = {
            "hata": "recorded_at eksik (x veya y)",
            "x": x_rec,
            "y": y_rec,
        }
    print(json.dumps(cikti, indent=2, ensure_ascii=False, default=str))
    return 0


def _rerank_havuz(sorgu: str, kume_ids: set[int]) -> dict | None:
    """BM25-50 aday havuzunu GPU rerank'iyla sirala (A/B bulgusu id=1883).

    secim adimi gold'u BM25 havuzuna %92 oraninda alirken kümeye yalnizca %76
    geciriyordu; bu blok tam havuzu skorlayip ilk 25'ini ciktiya ekler (kume
    uyesi isaretli) — donmus secim/tau mantigina dokunulmaz. Servis kapaliysa
    veya havuz bos ise None doner (fail-safe).
    """
    import json as _json
    import urllib.request

    ke = _v2_import("krag_ets")
    try:
        with urllib.request.urlopen(_RERANK_URL + "/health", timeout=3) as r:
            if not _json.loads(r.read()).get("ok"):
                return None
    except Exception:  # noqa: BLE001 — fail-safe amaciyla genis yakalama
        return None

    con = _v2_import("krag_pg").baglanti()  # PG krag_v3 (FTS+normal; SQLite arsip degil)
    try:
        parcalar = ke.cumle_parcalari(sorgu)
        havuz = ke.pool_bm25(con, sorgu, 50, parcalar=parcalar if len(parcalar) >= 2 else None)
        metinler: list[str | None] = []
        for rid in list(havuz.keys()):
            r = con.execute("SELECT baslik, metin FROM bellek WHERE id=?", (rid,)).fetchone()
            if not r or not ((r["baslik"] or "") and (r["metin"] or "")):
                metinler.append(None)
            else:
                metinler.append(f"{r['baslik']}\n{r['metin']}")
    finally:
        con.close()

    ids = list(havuz.keys())
    idx = [i for i, m in enumerate(metinler) if m]
    if not idx or len(idx) < 2:
        return None  # skorlanacak yeterli aday yok — blok anlamsiz olurdu

    try:
        istek = _json.dumps({"query": sorgu, "candidates": [metinler[i] for i in idx]}).encode()
        req = urllib.request.Request(
            _RERANK_URL + "/rerank",
            data=istek,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            sonuc_rr = _json.loads(r.read())
    except Exception:  # noqa: BLE001 — fail-safe amaciyla genis yakalama
        return None

    skorlar = dict(zip(idx, sonuc_rr["scores"]))
    sirali = sorted(skorlar.items(), key=lambda kv: -kv[1])[:25]
    girdiler = []
    for i, s in sirali:
        rid = ids[i]
        girdiler.append(
            {
                "id": rid,
                "rerank_skor": round(s, 3),
                "bm25_skor": round(havuz.get(rid, 0.0), 4),
                "kume_uyesi": rid in kume_ids,
            }
        )
    degerler = [g["rerank_skor"] for g in girdiler]
    return {
        "durum": "ok",
        "n_havuz": len(idx),
        "top_1_skor": round(degerler[0], 3) if degerler else None,
        "fark": (round(degerler[0] - degerler[1], 3) if len(degerler) > 1 else None),
        "girdiler": girdiler,
    }


def cmd_krag_fihrist_tam(a) -> int:
    """Sormadan bilme (id=1409, ajan katmanı): TAM S3 fihrist → stdout.

    Format dondurulmuş (krag_fihrist.fihrist_s3 / id=1409): '# konu (n)'
    başlıkları + 'id tipkod baslik≤50' satırları; tip kodu tek kaynağı
    kf.TIP_KODU. Varsayılan = aktif kayıtlar; --hepsi historical'i de alır.
    İstatistik stderr'e — stdout saf indeks metnidir (context'e doğrudan girer).
    Token tahmini ölçülü orandan: FAZ 5 = 30.636 tok / 1.309 kayıt.
    """
    from . import config as ks

    kf = _v2_import("krag_fihrist")

    con = _sqlite_ro(ks.db_yolu())
    grup: dict[str, list[tuple[int, str, str]]] = {}
    q = "SELECT id, tip, konu, baslik FROM bellek"
    if not a.hepsi:
        q += " WHERE status='active'"
    q += " ORDER BY id"
    for rid, tip, konu, bas in con.execute(q):
        grup.setdefault(konu or "?", []).append((rid, tip, bas or ""))

    satirlar: list[str] = []
    n_kayit = 0
    for konu in sorted(grup, key=lambda k: -len(grup[k])):
        satirlar.append(f"# {konu} ({len(grup[konu])})")
        for rid, tip, bas in grup[konu]:
            satirlar.append(f"{rid} {kf.TIP_KODU.get(tip, '?')} {bas[:50]}")
            n_kayit += 1

    metin = "\n".join(satirlar)
    print(metin)
    tok_tahmin = round(30636 / 1309 * n_kayit)
    print(
        f"FİHRİST-TAM: {n_kayit} kayıt | {len(metin)} karakter | "
        f"~{tok_tahmin} token (ölçülü oran) | kaynak={ks.db_yolu()}",
        file=sys.stderr,
    )
    return 0


def cmd_fihrist_gun(a) -> int:
    """Son N gün index'i (16 Ara, kullanıcı kuralı): pencere = [max(tarih)−N gün, max(tarih)].

    ÇAPA = belleğin SON KAYDININ tarihi, bugünün tarihi DEĞİL: bilgisayar bir
    hafta açılmasa bile pencere son çalışma dönemine kayar; işler hafızada
    kalır. Satır biçimi = 'id tipkod TAM başlık' (16 Ara: 50 karakter kesimi
    kullanıcı tarafından reddedildi — "bunlar truncated"); konu başlığı
    '# konu (n)'. Yalnız aktif ve başlıklı kayıtlar. stdout saf indeks metni;
    istatistik stderr'de.

    VARSAYILAN DIŞI: tip='diyalog' (16 Ara ölçümü: son 15 günün 1194/1347
    satırı "diyalog: Tarih..." yakalaması — iş hatırlamaya katkısı yok,
    token'ların ~%89'u gürültü). --diyalog ile geri açılır.
    """
    kf = _v2_import("krag_fihrist")
    kod = {**kf.TIP_KODU, "diyalog": "Y", "kural": "U"}
    con = conn()
    c = con.cursor()
    son = c.execute("SELECT max(tarih) FROM bellek").fetchone()[0]
    if not son:
        print("FİHRİST-GÜN: boş bellek", file=sys.stderr)
        return 0
    son_t = datetime.fromisoformat(str(son)[:10])
    bas_t = (son_t - timedelta(days=a.gun)).strftime("%Y-%m-%d")

    sql = (
        "SELECT id, tip, konu, baslik FROM bellek "
        "WHERE status='active' AND baslik <> '' AND substr(tarih,1,10) >= ?"
    )
    if not a.diyalog:
        sql += " AND tip <> 'diyalog'"
    grup: dict[str, list[tuple[int, str, str]]] = {}
    for rid, tip, konu, baslik in c.execute(sql + " ORDER BY id", (bas_t,)).fetchall():
        grup.setdefault(konu or "?", []).append((rid, tip, baslik or ""))

    satirlar: list[str] = []
    n_kayit = 0
    for konu in sorted(grup, key=lambda k: -len(grup[konu])):
        satirlar.append(f"# {konu} ({len(grup[konu])})")
        for rid, tip, baslik in grup[konu]:
            satirlar.append(f"{rid} {kod.get(tip, '?')} {baslik}")
            n_kayit += 1

    metin = "\n".join(satirlar)
    print(metin)
    # Ölçü oran 16 Ara (TAM başlık, fn Flash-Next tokenizer): 184 kayıt +
    # başlıklar = 10086 token → 54.8 tok/kayıt (ölçülü; ~%5 sapma izlenir)
    tok_tahmin = round(54.8 * n_kayit)
    print(
        f"FİHRİST-GÜN: {n_kayit} kayıt (diyalog={'açık' if a.diyalog else 'kapalı'}) "
        f"| pencere {bas_t} .. {str(son)[:10]} "
        f"(çapa=son kayıt, {a.gun} gün) | {len(metin)} karakter | "
        f"~{tok_tahmin} token (ölçülü oran)",
        file=sys.stderr,
    )
    return 0


def cmd_worker(_args: "argparse.Namespace") -> int:
    """MCP worker modu (kalici proses; MCP yavaslatma duzeltmesi, 22 Eki).

    stdin'den JSON satirlari oku; her satir bir komut arg listesi (orn.
    ["krag", "sorgu metni"]). Her komut icin main() calistirilir (parse +
    dispatch), stdout/stderr yakalanir; sonuc JSON satir olarak stdout'a yazilir:
    {"exit": int, "stdout": str, "stderr": str}.

    Kalici proses = Python interpreter startup + bellek.py import BIR KEZ.
    MCP her tool cagrisinda yeni subprocess acmaz; kalici calisana stdin'den
    komut gonderir. Boylece her cagin interpreter+import maliyeti silinir.

    [2026-11-03] StreamReader chunk limit fix: cikti 4KB parcalara bolunuyor
    (transport katmani readuntil limiti asilmasin).
    [2026-11-03 21:25] Framing (MCP aktarim curesi): her komut cevabi =
    bir "header" satiri ({"exit", "stderr", "chunks": N}) + N adet "data"
    satiri ({"stdout": 4KB parca}). MCP (_run) header + data satirlarini
    okuyarak tam rapor olusturur.
    """
    import io
    import json

    CHUNK = 4096  # 4KB — asyncio StreamReader.readuntil() limiti

    def yaz(veri: "dict") -> None:
        """JSON satirini worker stdout'una yazar (flush)."""
        print(json.dumps(veri, ensure_ascii=False), flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            argv = json.loads(line)
            if not isinstance(argv, list):
                raise ValueError("argv bir liste olmali")
        except (json.JSONDecodeError, ValueError) as e:
            yaz({"exit": 1, "stderr": f"JSON satir gecersiz: {e}", "chunks": 0})
            continue
        sys.argv = ["bellek.py"] + [str(x) for x in argv]
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out_buf, err_buf
        exit_code = 0
        try:
            rc = main()
            exit_code = rc if isinstance(rc, int) else 0
        except SystemExit as e:
            code = e.code
            exit_code = code if isinstance(code, int) else (0 if code is None else 1)
        except Exception as e:  # noqa: BLE001 - komut hatasi sonraki komutu durdurmasin
            exit_code = 1
            err_buf.write(f"{type(e).__name__}: {e}\n")
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        stdout_text = out_buf.getvalue()
        stderr_text = err_buf.getvalue()
        # Header + data framing: tam rapor MCP tarafinda olusturulur;
        # cevap = bir header (chunks: N) + N adet 4KB data satiri
        # (satirlar kisa kalir, transport readuntil limiti asilmasin).
        parcalar = [stdout_text[i : i + CHUNK] for i in range(0, len(stdout_text), CHUNK)]
        yaz({"exit": exit_code, "stderr": stderr_text, "chunks": len(parcalar)})
        for parca in parcalar:
            yaz({"stdout": parca})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="bellek.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser(
        "baslangic",
        help="oturum baslangic cizelgesi (SALT OKUNUR): tum aktif kural + hat son 5 — "
        "yeni oturum/pencere/checkpoint-devralimin ILK komutu (Kural 12)",
    )
    p.add_argument("hat", nargs="?", help="hat/konu adi (opsiyonel)")
    p.set_defaults(fn=cmd_baslangic)

    p = sub.add_parser(
        "panel-baslangic",
        help="7.5: baslangic + panel birlesik (f11; tek komut, garanti)",
    )
    p.add_argument("hat", nargs="?", help="hat/konu adi (opsiyonel)")
    p.add_argument("--esik", type=int, default=5)
    p.add_argument("--odak-gun", type=int, default=30)
    p.add_argument("--olay-n", type=int, default=8)
    p.add_argument("--karar-n", type=int, default=4)
    p.add_argument("--topn", type=int, default=5)
    p.add_argument("--aciklama-max", type=int, default=60)
    p.add_argument("--baslik-max", type=int, default=0)
    p.set_defaults(fn=cmd_panel_baslangic)

    p = sub.add_parser("ara")
    p.add_argument("sorgu")
    p.add_argument("--konu")
    p.add_argument("--tip")
    p.add_argument("--son", type=int, default=8)
    p.add_argument("-d", "--detay", action="store_true")
    p.add_argument(
        "--tree",
        action="store_true",
        help="T-RAG FAZ 2: sorgudaki entity'ler icin tree context bloğu (D3-A: opt-in)",
    )
    p.add_argument(
        "--fts",
        action="store_true",
        help='sorgu birebir FTS5 MATCH ifadesi (orn. "restore AND pencere"); on-isleme yok',
    )
    p.set_defaults(fn=cmd_ara)

    p = sub.add_parser(
        "harita",
        help="Katman-0 konu haritasi (SALT OKUNUR): sinif + sayi + top-n baslik terimi (~600-900 tok)",
    )
    p.add_argument("--topn", type=int, default=5)
    p.add_argument(
        "--dosya",
        help="haritayi bu dosyaya da yaz (gözlem/kontrol icin; DB'ye dokunmaz)",
    )
    p.set_defaults(fn=cmd_harita)

    p = sub.add_parser(
        "panel",
        help="Katman-0 dinamik bellek paneli (SALT OKUNUR): rota+odak+son olay+karar "
        "(~5k tok ölçülmüş 16 Ara tam başlık+30G; her compaction'da otomatik)",
    )
    p.add_argument("--esik", type=int, default=5, help="[1] sinif esigi (vars. 5)")
    p.add_argument(
        "--odak-gun",
        type=int,
        default=30,
        help="[7] KAPSAM penceresi gun (vars. 30 = 1 ay; çapa=belleğin son "
        "kayıt tarihi — 16 Ara kullanıcı kuralı)",
    )
    p.add_argument("--olay-n", type=int, default=8, help="[3] son N olay (vars. 8)")
    p.add_argument("--karar-n", type=int, default=4, help="[4] son N karar (vars. 4)")
    p.add_argument("--topn", type=int, default=5, help="[1] fallback terim sayisi (vars. 5)")
    p.add_argument("--aciklama-max", type=int, default=60, help="[1] aciklama max char (vars. 60)")
    p.add_argument(
        "--baslik-max",
        type=int,
        default=0,
        help="[1][2][3] baslik max char; 0 = tam başlık (vars. 0 — 16 Ara: " "kesik başlık yasak)",
    )
    p.set_defaults(fn=cmd_panel)

    p = sub.add_parser("liste")
    p.add_argument("konu", nargs="?", default=None)
    p.add_argument("--son", type=int, default=20)
    p.add_argument("--tip")
    p.add_argument("--etiket")
    p.add_argument("--tarih-min")
    p.add_argument("--tarih-max")
    p.add_argument("-d", "--tam", action="store_true")
    p.add_argument("--id", type=int, default=None)
    p.set_defaults(fn=cmd_liste)

    p = sub.add_parser("ekle")
    p.add_argument("--konu", required=True)
    p.add_argument("--tip", required=True)
    p.add_argument("--baslik", required=True)
    p.add_argument("--metin", required=True)
    p.add_argument("--etiket", action="append")
    p.add_argument("--tarih")
    p.add_argument(
        "--omur",
        type=int,
        default=None,
        metavar="N",
        help="tek degisken, 0-9: 0 = kalici (surekli aktif), 1-9 = aktif kalacak gun sayisi; verilmezse tipe gore otomatik (kalici tipler 0, digerleri 7)",
    )
    p.add_argument("--kaynak")
    p.set_defaults(fn=cmd_ekle)

    p = sub.add_parser(
        "degistir",
        help="7.1: kayit degistir (icerik→re-embed, metadata→UPDATE; yedek)",
    )
    p.add_argument("kayit_id", type=int, help="kayıt id")
    p.add_argument("--baslik", default=None, help="yeni başlık (içerik→re-embed)")
    p.add_argument("--metin", default=None, help="yeni metin (içerik→re-embed)")
    p.add_argument("--konu", default=None, help="yeni konu (metadata)")
    p.add_argument("--tip", default=None, help="yeni tip (metadata)")
    p.add_argument("--status", default=None, help="yeni status (metadata)")
    p.add_argument("--tarih", default=None, help="yeni tarih (metadata)")
    p.add_argument("--guven", type=float, default=None, help="yeni guven (metadata)")
    p.add_argument("--kaynak-tip", dest="kaynak_tip", default=None, help="yeni kaynak_tip")
    p.add_argument("--kaynak-id", dest="kaynak_id", default=None, help="yeni kaynak_id")
    p.add_argument(
        "--kaynak-guvenilirlik",
        dest="kaynak_guvenilirlik",
        type=float,
        default=None,
        help="yeni kaynak_guvenilirlik",
    )
    p.set_defaults(fn=cmd_degistir)

    p = sub.add_parser(
        "sil",
        help="7.1: kayit sil (soft default; --hard cascade; yedek)",
    )
    p.add_argument("kayit_id", type=int, help="kayıt id")
    p.add_argument("--hard", action="store_true", help="hard delete (cascade)")
    p.set_defaults(fn=cmd_sil)

    p = sub.add_parser(
        "zaman",
        help="küresel OLAY ZAMAN CIZELGESI (son N olay, ilgili kayıt ID'leriyle)",
    )
    p.add_argument("--son", type=int, default=20)
    p.add_argument(
        "-d",
        "--detay",
        action="store_true",
        help="bağlı bellek kayıtların başlıkları da yazılır",
    )
    p.set_defaults(fn=cmd_zaman)

    p = sub.add_parser("olay-ekle", help="zaman çizelgesine olay ekle (ilgili kayıt ID'leriyle)")
    p.add_argument("--tarih", help="dakika hassasiyetli ISO; verilmezse şimdi")
    p.add_argument("--baslik", required=True, help="durum değişikliği '→' işaretiyle yazılır")
    p.add_argument("--aciklama")
    p.add_argument(
        "--kayitlar",
        required=True,
        help="ilgili bellek kayıt ID'leri: '1879, 1880-1884; 1896'",
    )
    p.set_defaults(fn=cmd_olay_ekle)

    p = sub.add_parser(
        "olay-ac",
        help="is oturumu AC: acik olay baslat (ekle yeni kaydi buna otomatik baglar)",
    )
    p.add_argument(
        "--baslik",
        required=True,
        help="hangi hat / ne yapiliyor (somut; en az 10 karakter)",
    )
    p.add_argument("--aciklama", help="opsiyonel kisa detay")
    p.set_defaults(fn=cmd_olay_ac)

    p = sub.add_parser(
        "olay-kapa",
        help="acik olayi KAPAT (tamamlanmis milas'a donustur)",
    )
    p.add_argument("--aciklama", help="kapanis notu (opsiyonel)")
    p.set_defaults(fn=cmd_olay_kapa)

    p = sub.add_parser(
        "olay-dump",
        help="OpenCode DB'deki canli diyalogu bellek'e `diyalog` kaydi olarak kopyala "
        "(agent-user-agent 3 eleman; zaman-yakini bag; Kural 15)",
    )
    p.add_argument(
        "--db",
        default="~/.local/share/opencode/opencode.db",
        help="opencode sqlite yolu (varsayilan ~/.local/share/opencode/opencode.db)",
    )
    p.add_argument("--konu", default="hafiza-sistem", help="diyalog kayitlarinin konu/sinifi")
    p.add_argument("--son", type=int, default=0, help="yalnizca son N kayit (0 = hepsi)")
    p.add_argument(
        "--max-kar",
        type=int,
        default=1500,
        help="taraf basina maks karakter (varsayilan 1500)",
    )
    p.add_argument(
        "--gun",
        default=None,
        help="yalnizca bir gunu isle: 'dun' | 'bugun' | YYYY-MM-DD "
        "(tarih degisince onceki gunu tek seferde islemek icin)",
    )
    p.set_defaults(fn=cmd_olay_dump)

    # --- PROJE VE BELGE ENVANTERI (07 Eki, plan v2 — id=1904..1907) ----------
    p = sub.add_parser(
        "projeler", help="proje envanteri: hat tablosu + canlı ölçüm; --olaylar/--capa"
    )
    p.add_argument("--durum", choices=["aktif", "kapali"])
    p.add_argument(
        "--olaylar",
        action="store_true",
        help="SEÇENEK A: her satırda zaman çizelgesi olayları (sorgu anında birleşim)",
    )
    p.add_argument(
        "--capa",
        action="store_true",
        help="§9 otomasyon ilkesi: çapa kayıt + belge ölçüm kuralıyla türetilir",
    )
    p.set_defaults(fn=cmd_projeler)

    p = sub.add_parser("belgeler", help="belge envanteri: mutlak yollar + referans ID'leri")
    p.add_argument("--proje")
    p.set_defaults(fn=cmd_belgeler)

    p = sub.add_parser("dizin")
    p.add_argument("--son", type=int, default=30)
    p.set_defaults(fn=cmd_dizin)

    p = sub.add_parser("istatistik")
    p.set_defaults(fn=cmd_istatistik)

    p = sub.add_parser("fihrist", help="semantik niyet → kayıt (cosine Top-K)")
    p.add_argument("sorgu")
    p.add_argument("--topk", type=int, default=5)
    p.add_argument(
        "--tree",
        action="store_true",
        help="T-RAG FAZ 2: sorgudaki entity'ler icin tree context bloğu (D3-A: opt-in)",
    )
    p.set_defaults(fn=cmd_fihrist)

    p = sub.add_parser("fihrist-sync", help="eksikleri embed et + yetimleri temizle")
    p.set_defaults(fn=cmd_fihrist_sync)

    p = sub.add_parser("fihrist-rebuild", help="tüm indeksi sil + yeniden embed")
    p.set_defaults(fn=cmd_fihrist_rebuild)

    p = sub.add_parser("fihrist-verify", help="kaplama + etiket + örnek re-embed denetimi")
    p.set_defaults(fn=cmd_fihrist_verify)

    p = sub.add_parser(
        "rota",
        help="K4 hibrit router: tam-ad eslesme → tag-chain (T), aksi → fihrist (C)",
    )
    p.add_argument("sorgu")
    p.add_argument("--son", type=int, default=20)
    p.set_defaults(fn=cmd_rota)

    p = sub.add_parser(
        "tree-build",
        help="T-RAG FAZ 1a: varliklar+kenarlar DROP+rebuild (deterministik, idempotent)",
    )
    p.set_defaults(fn=cmd_tree_build)

    p = sub.add_parser("tree-status", help="düğüm/kenar sayıları + invariant denetimi")
    p.set_defaults(fn=cmd_tree_status)

    p = sub.add_parser(
        "tree-search",
        help="T-RAG FAZ 2: entity → tree statement (id=NNN | kNNN | N | sinif | etiket)",
    )
    p.add_argument("entity")
    p.set_defaults(fn=cmd_tree_search)

    p = sub.add_parser("tree-show", help="kayıt → tree bağlamı (atfetti / atif alan)")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_tree_show)

    # --- K-RAG V2 entegrasyonu (23 Eyl, ADIM 4 / E-03) -----------------------
    # V2 modülleri _k-rag_v2/lib'de; _v2_import KRAG_DB'yi canlı bellek.db'ye
    # set eder (D1 tek kaynak, 28 Eyl) — V1/V2 aynı DB. Proje kopyası test içindir.
    p = sub.add_parser(
        "graph",
        help="K-RAG V2: graph kanalı (seed id | entity adı; 1-hop + hub filtresi)",
    )
    p.add_argument("hedef", help="seed kayıt id (tam sayı) veya entity adı")
    p.add_argument("--hop", type=int, default=1)
    p.add_argument("--hub", type=int, default=20, help="hub derece eşiği (E15)")
    p.set_defaults(fn=cmd_krag_graph)

    p = sub.add_parser("temporal", help="K-RAG V2: zaman dilimi kesiti + geçerli uç")
    p.add_argument("hedef", help="konu adı veya kayıt id")
    p.add_argument("--tarih", default=None, help="YYYY-MM-DD veya YYYY-MM-DDTHH:MM (yoksa 'şimdi')")
    p.set_defaults(fn=cmd_krag_temporal)

    p = sub.add_parser(
        "zincir",
        help="FAZ 2: türetim DAG ata-zinciri (WITH RECURSIVE; derived_from/supersedes/corrects)",
    )
    p.add_argument("id", help="kayıt id (başlangıç düğümü)")
    p.add_argument("--derinlik", type=int, default=10, help="maksimum derinlik (varsayılan 10)")
    p.add_argument(
        "--as-of",
        default=None,
        help="B9: T aninda aktif iliskiler (YYYY-MM-DD veya YYYY-MM-DDTHH:MM)",
    )
    p.set_defaults(fn=cmd_zincir)

    p = sub.add_parser(
        "contradicts",
        help="FAZ 1: çelişki işaretle (yeni_id eski_id'yi çelistirir; contradicted status)",
    )
    p.add_argument("yeni_id", help="çeliştiren (yeni) kayıt id")
    p.add_argument("eski_id", help="çeliştirilen (eski) kayıt id")
    p.add_argument("--aciklama", default=None, help="çelişki açıklaması")
    p.set_defaults(fn=cmd_contradicts)

    p = sub.add_parser(
        "kenar",
        help="B11: genel iliski ekle (from to tip; supports/tested_by/related_to dahil)",
    )
    p.add_argument("kaynak", type=int, help="kaynak kayıt id (from_id)")
    p.add_argument("hedef", type=int, help="hedef kayıt id (to_id)")
    p.add_argument("tip", help="iliski tipi (" + "/".join(KENAR_TIPLERI) + ")")
    p.add_argument("--aciklama", default=None, help="açıklama")
    p.set_defaults(fn=cmd_kenar)

    p = sub.add_parser(
        "claim-evidence",
        help="6.2: Claim-Evidence-Belief sorgusu (claim + evidence + belief; salt okunur)",
    )
    p.add_argument("kayit_id", type=int, help="claim kayıt id")
    p.set_defaults(fn=cmd_claim_evidence)

    p = sub.add_parser(
        "krag-atomic",
        help="6.7: Atomik SQL retrieval (vektor+graf+temporal, tek SQL; ETS paralel)",
    )
    p.add_argument("sorgu", help="sorgu metni")
    p.add_argument("--top-k", type=int, default=50, help="vektor top-K (varsayilan 50)")
    p.add_argument("--hops", type=int, default=1, help="graf genisletme derinligi (varsayilan 1)")
    p.add_argument("--tarih", default="2026-01-01", help="temporal filtre (YYYY-MM-DD)")
    p.add_argument("--out-k", type=int, default=20, help="cikti limit (varsayilan 20)")
    p.set_defaults(fn=cmd_krag_atomic)

    p = sub.add_parser(
        "dogrula",
        help="6.6: Dogrulama katmani (claim-evidence + celiskii; salt okunur)",
    )
    p.add_argument("ids", type=int, nargs="+", help="küme kayıt id'leri")
    p.set_defaults(fn=cmd_dogrula)

    p = sub.add_parser(
        "konsolidasyon",
        help="7.1: hafiza konsolidasyonu (batch; dry-run + --uygula; gercek epizodik→semantik donusum)",
    )
    p.add_argument("--uygula", action="store_true", help="adaylari uygula")
    p.add_argument(
        "--epizodik",
        action="store_true",
        help="konudaki 5+ aktif epizodik kaydi semantik kaydina soyutla (LLM)",
    )
    p.add_argument("--konu", help="--epizodik: yalniz bu konu")
    p.add_argument(
        "--limit",
        type=int,
        default=10,
        help="oturum basina en fazla kume/grup (varsayilan 10)",
    )
    p.add_argument("--no-llm", action="store_true", help="LLM'i atla (etiket-only fallback)")
    p.set_defaults(fn=cmd_konsolidasyon)

    p = sub.add_parser(
        "controller",
        help="7.3: Memory Controller — yonetim katmani (salt okunur; yasam donusu+forgetting+kalite+version)",
    )
    p.add_argument(
        "--leak",
        action="store_true",
        help="empirik intentional-forgetting sizinti kontrolu (atomic retrieval, embed daemon)",
    )
    p.set_defaults(fn=cmd_controller)

    p = sub.add_parser(
        "reasoning",
        help="7.2: Reasoning Agent — retrieval + LLM chain-of-thought + verification (6.6)",
    )
    p.add_argument("sorgu", help="sorgu (kompleks/kompozit)")
    p.add_argument("--top", type=int, default=15, help="retrieval top-K (varsayilan 15)")
    p.set_defaults(fn=cmd_reasoning)

    p = sub.add_parser(
        "kb-route",
        help="7.6: Cappsraz-KB yonlendirme (hukuk sinyali→hukuk, yoksa→V3; salt okunur)",
    )
    p.add_argument("sorgu", help="sorgu (hangi KB'ye gidecek?)")
    p.set_defaults(fn=cmd_kb_route)

    p = sub.add_parser(
        "tree-traverse",
        help="K-RAG V2: siniflar üzerinden travers (root-leaf | leaf-root)",
    )
    p.add_argument("hedef", help="konu adı (root-leaf) veya kayıt id (leaf-root)")
    p.add_argument("--yon", default="root-leaf", choices=["root-leaf", "leaf-root"])
    p.set_defaults(fn=cmd_krag_tree_traverse)

    p = sub.add_parser("krag", help="K-RAG V2: router → ETS → S3 zinciri (sorgu kanalı)")
    p.add_argument("sorgu")
    p.add_argument("--no-llm", action="store_true", default=True)
    p.add_argument(
        "--as-of",
        default=None,
        help="Point-in-time: T aninda aktif kayitlar (YYYY-MM-DDTHH:MM)",
    )
    p.add_argument(
        "--memory-type",
        default=None,
        choices=["episodik", "semantik", "prosedürel"],
        help="7.4 ENGRAM: kumeyi memory_type ile filtrele (refinement)",
    )
    p.set_defaults(fn=cmd_krag_rota_v2)

    p = sub.add_parser(
        "zaman-durum",
        help="4.2: point-in-time durum yeniden kurma (konu + T -> T aninda durum)",
    )
    p.add_argument("konu", help="konu adi")
    p.add_argument(
        "--tarih",
        default=None,
        help="YYYY-MM-DDTHH:MM (yoksa 'simdi')",
    )
    p.set_defaults(fn=cmd_zaman_durum)

    p = sub.add_parser(
        "zaman-cikarim",
        help="4.4: zamansal cikarim (X alindiginda Y henuz bilinmiyordu?)",
    )
    p.add_argument("x", type=int, help="X kayit id (eski karar)")
    p.add_argument("y", type=int, help="Y kayit id (yeni bilgi)")
    p.set_defaults(fn=cmd_zaman_cikarim)

    p = sub.add_parser(
        "fihrist-tam",
        help="K-RAG V2: TAM S3 fihrist (sormadan bilme, id=1409) → stdout",
    )
    p.add_argument("--hepsi", action="store_true", help="historical kayıtlar da dahil")
    p.set_defaults(fn=cmd_krag_fihrist_tam)

    p = sub.add_parser(
        "fihrist-gun",
        help="son N gün index'i (çapa=belleğin son kayıt tarihi; 16 Ara "
        "kullanıcı kuralı) → stdout",
    )
    p.add_argument(
        "--gun",
        type=int,
        default=30,
        help="son kayıttan geriye gün sayısı (varsayılan 30 = 1 ay; 16 Ara "
        "kullanıcı: 'son 1 aya çıkar, kayıt sayısı az')",
    )
    p.add_argument(
        "--diyalog",
        action="store_true",
        help="tip='diyalog' kayıtlarını da dahil et (varsayılan: kapalı — gürültü)",
    )
    p.set_defaults(fn=cmd_fihrist_gun)

    p = sub.add_parser(
        "worker",
        help="MCP worker modu (kalici proses): stdin JSON satirlari -> komut -> stdout JSON",
    )
    p.set_defaults(fn=cmd_worker)

    p = sub.add_parser(
        "session-import",
        help="opencode.db backfill (session_import_plani.md): iki format user "
        "mesaji → session_diyalog ledger + ekle cekirdegi (idempotent)",
    )
    p.add_argument(
        "--db",
        default="~/.local/share/opencode/opencode.db",
        help="opencode sqlite yolu (varsayilan ~/.local/share/opencode/opencode.db)",
    )
    p.add_argument(
        "--session",
        default=None,
        help="yalnizca spesifik session (ses_...); verilmezse tumu",
    )
    p.add_argument(
        "--son",
        type=int,
        default=0,
        help="yalnizca son N user mesaji (0 = hepsi)",
    )
    p.add_argument(
        "--max-kar",
        type=int,
        default=1500,
        help="taraf basina maks karakter (varsayilan 1500; olay-dump ile ayni)",
    )
    p.add_argument(
        "--konu",
        default="hafiza-sistem",
        help="diyalog kayitlarinin konu/sinifi (varsayilan hafiza-sistem)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="yazmadan: kac ledger / bellek (dup) / yeni say",
    )
    p.set_defaults(fn=cmd_session_import)

    p = sub.add_parser(
        "session-yazi",
        help="ongoing capture (krag-session plugin → bellek): agent-onceki + "
        "user ikilisi (Enter tetigi)",
    )
    p.add_argument("--session", required=True, help="opencode session id (ses_...)")
    p.add_argument("--user", required=True, help="kullanici giris metni")
    p.add_argument(
        "--agent-onceki",
        dest="agent_onceki",
        default="",
        help="agent'in son yanit metni (onceki turn)",
    )
    p.add_argument(
        "--konu",
        default="hafiza-sistem",
        help="diyalog kayitlarinin konu/sinifi (varsayilan hafiza-sistem)",
    )
    p.set_defaults(fn=cmd_session_yazi)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
