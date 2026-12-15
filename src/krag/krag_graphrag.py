"""K-RAG V2 FAZ 4: GraphRAG sentez (topluluk kümeleri + sürümlenmiş özetler).

Plan §FAZ 4 (bellek_mimarisi_cikarim_plani_20261011.md):
- Hedef: Projeler arası ortak örüntüler; geniş sentez ("tüm projelerde ortak sorun?").
- Mekanizma: GraphRAG topluluk kümeleri + sürümlenmiş özetler (kaynak kayıtlara
  bağlı; veri değişince yeniden üretilir).

Yaklaşım (11 Eki):
1. Kayıt-grafı = entity_kenarlari (kayıt-kayıt, ortak entity üzerinden).
   Hub entity'ler (derece > eşik) elenir — genel terimler ("bellek", "PG")
   konusal yakınlık göstermez; spesifik entity'ler (derece <= eşik) gösterir.
   Eşik = 5 (ölçüm: modularity 0.659, dev küme yok; eşik 20'de mod 0.191 + 945'lik
   dev küme).
2. Label Propagation ile topluluk tespiti (networkx.algorithms.community).
3. Her topluluk için LLM özet (kaynak kayıtlara bağlı; ozet_imza = kaynak ID
   imzası, veri değişince 'stale' işaretlenir + yeniden üretilir).

Çalıştırma:
    python krag_graphrag.py tespit [--esik 5]      # toplulukları bul + kaydet
    python krag_graphrag.py ozet [--topluluk N]    # özet üret (LLM)
    python krag_graphrag.py liste [--son N]        # toplulukları listele
"""

import argparse
import hashlib
import json
import sys
import time

import krag_pg  # noqa: E402
import krag_sabitler as ks  # noqa: E402
import networkx as nx
from networkx.algorithms.community import (label_propagation_communities,
                                           modularity)

# Hub eşiği (ölçümle seçildi; bkz. modül docstring).
HUB_ESIK = 5

# Özet başına en fazla kaç kaynık başlık verilecek (LLM context bütçesi).
MAKS_KAYNAK = 40


def _conn():
    """Tek bağlantı giriş noktası (krag_pg.baglanti)."""
    return krag_pg.baglanti()


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] graphrag: {msg}", file=sys.stderr)


def _ensure_schema(con) -> None:
    """bellek_topluluklar tablosu (yoksa oluştur)."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS bellek_topluluklar (
            id SERIAL PRIMARY KEY,
            topluluk_no INTEGER NOT NULL,
            kayit_idler TEXT NOT NULL,
            boyut INTEGER NOT NULL,
            ortak_entityler TEXT,
            ozet TEXT,
            ozet_imza TEXT,
            kayit_tarihi TEXT,
            ozet_tarihi TEXT,
            durum TEXT DEFAULT 'aktif'
        )
        """)
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_topluluk_no ON bellek_topluluklar(topluluk_no)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_topluluk_durum ON bellek_topluluklar(durum)"
    )
    con.commit()


def _imza(kayit_idler: list[int]) -> str:
    """Kaynak kayıt ID listesinin imzası (değişim tespiti)."""
    anahtar = ",".join(str(i) for i in sorted(kayit_idler))
    return hashlib.sha1(anahtar.encode()).hexdigest()[:16]


