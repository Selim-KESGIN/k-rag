"""K-RAG V2: Tree traversal (siniflar üzerinden, entity graph DEĞİL).

FAZ 3, madde 1.3. Omurga = siniflar tablosu (24 satır, oncelik sıralı).
- root→leaf: sınıf kökü → konu → bölge yönlendirmesi
- leaf→root: id → kayıt → sınıf → komşu sınıflar (oncelik + etiket)
"""

import sqlite3

import krag_pg  # noqa: E402
import krag_sabitler as ks  # noqa: E402

# KRAG_DB env override (Adım 4, hukuk K kolu) — tek kaynak ks.db_yolu();
# varsayılan = proje bellek.db (mevcut 107 test bu varsayılanla koşar).
DB_PATH = ks.db_yolu()


def _conn() -> sqlite3.Connection:
    con = krag_pg.baglanti()
    return con


def root_to_leaf(konu: str) -> dict:
    """Root→leaf: konu için navigasyon haritası.

    Döndürür: {
        'konu': str,
        'sinif': {ad, aciklama, oncelik, etiket} veya None,
        'kayit_sayisi': int,
        'aktif_kayit': int,
        'bolgeler': [str, ...],
        'yonlendirme': str,  # "hangi alt bölgeye gidilecek"
    }
    """
    con = _conn()
    try:
        cur = con.cursor()

        # Sınıf bilgisi
        sinif = cur.execute(
            "SELECT ad, aciklama, oncelik, etiket FROM siniflar WHERE ad=?", (konu,)
        ).fetchone()

        # Kayıt sayıları
        row = cur.execute(
            """
            SELECT COUNT(*) as toplam,
                   SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) as aktif
            FROM bellek WHERE konu=?
        """,
            (konu,),
        ).fetchone()

        # Bölgeler
        bolgeler = [
            r["ad"]
            for r in cur.execute(
                "SELECT ad FROM bolgeler WHERE konu=?", (konu,)
            ).fetchall()
        ]

        # Yönlendirme: en ilintli alt bölge (F12 kuralı) — üst düğüm ÖZET
        # vermez, HANGİ alt bölgeye gidileceğini gösterir. Üyelik canlı hesap
        # (bolgeler + bolge_birimi; F13: üye tablosu yok).
        yonlendirme = None
        if bolgeler:
            en_dolu = max(
                bolgeler,
                key=lambda b: (
                    cur.execute(
                        """
                    SELECT COUNT(DISTINCT bellek_id) FROM entiteler e
                    WHERE e.ad IN (
                        SELECT entite_ad FROM bolge_birimi WHERE bolge_ad=?
                    )
                """,
                        (b,),
                    ).fetchone()[0]
                    if cur.execute(
                        "SELECT COUNT(*) FROM bolge_birimi WHERE bolge_ad=?", (b,)
                    ).fetchone()[0]
                    else 0
                ),
            )
            yonlendirme = (
                f"→ {en_dolu} (F12: bu alt bölgeye in; canlı üyelik "
                f"bellek.py fihrist/ETS ile)"
            )

        return {
            "konu": konu,
            "sinif": dict(sinif) if sinif else None,
            "kayit_sayisi": row["toplam"] or 0,
            "aktif_kayit": row["aktif"] or 0,
            "bolgeler": bolgeler,
            "yonlendirme": yonlendirme,
        }
    finally:
        con.close()


def _topluluk_bul(cur, record_id: int) -> dict | None:
    """B1: kaydın FAZ 4 topluluğunu bul (cohesion tabanlı bölge).

    bellek_topluluklar.kayit_idler virgül-string; kayıt id'sini arar.
    Birden fazla toplulukta ise en küçük boyutluyu döndürür (en spesifik).
    """
    # B1: LIKE deseni Python tarafinda (parametre) — SQL string'inde literal '%'
    # psycopg2 format specifi olarak yorumlanir (krag_pg ? -> %s cevirisinden sonra).
    desen = f"%,{record_id},%"
    try:
        rows = cur.execute(
            """
            SELECT topluluk_no, boyut, ortak_entityler, ozet, durum
            FROM bellek_topluluklar
            WHERE (',' || kayit_idler || ',') LIKE ?
            ORDER BY boyut ASC
            LIMIT 1
            """,
            (desen,),
        ).fetchall()
    except Exception:
        # Tablo yok (test SQLite) → topluluk katmanı devre dışı
        return None
    if not rows:
        return None
    r = rows[0]
    return {
        "topluluk_no": r["topluluk_no"],
        "boyut": r["boyut"],
        "ortak_entityler": r["ortak_entityler"],
        "ozet": r["ozet"],
        "durum": r["durum"],
    }


