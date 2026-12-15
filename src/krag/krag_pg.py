"""K-RAG V2: PG baglanti katmani (sqlite3 benzeri arayuz).

V2 modulleri tarihsel olarak SQLite (ks.db_yolu()) uzerinde yazildi.
PG migrasyonu (bellek DB'si @5437) sonrasinda CANLI veri PG'de; proje
bellek.db salt-okunur arsip. Bu modul V2 modullerinin canli PG'ye
baglanmasini saglar ve SQLite/PG arasinda tek giris noktasi verir:

    baglanti()
        - KRAG_DB env SET ise  -> SQLite (test modu; mevcut 107 test bu yoldan kosar)
        - KRAG_DB env SET DEGIL -> PG (canli; bellek DB'si @5437)

Arayuz sqlite3.Connection benzeri: execute/cursor/commit/close; satirlar
dict-benzeri erisim destekler (r['kolon']) + index. SQL'de SQLite sozdizimi
('?', INSERT OR IGNORE, GROUP_CONCAT, datetime('now'), PRAGMA table_info,
sqlite_master, bellek_fts MATCH) otomatik PG'ye cevrilir.
"""

import os
import re
import sqlite3

import krag_sabitler as ks

# PG baglanti sabitleri (krag_v3 DB'si @5437; V3 kendi kendine yeter).
# V3 verisi AYRI 'krag_v3' DB'sindedir; canli 'bellek' (V2) ile karisdirilmez.
PG_HOST = "/home/gm/_cerebrum_hukuk/pg_sock"
PG_PORT = 5437
PG_DB = "krag_v3"
PG_USER = "gm"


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

    def __init__(self, cur):
        self._cur = cur
        self._cols: list[str] = []
        self._lastrowid = None

    def _convert(self, sql, params):
        is_fts = ("bellek_fts" in sql) or ("bellek_claim_fts" in sql)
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
        sql = sql.replace(
            "datetime('now','localtime')",
            "to_char(now(), 'YYYY-MM-DD HH24:MI:SS')",
        )
        sql = sql.replace("datetime('now')", "now()::text")
        sql = sql.replace("date('now', ?)", "(CURRENT_DATE + ?::interval)::date::text")
        # ? -> %s
        sql = sql.replace("?", "%s")
        # FTS5 parametresi (sorgu ifadesi) -> tsquery formati
        if is_fts and params:
            params = tuple(
                self._fts5_to_tsquery(p) if isinstance(p, str) else p for p in params
            )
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
            (
                "SELECT COUNT(*) FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)"
                if sql.strip().upper().startswith("SELECT COUNT")
                else "FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)"
            ),
            sql,
        )
        # kalan: "SELECT COUNT(*) FROM bellek_fts" (MATCH yok)
        sql = sql.replace("FROM bellek_fts", "FROM bellek")
        # bellek_claim_fts (claim granulu FTS5) -> bellek.fts (PG tsvector)
        # "SELECT bellegid FROM bellek_claim_fts WHERE bellek_claim_fts MATCH ?"
        #   -> "SELECT id FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)"
        sql = re.sub(
            r"SELECT\s+bellegid\s+FROM\s+bellek_claim_fts\s+WHERE\s+bellek_claim_fts\s+MATCH\s*\?",
            "SELECT id AS bellegid FROM bellek b WHERE b.fts @@ to_tsquery('turkish', ?)",
            sql,
        )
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
        self._cols = (
            [d[0] for d in self._cur.description] if self._cur.description else []
        )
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

        self._con = psycopg2.connect(
            host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER
        )
        self._con.autocommit = False

    def execute(self, sql, params=None):
        cur = self._con.cursor()
        wc = _PGCursor(cur)
        wc.execute(sql, params)
        return wc

    def cursor(self):
        # sqlite3.Connection.cursor() benzeri: _PGCursor don
        return _PGCursor(self._con.cursor())

    def commit(self):
        self._con.commit()

    def close(self):
        self._con.close()


def pg_baglanti() -> _PGConn:
    """Canli bellek DB'sine (PG @5437) baglanti."""
    return _PGConn()


def baglanti():
    """V2 modulleri icin TEK baglanti giris noktasi.

    KRAG_DB env set ise -> SQLite (test modu; ks.db_yolu() yolu);
    KRAG_DB env set degilse -> PG (canli bellek DB'si @5437).

    Dönen nesne sqlite3.Connection benzeri arayuz sunar (execute/cursor/
    commit/close); satirlar dict-benzeri erisim destekler.
    """
    if os.environ.get("KRAG_DB"):
        con = sqlite3.connect(str(ks.db_yolu()))
        con.row_factory = sqlite3.Row
        return con
    return _PGConn()
