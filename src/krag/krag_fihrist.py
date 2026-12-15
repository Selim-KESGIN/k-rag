"""K-RAG V2 — Fihrist + granül katmanı (FAZ 5 / madde 4.2).

S3 fihrist temsili (dondurulmuş format, id=1409): konu-gruplu başlıklar +
'id tip-kodu(1 harf) başlık≤50' satırları. Token bütçesi = pencerenin ≤%25'i;
ölçüm (23 Eyl, canlı 27B tokenizer fark yöntemi): artefakt/faz5_token_olcumu_20260923.json
→ 30.636 token / 1309 kayıt (128K %23.9).

Granül rolleri (K7 türetmesi, D-K7 onaylı — tek kaynak scripts/k7_27b_gecis.py):
    summary = başlık.strip()
    claim   = metnin ilk parçası  (re.split (?<=[.!?])\\s+)
    raw     = "başlık. metin"
Sorgu tipi → granül öncelik sıralaması artefakt/granul_matrisi.json'dan okunur
(T2: kodda hardcode YOK).
"""

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

MATRIS_PATH = (
    Path(__file__).resolve().parent.parent / "artefakt" / "granul_matrisi.json"
)

# Tek kaynak: krag_ets.s3_temsil (id=1409 satır formatının dondurulmuş üreticisi).
TIP_KODU = {
    "karar": "K",
    "durum": "D",
    "olay": "O",
    "tespit": "T",
    "ders": "E",
    "plan": "P",
    "tercih": "R",
}

# K7 claim türetmesi (D-K7 onaylı) — scripts/k7_27b_gecis.py:ilk_parca ile birebir.
_CLAIM_SPLIT = re.compile(r"(?<=[.!?])\s+")


def fihrist_s3(con: sqlite3.Connection) -> str:
    """Tam S3 fihrist metni (id=1409 formatı).

    Konu sırası = üye sayısı azalan; konu içi sıra = id artan.
    Regresyon çapası: tmp/fihrist_s3_mevcut.txt (23 Eyl token ölçümü kaynağı).
    """
    grup: dict[str, list[tuple[int, str, str]]] = {}
    for rid, tip, konu, bas in con.execute(
        "SELECT id, tip, konu, baslik FROM bellek ORDER BY id"
    ):
        grup.setdefault(konu, []).append((rid, tip, bas or ""))
    out: list[str] = []
    for konu in sorted(grup, key=lambda k: -len(grup[k])):
        out.append(f"# {konu} ({len(grup[konu])})")
        for rid, tip, bas in grup[konu]:
            out.append(f"{rid} {TIP_KODU.get(tip, '?')} {bas[:50]}")
    return "\n".join(out) + "\n"


def granul_matrisi(path: Path = MATRIS_PATH) -> dict:
    """Granül rol matrisini JSON'dan oku (T2). Dosya yoksa {} (uydurma YOK)."""
    if not path.exists():
        return {}
    d = json.loads(path.read_text(encoding="utf-8"))
    for k in ("R1", "R2", "R3", "R4", "R5", "R6"):
        if k not in d.get("matris", {}):
            raise ValueError(f"granul_matrisi: '{k}' satırı eksik")
    return d


def granul_siralama(
    matris: dict, tip: str, cozulen_tip: str | None = None
) -> list[str]:
    """Tip → granül öncelik sıralaması (matristen; hardcode yok).

    R6 = LLM'in çözdüğü tipin satırı (cozulen_tip zorunlu). R4 = ['fihrist'].
    Eksik/geçersiz girdi → ValueError (sessiz fallback YASAK — 'ölçemedik' kuralı).
    """
    mat = matris["matris"]
    if tip == "R6":
        if not cozulen_tip or cozulen_tip not in mat:
            raise ValueError(
                f"granul_siralama: R6 için geçersiz cozulen_tip={cozulen_tip!r}"
            )
        satir = mat[cozulen_tip]
    else:
        satir = mat[tip]
    if satir == "resolved":
        raise ValueError(
            f"granul_siralama: '{tip}' satırı 'resolved' — cozulen_tip gerekli"
        )
    return list(satir)


def summary_metni(baslik: str | None) -> str:
    """K7 summary granülü (D-K7 onaylı): başlık.strip()."""
    return (baslik or "").strip()


def claim_metni(metin: str | None) -> str:
    """K7 claim granülü (D-K7 onaylı): metnin ilk parçası (?<=[.!?])\\s+ bölmesiyle)."""
    parcalar = _CLAIM_SPLIT.split((metin or "").strip())
    return parcalar[0].strip() if parcalar else ""


def raw_metni(baslik: str | None, metin: str | None) -> str:
    """K7 raw granülü (D-K7 onaylı): 'başlık. metin'."""
    return f"{baslik}. {metin}"


