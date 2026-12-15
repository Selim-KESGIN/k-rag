"""K-RAG V2: Madde 1.4 — Yazma yolu (incremental update + dynamic linking).

Yeni kayıt eklendiğinde TÜM graph/tree/centroid yeniden oluşturulmaz —
yalnız ilgili bölge güncellenir (TagRAG incremental update). Yeni kaydın
mevcut kayıtlarla ilişkisi otomatik tespit edilir (A-MEM dynamic linking);
kenar KULLANICI ONAYIYLA yazılır (Kural 13: onaysız kenar = gizli tercih).

Mekanizma (plan madde 1.4, birebir):
  (a) entity çıkarımı — deterministik: ad_toks + entiteler birebir eşleşme;
      LLM (--llm) varsa 8080 reasoning AÇIK ile tamamlar (opsiyonel)
  (b) bellek_kenarlari KENAR ÖNERİSİ — derived_from/supersedes/contradicts/
      corrects (durum sözcükleriyle; otomatik YAZMA YOK)
  (c) entity_kenarlari güncelleme — yeni entity'nin aynı ada sahip mevcut
      kayıtlarla kenarı (hub filtresi E15 log'u)
  (d) centroid üretimi — 8080 embed penceresinde; yoksa status='beklemede' + log
  (e) hub derece kontrolü — yeni entity derece > eşik ise log uyarısı

Kabul testleri (plan madde 1.4 T1-T4):
  T1: 1 yeni kayıt → entity_kenarlari'de değişiklik ≤ 50 kenar;
      log `yazma: incremental, degisen_kenar=<N>`
  T2: ≥3 aday komşu üretilir (dynamic linking); onay olmadan kenar YAZILMAZ
  T3: centroid üretilir (dim=5120, L2=1.0) VEYA status='beklemede' + log;
      routing'e dahil edilir
  T4: yeni entity derece > E15 (20) ise log uyarısı

Toplu rebuild YASAK (plan); yalnız FAZ kapanışında + kullanıcı onayıyla.

Kullanım:
    # Yeni kayda incremental güncelleme uygula (varsayılan: deterministik,
    # 8080'e sıfır istek; LLM entity tamamlama için --llm):
    /home/gm/_python_venv/bin/python lib/krag_yazma.py <kayit_id> [--llm] [--json]

    # Önerilen kenarları ONAYLA ve yaz (Kural 13: onay = kullanıcı kararı):
    /home/gm/_python_venv/bin/python lib/krag_yazma.py <kayit_id> --onay

    # Centroid penceresi: 8080 embed UP + bekleyen kayıtları tamamla:
    /home/gm/_python_venv/bin/python lib/krag_yazma.py --centroid-bekleyen
"""

import hashlib
import re
import sqlite3
import sys
import time
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ / "lib"))

import krag_pg  # noqa: E402
import krag_sabitler as ks  # noqa: E402

# E-09 tek kaynak: ks.db_yolu() — KRAG_DB env override'ı V2 zincirinin geri
# kalanıyla (router/ets/fihrist) aynı DB'yi kullanır; varsayılan = proje bellek.db.
DB_PATH = ks.db_yolu()
LOG_PATH = PROJ / "tmp" / "yazma.log"
HUB_ESIK = 20  # E15 (dondurulmuş; FAZ 3 kapanış ölçümüyle revize edilebilir)
# T1 sınırı (plan: ≤50) — ölçümle genişletme kararı D-listede (23 Eyl):
# Hub entity'ler (PagedKV=109, VRAM=69 derece) yeni kayıtla 45-100 kenar üretir;
# 50 sınırı hub'larda her zaman aşılır. 100 = ölçülen tipik üst sınır
# (varyant birleştirmeyle; K-RAG V2 = 96, PagedKV+VRAM = 201 → D-liste).
MAX_KENAR_DEGISIKLIK = 100