def topluluk_tespit(con, esik: int = HUB_ESIK):
    """Kayıt-grafında topluluk tespiti.

    Dönüş: (topluluklar, istatistik)
      topluluklar: list[dict] — her biri {kayit_idler, ortak_entityler, boyut}
      istatistik: dict — graf/topluluk/modularity özetleri
    """
    # 1) Entity derece (kaç farklı kayıtta geçer)
    rows = con.execute(
        "SELECT ortak_entity, count(DISTINCT kaynak_bid) FROM entity_kenarlari "
        "GROUP BY ortak_entity"
    ).fetchall()
    derece = {r[0]: r[1] for r in rows}
    non_hub = {e for e, k in derece.items() if k <= esik}

    # 2) Non-hub entity kenarlarıyla kayıt-grafı
    G = nx.Graph()
    entity_ortak: dict[tuple, set] = {}
    for a, b, e in con.execute(
        "SELECT kaynak_bid, hedef_bid, ortak_entity FROM entity_kenarlari"
    ).fetchall():
        if e in non_hub:
            G.add_edge(a, b)
            entity_ortak.setdefault((a, b), set()).add(e)
            entity_ortak.setdefault((b, a), set()).add(e)

    if G.number_of_edges() == 0:
        _log("graf BOŞ — topluluk tespit edilemedi")
        return [], {"dugum": 0, "kenar": 0, "topluluk": 0, "modularity": 0.0}

    # 3) Label Propagation ile topluluklar
    comms = list(label_propagation_communities(G))
    comms = [set(c) for c in comms if len(c) >= 2]  # tekil düğümler topluluk değil
    comms.sort(key=len, reverse=True)

    # 4) Her topluluk için ortak entity'leri topla (provenance)
    topluluklar = []
    for i, c in enumerate(comms, 1):
        ortak: set[str] = set()
        for a in c:
            for b in c:
                if a < b and (a, b) in entity_ortak:
                    ortak |= entity_ortak[(a, b)]
        topluluklar.append(
            {
                "topluluk_no": i,
                "kayit_idler": sorted(c),
                "ortak_entityler": sorted(ortak),
                "boyut": len(c),
            }
        )

    istatistik = {
        "dugum": G.number_of_nodes(),
        "kenar": G.number_of_edges(),
        "entity_toplam": len(derece),
        "entity_non_hub": len(non_hub),
        "entity_hub": len(derece) - len(non_hub),
        "topluluk": len(topluluklar),
        "modularity": round(modularity(G, [set(c) for c in comms]), 3),
        "esik": esik,
    }
    return topluluklar, istatistik


def topluluklari_kaydet(con, topluluklar: list[dict]) -> int:
    """Toplulukları bellek_topluluklar tablosuna yaz (topluluk_no bazlı upsert).

    Mevcut bir topluluğun kaynak ID'leri değiştiyse ozet_imza uyuşmaz → durum
    'stale' (özet yeniden üretilmeli). Değişmediyse mevcut özet korunur.
    """
    _ensure_schema(con)
    simdi = time.strftime("%Y-%m-%dT%H:%M")
    guncellenen = 0
    for t in topluluklar:
        ids = t["kayit_idler"]
        imza = _imza(ids)
        idler_str = ",".join(str(i) for i in ids)
        entity_str = ",".join(t["ortak_entityler"]) if t["ortak_entityler"] else None

        mevcut = con.execute(
            "SELECT id, ozet_imza, ozet FROM bellek_topluluklar WHERE topluluk_no=?",
            (t["topluluk_no"],),
        ).fetchone()

        if mevcut:
            eski_imza = mevcut[1]
            ozet = mevcut[2]
            if eski_imza != imza:
                durum = "stale"  # kaynak değişti → özet bayat
            else:
                durum = "aktif"
            con.execute(
                "UPDATE bellek_topluluklar SET kayit_idler=?, boyut=?, "
                "ortak_entityler=?, ozet_imza=?, durum=?, kayit_tarihi=? "
                "WHERE id=?",
                (
                    idler_str,
                    t["boyut"],
                    entity_str,
                    imza,
                    durum,
                    simdi,
                    mevcut[0],
                ),
            )
        else:
            con.execute(
                "INSERT INTO bellek_topluluklar "
                "(topluluk_no, kayit_idler, boyut, ortak_entityler, ozet_imza, "
                "kayit_tarihi, durum) VALUES (?,?,?,?,?,?,?)",
                (
                    t["topluluk_no"],
                    idler_str,
                    t["boyut"],
                    entity_str,
                    imza,
                    simdi,
                    "aktif",
                ),
            )
        guncellenen += 1
    con.commit()
    return guncellenen