def claim_dokuman(baslik: str | None, metin: str | None) -> str:
    """Claim FTS dokümanı: 'başlık. metin-ilk-parçası'.

    Yalnızca BM25 metni (bellek_claim_fts); K7 embedding tanımı DEĞİŞMEZ
    (claim vektörü hâlâ ilk_parca(metin) — D-K7). 23 Eyl kararı: başlıksız
    doküman 'kapandı' gibi durum kelimelerini kaçırdığı için başlık eklendi.
    """
    b = (baslik or "").strip()
    p = ilk_parca(metin)
    if b and p:
        return f"{b}. {p}"
    return b or p


def ilk_parca(metin: str | None) -> str:
    """Metnin ilk parçası (K7, D-K7 onaylı) — scripts/k7_27b_gecis.py ile birebir."""
    parcalar = _CLAIM_SPLIT.split((metin or "").strip())
    return parcalar[0].strip() if parcalar else ""


def bolge_uyeligi(con: sqlite3.Connection, bolge_ad: str) -> list[int]:
    """Canlı bölge üyeliği (F13). Üç bölge türü:

    1) **entity-birimli** — ``bolge_birimi`` tablosunda entite_ad kaydı var;
       üyelik = her birim adını taşıyan entity'ye sahip kayıtların birleşimi.
    2) **etiket-birimli** — bölge adı ``{konu}-{etiket}`` deseni (ör.
       ``kv-pmem-transcript``); üyelik = o konuda o etikete sahip kayıtlar.
    3) **tekil / kalan** — entity ve etiket kriteri yok;
       "-tam" sonu → konu tümü; "-kalan" sonu → konu eksi diğer bölgelerin üyeleri.
    """
    birimler = [
        r["entite_ad"]
        for r in con.execute(
            "SELECT entite_ad FROM bolge_birimi WHERE bolge_ad=?", (bolge_ad,)
        )
    ]
    if birimler:
        kumeler = [
            set(
                r["bellek_id"]
                for r in con.execute(
                    "SELECT DISTINCT bellek_id FROM entiteler WHERE ad=?", (b,)
                )
            )
            for b in birimler
        ]
        return sorted(set.union(*kumeler)) if kumeler else []

    # Entity kriteri yok → bölge tanımını çek
    bolge = con.execute(
        "SELECT konu, tanim FROM bolgeler WHERE ad=?", (bolge_ad,)
    ).fetchone()
    if not bolge or not bolge["konu"]:
        return []
    konu = bolge["konu"]

    # Tekil bölge ("-tam" sonu): konu tümü
    if bolge_ad.endswith("-tam"):
        return [
            r["id"]
            for r in con.execute(
                "SELECT id FROM bellek WHERE konu=? ORDER BY id", (konu,)
            )
        ]

    # Kalan bölge ("-kalan" sonu): konu eksi diğer bölgelerin üyeleri
    if bolge_ad.endswith("-kalan"):
        digerler: set[int] = set()
        for diger in con.execute(
            "SELECT ad FROM bolgeler WHERE konu=? AND ad!=?", (konu, bolge_ad)
        ):
            digerler.update(bolge_uyeligi(con, diger["ad"]))
        return [
            r["id"]
            for r in con.execute(
                "SELECT id FROM bellek WHERE konu=? ORDER BY id", (konu,)
            )
            if r["id"] not in digerler
        ]

    # Etiket-birimli: bölge adı = "{konu}-{etiket}" → etiket = ad - konu -
    if bolge_ad.startswith(konu + "-"):
        etiket = bolge_ad[len(konu) + 1 :]
        return [
            r["id"]
            for r in con.execute(
                "SELECT id FROM bellek WHERE konu=? AND COALESCE(etiket,'')=? "
                "ORDER BY id",
                (konu, etiket),
            )
        ]

    # Etiket dalı da eşleşmedi → bölge tanımı yok, boş dön (uydurma YASAK)
    return []


def bolge_sinirli_havuz(con: sqlite3.Connection, konu: str) -> dict[int, float]:
    """4.3 T1: R5 + konu-adı → arama uzayı = o konudaki bölgelerin üyeleri.

    Bölgesi OLMAYAN konularda kısıt = konunun tüm kayıtları (degenerasyon;
    bölge dışı aday yine YOK — arama uzayı konu içinde kalır).
    Dönüş: {id: skor} (skor = 1 - sıra/bölge-boyu, bölge içi sıralama 4.3b'de
    meta_vec cosine ile yapılır; deterministik aşamada id sırası).
    """
    bolgeler = [
        r["ad"] for r in con.execute("SELECT ad FROM bolgeler WHERE konu=?", (konu,))
    ]
    konu_kumesi = {
        r["id"] for r in con.execute("SELECT id FROM bellek WHERE konu=?", (konu,))
    }
    if bolgeler:
        # 4.3 T1: arama uzayı = bölgelerin birleşimi KESİ konu — bölge dışı
        # (ve cross-topik) adaylar havuza GİRMEZ (F13: cross-atıflar travers
        # katmanında ele alınır, arama uzayında değil).
        uyeler = set()
        for b in bolgeler:
            uyeler.update(bolge_uyeligi(con, b))
        uyeler &= konu_kumesi
    else:
        uyeler = konu_kumesi
    sirali = sorted(uyeler)
    return {rid: 1.0 - i / max(len(sirali), 1) for i, rid in enumerate(sirali)}