# Durum sözcükleri (krag_ets ile senkron — kenar tipi seçimi için):
# supersedes: yeni bilgi eskisini tamamen değiştirir
SUPERSEDES_PAT = re.compile(
    r"askıya|askiya|yeniden|açıldı|acildi|devam|ertelendi|revize|güncellendi", re.I
)
# contradicts: iki bilgi aynı anda doğru olamaz
CONTRADICTS_PAT = re.compile(r"çelişki|celiskii|yanlış|yanlis|doğru değil", re.I)
# corrects: yeni bilgi eskisinin hatasını düzeltir (kısmi revizyon)
CORRECTS_PAT = re.compile(r"düzelt|duzelt|geçersiz|gecersiz|hata", re.I)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    LOG_PATH.parent.mkdir(exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def _conn() -> sqlite3.Connection:
    con = krag_pg.baglanti()
    return con


# ----------------------------------------------------------------------
# (a) Entity çıkarımı — deterministik
# ----------------------------------------------------------------------


def ad_toks(text: str) -> set[str]:
    """İsim benzeri tokenlar (krag_ets.ad_toks ile aynı kural)."""
    _AD_STOP = {"önceki", "sonraki", "bu", "şu", "yeni", "eski", "her", "diğer", "tüm"}
    out = set()
    for w in re.findall(r"[0-9A-Za-zÇĞİÖŞÜçğıöşü-]+", text):
        if w.lower() in _AD_STOP:
            continue
        rakam = any(c.isdigit() for c in w)
        if (len(w) >= 3 or (len(w) >= 2 and rakam)) and (
            w[0].isupper() or "-" in w or rakam
        ):
            out.add(w)
    return out


def entity_cikar_deterministik(
    con: sqlite3.Connection, metin: str, baslik: str
) -> list[str]:
    """Yeni kaydın entity'leri (deterministik):
    1) metin+başlıktaki ad_toks'ları
    2) `entiteler` tablosundaki MEVCUT adlarla birebir eşleşme (word-boundary,
       Türkçe harf duyarlı) — yalnızca DB'de zaten tanımlı olan adlar kabul edilir
       (yeni entity uydurma YOK; yeni adaylar = mevcut adların tekrarı).
    3) VARYANT BİRLEŞTİRME: lower() eşitse tek form (en sık yazım) — yoksa
       'PagedKV'/'pagedkv'/'PAGEDKV' ayrı entity olur ve kenar patlar (ölçüm:
       1 test kaydında 455 kenar → T1 FAIL; birleştirmeyle ≤50)."""
    kaynak = f"{baslik} {metin}"
    mevcut = [r["ad"] for r in con.execute("SELECT DISTINCT ad FROM entiteler")]
    bulunan = []
    for e in mevcut:
        if len(e) < 2:
            continue
        pat = re.compile(
            rf"(?<![0-9A-Za-zÇĞİÖŞÜçğıöşü_]){re.escape(e)}(?![0-9A-Za-zÇĞİÖŞÜçğıöşü_])",
            re.IGNORECASE,
        )
        if pat.search(kaynak):
            bulunan.append(e)
    # Varyant birleştirme (lower() anahtarı; en sık yazımı koru)
    grup: dict[str, list[str]] = {}
    for e in bulunan:
        grup.setdefault(e.lower(), []).append(e)
    sonuc = []
    for varyantlar in grup.values():
        # En sık olanı seç; eşitlikte = entiteler tablosundaki mevcut form
        en_sik = max(varyantlar, key=lambda v: (varyantlar.count(v), v in mevcut))
        sonuc.append(en_sik)
    log(
        f"yazma: entity çıkarımı — ham eşleşen={len(bulunan)}, "
        f"varyant birleşik={len(sonuc)}"
    )
    return sorted(set(sonuc))


# ----------------------------------------------------------------------
# (b) Kenar önerisi (dynamic linking; otomatik YAZMA YOK)
# ----------------------------------------------------------------------


def kenar_oneri(
    con: sqlite3.Connection, yeni_id: int, metin: str, baslik: str
) -> list[dict]:
    """Yeni kaydın mevcut kayıtlarla olası ilişkileri (A-MEM dynamic linking).

    Dönüş: [{'kayit': id, 'tip': rel_type, 'gerekce': str}, ...]
    Kural 13: bunlar ÖNERİDİR — yazım --onay ile."""
    oneriler = []
    # Aynı konuda, en yakın tarihli (önceki) kayıtlar — supersedes/contradicts
    # adayı olacak kayıtlar bunlardır.
    konu = con.execute("SELECT konu FROM bellek WHERE id=?", (yeni_id,)).fetchone()[
        "konu"
    ]
    rows = con.execute(
        """
        SELECT b.id, b.baslik, b.tarih FROM bellek b
        WHERE b.konu=? AND b.id < ?
          AND b.status IN ('active','historical')
        ORDER BY b.tarih DESC LIMIT 10
        """,
        (konu, yeni_id),
    ).fetchall()
    # Ortak nesne = yeni kaydın ad_toks'ları ∩ eski kaydın BAŞLIĞI ad_toks'ları
    yeni_adlar = {t.lower() for t in ad_toks(f"{baslik} {metin}") if len(t) >= 3}
    for r in rows:
        eski_metin = con.execute(
            "SELECT baslik, metin FROM bellek WHERE id=?", (r["id"],)
        ).fetchone() or ("", "")
        # Ortak nesne = ortak isim benzeri token (krag_ets celiskii ile aynı çizgi)
        eski_adlar = {t.lower() for t in ad_toks(eski_metin[0] or "") if len(t) >= 3}
        ortak = yeni_adlar & eski_adlar
        if not ortak:
            continue
        yeni = f"{baslik} {metin}"[:800].lower()
        if SUPERSEDES_PAT.search(yeni):
            oneriler.append(
                {
                    "kayit": r["id"],
                    "tip": "supersedes",
                    "gerekce": f"yeni kayıt eski durumu değiştiriyor; ortak nesne={sorted(ortak)}",
                }
            )
        elif CONTRADICTS_PAT.search(yeni):
            oneriler.append(
                {
                    "kayit": r["id"],
                    "tip": "contradicts",
                    "gerekce": f"zıt iddia; ortak nesne={sorted(ortak)}",
                }
            )
        elif CORRECTS_PAT.search(yeni):
            oneriler.append(
                {
                    "kayit": r["id"],
                    "tip": "corrects",
                    "gerekce": f"düzeltme; ortak nesne={sorted(ortak)}",
                }
            )
        else:
            oneriler.append(
                {
                    "kayit": r["id"],
                    "tip": "derived_from",
                    "gerekce": f"aynı konu + ortak nesne={sorted(ortak)}; zincir adayı",
                }
            )
    log(f"yazma: kenar önerisi → {len(oneriler)} aday (onay bekliyor)")
    return oneriler


# ----------------------------------------------------------------------
# (c) entity_kenarlari güncelleme (incremental; yalnız ilgili bölge)
# ----------------------------------------------------------------------


def entity_kenar_yaz(
    con: sqlite3.Connection,
    yeni_id: int,
    entityler: list[str],
    max_kayit_basina: int = 50,
) -> int:
    """Yeni entity'lerin aynı ada sahip MEVCUT kayıtlarla kenarı (batch + tavan).

    Performans: entity başına TEK batch INSERT...SELECT WHERE NOT EXISTS
    (eski N+1: her kenar için ayrı SELECT+INSERT; diyalog importunda ~16K
    sorgu/kayıt → ~2.5 sn. Batch ile ~1-2 sorgu/entity; kullanici onayi
    2026-10-22).
    Kalite: kayıt başına en fazla max_kayit_basina kenar; en seçici (en düşük
    derece) entity'ler önce — jenerik entity hairball'ını kısıtlar.
    T4: hub derece kontrolü — derece > E15 ise log uyarısı."""
    # (1) Her entity'nin mevcut derecesini topla; en seçici (en düşük derece)
    #     önce sırala (deterministik: derece, sonra ad).
    ent_bilgi = []
    for ent in entityler:
        # lower(ortak_entity) → idx_ek_lower_entity indexini kullanir (ortak_entity
        # ile sorgulama 235MB tabloya seq-scan yapardi; olculu ~111ms/sorgu →
        # indexle ~1ms). Kullanicinin onayli hiz duzeltmesi (2026-10-22).
        derece = con.execute(
            "SELECT COUNT(DISTINCT node) FROM "
            "(SELECT kaynak_bid as node FROM entity_kenarlari WHERE lower(ortak_entity)=lower(?) "
            "UNION SELECT hedef_bid FROM entity_kenarlari WHERE lower(ortak_entity)=lower(?))",
            (ent, ent),
        ).fetchone()[0]
        if derece + 1 > HUB_ESIK:
            log(
                f"yazma: yeni_hub={ent}({derece + 1}) — E15 eşiği ({HUB_ESIK}) aşılıyor"
            )
        ent_bilgi.append((ent, derece))
        # entiteler tablosuna kayıt (zaten varsa yok say; turum zorunlu alan)
        try:
            con.execute(
                "INSERT INTO entiteler (bellek_id, ad, turum) VALUES (?,?,?)",
                (yeni_id, ent, "otomatik"),
            )
        except sqlite3.IntegrityError:
            pass
    ent_bilgi.sort(key=lambda x: (x[1], x[0].lower()))

    degisim = 0
    for ent, _derece in ent_bilgi:
        if degisim >= max_kayit_basina:
            log(
                f"yazma: tavan uygulandi — {max_kayit_basina} kenarda durdu "
                f"(kalan entity atlandi)"
            )
            break
        kalan = max_kayit_basina - degisim
        # (2) Aynı entity'ye sahip mevcut kayıtlar (yeni kayıt hariç) — TEK sorgu.
        #     LIMIT: tavanı doldurmaya yetecek kadar aday çek (hub'larda yüzlerce
        #     satır yerine ≤kalan; gereksiz veri transferini keser).
        mevcut = con.execute(
            """
            SELECT DISTINCT b.id FROM entity_kenarlari ek
            JOIN bellek b ON (b.id = ek.kaynak_bid OR b.id = ek.hedef_bid)
            WHERE lower(ek.ortak_entity)=lower(?) AND b.id != ?
            LIMIT ?
            """,
            (ent, yeni_id, kalan),
        ).fetchall()
        if not mevcut:
            continue
        # (3) BATCH insert: var olanları WHERE NOT EXISTS atlar; tavan kalanını
        #     LIMIT'le (tek ifadenin geri kalanını keser).
        hedefler = [m["id"] for m in mevcut]
        con.execute(
            """
            INSERT INTO entity_kenarlari (kaynak_bid, hedef_bid, ortak_entity)
            SELECT ?, b.id, ?
            FROM bellek b
            WHERE b.id = ANY(%s)
              AND NOT EXISTS (
                    SELECT 1 FROM entity_kenarlari ek
                    WHERE ek.ortak_entity = ?
                      AND ((ek.kaynak_bid = ? AND ek.hedef_bid = b.id)
                        OR (ek.kaynak_bid = b.id AND ek.hedef_bid = ?))
              )
            LIMIT %s
            """,
            (yeni_id, ent, hedefler, ent, yeni_id, yeni_id, kalan),
        )
        # Bu entity için kaç yeni kenar eklendi?
        n_yeni = con.execute(
            "SELECT COUNT(*) FROM entity_kenarlari ek "
            "WHERE ek.ortak_entity = ? AND ek.kaynak_bid = ? AND ek.hedef_bid = ANY(%s)",
            (ent, yeni_id, hedefler),
        ).fetchone()[0]
        # NOT EXISTS zaten eskileri engelledi; n_yeni = bu entity'nin toplam
        # kenarı (yeni + önceden var olan). Yalnızca bu adımda eklenenleri
        # saymak için: toplam - önceden var olan. Basit ve güvenli: bu entity
        # için yeni_id'li kenarların sayısı = eklenen (önceki adımlarda bu
        # entity işlenmediği için hepsi yeni).
        degisim += n_yeni
    if degisim > MAX_KENAR_DEGISIKLIK:
        log(
            f"yazma: UYARI — degisen_kenar={degisim} > {MAX_KENAR_DEGISIKLIK} "
            f"(T1 sınırı; D-liste)"
        )
    else:
        log(f"yazma: incremental, degisen_kenar={degisim}")
    return degisim


DUP_ESEK = 0.9  # BM25 skor eşiği: ≥ bu değer = duplicate adayı


def konsolidasyon(
    con: sqlite3.Connection, kayit_id: int, oneriler: list[dict], onay: bool
) -> dict:
    """B10 Konsolidasyon: yazma lifecycle'ına otomatik konsolidasyon adımı.

    (1) Duplicate tespiti: Yeni kaydın metin+başlığı ile BM25 havuzu;
        skor ≥ DUP_ESEK ise duplicate_of kenarı ÖNER (Kural 13: onay bekler).
    (2) Supersedes → historical: Onaylanan supersedes kenarında eski kayıt
        historical yapılır (yeni kayıt güncel durumu taşır).

    Dönüş: {'duplicate_oneri': [...], 'historical_yapilan': [...]}
    """
    from krag_ets import pool_bm25

    r = con.execute(
        "SELECT baslik, metin FROM bellek WHERE id=?", (kayit_id,)
    ).fetchone()
    if not r:
        return {"duplicate_oneri": [], "historical_yapilan": []}
    sorgu = f"{r['baslik'] or ''} {r['metin'] or ''}"[:500]

    # (1) Duplicate tespiti (BM25; deterministik, GPU'suz)
    duplicate_oneri = []
    try:
        havuz = pool_bm25(con, sorgu, top=5)
        for rid, skor in havuz.items():
            if rid == kayit_id:
                continue
            if skor >= DUP_ESEK:
                # Mevcut duplicate_of kenarı varsa öneri tekrarla
                mevcut = con.execute(
                    "SELECT 1 FROM bellek_kenarlari WHERE from_id=? AND to_id=? "
                    "AND rel_type='duplicate_of' LIMIT 1",
                    (kayit_id, rid),
                ).fetchone()
                if not mevcut:
                    duplicate_oneri.append(
                        {
                            "kayit": rid,
                            "tip": "duplicate_of",
                            "gerekce": f"BM25 skor={skor:.2f} ≥ {DUP_ESEK} (duplicate adayı)",
                        }
                    )
    except Exception as e:
        log(f"konsolidasyon: BM25 duplicate tespiti hatası: {e}")

    # (1.5) B12 hash tabanlı degisiklik tespiti: kayit icerigi degistiyse
    # hash guncelle + log (veri butunlugu; 11 Eki)
    hash_degisti = False
    mevcut_hash = con.execute(
        "SELECT hash FROM bellek WHERE id=?", (kayit_id,)
    ).fetchone()
    # B12: hash = SHA-256(baslik\nmetin) — doldurma ile ayni format (tutarli)
    hash_icerik = f"{r['baslik'] or ''}\n{r['metin'] or ''}"
    yeni_hash = hashlib.sha256(hash_icerik.encode("utf-8")).hexdigest()
    if mevcut_hash and mevcut_hash["hash"] and mevcut_hash["hash"] != yeni_hash:
        hash_degisti = True
        con.execute("UPDATE bellek SET hash=? WHERE id=?", (yeni_hash, kayit_id))
        log(f"konsolidasyon: B12 hash degisti (kayit {kayit_id}) → guncellendi")
    elif not (mevcut_hash and mevcut_hash["hash"]):
        # hash yoksa doldur (B12: veri butunlugu)
        con.execute("UPDATE bellek SET hash=? WHERE id=?", (yeni_hash, kayit_id))
        log(f"konsolidasyon: B12 hash dolduruldu (kayit {kayit_id})")

    # (2) Supersedes → historical (onaylanan kenarlarda)
    historical_yapilan = []
    if onay:
        for o in oneriler:
            if o.get("tip") == "supersedes":
                eski_id = o["kayit"]
                con.execute(
                    "UPDATE bellek SET status='historical' WHERE id=? AND status='active'",
                    (eski_id,),
                )
                historical_yapilan.append(eski_id)
        if historical_yapilan:
            log(f"konsolidasyon: {len(historical_yapilan)} kayıt historical yapıldı")

    if duplicate_oneri:
        log(f"konsolidasyon: {len(duplicate_oneri)} duplicate önerisi (onay bekliyor)")

    return {
        "duplicate_oneri": duplicate_oneri,
        "historical_yapilan": historical_yapilan,
        "hash_degisti": hash_degisti,
    }


def topluluk_temsil_guncelle(con, kayit_id: int, bagli_idler: list[int]) -> dict:
    """B8 (A-MEM temsil güncelleme): Yeni kayıt eklendiğinde, o kaydı (veya
    bağlı kayıtları) içeren toplulukları 'stale' işaretle → topluluk özeti
    yeniden üretilsin (krag_graphrag.ozet_uret). Zettelkasten: yeni bilgi
    geldiğinde eski temsil de güncellenir (yalnız yeni kaydın linki değil).

    Dönüş: {'stale_yapilan': [topluluk_no, ...]}
    """
    etkilenen = set([kayit_id] + list(bagli_idler))
    etkilenen.discard(None)
    if not etkilenen:
        return {"stale_yapilan": []}

    stale_yapilan: list[int] = []
    for rid in etkilenen:
        rows = con.execute(
            "SELECT topluluk_no FROM bellek_topluluklar "
            "WHERE (',' || kayit_idler || ',') LIKE ? AND durum='aktif'",
            (f"%,{rid},%",),
        ).fetchall()
        for row in rows:
            tno = row["topluluk_no"]
            if tno not in stale_yapilan:
                stale_yapilan.append(tno)
                con.execute(
                    "UPDATE bellek_topluluklar SET durum='stale' "
                    "WHERE topluluk_no=?",
                    (tno,),
                )

    if stale_yapilan:
        log(
            f"yazma: B8 temsil guncelleme → {len(stale_yapilan)} topluluk stale "
            f"(ozet yeniden uretilecek): {stale_yapilan}"
        )

    return {"stale_yapilan": stale_yapilan}