def leaf_to_root(record_id: int) -> dict:
    """Leaf→root: id'den sınıf + komşu sınıflar + topluluk (B1).

    Döndürür: {
        'id': int,
        'baslik': str,
        'konu': str,
        'sinif': {...} veya None,
        'komşu_siniflar': [{ad, oncelik, mesafe}, ...],
        'topluluk': {topluluk_no, boyut, ortak_entityler, ozet, durum} veya None,
    }
    """
    con = _conn()
    try:
        cur = con.cursor()

        # Kayıt bilgisi
        row = cur.execute(
            "SELECT id, baslik, konu FROM bellek WHERE id=?", (record_id,)
        ).fetchone()
        if not row:
            return {"id": record_id, "hata": "kayıt yok"}

        # B1: cohesion tabanlı bölge (FAZ 4 topluluğu)
        topluluk = _topluluk_bul(cur, record_id)

        # Sınıf bilgisi
        sinif = cur.execute(
            "SELECT ad, aciklama, oncelik, etiket FROM siniflar WHERE ad=?",
            (row["konu"],),
        ).fetchone()

        # Komşu sınıflar: oncelik yakınlığı + etiket örtüşmesi
        komşular = []
        if sinif:
            # Oncelik yakınındaki sınıflar (±3)
            yakin = cur.execute(
                """
                SELECT ad, oncelik, etiket FROM siniflar
                WHERE oncelik BETWEEN ? AND ? AND ad != ?
                ORDER BY ABS(oncelik - ?)
            """,
                (
                    sinif["oncelik"] - 3,
                    sinif["oncelik"] + 3,
                    row["konu"],
                    sinif["oncelik"],
                ),
            ).fetchall()

            # Etiket örtüşmesi
            if sinif["etiket"]:
                self_tags = set(sinif["etiket"].split("|"))
                for s in yakin:
                    s_tags = set(s["etiket"].split("|")) if s["etiket"] else set()
                    ortak = self_tags & s_tags
                    komşular.append(
                        {
                            "ad": s["ad"],
                            "oncelik": s["oncelik"],
                            "mesafe": abs(s["oncelik"] - sinif["oncelik"]),
                            "etiket_ortak": list(ortak),
                        }
                    )

        return {
            "id": record_id,
            "baslik": row["baslik"],
            "konu": row["konu"],
            "sinif": dict(sinif) if sinif else None,
            "komşu_siniflar": komşular,
            "topluluk": topluluk,
        }
    finally:
        con.close()


def tree_traverse(hedef: str, yon: str = "root-leaf") -> dict:
    """CLI/API giriş noktası."""
    if yon == "root-leaf":
        return root_to_leaf(hedef)
    elif yon == "leaf-root":
        if not hedef.isdigit():
            return {"hata": f"leaf-root için id gerekli, '{hedef}' verildi"}
        return leaf_to_root(int(hedef))
    else:
        return {"hata": f"geçersiz yön: {yon} (root-leaf | leaf-root)"}


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("Kullanım: python krag_tree.py <hedef> [--yön root-leaf|leaf-root]")
        sys.exit(1)

    hedef = sys.argv[1]
    yon = "root-leaf"
    if "--yön" in sys.argv:
        i = sys.argv.index("--yön")
        if i + 1 < len(sys.argv):
            yon = sys.argv[i + 1]

    result = tree_traverse(hedef, yon)
    print(json.dumps(result, indent=2, ensure_ascii=False))