def katman_genisletme(
    con: sqlite3.Connection, kume: list[int], havuz: "dict[int, Any]"
) -> list[int]:
    """4.4: Çok katmanlı sorgu için küme genişletmesi (durum+olay+karar/ders).

    Kriter: kumedeki tip sayısı < 3 VEYA 'neden/gerekçe/başarısız' pattern'i
    sorguda varsa → havuzdan en yüksek skorlu eksik tip temsilcilerini ekle.
    Sonuç: ≥3 farklı tip içeren küme (tek katmanla top-k bunu vermez — plan 4.4).
    """

    # Kumedeki mevcut tipler
    mevcut_tip: set[str] = set()
    for rid in kume:
        r = con.execute("SELECT tip FROM bellek WHERE id=?", (rid,)).fetchone()
        if r:
            mevcut_tip.add(r["tip"])

    # Hedef tip seti: durum + olay + (karar veya ders) — 4.4 T1/T2 kriteri
    hedef_tipler = {"durum", "olay", "karar", "ders"}
    eksik = hedef_tipler - mevcut_tip

    if not eksik or len(mevcut_tip) >= 3:
        return kume  # Zaten ≥3 tip var → genişletme gerekmez

    # Havuzdan en yüksek skorlu eksik tip temsilcilerini ekle
    yeni = list(kume)
    for tip in sorted(eksik):
        # Havuzda bu tipe sahip, kümeye henüz girmemiş en yüksek skorlu kayıt
        aday = []
        for rid, e in havuz.items():
            if rid in yeni:
                continue
            r = con.execute("SELECT tip FROM bellek WHERE id=?", (rid,)).fetchone()
            if r and r["tip"] == tip:
                skor = e["skor"] if isinstance(e, dict) else float(e)
                aday.append((rid, skor))
        if aday:
            en_iyi = max(aday, key=lambda x: x[1])
            yeni.append(en_iyi[0])

    return yeni


def konu_ozeti(con: sqlite3.Connection, konu: str) -> str:
    """4.3 T4 (RAPTOR navigasyon katmanı): konunun 1-2 cümlelik otomatik özeti.

    İçerik: en son 5 kaydın başlık birleşimi (kısaltılmış) + tip dağılımı.
    **Source-of-truth DEĞİL** — navigasyon/oryantasyon katmanı. Model detay
    isterse verbatim çekme tetiklenir (ETS ikinci aşaması).
    Güncelleme: her +250 kayıt eşiğinde yeniden üretilir (F19); toplu rebuild YASAK.
    """
    son5 = con.execute(
        "SELECT tip, baslik FROM bellek WHERE konu=? ORDER BY id DESC LIMIT 5",
        (konu,),
    ).fetchall()
    if not son5:
        return ""
    dist = con.execute(
        "SELECT tip, COUNT(*) n FROM bellek WHERE konu=? GROUP BY tip ORDER BY n DESC",
        (konu,),
    ).fetchall()
    dist_str = ", ".join(f"{d['tip']}×{d[1]}" for d in dist)
    basliklar = " | ".join(r["baslik"][:40] for r in son5[:3])
    return f"[{konu}] {dist_str}. Son: {basliklar}"


def claim_arama(con: sqlite3.Connection, sorgu: str, top: int = 20) -> list[int]:
    """Claim granülü BM25 araması (4.2 T1 yolu; bellek_claim_fts).

    Token kuralı pool_bm25 ile aynı çizgide: anlamlı tokenlar (≥3 char) +
    'k-rag'/'v1' gibi kısa ama belirleyici terimler, OR eşleşmesiyle.
    Sonuç = rank sırası (en yüksek BM25 önce); boş havuz → [].
    """
    kelimeler = [
        w.strip("?!.,;:").replace('"', "")
        for w in re.split(r"\s+", sorgu.strip())
        if w.strip("?!.,;:")
    ]
    # pool_bm25 kuraliyla ayni: ≥3 char anlamlı + rakam içeren kısa tokenlar (V1)
    gorulen: set[str] = set()
    terimler: list[str] = []
    for t in sorted(kelimeler, key=len, reverse=True):
        if (
            len(t) >= 3 or (len(t) >= 2 and any(c.isdigit() for c in t))
        ) and t.lower() not in gorulen:
            gorulen.add(t.lower())
            terimler.append(t)
    match = " OR ".join(f'"{t}"' for t in terimler)
    if not match:
        return []
    rows = con.execute(
        "SELECT bellegid FROM bellek_claim_fts WHERE bellek_claim_fts MATCH ? "
        "ORDER BY rank LIMIT ?",
        (match, top),
    ).fetchall()
    return [r["bellegid"] for r in rows]