def _topluluk_kaynaklari(con, kayit_idler: list[int]) -> list[dict]:
    """Topluluk kayıtlarının (id, baslik, tip, tarih) listesini getir."""
    if not kayit_idler:
        return []
    ph = ",".join("?" * len(kayit_idler))
    rows = con.execute(
        f"SELECT id, baslik, tip, tarih FROM bellek WHERE id IN ({ph}) " "ORDER BY id",
        kayit_idler,
    ).fetchall()
    return [{"id": r[0], "baslik": r[1], "tip": r[2], "tarih": r[3]} for r in rows]


def ozet_uret(con, topluluk_no: int | None = None) -> int:
    """Topluluk özetleri üret (LLM).

    topluluk_no=None → tüm 'aktif' + 'stale' topluluklar; yoksa tek topluluk.
    Özet, kaynak kayıtlara bağlıdır (ozet_imza). Üretim sonrası durum='aktif'.
    """
    _ensure_schema(con)
    if topluluk_no is None:
        rows = con.execute(
            "SELECT topluluk_no, kayit_idler FROM bellek_topluluklar "
            "WHERE durum IN ('aktif','stale') ORDER BY topluluk_no"
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT topluluk_no, kayit_idler FROM bellek_topluluklar "
            "WHERE topluluk_no=?",
            (topluluk_no,),
        ).fetchall()

    if not rows:
        _log("özet üretilecek topluluk yok")
        return 0

    uretilen = 0
    for topluluk_no, idler_str in rows:
        kayit_idler = [int(x) for x in idler_str.split(",") if x]
        kaynaklar = _topluluk_kaynaklari(con, kayit_idler)
        if not kaynaklar:
            continue
        ozet = _llm_ozet(kaynaklar)
        if not ozet:
            _log(f"topluluk {topluluk_no}: LLM özeti alınamadı → atlandı")
            continue
        simdi = time.strftime("%Y-%m-%dT%H:%M")
        imza = _imza(kayit_idler)
        con.execute(
            "UPDATE bellek_topluluklar SET ozet=?, ozet_tarihi=?, durum='aktif' "
            "WHERE topluluk_no=?",
            (ozet, simdi, topluluk_no),
        )
        con.commit()
        uretilen += 1
        _log(
            f"topluluk {topluluk_no}: özet üretildi ({len(ozet)} char, {len(kaynaklar)} kaynak)"
        )
    return uretilen


