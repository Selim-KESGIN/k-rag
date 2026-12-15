"""K-RAG V2: Temporal kanal (zaman dilimi kesiti + geçerli uç).

FAZ 3, madde 1.2. İki aşama:
(a) Kesit hesabı (tarih parametresi yoksa = "şimdi")
(b) status != 'active' eleme

Geçerli olmayan (historical/superseded) kayıt ASLA cevap kümesine girmez.
"""

import sqlite3
from datetime import datetime

from . import config  # noqa: E402
from . import krag_pg  # noqa: E402

# KRAG_DB env override (Adım 4, hukuk K kolu) — tek kaynak config.db_yolu();
# varsayılan = proje bellek.db (mevcut 107 test bu varsayılanla koşar).
DB_PATH = config.db_yolu()


def _conn():
    """Tek bağlantı giriş noktası (krag_pg.baglanti).

    KRAG_DB env set ise -> SQLite (test modu; proje bellek.db);
    KRAG_DB env set değilse -> PG (canlı bellek DB'si @5437).
    """
    return krag_pg.baglanti()


def parse_tarih(t: str) -> datetime | None:
    """Tarih stringini naive YEREL SAAT (+03) datetime'a çevir (2 format).

    DB'deki tarihler naive yerel saattir (strftime local; +03).
    Karşılaştırma her zaman aynı naive yerel düzlemde yapılır.
    """
    if not t:
        return None
    t = t.strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            pass
    return None


def simdi_naive() -> datetime:
    """Şu anki zamanı naive YEREL SAAT (+03) olarak döndür.

    DB'deki tarihler naive yerel saat (+03) ile yazılmıştır (strftime local).
    Karşılaştırma aynı saat diliminde yapılır. (E-06: eski ad utc_now_naive
    davranışı yanıltıyordu; davranış değişmedi, ad düzeltildi.)
    """
    return datetime.now()


# Geri uyumluluk (dış import'lar için): E-06 ad düzeltmesi
utc_now_naive = simdi_naive


def kesit(
    con: sqlite3.Connection,
    konu: str | None = None,
    tarih: str | None = None,
    id: int | None = None,
) -> dict:
    """Zaman dilimi kesiti.

    tarih=None → "şimdi" (en yeni geçerli uç)
    tarih="2026-09-17" veya "2026-09-17T18:54" → o andaki durum

    Döndürür: {
        'tarih': sorgu tarihi,
        'kesit': [(id, baslik, status, valid_from, valid_to), ...],
        'eleneden': [id, ...],
        'no_match': bool,
    }
    """
    sorgu_t = parse_tarih(tarih) if tarih else simdi_naive()

    cur = con.cursor()
    elenen = []

    # 1. Adayları getir (konu veya id'ye göre)
    if id is not None:
        rows = cur.execute(
            """
            SELECT id, baslik, status, valid_from, valid_to, tarih, recorded_at
            FROM bellek WHERE id=?
        """,
            (id,),
        ).fetchall()
    elif konu:
        rows = cur.execute(
            """
            SELECT id, baslik, status, valid_from, valid_to, tarih, recorded_at
            FROM bellek WHERE konu=? ORDER BY tarih
        """,
            (konu,),
        ).fetchall()
    else:
        return {"tarih": str(sorgu_t), "kesit": [], "eleneden": [], "no_match": True}

    if not rows:
        return {"tarih": str(sorgu_t), "kesit": [], "eleneden": [], "no_match": True}

    # Tip sabitleme (mypy): sorgu_t yukaridaki erken-disler nedeniyle burada
    # her zaman datetime'dir; assert davranisi degistirmez, kaniti belirtir.
    assert sorgu_t is not None

    # 2. Kesit hesabı + eleme
    kesit = []
    for r in rows:
        vf = parse_tarih(r["valid_from"])
        vt = parse_tarih(r["valid_to"]) if r["valid_to"] else None
        ra = parse_tarih(r["recorded_at"]) if r["recorded_at"] else None

        # Bitemporal (transaction time): sistem bu kaydı sorgu_t'de biliyor muydu?
        # recorded_at > sorgu_t → henüz öğrenilmemiş → kesite girmez (geçmişe yansıtma yok).
        if ra and ra > sorgu_t:
            elenen.append(r["id"])  # henüz öğrenilmemiş (recorded_at)
            continue

        # Geçerlilik kontrolü: valid_from <= sorgu_t AND (valid_to IS NULL OR valid_to > sorgu_t)
        if vf and vf > sorgu_t:
            elenen.append(r["id"])  # henüz başlamamış
            continue
        if vt and vt <= sorgu_t:
            elenen.append(r["id"])  # sona ermiş
            continue

        # Status kontrolü
        if r["status"] != "active" and tarih is None:
            # "Şimdi" sorgusunda historical ele (geçmiş sorgusunda kesit ver)
            elenen.append(r["id"])
            continue

        kesit.append(
            {
                "id": r["id"],
                "baslik": r["baslik"],
                "status": r["status"],
                "valid_from": r["valid_from"],
                "valid_to": r["valid_to"],
            }
        )

    return {
        "tarih": str(sorgu_t),
        "kesit": kesit,
        "eleneden": elenen,
        "no_match": len(kesit) == 0,
    }


def gecarli_uc(con: sqlite3.Connection, konu: str) -> dict | None:
    """Konunun şu anki geçerli ucu (en yeni active kayıt)."""
    cur = con.cursor()
    row = cur.execute(
        """
        SELECT id, baslik, tarih FROM bellek
        WHERE konu=? AND status='active'
        ORDER BY tarih DESC, id DESC LIMIT 1
    """,
        (konu,),
    ).fetchone()
    if not row:
        return None
    return {"id": row["id"], "baslik": row["baslik"], "tarih": row["tarih"]}


def temporal_query(
    konu: str | None = None, tarih: str | None = None, id: int | None = None
) -> dict:
    """CLI/API giriş noktası."""
    con = _conn()
    try:
        sonuc = kesit(con, konu, tarih, id)

        # Geçerli uç ekle (konu varsa)
        if konu and not tarih:
            uc = gecarli_uc(con, konu)
            sonuc["gecarli_uc"] = uc
        else:
            sonuc["gecarli_uc"] = None

        return sonuc
    finally:
        con.close()


if __name__ == "__main__":
    import json
    import sys

    args = sys.argv[1:]
    if not args:
        print("Kullanım: python krag_temporal.py <konu|id> [--tarih T]")
        sys.exit(1)

    hedef = args[0]
    tarih = None
    if "--tarih" in args:
        i = args.index("--tarih")
        if i + 1 < len(args):
            tarih = args[i + 1]

    if hedef.isdigit():
        result = temporal_query(id=int(hedef), tarih=tarih)
    else:
        result = temporal_query(konu=hedef, tarih=tarih)

    print(json.dumps(result, indent=2, ensure_ascii=False))