def _llm_ozet(kaynaklar: list[dict]) -> str | None:
    """Topluluk kayıtlarının LLM özeti (8080). Hata → None."""
    import urllib.request

    # Context bütçesi: en fazla MAKS_KAYNAK başlık
    goster = kaynaklar[:MAKS_KAYNAK]
    liste = "\n".join(
        f"- [{k['id']}] ({k['tip']}, {k['tarih']}) {k['baslik']}" for k in goster
    )
    prompt = (
        "Aşağıdaki kayıtlar, bir bellek sisteminde ortak entity'ler üzerinden "
        "birlikte kümelenmiş kayıtlardır. Bu kümenin NE HAKKINDA olduğunu, "
        "kayıtlar arasındaki ORTAK ÖRNEKLERİ ve TUTARLI DERSLERİ kısa ve "
        "düz bir dille özetle. 3-5 madde, her madde tek cümle. Kayıt ID'lerine "
        "atıf yap. Başka metin yok, YALNIZCA özet.\n\n"
        f"Kayıtlar ({len(kaynaklar)} toplam, ilk {len(goster)} gösteriliyor):\n"
        f"{liste}"
    )
    payload = {
        "model": ks.model_adi(),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 1024,
    }
    try:
        req = urllib.request.Request(
            "http://localhost:8080/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
        return result["choices"][0]["message"]["content"].strip()
    except Exception as e:
        _log(f"LLM özet hatası: {type(e).__name__}: {e}")
        return None


def liste(con, son: int = 20) -> list[dict]:
    """Toplulukları listele (boyut sıralı)."""
    _ensure_schema(con)
    rows = con.execute(
        "SELECT topluluk_no, boyut, durum, ozet_tarihi, "
        "left(ozet, 80) FROM bellek_topluluklar "
        "ORDER BY boyut DESC, topluluk_no LIMIT ?",
        (son,),
    ).fetchall()
    return [
        {
            "topluluk_no": r[0],
            "boyut": r[1],
            "durum": r[2],
            "ozet_tarihi": r[3],
            "ozet_ozet": r[4],
        }
        for r in rows
    ]


def tagchain_bolge(con, entityler: list[str]) -> int | None:
    """B2 (TagRAG tag-chain routing): 2+ entity'nin ortak baskin toplulagini bul.

    Entity'lerin baskin topluluklari (entity_bolge) kesisilir; en az 2 entity ayni
    toplulugu gostermesiyse o topluluk dondurulur (guclu cross-entity routing
    sinyali). Havuz bu topluluga daraltilir. Yoksa None (normal pool'a don).
    """
    if not entityler or len(entityler) < 2:
        return None
    # Entity matcher kucuk harf uretir; entity_bolge orijinal harf tasir →
    # case-insensitive eslesme (LOWER).
    ph = ",".join("?" * len(entityler))
    kucuk = [e.lower() for e in entityler]
    try:
        r = con.execute(
            f"SELECT topluluk_no, count(*) FROM entity_bolge "
            f"WHERE lower(ad) IN ({ph}) AND topluluk_no IS NOT NULL "
            f"GROUP BY topluluk_no HAVING count(*) >= 2 "
            f"ORDER BY count(*) DESC LIMIT 1",
            kucuk,
        ).fetchone()
    except Exception:
        return None  # tablo yok (test modu) → normal pool
    return r[0] if r else None


def main() -> int:
    p = argparse.ArgumentParser(description="K-RAG V2 FAZ 4: GraphRAG sentez")
    sub = p.add_subparsers(dest="komut", required=True)

    p_t = sub.add_parser("tespit", help="toplulukları bul + kaydet")
    p_t.add_argument("--esik", type=int, default=HUB_ESIK, help="hub eşiği (vars. 5)")

    p_o = sub.add_parser("ozet", help="özet üret (LLM)")
    p_o.add_argument("--topluluk", type=int, default=None, help="tek topluluk no")

    p_l = sub.add_parser("liste", help="toplulukları listele")
    p_l.add_argument("--son", type=int, default=20)

    a = p.parse_args()
    con = _conn()
    try:
        if a.komut == "tespit":
            topluluklar, ist = topluluk_tespit(con, esik=a.esik)
            n = topluluklari_kaydet(con, topluluklar)
            print(
                f"TESPIT: {n} topluluk kaydedildi | "
                f"graf={ist['dugum']}d/{ist['kenar']}k | "
                f"entity non-hub={ist['entity_non_hub']}/{ist['entity_toplam']} | "
                f"modularity={ist['modularity']} | esik={ist['esik']}"
            )
            if topluluklar:
                boyutlar = sorted((t["boyut"] for t in topluluklar), reverse=True)
                print(f"boyut: max={boyutlar[0]}, medyan={boyutlar[len(boyutlar)//2]}")
        elif a.komut == "ozet":
            n = ozet_uret(con, a.topluluk)
            print(f"ÖZET: {n} topluluk özeti üretildi")
        elif a.komut == "liste":
            for t in liste(con, a.son):
                ozet = (t["ozet_ozet"] or "(özet yok)").replace("\n", " ")
                print(
                    f"[{t['topluluk_no']}] boyut={t['boyut']} durum={t['durum']} "
                    f"ozet={t['ozet_tarihi'] or '-'} | {ozet}"
                )
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
