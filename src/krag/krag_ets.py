"""K-RAG V2: ETS — kanıt KÜMESİ seçimi (kümesel yeterlilik, top-k değil).

FAZ 4, madde 3. Hedef: cevap kümesi "tek tek en benzer N kayıt" DEĞİL,
sorguyu BİRLİKTE cevaplayan en küçük yeterli küme.

Mekanizma (plana birebir):
- Aday havuzu = ana kanal + genişletmeler (madde 1) + füzyon
- Gereksinim birimleri = sorgunun alt-parçaları (nesne/konu/zaman/ilişki/tema)
  - deterministik: entiteler birebir + konu adı + zaman pattern + ilişki pattern
    + cümle bölme (ve/hem...hem) → tema birimi
  - LLM (opsiyonel, --llm): 8080 reasoning AÇIK; parse hatası → deterministik
    fallback + "ETS düşük güven" rozeti (2. deneme YOK)
- Kümesel yeterlilik = her gereksinim birimini kümede ≥1 kayıt karşılıyor:
  - vektör modu (query_vec/unit_vec'ler + τ artefaktları varsa):
    * nesne birimi: HİBRİT kapı — cos(birim, centroid) ≥ τ_unit VEYA yapısal
      (entity edge / metin birebir). Vektör yapısal zemini daraltmaz; leksikal
      kaçış EKLER (G21 sınıfı). τ_unit yoksa → yalnız yapısal.
    * bireysel skor + NO_MATCH disiplini: cos(sorgu, centroid) ≥ τ_req
  - deterministik mod (varsayılan; embed penceresi gerekmez):
    yapısal/leksikal kapsam (entity_kenarlari, konu, tarih kesiti, token örtüşmesi)
- Seçim: en yüksek bireysel skordan başla; her eklemede eksik birim kümesi
  daralır; tümü kapanınca DUR. Hard cap = 50 (E1).
- Zincir gereksinimi (R2): kümede kesintisiz bellek_kenarlari yolu; kopuksa
  uyarı: "zincir eksik" (T2)
- Çelişki denetimi: contradicts/supersedes kenarı VEYA durum sözcüğü karşıtlığı
  (kapandı/askıya) → her iki kayıt KALIR + provenance; log `ets: celiskii=[...]` (T6)
- Verbatim çekme = ETS'nin ikinci aşaması: bellek.metin DB'den (5.2 T5)
- Eşikler (her ikisi de Gate-B1 ile ölçülür; sabit YOK — E8):
  * τ_req: artefakt/tau_req.json — SORGU seviyesi (tests/tau_gate_kos.py).
  * τ_unit: artefakt/tau_unit.json — BİRİM seviyesi (tests/tau_unit_olcum.py);
    kısa isim string'leri ayrı dağılım oluşturur, sorgu τ'sı ile kalibre edilmez
    (2026-09-22 ölçümü: τ_req ile tüm nesne birimleri düştü → ETS 9/15 gerileme).
  Yoksa o katman yapısal fallback'e düşer + log ("ölçemedik" = artefaktsız).

Kullanım:
    python krag_ets.py --sorgu "<sorgu>" [--kanal bm25|graph|ppr|temporal|tree|tag|olay]
                       [--hedef H] [--top N] [--llm] [--json]
"""

import argparse
import json
import math
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# KRAG_DB env override
import krag_pg  # noqa: E402 (Adım 4, hukuk K kolu) — tek kaynak ks.db_yolu();
import krag_sabitler as ks  # noqa: E402
from krag_graph import DEFAULT_HUB_THRESHOLD, zincir_kontrolu  # noqa: E402
from krag_router import TIME_PATTERNS  # noqa: E402
from krag_router import (
    RELATION_PATTERNS,
    EntityMatcher,
    _has_any,
    cok_kavram_mi,
    get_entities,
    get_konular,
)

# varsayılan = proje bellek.db (mevcut 107 test bu varsayılanla koşar).
DB_PATH = ks.db_yolu()
LOG_PATH = Path(__file__).resolve().parent.parent / "tmp" / "ets.log"
TAU_PATH = Path(__file__).resolve().parent.parent / "artefakt" / "tau_req.json"
HARD_CAP = 50  # E1 (dondurulmuş)
# B13 vektor (11 Eki): vektor modunda per-unit seçim top-1 değil top-N —
# beklenen kayıt saf cosine top-10'da ama top-1 değilse (G53/G57 sınıfı)
# kumeye girer. Deterministik modda davranış değişmez (top-1).
VEKTOR_TOP_N = 3
# B7 PPR (11 Eki): vektor modunda PPR top-N kayıtlarına cosine skoruna eklenen
# maksimum boost (graph yakınlığı sinyali). PPR skoru normalize edilir (max=1.0);
# boost = PPR_BOOST * (ppr_skor / ppr_max). Küçük tutulur: cosine asıl sinyal,
# PPR yalnız tie-break / τ_req sınırındaki kayıtları itme.
PPR_BOOST = 0.05
# 3010 açığı (21 Eki): tip= gereksinimi SERT filtre değil, AĞIRLIK. Tip eşleşen
# kayda küçük bonus (tip eşleşmezse elenmez, hafif geriler). İçerik asıl sinyal;
# tip yalnız lehte küçük itki (PPR_BOOST ile aynı küçük mertebede).
TIP_AAGIRLIK = 0.05

STOPWORDS = {
    "ve",
    "hem",
    "ile",
    "mi",
    "mu",
    "mı",
    "mü",
    "i",
    "ı",
    "u",
    "ü",
    "e",
    "a",
    "de",
    "da",
    "ne",
    "nedir",
    "neydi",
    "niye",
    "nasıl",
    "kaç",
    "hangi",
    "olarak",
    "bu",
    "şu",
    "o",
    "biz",
    "ben",
    "sen",
    "siz",
    "onlar",
}

# Türkçe-farkındalıklı word boundary (token eşleşmeleri için): Türkçe harfler
# kelime PARÇASIDIR — yoksa "ba"→"bağlantılı", "alındı"→"alındığı" yanlış eşleşir.
_BN = r"(?<![0-9A-Za-zÇĞİÖŞÜçğıöşü_-])"
_BS = r"(?![0-9A-Za-zÇĞİÖŞÜçğıöşü_-])"


def _tok_pat(t: str):
    return re.compile(_BN + re.escape(t) + _BS, re.I)


# Durum sözcüğü karşıtlığı (çelişki denetimi, T6): aynı nesne için zıt iddia
CEKISKI_A = re.compile(
    r"kapand|kapaniş|kapatıldı|kapatildi|sonuçlandı|sonuclandi|tamam|bitti", re.I
)
CEKISKI_B = re.compile(
    r"askıya|askiya|devam|aktif|yeniden|açıldı|acildi|beklemede|ertelendi", re.I
)

# Durum-doğrulama sorusu ("X kapandı mı?" / "X tamamlandı mı yoksa eksik mi?"):
# durum fiili + evet/hayır işareti (router'daki DURUM_FIIL_ROLLER/DURUM_SORU_ISARET
# ile senkron — tek kaynak kuralı: değişiklikte ikisi birden güncellenir).
DURUM_FIILLER = [
    "kapandı",
    "kapatildi",
    "çalışıyor",
    "bitti",
    "tamamlandı",
    "açık",
    "kapalı",
    "askıda",
    "kaldı",
    "yapıldı",
    "kuruldu",
    "değişti",
    "degisti",
]
DURUM_SORU_FORMU = re.compile(r"\b(mı|mi|mu|mü)\b", re.I)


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


def load_tau_req():
    """τ_req artefaktından oku (Gate-B1 ile üretilir). Yoksa None (sabit UYDURMA).

    τ_req = SORGU seviyesi: bireysel skor sıralaması + NO_MATCH disiplini
    (top-1 < τ → boş küme). Kaynak: tests/tau_gate_kos.py (gold matris)."""
    if TAU_PATH.exists():
        try:
            d = json.loads(TAU_PATH.read_text())
            return float(d["tau_req"])
        except Exception as e:
            log(f"ets: tau_req.json okunamadı: {e} → None")
    return None


TAU_UNIT_PATH = Path(__file__).resolve().parent.parent / "artefakt" / "tau_unit.json"


def load_tau_unit():
    """τ_unit artefaktından oku (BİRİM seviyesi Gate-B1). Yoksa None.

    τ_unit = NESNE birimi kapısı: cos(entity adı, kayıt centroid'u) ≥ τ_unit.
    Sorgu dağılımından AYRI ölçülür — kısa isim string'lerinin cosine'ı sistemli
    olarak daha düşüktür (2026-09-22 vektör koşusu: τ_req ile tüm nesne birimleri
    düştü → ETS 9/15 < deterministik 12/15; kök neden ölçümüyle doğrulandı).
    Yoksa None → nesne kapısı yapısal kalır (deterministik zemin)."""
    if TAU_UNIT_PATH.exists():
        try:
            d = json.loads(TAU_UNIT_PATH.read_text())
            return float(d["tau_unit"])
        except Exception as e:
            log(f"ets: tau_unit.json okunamadı: {e} → None")
    return None


# ----------------------------------------------------------------------
# Vektör modu (10 Eki geçişi, id=2059): TEK embedding = bge-m3-turkish-
# legal-selimkeskin (1024 boyut, yerel; 8080 gerekmez) + vektörler PG
# 'bellek' DB'sinden (bellek_vektor). Eski: 8080 27B-5120 + bellek_pmem.
# ----------------------------------------------------------------------
SELIMKESKIN_MODEL = "/mnt/twinmos-data/ai_models/bge-m3-turkish-legal-selimkeskin"
PG_DSN = "host=localhost port=5437 dbname=krag_v3 user=gm"
PG_BATCH = 16
EXPECTED_DIM = 1024  # selimkeskin (XLM-RoBERTa hidden_size; ölçülü)
_EMBED_CACHE: dict[str, list[float]] = {}
_ST_MODEL = None  # SentenceTransformer (gecikmeli, süreç tek örneği)
_PG_MATRIS = None  # (ids, mat, idx) — süreç tek örneği
EMBED_DAEMON_URL = "http://127.0.0.1:8091"  # selimkeskin embed daemon (Dalga 1.1)


def _st_model():
    """selimkeskin modeli — gecikmeli yükleme (süreç tek örneği)."""
    global _ST_MODEL
    if _ST_MODEL is None:
        from sentence_transformers import SentenceTransformer

        _ST_MODEL = SentenceTransformer(
            SELIMKESKIN_MODEL, device="cuda", model_kwargs={"dtype": "float16"}
        )
    return _ST_MODEL


def pg_vektor_matrisi():
    """Tüm kayıt vektorları PG'den (bellek DB, bellek_vektor) — TEK sorgu,
    süreç tek örneği. (ids, mat, idx) döner; mat (N,1024) float32 normalize.
    Hata (PG kapalı, boş tablo, boyut) → None (çağıran deterministik'e düşer)."""
    global _PG_MATRIS
    if _PG_MATRIS is not None:
        return _PG_MATRIS
    try:
        import numpy as np
        import psycopg2

        conn = psycopg2.connect(PG_DSN)
        cur = conn.cursor()
        cur.execute("SELECT bellek_id, vec::text FROM bellek_vektor ORDER BY bellek_id")
        rows = cur.fetchall()
        conn.close()
        if not rows:
            log("ets: PG bellek_vektor BOŞ → None (deterministik mod)")
            return None
        mat = np.empty((len(rows), EXPECTED_DIM), dtype="float32")
        ids: list[int] = []
        for i, (rid, t) in enumerate(rows):
            vals = [float(x) for x in t[1:-1].split(",")]
            if len(vals) != EXPECTED_DIM:
                log(f"ets: PG vektor boyutu {len(vals)} ≠ {EXPECTED_DIM} → None")
                return None
            mat[i] = vals
            ids.append(rid)
        mat /= np.linalg.norm(mat, axis=1, keepdims=True)
        _PG_MATRIS = (ids, mat, {rid: i for i, rid in enumerate(ids)})
        log(f"ets: PG vektor matrisi — {len(ids)} kayıt (bellek DB @5437)")
        return _PG_MATRIS
    except Exception as e:
        log(
            f"ets: PG erişimi hatası: {type(e).__name__}: {e} → None "
            "(PG @5437 ayakta mı? — kalıcı kural: ayakta kalır, kapalıysa başlat)"
        )
        return None


def pg_vektor_topk(query_vec: list[float], k: int = 100) -> dict[int, float] | None:
    """Vektör modu top-k (Dalga 1.2): SQL `ORDER BY vec <-> query LIMIT k`.

    Cosine C'de (pgvector); büyük ölçekte HNSW index devreye girer (bv_hnsw_test).
    Matrix cosine ile birebir aynı sonuç (5/5 gold top-10 %100 kesiş, 21 Eki).
    Dönüş: {bellek_id: cosine} (cosine = 1 - cosine_distance). Hata → None.
    """
    try:
        import psycopg2

        qstr = "[" + ",".join(repr(float(x)) for x in query_vec) + "]"
        conn = psycopg2.connect(PG_DSN)
        cur = conn.cursor()
        cur.execute(
            "SELECT bellek_id, 1 - (vec <-> %s::vector) AS cos "
            "FROM bellek_vektor ORDER BY vec <-> %s::vector LIMIT %s",
            (qstr, qstr, k),
        )
        rows = cur.fetchall()
        conn.close()
        return {int(rid): float(cos) for rid, cos in rows}
    except Exception as e:  # noqa: BLE001
        log(f"ets: pg_vektor_topk hatası: {type(e).__name__}: {e} → None")
        return None


def atomic_retrieval(
    con,
    query_vec: str,
    top_k: int = 50,
    hops: int = 1,
    tarih_after: str = "2026-01-01",
    out_k: int = 20,
) -> list[dict]:
    """6.7 (21 Eki): Atomik SQL retrieval (Omni RAG → Postgres).

    Tek SQL'de: (1) vektor top-K (cosine, HNSW'li), (2) recursive graf
    genisletmesi (N hop, idx_bkenar_from/to ile), (3) temporal + status filtre.
    Motor degisimi gerekmez (Postgres+pgvector+graph yetiyor); atomiclik SQL
    icerinde (recursive CTE) elde edilir. Mevcut ETS/fuse korunur; bu yeni,
    paralel bir yol (daha sade: B13/supersession yok).

    Args:
        con: krag_pg baglantisı (execute/cursor destekli).
        query_vec: query vektoru (text, '::vector' cast edilecek).
        top_k: vektor top-K (varsayilan 50).
        hops: graf genisletme derinligi (varsayilan 1).
        tarih_after: temporal filtre (varsayilan 2026-01-01).
        out_k: cikti limit (varsayilan 20).

    Returns:
        [{id, skor, status, tip, baslik}, ...] (skor=cosine, aktif + tarih>=T).
    """
    SQL = """
    WITH RECURSIVE
    vektoralan AS (
        SELECT bellek_id AS rid
        FROM bellek_vektor
        ORDER BY vec <-> %(qvec)s::vector
        LIMIT %(k)s
    ),
    graf(rid, hop) AS (
        SELECT rid, 0 FROM vektoralan
        UNION
        SELECT
            CASE WHEN k.from_id = g.rid THEN k.to_id ELSE k.from_id END,
            g.hop + 1
        FROM graf g
        JOIN bellek_kenarlari k ON k.from_id = g.rid OR k.to_id = g.rid
        WHERE g.hop < %(hops)s
    ),
    tum AS (
        SELECT DISTINCT rid FROM vektoralan
        UNION
        SELECT DISTINCT rid FROM graf
    )
    SELECT b.id, 1 - (bv.vec <-> %(qvecb)s::vector) AS skor,
           b.status, b.tip, b.baslik
    FROM tum t
    JOIN bellek b ON b.id = t.rid
    JOIN bellek_vektor bv ON bv.bellek_id = b.id
    WHERE b.status = 'active' AND b.tarih >= %(tarih)s
    ORDER BY skor DESC
    LIMIT %(outk)s
    """
    rows = con.execute(
        SQL,
        {
            "qvec": query_vec,
            "qvecb": query_vec,
            "k": top_k,
            "hops": hops,
            "tarih": tarih_after,
            "outk": out_k,
        },
    ).fetchall()
    return [
        {
            "id": r["id"],
            "skor": float(r["skor"]),
            "status": r["status"],
            "tip": r["tip"],
            "baslik": r["baslik"],
        }
        for r in rows
    ]


def _embed_daemon(texts: list[str]) -> list[list[float]] | None:
    """Embed daemon (:8091, selimkeskin) üzerinden batch embed (Dalga 1.1/1.2).

    In-process sentence_transformers (_python_venv) kırık (CoSENTLoss circular
    import) → hem sorgu hem birim embed daemon'a gider (ayni reçete; matrix
    cosine ile 0.999999 uyumlu). Daemon kapalıysa/hatada → None.
    """
    import json as _json
    import urllib.request

    try:
        istek = _json.dumps({"texts": texts}).encode()
        req = urllib.request.Request(
            EMBED_DAEMON_URL + "/embed",
            data=istek,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            return _json.loads(r.read())["vectors"]
    except Exception as e:  # noqa: BLE001
        log(f"ets: daemon embed hatası: {type(e).__name__}: {e} → None")
        return None


def _embed_sorgu_daemon(sorgu: str) -> list[float] | None:
    """Sorgu vektörü — daemon üzerinden (tek metin). Hata/kapalı → None."""
    v = _embed_daemon([sorgu])
    return v[0] if v else None


def _embed_daemon_hazir() -> bool:
    """Embed daemon (:8091) erişilebilir mi? (fail-safe probe, ~1-2 ms).

    HYBRID (retrieval integration, 21 Eki): default yol semantic'i kullanmak
    için daemon'un canlı olduğunu kontrol eder; kapalıysa deterministik (BM25)
    'e düşer (fail-safe). /health ucu JSON {'ok': true} döndürür."""
    import urllib.request

    try:
        with urllib.request.urlopen(EMBED_DAEMON_URL + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def embed_metinler(texts: list[str]) -> list[list[float]] | None:
    """Batch embed (yerel selimkeskin — 8080 gerekmez). Süreç içi cache;
    yalnız eksikleri göder. Hata/eksik → None (çağıran deterministik'e düşer)."""
    import numpy as np

    eksik = [t for t in dict.fromkeys(texts) if t not in _EMBED_CACHE]
    if eksik:
        # Daemon önce dene (CPU/CUDA ayarı daemon'da; fn kapalı olmadan çalışır).
        for i in range(0, len(eksik), PG_BATCH):
            parca = eksik[i : i + PG_BATCH]
            vektorler = _embed_daemon(parca)
            if vektorler is None or len(vektorler) != len(parca):
                break
            for t, row in zip(parca, vektorler):
                _EMBED_CACHE[t] = [float(x) for x in row]
        if all(t in _EMBED_CACHE for t in eksik):
            log(
                f"ets: embed — {len(eksik)} metin (daemon :8091, cache={len(_EMBED_CACHE)})"
            )
            return [_EMBED_CACHE[t] for t in texts]
        # In-process fallback (CUDA penceresi; 312 venv + boş GPU gerekir).
        try:
            model = _st_model()
            for i in range(0, len(eksik), PG_BATCH):
                parca = eksik[i : i + PG_BATCH]
                v = model.encode(
                    parca, normalize_embeddings=True, convert_to_numpy=True
                )
                v = np.asarray(v, dtype="float32")
                if v.shape[1] != EXPECTED_DIM:
                    log(f"ets: embed boyutu {v.shape[1]} ≠ {EXPECTED_DIM} → None")
                    return None
                for t, row in zip(parca, v):
                    _EMBED_CACHE[t] = [float(x) for x in row]
            log(
                f"ets: embed — {len(eksik)} metin (yerel selimkeskin, cache={len(_EMBED_CACHE)})"
            )
        except Exception as e:
            log(f"ets: embed hatası: {type(e).__name__}: {e} → None")
            return None
    return [_EMBED_CACHE[t] for t in texts]


def embed_kontrol() -> int:
    """Yerel selimkeskin + PG erişim kontrolü (fail-fast).

    Hata durumunda --vektor KULLANILMAZ; deterministik mod çalışmaya devam
    eder. (Eski 8080/Cerberus pencere bağımlılığı kalktı — id=2059.)"""
    mat = pg_vektor_matrisi()
    if mat is None:
        raise SystemExit(
            "[HATA] PG bellek DB vektör matrisi alınamadı.\n"
            "       PG @5437 ayakta mı? (kalıcı kural: ayakta; kapalıysa başlat)\n"
            "       Sakin pencerede --vektor KULLANMA (deterministik mod geçerli)."
        )
    vec = embed_metinler(["k-rag v2 embed kontrol"])
    if vec is None:
        raise SystemExit("[HATA] yerel embed yanıt vermedi → vektör modu ölçülemez")
    dim = len(vec[0])
    if dim != EXPECTED_DIM:
        log(f"ets: embed boyutu {dim} ≠ {EXPECTED_DIM} (D-liste)")
    return dim


# ----------------------------------------------------------------------
# Gereksinim birimi ayrıştırma
# ----------------------------------------------------------------------


def _tokens(text: str) -> list[str]:
    out = []
    for w in re.split(r"[^0-9A-Za-zÇĞİÖŞÜçğıöşü]+", text.lower()):
        if len(w) >= 3 and w not in STOPWORDS:
            out.append(w)
    return out


# Cümle başı büyük harf YALNIZCA yazım: bunlar isim sayılmaz (dondurulmuş liste)
_AD_STOP = {"önceki", "sonraki", "bu", "şu", "yeni", "eski", "her", "diğer", "tüm"}


def ad_toks(text: str) -> set[str]:
    """İsim benzeri tokenlar: büyük harfle başlayan / tireli / rakam içeren.
    Uzunluk ≥3, AMA rakam içerenler ≥2 ('V1', '4B' versiyon işaretleri).
    'K-RAG', 'V1', '27B' → yakalanır; 'askıya' → yakalanmaz.
    _AD_STOP'taki sıradan sözcükler cümle başı büyük harfle bile isim sayılmaz
    ("Önceki durum neydi" → 'önceki' referans DEĞİL)."""
    out = set()
    for w in re.findall(r"[0-9A-Za-zÇĞİÖŞÜçğıöşü-]+", text):
        if w.lower() in _AD_STOP:
            continue
        rakam = any(c.isdigit() for c in w)
        if (len(w) >= 3 or (len(w) >= 2 and rakam)) and (
            w[0].isupper() or "-" in w or rakam
        ):
            out.add(w.lower())
    return out


def cumle_parcalari(sorgu: str) -> list[str]:
    """Sorguyu 've'/'hem' bağlaçları VEYA cümle sonu ('?') ile parçalara böl.
    Çok-cümleli sorgu = çok-parçalı bilgi gereksinimi (tema birimleri + havuz)."""
    # Non-capturing group: re.split, capturing grup varsa separator'ı listede
    # None olarak döndürür (kapmayan dalda).
    parcalar = [
        p.strip(" ?!.,;:")
        for p in re.split(r"\b(?:ve|hem)\b|\?", sorgu, flags=re.I)
        if p and p.strip(" ?!.,;:")
    ]
    return [p for p in parcalar if len(_tokens(p)) >= 2 or ad_toks(p)]


# G-2a (28 Eyl, id=1647): konu-adı eşleştirmesi toleranslı.
# Eski matcher = birebir tam-sözcük regex: sorgudaki 'hukuk korpusu', 'hukuk-corpus'
# konusu için konu birimi üretmiyordu (tire + corpus/korpus yazımı + Türkçe son ek).
# Şimdi İKİ TARAFTAN aynen normalize edilir: küçük harf, çğıöşü → ASCII,
# c→k transliterasyonu (corpus/korpus), '-'/'_' → ' '. Eşleşme = konunun TÜM
# tokenlarının sorgu token dizisinde ARDI ARDINA görünmesi; tek token için ek
# toleransı (ör. 'korpusu' ↔ 'korpus') en az 5 karakterde önek eşleşmesiyle.
_KONU_ASRILMA = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


def _konu_norm(s: str) -> str:
    s = s.translate(_KONU_ASRILMA).lower().replace("c", "k")
    return re.sub(r"[^a-z0-9]+", " ", s)


def _konu_toklari(s: str) -> list[str]:
    return [t for t in _konu_norm(s).split() if t]


def _konu_iceriyor(sorgu: str, konu: str) -> bool:
    """Sorgu, konuyu (transliterasyon/tire/ek toleranslı) içeriyor mu?"""
    kt = _konu_toklari(konu)
    qt = _konu_toklari(sorgu)
    if not kt or not qt:
        return False

    def uyumlu(a: str, b: str) -> bool:
        if a == b:
            return True
        return min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a))

    n = len(kt)
    for i in range(len(qt) - n + 1):
        if all(uyumlu(q, k) for q, k in zip(qt[i : i + n], kt)):
            return True
    return False


def parse_gereksinimler(sorgu: str, con: sqlite3.Connection) -> list[dict]:
    """Deterministik gereksinim birimi ayrıştırma (8080 KAPALI senaryo dahil).

    D3.2 (FAZ D-1, 28 Eyl; düzeltme 03 Eki): çok-kavram sorgusunda entity
    birimleri YOK — adres çözümü (krag_address.py L0-L3) bu sorguları çözer.
    Entity matcher'ı tekil tokenları ('mahkemesi', 'davalının') entity sanıp
    hub birimleri üretir; çok-kavram sorgusunda bu birimler gold'u değil
    hub'ı seçer. Tespit = krag_router.cok_kavram_mi() (TEK KAYNAK): ≥2 virgül/
    semikolon parçası VEYA tekil ≥3-token kavram + birebir entity YOK."""
    entities = get_entities(con)
    konular = get_konular(con)

    # D3.2: çok-kavram tespiti — TEK KAYNAK krag_router.cok_kavram_mi() (03 Eki).
    # Önce entity eşleşmesi, sonra tespit: birebir entity içeren tekil sorgu
    # demote edilmez (eski kural her ≥3-kelimelik soruyu düşürüyordu; gold-60 ölçümü).
    # cok_kavram=True ise entity birimleri YOK (id=1598(2): 'mahkemesi' → 10969 kayıt hub'u).
    matcher = EntityMatcher(entities)
    found_ents = matcher.match(sorgu)
    if cok_kavram_mi(sorgu, found_ents):
        found_ents = []
    # G-2a (28 Eyl): toleranslı eşleşme — eski birebir regex'in yerini aldı
    # (tire/boşluk + c↔k + ek toleransı; ölçüm id=1646/1647).
    konu_adi = next((k for k in konular if _konu_iceriyor(sorgu, k)), None)

    birimler: list[dict] = []

    for e in found_ents:
        birimler.append({"tip": "nesne", "deger": e, "kanit": "entiteler-birebir"})

    if konu_adi:
        birimler.append({"tip": "konu", "deger": konu_adi, "kanit": "konu-adı"})

    zaman_pat = _has_any(sorgu, TIME_PATTERNS)
    if zaman_pat:
        tarih_parca = None
        m = re.search(
            r"(\d{1,2})\s+(oca|şub|mar|nis|may|haz|tem|a?gu|eyl|eki|kas|ara)",
            sorgu,
            re.I,
        )
        if m:
            aylar = [
                "",
                "oca",
                "şub",
                "mar",
                "nis",
                "may",
                "haz",
                "tem",
                "ağu",
                "eyl",
                "eki",
                "kas",
                "ara",
            ]
            ay_idx = next(
                i
                for i, a in enumerate(aylar)
                if a and m.group(2).lower().startswith(a[:3])
            )
            tarih_parca = f"2026-{ay_idx:02d}-{int(m.group(1)):02d}"
        birimler.append(
            {
                "tip": "zaman",
                "deger": zaman_pat,
                "tarih_parca": tarih_parca,
                "kanit": "zaman-pattern",
            }
        )

    iliski_pat = _has_any(sorgu, RELATION_PATTERNS)
    if iliski_pat:
        birimler.append(
            {"tip": "ilişki", "deger": iliski_pat, "kanit": "ilişki-pattern"}
        )

    # Tip birimi: sorgu belirli KAYIT TİPİ soruyorsa ("bge-m3 sapması DERSİ" → ders).
    # bellek.tip ilk sınıf alanıdır; kök + ek (≤8 harf, Türkçe bitişik ekler:
    # "kararlarının"=7). İLİŞKİ pattern'ın tükettiği kök tip sayılmaz:
    # "önceki durum neydi?" → "durum" buradaki bilgi yönüdür, kayıt tipi değil.
    TIP_STEMLER = {
        "karar": "karar",
        "durum": "durum",
        "olay": "olay",
        "tespit": "tespit",
        "ders": "ders",
        "plan": "plan",
        "tercih": "tercih",
    }
    # Tüketilen ifadeler: durum-sorgulama kalıpları — içindeki kök kayıt tipi
    # değil, bilgi yönüdür ("...ve önceki durum neydi?"). D-liste (2026-09-22):
    # "önceki durum" RELATION_PATTERNS'tan da çıkarıldı (sahte R2).
    tuketilen = [p for p in ("önceki durum",) if re.search(re.escape(p), sorgu, re.I)]
    tip_birim = None
    for w in re.findall(r"[a-zçğıöşü]+", sorgu.lower()):
        for stem, tip in TIP_STEMLER.items():
            if any(stem in c.lower() for c in tuketilen):
                continue
            if iliski_pat and stem in iliski_pat.lower():
                continue
            if (
                w == stem or (w.startswith(stem) and len(w) - len(stem) <= 8)
            ) and not tip_birim:
                tip_birim = {"tip": "tip", "deger": tip, "kanit": f"tip-kök ({w})"}
        if tip_birim:
            break
    if tip_birim:
        birimler.append(tip_birim)

    # Durum-doğrulama sorusu ("K-RAG V1 kapandı mı?"): durum fiili + evet/hayır
    # formu. Bilgi gereksinimi = nesnenin güncel durumu + (varsa) karşıt
    # durum kayıtları — cevap kümesi TEKIL değil, durum kanıtı.
    fiil_hitap = next(
        (f for f in DURUM_FIILLER if re.search(rf"\b{re.escape(f)}\b", sorgu, re.I)),
        None,
    )
    if fiil_hitap and DURUM_SORU_FORMU.search(sorgu):
        birimler.append(
            {
                "tip": "durum",
                "deger": fiil_hitap,
                "referent_kendi": ad_toks(sorgu),
                "referent_miras": set(),
                "kanit": f"durum-soru ({fiil_hitap})",
            }
        )

    # Tema birimleri: cümle bölme (ve / hem...hem). Her parça ayrı bilgi
    # gereksinimidir. Çekirdek çözüm (deterministik): önceki parçadaki İSİMLER,
    # sonraki parçanın bağlamıdır — "K-RAG V1 neden kapandı ve önceki durum
    # neydi?" → 2. parçadaki "önceki durum" referansı K-RAG V1'e aittir.
    parcalar = cumle_parcalari(sorgu)
    if len(parcalar) >= 2:
        baglam: set[str] = set()
        for p in parcalar:
            kendi_ad = ad_toks(p)
            birimler.append(
                {
                    "tip": "tema",
                    "deger": p,
                    "kanit": "cümle-bölme",
                    "efektif_toks": set(_tokens(p)) | kendi_ad | baglam,
                    "referent_kendi": kendi_ad,  # bu parçanın kendi nesneleri
                    "referent_miras": baglam.copy(),  # önceki parçalardan devralınan
                }
            )
            baglam |= kendi_ad
        log(
            f"ets: tema bağlamı (sol→sağ isim aktarımı): "
            f"{[(b['referent_kendi'], b['referent_miras']) for b in birimler if b['tip'] == 'tema']}"
        )

    log(
        f"ets: gereksinimler(n={len(birimler)}) = "
        f"{[(b['tip'], b['deger'][:40]) for b in birimler]}"
    )
    return birimler


def llm_gereksinimler(sorgu: str) -> list[dict] | None:
    """LLM gereksinim ayrıştırma (8080, reasoning AÇIK). Parse hatası → None."""
    import urllib.request

    prompt = (
        "K-RAG bellek sisteminde bir sorgunun bilgi gereksinimlerini alt-parçalara ayır.\n"
        "Her parça ayrı bir kayıtlarla karşılanabilir bilgi isteğidir.\n"
        "YALNIZCA şu JSON şemasını üret, başka metin yok:\n"
        '{"birimler": [{"tip": "nesne|konu|zaman|ilişki|tema", '
        '"deger": "<kısa ifade>", "aciklama": "<tek cümle>"}]}\n'
        f"Sorgu: {sorgu}"
    )
    import krag_sabitler as ks  # noqa: E402

    payload = {
        "model": ks.model_adi(),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 4608,
    }  # reasoning bütçesi + çıktı (madde 2 kuralı)
    log(f"ets: LLM gereksinim ayrıştırması — {sorgu[:60]!r}")
    t0 = time.time()
    try:
        req = urllib.request.Request(
            "http://localhost:8080/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
        content = result["choices"][0]["message"]["content"]
        log(f"ets: LLM yanıt {time.time() - t0:.1f} sn, {len(content)} char")
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            log("ets: LLM JSON bulunamadı → deterministik fallback")
            return None
        out = json.loads(m.group(0))
        birimler = []
        for b in out.get("birimler", []):
            tip = b.get("tip")
            if tip in ("nesne", "konu", "zaman", "ilişki", "tema"):
                birimler.append(
                    {"tip": tip, "deger": str(b.get("deger", "")), "kanit": "llm"}
                )
        return birimler or None
    except Exception as e:
        log(
            f"ets: LLM çağrısı hatası: {type(e).__name__}: {e} → deterministik fallback"
        )
        return None


def _referent_devri(llm_bir: list[dict], det_bir: list[dict]) -> list[dict]:
    """E18 (11 Eki): LLM birimlerine deterministik parse'ın referent bilgisini devret.

    ETS --llm modda LLM birimleri deterministik birimleri TAMAMEN değiştirir ve
    referent_kendi/referent_miras/efektif_toks devralmazdı → tema kapısı ham
    token'lara düşer (probe: 'önceki durum' ancırı 1342→1244; 1342 kapıdan
    elenmişti). Düzeltme: her LLM birimi için en iyi eşleşen deterministik birimi
    bul (LLM tokenlarının det birimindeki örtüşme oranı) ve referent alanlarını
    kopyala. Eşleşme yoksa birim ham token'larla kalır (mitigasyon: çelişki +
    karşılanamayan birim + düşük_güven).
    """
    # Referent bilgisi taşıyan deterministik birimleri (tema/durum) topla
    det_kandit: list[tuple[dict, set[str]]] = []
    for b in det_bir:
        if not (
            b.get("referent_kendi") or b.get("referent_miras") or b.get("efektif_toks")
        ):
            continue
        toks = set(_tokens(str(b.get("deger", ""))))
        if toks:
            det_kandit.append((b, toks))
    if not det_kandit:
        return llm_bir

    devredilen = 0
    for lb in llm_bir:
        ltoks = set(_tokens(str(lb.get("deger", ""))))
        if not ltoks:
            continue
        # En iyi eşleşme: LLM tokenlarının kaçı det biriminde var (oran)
        best, best_oran = None, 0.0
        for db, dtoks in det_kandit:
            ortak = ltoks & dtoks
            if ortak:
                oran = len(ortak) / len(ltoks)
                if oran > best_oran:
                    best, best_oran = db, oran
        if best is not None and best_oran >= 0.5:
            for alan in ("referent_kendi", "referent_miras", "efektif_toks"):
                if best.get(alan):
                    lb[alan] = best[alan]
            devredilen += 1
    if devredilen:
        log(
            f"ets: E18 referent devri — {devredilen} LLM birimine referent "
            f"bilgisi devredildi (tema kapısı ham token'a düşmez)"
        )
    return llm_bir


# ----------------------------------------------------------------------
# Aday havuzu + füzyon
# ----------------------------------------------------------------------


def pool_bm25(
    con: sqlite3.Connection,
    sorgu: str,
    top: int = 20,
    parcalar: list[str] | None = None,
) -> dict[int, float]:
    """BM25 (FTS5) havuzu — K0b SQL'si. Eşleşme merdiveni (deterministik):
    (1) AND(tüm tokenlar) → (2) AND(anlamlı tokenlar) → (3) OR(terimler).
    OR terimleri: çok-parçalı sorguda HER parçanın anlamlı tokenları + isimler
    ("ve"li sorguda her parça ayrı bilgi gereksinimi → her parçanın adayları
    havuza girer); tek parçada global top-4 + isimler.
    Skor = 1 - sıralama/top (ilk kayıt 1.0)."""
    kelimeler = [
        w.strip("?!.,;:").replace('"', "")
        for w in re.split(r"\s+", sorgu.strip())
        if w.strip("?!.,;:")
    ]
    anlamlı = [k for k in kelimeler if _tokens(k)]

    aday_liste: list[tuple[list[str], str, str]] = [(kelimeler, "AND", "AND-tümü")]
    if len(kelimeler) > 2 and anlamlı != kelimeler:
        aday_liste.append((anlamlı, "AND", "AND-anlamlı"))

    terimler: list[str] = []
    if parcalar and len(parcalar) >= 2:
        for p in parcalar:
            terimler.extend(sorted(_tokens(p), key=len, reverse=True)[:4])
            terimler.extend(ad_toks(p))
    else:
        terimler.extend(sorted(anlamlı, key=len, reverse=True)[:4])
        terimler.extend(ad_toks(sorgu))
    # dedupe (sıra korunur); rakam içeren kısa tokenlar (V1) geçebilir
    gorulen: set[str] = set()
    or_terim: list[str] = []
    for t in terimler:
        if (
            len(t) >= 3 or (len(t) >= 2 and any(c.isdigit() for c in t))
        ) and t.lower() not in gorulen:
            gorulen.add(t.lower())
            or_terim.append(t)
    if len(or_terim) >= 2:
        aday_liste.append((or_terim, "OR", "OR-terim"))

    # Merdiven + birleştirme: AND basamağı MIN_POOL'dan az döndürürse sonraki
    # basamak BİRLEŞTİRİLİR (durum-doğrulama sorularında karşıt durum kaydının
    # havuzda görünmesi gerekir; T6). Skor = 1 - basamak-içi sıralama/basamak-boyu.
    MIN_POOL = 5
    birlesik: dict[int, float] = {}
    for parts, op, isim in aday_liste:
        match = f" {op} ".join(f'"{p}"' for p in parts)
        try:
            rows = con.execute(
                "SELECT b.id FROM bellek_fts f JOIN bellek b ON b.id = f.rowid "
                "WHERE bellek_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, top),
            ).fetchall()
        except sqlite3.OperationalError as e:
            log(f"ets: bm25 [{isim}] FTS hatası: {e}")
            rows = []
        if not rows:
            continue
        for pos, r in enumerate(rows):
            if r["id"] not in birlesik:
                birlesik[r["id"]] = 1.0 - pos / max(len(rows), 1)
        son_basamak = isim == aday_liste[-1][2]
        log(f"ets: bm25 [{isim}] {len(rows)} kayıt, havuz={len(birlesik)}")
        if len(birlesik) >= MIN_POOL or son_basamak:
            return birlesik
    log("ets: bm25 → 0 kayıt (tüm merdivenler boş)")
    return {}


def _seed_id(con: sqlite3.Connection, hedef: str | int) -> int | None:
    """Graph seed çözümleme (ADIM 1 / E-01): int → direkt id; string → entity adı.

    Entity adı = en yeni aktif kaydı (geçerli uç; pool_tag mantığıyla aynı).
    Çözülmezse None (graph_query NO_MATCH; sessiz int() çökmesi YASAK)."""
    if isinstance(hedef, int):
        return hedef
    row = con.execute(
        "SELECT b.id AS nid FROM entity_kenarlari ek "
        "JOIN bellek b ON (b.id = ek.kaynak_bid OR b.id = ek.hedef_bid) "
        "WHERE lower(ek.ortak_entity)=lower(?) GROUP BY b.id "
        "ORDER BY b.tarih DESC, b.id DESC LIMIT 1",
        (str(hedef),),
    ).fetchone()
    return row["nid"] if row else None


# entity IDF agirligi icin NOISE FLOOR: eski E15 dahil etme sinirini (derece
# <= hub_threshold) BIREBIR koruyan esik — w(derece=hub_threshold) =
# 1/log(2+20) = 0.324. Altindaki agirliklar (dev hublar: "ID" derece 88090 →
# w=0.09) elenir; ustunde agirliklar KADEMELI olcuye donusur (IDF kazanimi).
# Olculu gerekce (15 Ara gold matris before/after): tabansiz surekli agirlik
# kumeyi 4→50 kayda sisirdi (B14 gürültüsü); taban siniri eski davranisi
# korurken kademeli agirligi korur.


def pool_graph(
    con: sqlite3.Connection,
    seed_id: int | str,
    hub_threshold: int = DEFAULT_HUB_THRESHOLD,
) -> dict[int, float]:
    from krag_graph import graph_query

    seed = _seed_id(con, seed_id)
    if seed is None:
        log(f"ets: graph seed çözülmedi: {seed_id!r} → NO_MATCH havuzu")
        return {}
    r = graph_query(seed, hop=1, hub_threshold=hub_threshold)
    # Seed KENDİSİ de havuzda: zincir sorusunun cevabı türetilen kaydı da içerir
    # (K6 gold: 1302→1303→1304 — 1304 = seed).
    pool: dict[int, float] = {}
    if not r["sonuc"]["no_match"]:
        # 15 Ara (b): duz 1.0 yerine entity IDF agirligi (nadir entity guclu,
        # hub entity zayif sinyal). GRAFIK_AGIRLIK_TABANI: guven eşiğinin
        # altindaki agirliklar NOISE FLOOR'dur (dev hublar: "ID" derece 88090
        # → w=0.09) — havuzu birim kapilarindan doldurup kumeyi sisirmesinler
        # diye elenir (E15 olcumlu korumasi, surekli agirlikla birlesik).
        taban = 1.0 / math.log(2 + hub_threshold)  # = w(derece=hub_threshold)
        agirliklar = r["sonuc"].get("agirliklar", {})
        pool = {
            nid: agirliklar.get(nid, 1.0)
            for nid in r["sonuc"]["komşular"]
            if agirliklar.get(nid, 1.0) >= taban
        }
    # Ledger kenarları (bellek_kenarlari): zincir sorusu seed'in KENDİ
    # derived_from/supersedes/corrects/contradicts kenarlarıyla cevaplanır —
    # entity çıkarımı kapalı kayıtlarda (id≥1300 boşluğu) bile yol bulunur.
    # Hub filtresi ledger kenarına uygulanmaz (elle küratörlü, provenance = kenar tipi).
    rows = con.execute(
        "SELECT to_id AS nid FROM bellek_kenarlari "
        "WHERE from_id=? AND rel_type IN ('derived_from','supersedes','corrects','contradicts') "
        "UNION SELECT from_id FROM bellek_kenarlari "
        "WHERE to_id=? AND rel_type IN ('derived_from','supersedes','corrects','contradicts')",
        (seed, seed),
    ).fetchall()
    for row in rows:
        pool[row["nid"]] = 1.0
    pool[seed] = 1.0
    return pool


def pool_ppr(
    con: sqlite3.Connection, seed_id: int | str, top_n: int = 20
) -> dict[int, float]:
    """B7 PPR (Personalized PageRank) — seed'den kişiselleştirilmiş graph sıralaması.

    BFS (1-hop/N-hop) yerine TÜM graph'ı dikkate alır; power iteration ile
    seed'e yakınlık + graph yapısı (ortak entity + ledger kenarları) birleşir.
    Döndürür: {record_id: ppr_skor} (top-N).
    """
    from krag_graph import ppr_rank

    seed = _seed_id(con, seed_id)
    if seed is None:
        log(f"ets: PPR seed çözülmedi: {seed_id!r} → NO_MATCH havuzu")
        return {}
    pool = ppr_rank(con, seed, top_n=top_n)
    log(f"ets: PPR → {len(pool)} kayıt (seed={seed}, top_n={top_n})")
    return pool


def pool_temporal(
    con: sqlite3.Connection, konu: str, tarih: str | None = None
) -> dict[int, float]:
    from krag_temporal import kesit

    r = kesit(con, konu=konu, tarih=tarih)
    if r["no_match"]:
        return {}
    # recency: en yeni valid_from = 1.0 (E-10 düzeltmesi — eski formül en ESKİ'ye
    # 1.0 veriyordu; kesit ASC sıralı → tersine çevir).
    sirali = sorted(
        r["kesit"], key=lambda k: (k["valid_from"] or "", k["id"]), reverse=True
    )
    n = max(len(sirali), 1)
    return {k["id"]: 1.0 - pos / n for pos, k in enumerate(sirali)}


def pool_tag(con: sqlite3.Connection, entity: str) -> dict[int, float]:
    """Tag chain (plan R1: "entiteler hücreleri; seed + komşu"):
    - entity'ye sahip kayıtlar, RECENCY sıralı (geçerli uç = en yeni)
    - seed'in bellek_kenarlari soy-komşuları (derived_from/supersedes/corrects/
      contradicts; elle küratörlü → hub filtresi yok)."""
    # Varyant birleştirme: çekim aynı entity için 'PagedKV'/'pagedkv' yazmış →
    # lower() ile tek havuz (birebir eşleşme havuzu bölüyordu).
    rows = con.execute(
        "SELECT b.id as nid FROM entity_kenarlari ek "
        "JOIN bellek b ON (b.id = ek.kaynak_bid OR b.id = ek.hedef_bid) "
        "WHERE lower(ek.ortak_entity)=lower(?) GROUP BY b.id "
        "ORDER BY b.tarih DESC, b.id DESC",
        (entity,),
    ).fetchall()
    if not rows:
        return {}
    n = len(rows)
    pool = {r["nid"]: 1.0 - pos / n for pos, r in enumerate(rows)}
    seed = rows[0]["nid"]
    for row in con.execute(
        "SELECT to_id AS nid FROM bellek_kenarlari WHERE from_id=? "
        "AND rel_type IN ('derived_from','supersedes','corrects','contradicts') "
        "UNION SELECT from_id FROM bellek_kenarlari WHERE to_id=? "
        "AND rel_type IN ('derived_from','supersedes','corrects','contradicts')",
        (seed, seed),
    ):
        pool.setdefault(row["nid"], 0.5)
    return pool


def pool_tree(con: sqlite3.Connection, konu: str, top: int = 20) -> dict[int, float]:
    """R5: konunun aktif kayıtları (recency skor)."""
    rows = con.execute(
        "SELECT id FROM bellek WHERE konu=? AND status='active' "
        "ORDER BY tarih DESC, id DESC LIMIT ?",
        (konu, top),
    ).fetchall()
    if not rows:
        return {}
    n = len(rows)
    return {r["id"]: 1.0 - pos / max(n, 1) for pos, r in enumerate(rows)}


OLAY_HIPERKENAR_MAX = 200  # bundan buyuk olaylar toplu import artefaktidir (atlani)


def pool_olay(con: sqlite3.Connection, sorgu: str, top: int = 20) -> dict[int, float]:
    """15 Ara (b): OLAY kanali — sorgu → eslesen olaylar → olayin isaret ettiği
    kayitlar (olaylar.kayit_idler, ';' ayrik).

    Olay = hiperkenar: bir olay N kaydi birlikte anar; "su isle ilgili ne
    konusmustuk" tipi sorgularin dogal primitifi. Skor = token-eslesme orani ×
    olay recency'si (e^(−ln2/90·Δt)) × acik-olay bonusu (×1.25, cap 1.0)."""
    kelimeler = [
        w.strip("?!.,;:\"'").lower()
        for w in re.split(r"\s+", sorgu.strip())
        if len(w.strip("?!.,;:\"'")) >= 3
    ]
    if not kelimeler:
        return {}
    rows = con.execute(
        "SELECT id, baslik, aciklama, kayit_idler, tarih, durum FROM olaylar "
        "ORDER BY tarih DESC LIMIT 200"
    ).fetchall()
    havuz: dict[int, float] = {}
    for r in rows:
        metin = f"{r['baslik'] or ''} {r['aciklama'] or ''}".lower()
        eslesen = sum(1 for w in kelimeler if w in metin)
        if not eslesen:
            continue
        oran = eslesen / len(kelimeler)
        recency = math.exp(-math.log(2) / 90.0 * _gec_gun(r["tarih"]))
        bonus = 1.25 if r["durum"] == "acik" else 1.0
        skor = min(oran * recency * bonus, 1.0)
        for parca in (r["kayit_idler"] or "").split(";"):
            p = parca.strip()
            if p.isdigit():
                rid = int(p)
                if skor > havuz.get(rid, 0.0):
                    havuz[rid] = skor
    if not havuz:
        return {}
    # top-N (skor sirali)
    sirali = sorted(havuz.items(), key=lambda kv: kv[1], reverse=True)[:top]
    return dict(sirali)


def _gec_gun(tarih_str) -> float:
    """tarih_str'den bugune gecen gun; okunamaz ise 0 (recency=1, fail-safe)."""
    if not tarih_str:
        return 0.0
    s = str(tarih_str)[:16]
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return max((datetime.now() - dt).total_seconds() / 86400.0, 0.0)
        except ValueError:
            continue
    return 0.0


def olay_hiperkenar(
    con: sqlite3.Connection, pool: dict[int, float], boost: float = 0.5
) -> dict[int, float]:
    """15 Ara (b): Olay hiperkenar genisletmesi — havuzdaki kayitlar → olaylari
    → kardes kayitlar (ayni olayda anilanlar) havuza eklenir.

    Kardes skor = eslesen kardesin pool_skor × boost (boost<1 → kardes kendi
    basina bulundugundan asla daha yuksek degil; gürültü kontrolü).

    OLAY_HIPERKENAR_MAX: bu sayidan buyuk olaylar TOPLU IMPORT artefaktidir
    (session-import backfill 3757, Araç Kataloğu 4618 kayit) — anlamli episodik
    hiperkenar degil; genisletmede ATLANIR (havuz patlamasi koruması)."""
    if not pool:
        return pool
    genis = dict(pool)
    rids = set(pool.keys())
    rows = con.execute("SELECT kayit_idler FROM olaylar").fetchall()
    for r in rows:
        ids = [
            int(x) for x in (r["kayit_idler"] or "").split(";") if x.strip().isdigit()
        ]
        if len(ids) > OLAY_HIPERKENAR_MAX:
            continue
        eslesen = [i for i in ids if i in rids]
        if not eslesen:
            continue
        taban = max(pool[i] for i in eslesen)
        for i in ids:
            if i not in rids:
                w = taban * boost
                if w > genis.get(i, 0.0):
                    genis[i] = w
    return genis


def fuse(pools: dict[str, dict[int, float]]) -> dict[int, dict]:
    """Çoklu kanal füzyonu (madde 3): skor = max + kanal sayısı rozeti.

    D3.1 (FAZ D-1, 28 Eyl): havuz değerleri `float` (klasik) VEYA `dict`
    ({'skor', 'kanalers', ...} — krag_address.py adres havuzu) olabilir.
    dict değerde 'skor' alanı kullanılır; 'kanalers' birleşimi korunur."""
    merged: dict[int, dict] = {}
    for kanal, pool in pools.items():
        if not pool:
            continue
        for rid, deger in pool.items():
            # dict değeri → 'skor' alanı (adres havuzu); float → direkt skor
            kanalers: list = []
            if isinstance(deger, dict):
                skor = deger.get("skor", 0.0)
                kanalers = deger.get("kanalers", [])
            else:
                skor = deger
            e = merged.setdefault(rid, {"skor": 0.0, "kanallar": [], "kanalers": []})
            e["skor"] = max(e["skor"], skor)
            if kanal not in e["kanallar"]:
                e["kanallar"].append(kanal)
            for k in kanalers:
                if k not in e["kanalers"]:
                    e["kanalers"].append(k)
    for e in merged.values():
        e["cross_doğrulama"] = len(e["kanallar"]) > 1
    log(
        f"ets: füzyon → {len(merged)} aday, cross-doğrulanmış={sum(1 for e in merged.values() if e['cross_doğrulama'])}"
    )
    return merged


# 15 Ara (b): Dinamik çürüme — W = W0 · e^(−λ·Δt). Statik ×0.5/×0.2 yerine
# taban ağırlık (W0) AYNI kalır, üzerine üstel zaman çürümesi biner: taze
# kayıt ≈ eski davranış (Δt≈0 → çarpan ≈1), eski kayıt W0'a bile varamaz.
# Yarılanma ömrü YARILANMA_GUN (λ = ln2/YARILANMA_GUN); fail-safe: tarih
# okunamaz/bozuksa çarpan 1.0 (statik W0'a düşer).
YARILANMA_GUN = 180.0
_LAMBDA_CURUME = math.log(2) / YARILANMA_GUN


def _curume_carpani(tarih_str) -> float:
    """e^(−λ·Δt_gün); Δt = kayıt tarihinden bugüne geçen gün. Bozuk → 1.0."""
    if not tarih_str:
        return 1.0
    s = str(tarih_str)[:16]
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    else:
        return 1.0
    gun = max((datetime.now() - dt).total_seconds() / 86400.0, 0.0)
    return math.exp(-_LAMBDA_CURUME * gun)


def status_ayarlama(con, adaylar: dict[int, dict]) -> dict[int, dict]:
    """B13 (11 Eki) + 15 Ara (b): status + tip tabanlı DINAMIK skor ayarlama.

    B13 benchmark (id=3503): ETS kumesinde stale (historical) oranı %38.7.
    Historical kayıtlar active'lere göre deprioritize edilir (taban W0=0.5).
    Aktif kayıt, aynı taban skorda historical'ın önüne geçer; historical
    τ_req altına düşerse NO_MATCH disipliniyle elenir (stale sızıntısı kapanır).

    B13 takibi (id=3505): diyalog kayıtları zaman-katmanidir (Kural 15); içerik
    aramada (BM25/centroid) bilgi kayıtlarını bastırıyor (B13 G55: top-50 havuz
    = 50/50 diyalog). Diyalog taban ağırlığı W0=0.2.

    15 Ara (b): statik çarpanlar → dinamik çürüme W = W0 · e^(−λΔt)
    (λ = ln2/180 gün; taze kayıt ≈ W0, eski kayıt W0'un da altına iner —
    'her eski diyalog ömürlüğü boyunca aynı ağırlıkta' sorunu kapanır).
    """
    if not adaylar:
        return adaylar
    rids = list(adaylar.keys())
    cur = con.cursor()
    placeholders = ",".join("?" for _ in rids)
    rows = cur.execute(
        f"SELECT id, status, tip, guven, tarih FROM bellek WHERE id IN ({placeholders})",
        rids,
    ).fetchall()
    info = {r["id"]: (r["status"], r["tip"], r["guven"], r["tarih"]) for r in rows}
    ayarlanan = 0
    diyalog_n = 0
    guven_n = 0
    for rid, e in adaylar.items():
        status, tip, guven, tarih = info.get(rid, (None, None, None, None))
        curume = _curume_carpani(tarih)
        if status is not None and status != "active":
            w = 0.5 * curume  # W0=0.5 · e^(−λΔt)
            e["skor"] = e["skor"] * w
            e["status_ayarlama"] = status
            e["curume_carpani"] = round(curume, 3)
            ayarlanan += 1
        if tip == "diyalog":
            w = 0.2 * curume  # W0=0.2 · e^(−λΔt)
            e["skor"] = e["skor"] * w
            e["diyalog_ayarlama"] = True
            e["curume_carpani"] = round(curume, 3)
            diyalog_n += 1
        # 6.1 (21 Eki): epistemic katman — guven (0.00-1.00) skor carpani.
        # B13 ×0.5/×0.2 ile birlikte; guven<1.00 kayit ek deprioritize edilir
        # (acik, data-driven guven sinyali; default 1.00 = etki yok).
        if guven is not None and float(guven) < 1.0:
            e["skor"] = e["skor"] * float(guven)
            e["guven_ayarlama"] = float(guven)
            guven_n += 1
    if ayarlanan:
        log(
            f"ets: status ayarlama → {ayarlanan} non-active skor "
            f"W0=0.5·e^(−λΔt) (λ=ln2/{YARILANMA_GUN:.0f} gun)"
        )
    if diyalog_n:
        log(
            f"ets: diyalog ayarlama → {diyalog_n} diyalog skor "
            f"W0=0.2·e^(−λΔt) (Kural 15 + dinamik curume)"
        )
    if guven_n:
        log(f"ets: guven ayarlama → {guven_n} kayit skor ×guven (epistemic katman)")
    return adaylar


def supersession_filtre(con, adaylar: dict[int, dict]) -> dict[int, dict]:
    """B13 takibi (11 Eki): supersession-aware filtreleme.

    Aynı konuda active kayıt varsa, o konudaki historical kayıtları ele.
    Historical = eski versiyon; active = geçerli uç. B13 benchmark: stale
    oran %34.8 (×0.5 ceza tek basına yetmez; historical taban skoru yüksek).
    Bu filtre, active versiyon mevcutken historical'in kumeye girmesini
    engeller → stale oranı doğrudan düşer.
    """
    if not adaylar:
        return adaylar
    rids = list(adaylar.keys())
    cur = con.cursor()
    placeholders = ",".join("?" for _ in rids)
    rows = cur.execute(
        f"SELECT id, konu, status FROM bellek WHERE id IN ({placeholders})", rids
    ).fetchall()
    info = {r["id"]: (r["konu"], r["status"]) for r in rows}
    # Konu bazında grupla
    konu_kayitlari: dict[str, list] = {}
    for rid in rids:
        konu, status = info.get(rid, (None, None))
        if konu:
            konu_kayitlari.setdefault(konu, []).append((rid, status))
    # Aynı konuda active varsa → historical'leri ele
    ele = set()
    for konu, kayitlar in konu_kayitlari.items():
        durumlar = [s for _, s in kayitlar]
        if "active" in durumlar:
            for rid, status in kayitlar:
                if status != "active":
                    ele.add(rid)
    if ele:
        for rid in ele:
            adaylar.pop(rid, None)
        log(
            f"ets: supersession filtre → {len(ele)} historical ele "
            f"(aynı konuda active var)"
        )
    return adaylar


def duplicate_collapse(con, kume: list[int]) -> list[int]:
    """Dalga 3 #1 (21 Eki): kume'deki duplicate_of kopyalarını asil'e indir.

    duplicate_of kenarı: from_id (kopya) → to_id (asil). Kume'de:
      - hem kopya hem asil varsa → kopya ele (saf dedup, asil kalır).
      - yalnız kopya varsa → asil ile değiştir (kanonik kayıt döner).
    Ölçüm (21 Eki, gold set, hybrid): kopya 26/455 (%5.7); 2 saf-dedup +
    24 replace; 0 recall riski (hiçbir gold beklenen kopya değil). Seçim
    mantığına dokunmaz (sonuç kumesi dönüştürülür); sıra korunur (asil,
    kopyanın konumunu devralır).
    """
    if not kume:
        return kume
    cur = con.cursor()
    ph = ",".join("?" for _ in kume)
    rows = cur.execute(
        f"SELECT from_id, to_id FROM bellek_kenarlari "
        f"WHERE rel_type='duplicate_of' AND from_id IN ({ph})",
        list(kume),
    ).fetchall()
    kopya_asil = {r["from_id"]: r["to_id"] for r in rows}
    if not kopya_asil:
        return kume
    kume_set = set(kume)
    yeni: list[int] = []
    eklendi: set[int] = set()
    dedup = 0
    degistir = 0
    for rid in kume:
        if rid in kopya_asil:
            asil = kopya_asil[rid]
            if asil in kume_set:
                # asil de kumede → yalnız asil kalsın (kopya ele)
                if asil not in eklendi:
                    yeni.append(asil)
                    eklendi.add(asil)
                dedup += 1
                continue
            # asil kumede yok → kopyayı asil ile degistir
            yeni.append(asil)
            eklendi.add(asil)
            degistir += 1
            continue
        if rid not in eklendi:
            yeni.append(rid)
            eklendi.add(rid)
    if dedup or degistir:
        log(
            f"ets: duplicate collapse → {dedup} dedup, {degistir} replace "
            f"(kopya {len(kopya_asil)} → asil)"
        )
    return yeni


def supersession_kume(con, kume: list[int]) -> list[int]:
    """Dalga 3 #2 (21 Eki): kumedeki historical'leri aynı konunun active'ine indir.

    Ölçüm (21 Eki, hybrid gold set): kumedeki historical'ların %100'u aynı
    konuda active bir karşılığa sahip (gürültü; meşru tarih 0). Mevcut
    supersession_filtre yalnızca POOL içindeki active'e bakar; active karşılık
    DB'de var ama aday havuzunda (top-100) değilse historical kalıyor. Bu fonksiyon
    DB-farkında: kumedeki historical'in konusunun en yeni active'i (DB'den) ile
    değiştirir (güncel durum döner). Seçim sonrası, çıktı öncesi; sıra korunur
    (active, historical'in konumunu devralır). Ölçüm: stale %28.7→%12.1,
    recall@kume 10/10 korundu (0 regresyon).
    """
    if not kume:
        return kume
    cur = con.cursor()
    yeni: list[int] = []
    eklendi: set[int] = set()
    degistir = 0
    for rid in kume:
        r = cur.execute("SELECT status, konu FROM bellek WHERE id=?", (rid,)).fetchone()
        if r and r["status"] != "active" and r["konu"]:
            a = cur.execute(
                "SELECT id FROM bellek WHERE konu=? AND status='active' "
                "ORDER BY tarih DESC, id DESC LIMIT 1",
                (r["konu"],),
            ).fetchone()
            if a and a["id"] not in eklendi:
                yeni.append(a["id"])
                eklendi.add(a["id"])
                degistir += 1
                continue
        if rid not in eklendi:
            yeni.append(rid)
            eklendi.add(rid)
    if degistir:
        log(f"ets: supersession kume → {degistir} historical → active (DB-farkında)")
    return yeni


# ----------------------------------------------------------------------
# Kapsam (coverage) kontrolü
# ----------------------------------------------------------------------


class _KapsamCache:
    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self._metin: dict[int, str] = {}
        self._baslik: dict[int, str] = {}
        self._tip: dict[int, str] = {}
        self._ent: dict[int, set[str]] = {}
        self._centroid: dict[int, list[float] | None] = {}

    def tip(self, rid: int) -> str:
        """Kayıt tipi (tembel; 'durum' seçimi diyalog hariç tutar)."""
        if rid not in self._tip:
            r = self.con.execute("SELECT tip FROM bellek WHERE id=?", (rid,)).fetchone()
            self._tip[rid] = (r["tip"] or "") if r else ""
        return self._tip[rid]

    def baslik(self, rid: int) -> str:
        if rid not in self._baslik:
            r = self.con.execute(
                "SELECT baslik FROM bellek WHERE id=?", (rid,)
            ).fetchone()
            self._baslik[rid] = (r["baslik"] or "").lower() if r else ""
        return self._baslik[rid]

    def metin(self, rid: int) -> str:
        if rid not in self._metin:
            r = self.con.execute(
                "SELECT baslik, metin FROM bellek WHERE id=?", (rid,)
            ).fetchone()
            if not r:
                self._metin[rid] = ""
            else:
                self._metin[rid] = f"{r['baslik']} {r['metin'] or ''}"[:800].lower()
        return self._metin[rid]

    def entityler(self, rid: int) -> set[str]:
        if rid not in self._ent:
            rows = self.con.execute(
                "SELECT DISTINCT ortak_entity FROM entity_kenarlari "
                "WHERE kaynak_bid=? OR hedef_bid=?",
                (rid, rid),
            ).fetchall()
            self._ent[rid] = {r["ortak_entity"].lower() for r in rows}
        return self._ent[rid]

    def centroid(self, rid: int) -> list[float] | None:
        """Kayıt vektörü — PG 'bellek' DB (bellek_vektor), süreç tek örneği
        matristen. (10 Eki geçişi, id=2059: eski kaynak bellek_pmem/SQLite.)"""
        if rid not in self._centroid:
            src = pg_vektor_matrisi()
            if src is None or rid not in src[2]:
                self._centroid[rid] = None
            else:
                self._centroid[rid] = src[1][src[2][rid]].tolist()
        return self._centroid[rid]


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def kapis_mi(
    rid: int,
    unit: dict,
    cache: _KapsamCache,
    unit_vecs: dict[str, list[float]] | None = None,
    tau_req: float | None = None,
    konu_gecarli_uc: dict[str, int] | None = None,
    tau_unit: float | None = None,
) -> bool:
    """Bir kaydın bir gereksinim birimini karşılayıp karşılamadığı."""
    tip = unit["tip"]

    if tip == "nesne":
        # HİBRİT kapı (2026-09-22, ölçümle donduruldu): vektör (cos ≥ τ_unit)
        # VEYA yapısal (entity edge / metin birebir). Vektör yapısal zemini ASLA
        # daraltmaz — deterministik kapsama korunur, vektör leksikal kaçış EKLER
        # (G21 sınıfı: 'fihrist' 994'ün metninde yok ama semantik komşu).
        # τ_unit yoksa (ölçülmedi) → yalnız yapısal (deterministik davranış).
        vec = (unit_vecs or {}).get(unit["deger"])
        if vec and tau_unit is not None:
            c = cache.centroid(rid)
            if c is not None and _cos(vec, c) >= tau_unit:
                return True
        # yapısal: entity birebir (entity_kenarlari) veya metin içi
        d = unit["deger"].lower()
        if d in cache.entityler(rid):
            return True
        return d in cache.metin(rid)

    if tip == "konu":
        row = cache.con.execute("SELECT konu FROM bellek WHERE id=?", (rid,)).fetchone()
        return bool(row and row["konu"] == unit["deger"])

    if tip == "zaman":
        tp = unit.get("tarih_parca")
        if tp:
            row = cache.con.execute(
                "SELECT tarih, valid_from, valid_to FROM bellek WHERE id=?", (rid,)
            ).fetchone()
            if not row:
                return False
            # Tarihin KENDİSİ o döneme ait mi? (kayıt tarihi)
            if str(row["tarih"] or "").startswith(tp):
                return True
            # VEYA kayıt o dönemde GEÇERLİ MİYDİ? (temporal kanal, madde 1.2):
            # "17 Eyl'de X neydi?" → T anında geçerli uç = valid_from ≤ T ve
            # (valid_to YOK veya > T) olan kayıt. Tarih + nesne birimi birlikte:
            # nesneyi taşıyan (başlık/metin) + o anda geçerli olan kayıt.
            from krag_temporal import parse_tarih as _pt

            t_yil, t_ay, t_gun = tp.split("-")
            t_son = f"{t_yil}-{t_ay}-{int(t_gun):02d}T23:59"
            vf = _pt(row["valid_from"]) if row["valid_from"] else None
            vt = _pt(row["valid_to"]) if row["valid_to"] else None
            t_bas = _pt(tp)
            t_bit = _pt(t_son)
            return (
                t_bas is not None
                and t_bit is not None
                and (vf is None or vf <= t_bas)
                and (vt is None or vt > t_bit)
            )
        # genel zaman ("şu an ne durumda" / "ne zaman"): kesit kuralı — kayıt
        # 'ŞİMDİ' için geçerli mi? (valid_from ≤ şimdi ve valid_to yok/sonra).
        # Kayıt tarihi YALNIZ buhar: "kararı ne zaman aldı?" sorusunda cevap,
        # kararın verildiği andaki geçersiz uçtur (temporal kanal, madde 1.2).
        from krag_temporal import parse_tarih as _pt
        from krag_temporal import simdi_naive as _simdi

        row = cache.con.execute(
            "SELECT valid_from, valid_to FROM bellek WHERE id=?", (rid,)
        ).fetchone()
        if not row:
            return False
        simdi = _simdi()
        vf = _pt(row["valid_from"]) if row["valid_from"] else None
        vt = _pt(row["valid_to"]) if row["valid_to"] else None
        return (vf is None or vf <= simdi) and (vt is None or vt > simdi)

    if tip == "ilişki":
        # ilişki birimi zincir kontrolüyle kapanır (seçim döngüsünde değil)
        return False

    if tip == "tip":
        row = cache.con.execute("SELECT tip FROM bellek WHERE id=?", (rid,)).fetchone()
        return bool(row and row["tip"] == unit["deger"])

    if tip == "tema":
        # Efektif tokenlar (parça + isim bağlamı); yoksa parça tokenları.
        toks = unit.get("efektif_toks") or set(_tokens(unit["deger"]))
        if not toks:
            return False
        metin = cache.metin(rid)
        for t in toks:
            if _tok_pat(t).search(metin):
                return True
        return False

    return False


# ----------------------------------------------------------------------
# Seçim döngüsü (ETS çekirdeği)
# ----------------------------------------------------------------------


def secim(
    adaylar: dict[int, dict],
    birimler: list[dict],
    con: sqlite3.Connection,
    query_vec: list[float] | None = None,
    unit_vecs: dict[str, list[float]] | None = None,
    hard_cap: int = HARD_CAP,
    sorgu: str | None = None,
    adres_pool: dict[int, float] | None = None,
    ppr_boost_map: dict[int, float] | None = None,
) -> dict:
    """Greedy küme seçimi: en yüksek skordan başla; eksik birim kapanınca DUR.

    D4.1 (FAZ D-1, 28 Eyl): `sorgu` parametresi çok-kavram tespiti için
    (adres havuzu + D3.2 router düzeltmesi ile birlikte top-5 seçim).
    D4.3 (28 Eyl): `adres_pool` verilirse çok-kavram sorgusunda adres havuzunun
    KENDİ SKOR SIRASIYLA (deterministik merdiven; füzyon sırası DEĞİL) top-N'si
    küme BAŞINA zorlanır + kalan N füzyon sırasından tamamlanır. Füzyon sırası
    adres birimlerini hub'lara gömer (ölçüldü: S01 10.969 kayıt havuz)."""
    tau_req = load_tau_req()
    tau_unit = load_tau_unit()
    mod = (
        "vektor"
        if (query_vec or unit_vecs) and tau_req is not None
        else "deterministik"
    )
    # B7 PPR (11 Eki): vektor modunda cos_raw'a eklenen graph boost haritası.
    ppr_boost_map = ppr_boost_map or {}
    log(
        f"ets: mod={mod}, tau_req={tau_req}, tau_unit={tau_unit}, "
        f"aday={len(adaylar)}, birim={len(birimler)}"
    )

    cache = _KapsamCache(con)
    konu_gecarli_uc: dict[str, int] = {}
    for b in birimler:
        if b["tip"] == "konu":
            r = con.execute(
                "SELECT id FROM bellek WHERE konu=? AND status='active' "
                "ORDER BY tarih DESC, id DESC LIMIT 1",
                (b["deger"],),
            ).fetchone()
            if r:
                konu_gecarli_uc[b["deger"]] = r["id"]

    # Karşılanabilir birimler (ilişki → zincir kontrolü; zaman/konu/nesne/tema burada)
    kapidanir = [b for b in birimler if b["tip"] != "ilişki"]

    kume: list[int] = []
    kapisik: dict[str, int] = {}  # birim → karşılayan id

    # vektör modunda bireysel skor = cosine(query_vec, centroid); yoksa kanal skoru
    def bireysel_skor(rid: int, taban: float) -> float:
        if query_vec:
            c = cache.centroid(rid)
            return _cos(query_vec, c) if c else 0.0
        return taban

    if not kapidanir:
        # Gereksinim birimi yok → en yüksek skorlu tekil (NO_MATCH disiplini:
        # vektör modunda τ_req altı ise boş küme); AMA ilişki birimi varsa
        # ZİNCİR MODU: havuz içi kenarlarla bağlı tüm kayıtlar kümeye girer
        # (T2: kesintisiz derived_from yolu — seed + atalar birlikte).
        sirali = sorted(
            adaylar.items(),
            key=lambda kv: (-bireysel_skor(kv[0], kv[1]["skor"]), -kv[0]),
        )
        if sirali and any(b["tip"] == "ilişki" for b in birimler) and len(sirali) > 1:
            tum_ids = [rid for rid, _e in sirali]
            zk = zincir_kontrolu(con, tum_ids)
            kenarli = set()
            for a, bb, _t in zk["zincirler"]:
                kenarli.add(a)
                kenarli.add(bb)
            kume = [rid for rid, _e in sirali if rid in kenarli][:hard_cap]
            log(
                f"ets: zincir modu → küme={kume} (havuz içi kenar={len(zk['zincirler'])})"
            )
        elif sirali:
            # D4.1 (FAZ D-1, 28 Eyl): düşük güvende kapıyı genişlet — çok-kavram
            # sorgusunda (adres havuzu dolu + entity birimi yok) TEKIL seçim
            # yerine TOP-5 (skor sırasıyla). Faz C bulgusu: K2 (kavram-only)
            # = 0/10 sentinel — tekil seçim hub'ı seçer, gold'u kaçırdı. Top-5
            # adres havuzunun üst üste birimlerini kümeye alır (cross-
            # doğrulama + L0 adres birimleri önce).
            # D4.3 (28 Eyl düzeltmesi): cok_kavram tespiti, krag_address.py ile
            # BİREBİR aynı kavram ayrıştırmasını kullanır (virgül/semikolon +
            # len>=3). Önceki versiyon '14 gün' gibi kısa kavramı saymıyordu →
            # S05'te 3 kavram sayıldı, adres_havuz 4 kavram çözdü →
            # adres_dolu=False (kanallar[:10] dilimi hub'lara takılmıştı) ve
            # D4.1 top-5 devre dışı kaldı (ölçüldü: kosum_d43.log).
            kav_parcalar = [
                p.strip() for p in re.split(r"[,;]", sorgu or "") if len(p.strip()) >= 3
            ]
            cok_kavram = len(kav_parcalar) >= 2
            # D4.3: adres pool kendi skor sırasıyla seçilir (deterministik);
            # yoksa eski D4.1 yolu (füzyon kanallarından adres tespiti).
            if cok_kavram and adres_pool:
                n_top = 5
                adres_sirali = sorted(
                    adres_pool.items(), key=lambda kv: (-kv[1], -kv[0])
                )
                adres_ids = [rid for rid, _s in adres_sirali[:3]]
                kume = list(adres_ids)
                for rid, _e in sirali:
                    if len(kume) >= n_top:
                        break
                    if rid not in kume:
                        kume.append(rid)
                log(
                    f"ets: D4.3 top-{n_top} (adres pool {len(adres_pool)} kayıt; adres_zorla={len(adres_ids)}) → küme={kume}"
                )
            elif cok_kavram and any(
                "adres" in (e.get("kanallar") or []) for _rid, e in sirali
            ):
                # D4.1 (eski): füzyon sırasından top-5
                kume = [rid for rid, _e in sirali[:5]]
                log(f"ets: D4.1 top-5 (çok-kavram + adres kanalı) → küme={kume}")
            else:
                rid, e = sirali[0]
                s = bireysel_skor(rid, e["skor"])
                if mod == "vektor" and tau_req is not None and s < tau_req:
                    log(f"ets: NO_MATCH — en yüksek skor {s:.4f} < τ_req {tau_req}")
                    return {
                        "kume": [],
                        "no_match": True,
                        "mod": mod,
                        "tau_req": tau_req,
                        "gereksinimler": birimler,
                        "elenen": [],
                        "uyarilar": [],
                    }
                kume.append(rid)
                log(f"ets: birimsiz sorgu → tekil seçim {kume}")
    else:
        # Sıralı birim işleme (parse sırası): her birim kendi kanıt kaynağını alır;
        # çok-parçalı sorguda her parça kendi kaydını bulur.
        #  - Birim küme üyesiyle zaten karşılanıyorsa yeni kayıt eklenmez (verim);
        #    AMA YALNIZCA miras referanslı tema birimi "aynı nesnenin farklı
        #    yönünü" sorar → bağlam kaydı onu kapatmaz, kendi kaydını ister.
        #  - Tema sıralaması: (eşleşen efektif token sayısı ↓, havuz skoru ↓,
        #    tarih ↓) — nesneyi gerçekten eşleşen kayıt > en ilgili > en yeni.
        sirali_ids = sorted(adaylar, key=lambda r: (-adaylar[r]["skor"], -r))
        tarih_map = dict(con.execute("SELECT id, COALESCE(tarih,'') FROM bellek"))

        for b in kapidanir:
            if len(kume) >= hard_cap:
                log("ets: hard cap (E1=50) → seçim duruyor")
                break

            if b["tip"] == "durum":
                # Durum-doğrulama: (1) referentin TAMAMI eşleşen kayıtlar arasından
                # en yeni = geçerli uç; (2) başlıkta ZIT durum sözcüğü taşıyan,
                # referans eşleşen diğer kayıtlar da kümeye girer (T6: kanıt kümesi).
                ref = set(b.get("referent_kendi") or ()) | set(
                    b.get("referent_miras") or ()
                )

                def ref_eslesme(r, _ref=ref):
                    metin = cache.metin(r)
                    if not _ref:
                        return 1
                    return sum(1 for t in _ref if _tok_pat(t).search(metin))

                def ref_eslesme_baslik(r, _ref=ref):
                    metin = cache.baslik(r)
                    if not _ref:
                        return 1
                    return sum(1 for t in _ref if _tok_pat(t).search(metin))

                aday_d = [rid for rid in sirali_ids if ref_eslesme(rid) > 0]
                if not aday_d:
                    log("ets: durum birimi karşılanamadı (referans eşleşmesi yok)")
                    continue
                # Ancak = nesnenin KENDİSİNİ başlıkta taşıyan kayıt (metin derinliği
                # değil): "K-RAG V1 kapandı mı?" → başlıkta K-RAG+V1 olan 1342,
                # metninde geçen 1399 (ders kaydı) DEĞİL.
                tam_baslik = [r for r in aday_d if ref_eslesme_baslik(r) == len(ref)]
                tam = [r for r in aday_d if ref_eslesme(r) == len(ref)]
                # Durum seçimi diyalog HARIÇ (kullanici onayi 2026-10-22): diyalog
                # = sohbet kaydi, nesnenin 'guncel durumu' bilgisi degil. 3756
                # diyalog importu sonu 'guncel durum' secimi sohbet kaydina
                # kaymisti (gold G54/G55: recall@kume 9→8). Tum adaylar diyalog
                # ise fallback: eski davranis (diyalog dahil).
                aday_hic = tam_baslik or tam or aday_d
                aday_diyalog_disi = [r for r in aday_hic if cache.tip(r) != "diyalog"]
                secilen = max(
                    (aday_diyalog_disi or aday_hic),
                    key=lambda r: tarih_map.get(r, ""),
                )
                if secilen not in kume:
                    kume.append(secilen)
                kapisik[b["tip"] + "|" + b["deger"]] = secilen
                log(
                    f"ets: durum birimi ({b['deger']}) → güncel durum id={secilen} "
                    f"(referans tam eşleşen: {len(tam)})"
                )
                sec_metin = cache.metin(secilen)
                a_sec, b_sec = bool(CEKISKI_A.search(sec_metin)), bool(
                    CEKISKI_B.search(sec_metin)
                )
                for rid in sirali_ids:
                    if rid in kume or len(kume) >= hard_cap:
                        continue
                    if ref_eslesme(rid) == 0:
                        continue
                    metin = cache.metin(rid)
                    a_r, b_r = bool(CEKISKI_A.search(metin)), bool(
                        CEKISKI_B.search(metin)
                    )
                    if (a_sec and b_r) or (b_sec and a_r):
                        kume.append(rid)
                        log(
                            f"ets: durum-çelişki kanıtı id={rid} (karşıt durum sözcüğü)"
                        )
                continue

            miras_only = (
                b["tip"] == "tema"
                and not b.get("referent_kendi")
                and bool(b.get("referent_miras"))
            )
            mevcut = [
                rid
                for rid in kume
                if kapis_mi(
                    rid, b, cache, unit_vecs, tau_req, konu_gecarli_uc, tau_unit
                )
            ]
            if mevcut and not miras_only:
                kapisik[b["tip"] + "|" + b["deger"]] = mevcut[0]
                log(
                    f"ets: birim {b['tip']}={b['deger'][:30]} → küme üyesi id={mevcut[0]} ile karşılandı"
                )
                continue
            yasak = set(mevcut) if miras_only else set()
            # tip= birimi: AĞIRLIK (sert filtre değil, 3010 açığı — 21 Eki).
            # Tip eşleşen kayıt küçük bonus alır; eşleşmeyen içerik-relevant kayıt
            # elenmez, hafif geriler. Sert filtrede tip'i uyan içerik kaydı
            # (örn. 3010/durum, tip=tercih birimi) asla adaya giremiyordu.
            tip_birim = b["tip"] == "tip"
            if tip_birim:
                aday_c = [rid for rid in sirali_ids if rid not in yasak]
            else:
                aday_c = [
                    rid
                    for rid in sirali_ids
                    if rid not in yasak
                    and kapis_mi(
                        rid, b, cache, unit_vecs, tau_req, konu_gecarli_uc, tau_unit
                    )
                ]
            if not aday_c:
                log(f"ets: birim karşılanamadı: {b['tip']}={b['deger'][:40]}")
                continue

            # tip= ağırlığı: tip eşleşen ID seti (sıralamada küçük bonus;
            # sert filtre değil). Sıralamada her aday için SQL açmamak için
            # aday kümesi üzerinde bir kez hesaplanır.
            tip_eslesme_ids: set[int] = set()
            if tip_birim:
                tip_eslesme_ids = {
                    rid
                    for rid in aday_c
                    if kapis_mi(
                        rid, b, cache, unit_vecs, tau_req, konu_gecarli_uc, tau_unit
                    )
                }
                log(
                    f"ets: tip birimi {b['deger']} → ağırlık (tip eşleşen "
                    f"{len(tip_eslesme_ids)}/{len(aday_c)} aday; sert filtre değil)"
                )

            # Ortak-kapsam tercihi: birden çok birimi AYNI anda karşılayan kayıt
            # öncelenir ("17 Eyl'de fihrist eşiği" → hem fihrist entity'si hem
            # 17 Eyl tarihli TEK kayıt). gain = adayın kapattığı toplam birim.
            def unit_kazanım(r):
                return sum(
                    1
                    for b2 in kapidanir
                    if kapis_mi(
                        r, b2, cache, unit_vecs, tau_req, konu_gecarli_uc, tau_unit
                    )
                )

            if b["tip"] == "tema":
                # Sıralama: ortak-kapsam > referans-BAŞLIK > referans-metin
                # > içerik > havuz skoru > yeni. Referans başlıkta = kayıt O
                # nesnenin hakkındadır; metin derinliğindeki geçici anışka değil
                # (T1: 1342 "K-RAG V1 final denetimi" başlık kazanmalı).
                ref_toks = set(b.get("referent_kendi") or ()) | set(
                    b.get("referent_miras") or ()
                )

                def tema_key(r, _b=b):
                    metin = cache.metin(r)
                    baslik = cache.baslik(r)

                    def hit(t: str, metin_: str) -> bool:
                        return (
                            re.search(
                                rf"(?<![0-9A-Za-zÇĞİÖŞÜçğıöşü_-]){re.escape(t)}"
                                rf"(?![0-9A-Za-zÇĞİÖŞÜçğıöşü_-])",
                                metin_,
                                re.I,
                            )
                            is not None
                        )

                    n_ref_bas = sum(1 for t in ref_toks if hit(t, baslik))
                    n_ref = sum(1 for t in ref_toks if hit(t, metin))
                    n_con = sum(
                        1
                        for t in (_b.get("efektif_toks") or ())
                        if t not in ref_toks and hit(t, metin)
                    )
                    return (
                        unit_kazanım(r),
                        n_ref_bas,
                        n_ref,
                        n_con,
                        adaylar[r]["skor"],
                        tarih_map.get(r, ""),
                    )

                secilenler = sorted(aday_c, key=tema_key, reverse=True)
            else:

                def basit_key(r):
                    # tip= ağırlığı (3010 açığı, 21 Eki): tip eşleşen kayda küçük
                    # bonus (sert filtre değil — içerik asıl sinyal; tip yalnız
                    # lehte itki, tip eşleşmezse kayıt elenmez, hafif geriler).
                    tip_bonus = TIP_AAGIRLIK if r in tip_eslesme_ids else 0.0
                    # G-2b (28 Eyl, id=1647): recency tie-break — havuz skoru
                    # eşitliğinde EN YENİ kayıt öne çıkar; 'son/güncel durum'
                    # sorguları güncel kayda ulaşır. ISO tarih string sıralaması
                    # (durum birimiyle aynı mekanizma).
                    # B13 vektor (11 Eki): vektor modunda RAW cosine BİRİNCİL
                    # sinyal (status ayarlamasız) — historical kayıtlar da adil
                    # yarışır. (G57: 1022 historical, raw cos 0.678 / saf cosine
                    # 3. sıra; ayarlı skor 0.3388 → active'ların arkasında
                    # kalıyordu. NO_MATCH disiplini τ_req'te ayarlı skor'da kalır.)
                    if mod == "vektor":
                        c = cache.centroid(r)
                        cos_raw = _cos(query_vec, c) if c else 0.0
                        # B7 PPR (11 Eki): graph yakınlığı sinyali — cos_raw'a
                        # küçük boost (tie-break / τ_req sınırındaki kayıtları itme).
                        cos_raw += ppr_boost_map.get(r, 0.0)
                        cos_raw += tip_bonus
                        return (cos_raw, unit_kazanım(r), tarih_map.get(r, ""))
                    return (
                        unit_kazanım(r) + tip_bonus,
                        adaylar[r]["skor"],
                        tarih_map.get(r, ""),
                    )

                secilenler = sorted(aday_c, key=basit_key, reverse=True)
            # Top-N (vektor modu, 11 Eki): tek-en-iyi yerine top-N — beklenen
            # kayıt saf cosine top-10'da ama top-1 değilse (G53/G57 sınıfı)
            # kumeye girer. Deterministik modda davranış değişmez (top-1).
            if mod == "vektor":
                secilenler = secilenler[:VEKTOR_TOP_N]
            else:
                secilenler = secilenler[:1]
            for s in secilenler:
                if s not in kume:
                    kume.append(s)
            secilen = secilenler[0]
            kapisik[b["tip"] + "|" + b["deger"]] = secilen
            log(
                f"ets: birim {b['tip']}={b['deger'][:30]} → id={secilen} "
                f"(top-N={len(secilenler)}, havuz skoru={adaylar[secilen]['skor']:.2f})"
            )

        if not kume:
            log("ets: boş küme — hiçbir aday birim karşılamadı")
            return {
                "kume": [],
                "no_match": True,
                "mod": mod,
                "tau_req": tau_req,
                "gereksinimler": birimler,
                "uyarilar": [],
            }

    # Zincir genişletme (R2/ilişki birimi): ledger soy-komşuluğu TRANSİTİF
    # kapanış — zincir sorusu seed + atalarla birlikte cevaplanır (T2/K6:
    # kesintisiz derived_from yolu KÜMENİN içinde olmalı: 1302→1303→1304).
    # Güvenlik: HARD_CAP (50); bellek_kenarlari ~700 kenar → bileşenler küçük.
    if kume and any(b["tip"] == "ilişki" for b in birimler):
        mevcut_set = set(kume)
        kuyruk = list(kume)
        while kuyruk and len(kume) < hard_cap:
            rid = kuyruk.pop(0)
            for row in con.execute(
                "SELECT to_id AS nid FROM bellek_kenarlari WHERE from_id=? "
                "AND rel_type IN ('derived_from','supersedes','corrects','contradicts') "
                "UNION SELECT from_id FROM bellek_kenarlari WHERE to_id=? "
                "AND rel_type IN ('derived_from','supersedes','corrects','contradicts')",
                (rid, rid),
            ):
                nid = row["nid"]
                if nid is not None and nid not in mevcut_set and len(kume) < hard_cap:
                    mevcut_set.add(nid)
                    kume.append(nid)
                    kuyruk.append(nid)
        log(f"ets: zincir genişletme → küme={kume} (n={len(kume)})")

    log(
        f"ets: küme={kume} (n={len(kume)}), karşılanan birim={len(kapisik)}/{len(kapidanir)}"
    )
    return {
        "kume": kume,
        "no_match": False,
        "mod": mod,
        "tau_req": tau_req,
        "gereksinimler": birimler,
        "kapisik_birimler": kapisik,
        "karşılanamayan": [
            b for b in kapidanir if (b["tip"] + "|" + b["deger"]) not in kapisik
        ],
    }


def zincir_denetimi(
    kume: list[int], birimler: list[dict], con: sqlite3.Connection
) -> dict:
    """R2 zincir gereksinimi: kümede kesintisiz bellek_kenarlari yolu (T2)."""
    if not any(b["tip"] == "ilişki" for b in birimler) or len(kume) < 2:
        return {"zincir_gerekli": False, "kopuk": False, "uyari": None, "kenarlar": []}

    r = zincir_kontrolu(con, kume)
    kenarlar = [(a, b, t) for a, b, t in r["zincirler"]]
    # bağlılık: küme üyeleri arasındaki kenarlarla tek bileşen var mı (seed dahil)
    if not kenarlar:
        return {
            "zincir_gerekli": True,
            "kopuk": True,
            "uyari": "zincir eksik: kümede bellek_kenarlari yolu yok",
            "kenarlar": [],
        }
    # union-find (küçük küme; O(n²) yeter)
    parent = {i: i for i in kume}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a, b, _t in kenarlar:
        if a in parent and b in parent:
            union(a, b)
    bileşenler = {find(i) for i in kume}
    kopuk = len(bileşenler) > 1
    return {
        "zincir_gerekli": True,
        "kopuk": kopuk,
        "uyari": None if not kopuk else f"zincir eksik: {len(bileşenler)} ayrı bileşen",
        "kenarlar": kenarlar,
    }


def celiskii_denetimi(kume: list[int], con: sqlite3.Connection) -> list[dict]:
    """Çelişki denetimi (T6): (a) contradicts/supersedes kenarı; (b) durum sözcüğü
    karşıtlığı. Her iki kayıt KALIR — eleme YOK."""
    if len(kume) < 2:
        return []
    bulgular = []

    # (a) kenar tabanlı
    rows = con.execute(
        "SELECT from_id, to_id, rel_type FROM bellek_kenarlari "
        "WHERE rel_type IN ('contradicts','supersedes')"
    ).fetchall()
    k = set(kume)
    for r in rows:
        if r["from_id"] in k and r["to_id"] in k:
            bulgular.append(
                {
                    "tip": "kenar",
                    "kenar": (r["from_id"], r["to_id"]),
                    "rel": r["rel_type"],
                }
            )

    # (b) durum sözcüğü karşıtlığı: aynı konu veya ortak entity, zıt durum ifadeleri
    rows = con.execute(
        "SELECT id, konu, baslik FROM bellek WHERE id IN (%s)"
        % ",".join("?" * len(kume)),
        kume,
    ).fetchall()
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            a, b = rows[i], rows[j]
            a_hitap = CEKISKI_A.search(a["baslik"] or "")
            b_hitap = CEKISKI_B.search(b["baslik"] or "")
            c_hitap = CEKISKI_A.search(b["baslik"] or "")
            d_hitap = CEKISKI_B.search(a["baslik"] or "")
            if (a_hitap and b_hitap) or (c_hitap and d_hitap):
                # Aynı nesne = aynı konu YA DA başlıklarda ortak isim benzeri token
                # (T6: 1342[hafiza-sistem] + 1396[hukuk-corpus] — ikisi de "K-RAG")
                ortak_obje = ad_toks(a["baslik"] or "") & ad_toks(b["baslik"] or "")
                if a["konu"] == b["konu"] or ortak_obje:
                    bulgular.append(
                        {
                            "tip": "durum-karşılığı",
                            "kayitlar": (a["id"], b["id"]),
                            "konu": a["konu"],
                            "ortak_nesne": sorted(ortak_obje),
                        }
                    )
    return bulgular


def s3_temsil(con: sqlite3.Connection, rid: int) -> str:
    """S3 fihrist temsili (dondurulmuş, id=1409): id + tip-kod + konu + başlık≤50."""
    r = con.execute(
        "SELECT id, tip, konu, baslik FROM bellek WHERE id=?", (rid,)
    ).fetchone()
    if not r:
        return f"{rid} ?|?|?"
    kod = {
        "karar": "K",
        "durum": "D",
        "olay": "O",
        "tespit": "T",
        "ders": "E",
        "plan": "P",
        "tercih": "R",
    }.get(r["tip"], "?")
    return f"{r['id']} {kod}|{r['konu']}|{(r['baslik'] or '')[:50]}"


def verbatim(con: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """ETS ikinci aşaması: verbatim metin DB'den (5.2 T5)."""
    out = {}
    for rid in ids:
        r = con.execute("SELECT metin FROM bellek WHERE id=?", (rid,)).fetchone()
        if r:
            out[rid] = r["metin"] or ""
    return out


# ----------------------------------------------------------------------
# Ana akış + CLI
# ----------------------------------------------------------------------


def ets_sorgu(
    sorgu: str,
    kanal: str = "bm25",
    hedef: str | None = None,
    top: int = 20,
    llm: bool = False,
    vektor: bool = False,
) -> dict:
    """ETS küme seçimi.

    vektor=True: yerel bge-m3-selimkeskin embed + artefakt/tau_req.json GEREKLİ.
      - Aday kumesi = tüm bellek_vektor (saf cosine search); BM25 yalnız fallback.
      - query_vec = sorgunun bge-m3 embed'i (bireysel skor + NO_MATCH disiplini)
      - unit_vecs = her nesne biriminin embed'i (kapı: cos ≥ τ_unit)
    vektor=False (varsayılan): tamamen deterministik; embed'e sıfır istek."""
    con = _conn()
    # 6.4 (21 Eki): Multi-stage retrieval — asama zamanlama (debuggability).
    # Her asamayi ayri olce; ciktiya 'asama_sureleri_ms' olarak ekle.
    _asama_sure: dict[str, float] = {}
    _t_prev = time.time()

    def _asama(adi: str) -> None:
        """Asama suresini kaydet (ms); sonraki asama icin saati sifirla."""
        nonlocal _t_prev
        _asama_sure[adi] = time.time() - _t_prev
        _t_prev = time.time()

    try:
        # 1. Aday havuzu
        pools: dict[str, dict[int, float]] = {}
        if kanal == "bm25":
            parcalar = cumle_parcalari(sorgu)
            pools["bm25"] = pool_bm25(
                con, sorgu, top, parcalar=parcalar if len(parcalar) >= 2 else None
            )
            # 15 Ara (b): olay hiperkenar genisletmesi — eslesen kaydin olaydaki
            # kardesleri (ayni olayda anilan kayitlar) havuza boost=0.5 ile girer.
            pools["bm25"] = olay_hiperkenar(con, pools["bm25"])
        elif kanal == "graph":
            # E-01 (ADIM 1): hedef tip sözleşmesi — int = seed id; string = entity
            # adı (en yeni aktif kayıt seed çözülür). YOKSA havuz boş + log;
            # sessiz int() çökmesi YASAK.
            if hedef is None:
                log("ets: graph kanalı hedef YOK → havuz boş (R2: entity/ad gerekli)")
            else:
                pools["graph"] = pool_graph(con, hedef)
        elif kanal == "ppr":
            # B7 PPR (11 Eki): seed'den kişiselleştirilmiş graph sıralaması.
            # BFS (1-hop/N-hop) yerine TÜM graph'ı dikkate alır (power iteration).
            if hedef is None:
                log("ets: PPR kanalı hedef YOK → havuz boş (seed gerekli)")
            else:
                pools["ppr"] = pool_ppr(con, hedef)
        elif kanal == "temporal" and hedef:
            pools["temporal"] = pool_temporal(con, hedef)
        elif kanal == "tree" and hedef:
            pools["tree"] = pool_tree(con, hedef)
        elif kanal == "tag" and hedef:
            pools["tag"] = pool_tag(con, hedef)
        elif kanal == "olay" and hedef:
            # 15 Ara (b): OLAY kanali — sorgu → eslesen olaylar → olayin isaret
            # ettigi kayitlar (olay = hiperkenar; "bu isle ilgili neydi" sorgulari).
            pools["olay"] = pool_olay(con, hedef)

        adaylar = fuse(pools)
        if not adaylar and kanal != "bm25":
            # Ana kanal boş (örn. temporal kesitte konu yok / entity kayıtsız) →
            # BM25 havuzu + birim tabanlı seçim (zaman/nesne birimleri yine
            # doğru kaydı seçer; T1/G21 sınıfı).
            log(f"ets: {kanal} havuzu boş → BM25 fallback")
            pools["bm25"] = pool_bm25(
                con,
                sorgu,
                top,
                parcalar=(
                    cumle_parcalari(sorgu) if len(cumle_parcalari(sorgu)) >= 2 else None
                ),
            )
            adaylar = fuse(pools)
        # 1.5 Vektör modu: aday kumesi = tüm bellek_vektor (saf cosine search).
        # Cosine asıl retrieval sinyali; BM25 havuzu yalnız vektor yoksa fallback.
        # (B13 vektor teşhisi, 11 Eki: BM25 havuzu aday kumesi → τ_req üstü
        #  kayıtlar havuzda yoksa seçilemiyordu; saf cosine ile G53/G51/G57 hit.)
        query_vec: list[float] | None = None
        # B7 PPR (11 Eki): vektor modunda PPR top-N kayıtlarına cos_raw'a eklenen
        # boost haritası (graph yakınlığı sinyali). basit_key (vektor modu) bu
        # haritayı cos_raw'a ekler; cosine asıl sinyal, PPR yalnız tie-break.
        ppr_boost_map: dict[int, float] = {}
        if vektor:
            if load_tau_req() is None:
                raise SystemExit(
                    "[HATA] artefakt/tau_req.json yok — önce Gate-B1 koşusu:\n"
                    "       /home/gm/_python_venv/bin/python tests/tau_gate_kos.py"
                )
            # Dalga 1.2: sorgu embed = daemon (:8091, selimkeskin). In-process
            # sentence_transformers (_python_venv) kırık (CoSENTLoss circular import)
            # → sorgu embed daemon'a gider (ayni reçete; matrix cosine ile 0.999999).
            query_vec = _embed_sorgu_daemon(sorgu)
            if query_vec is None:
                raise SystemExit(
                    "[HATA] daemon sorgu embed alınamadı (:8091) → vektör modu ölçülemez.\n"
                    "       Embed daemon çalışıyor mu? (Dalga 1.1: lib/krag_embed_daemon.py)"
                )
            # Dalga 1.2: aday kumesi = SQL top-100 (C cosine, HNSW'li; büyük
            # ölçekte hızlı). Matrix cosine ile birebir aynı sonuç (5/5 gold top-10
            # %100 kesiş, 21 Eki). Vektörsüz kayıtlar cosine ile skorlanamaz → elenir.
            import numpy as np

            qv_arr = np.asarray(query_vec, dtype="float32")
            qv_arr = qv_arr / (np.linalg.norm(qv_arr) + 1e-9)
            topk = pg_vektor_topk(query_vec, 100)
            if topk is None:
                raise SystemExit(
                    "[HATA] PG bellek_vektor topk alınamadı → vektör modu ölçülemez"
                )
            adaylar.clear()
            for rid, cos in topk.items():
                adaylar[int(rid)] = {"skor": float(cos), "kanallar": ["vektor"]}
            log(
                f"ets: vektor modu → {len(topk)} aday (SQL top-100, C cosine; "
                f"HNSW'li; matrix cosine ile aynı sonuç)"
            )
            # HYBRID (retrieval integration, 21 Eki, id=3000): semantic top-100
            # BIRINCI sinyal. BM25 havuzu YALNIZ cross-dogrulama rozeti olarak
            # kullanilir (yeni aday EKLENMEZ). Olcum: BM25 alone=0/10 (%0),
            # semantic recall@kume=9/10 (%90). Olcu: BM25'in YENI aday eklemesi
            # birim bazli secimde (durum/tema = referans+tarih) dogru cevaplari
            # yerinden ediyordu (G54/G55 gerileme) → kapsam genisletme semantic
            # top-100'u bozuyor; cross rozeti zararsiz (cross_dogrulama sinyali).
            bm25_pool = pools.get("bm25") or {}
            cross_bm25 = 0
            for _rid, _skor in bm25_pool.items():
                _ri = int(_rid)
                if _ri in adaylar and "bm25" not in adaylar[_ri]["kanallar"]:
                    adaylar[_ri]["kanallar"].append("bm25")
                    cross_bm25 += 1
            if bm25_pool:
                log(
                    f"ets: hybrid → BM25 cross-dogrulama {cross_bm25} adayda "
                    f"(havuz={len(bm25_pool)}; yeni aday eklenmedi, semantic korundu)"
                )
            # B7 PPR hibrit sinyali (11 Eki): kanal="ppr" + hedef varsa, PPR
            # top-N kayıtlarına cosine skoruna küçük bir boost ekle. PPR adayları
            # top-100 dışında kalabilir → matrix'ten cosine alıp havuza ekle (kaybolmasın).
            if kanal == "ppr" and hedef is not None and pools.get("ppr"):
                ppr_pool = pools["ppr"]
                ppr_max = max(ppr_pool.values())
                if ppr_max > 0:
                    eklenen = 0
                    for rid, ppr_skor in ppr_pool.items():
                        if rid not in adaylar:
                            matres = pg_vektor_matrisi()
                            if matres and rid in matres[2]:
                                c = float(matres[1][matres[2][rid]] @ qv_arr)
                                adaylar[int(rid)] = {"skor": c, "kanallar": ["vektor"]}
                            eklenen += 1
                        ppr_boost_map[int(rid)] = PPR_BOOST * (ppr_skor / ppr_max)
                    if eklenen:
                        log(f"ets: PPR {eklenen} aday top-100 dışından havuza eklendi")
                    log(
                        f"ets: PPR boost → {len(ppr_boost_map)} kayıt "
                        f"(PPR_BOOST={PPR_BOOST})"
                    )
        # B13: status tabanlı skor ayarlama (historical → ×0.5; stale oranı düşer)
        adaylar = status_ayarlama(con, adaylar)
        # B13 takibi: supersession-aware filtre (aynı konuda active varsa historical ele)
        adaylar = supersession_filtre(con, adaylar)
        _asama("havuz")  # 6.4: kanal+fusion+vektor+B13 (retrieval asamasi)
        if not adaylar:
            log("ets: aday havuzu BOŞ")
            return {"sorgu": sorgu, "kume": [], "no_match": True, "uyarilar": []}

        # 2. Gereksinim birimleri
        birimler = parse_gereksinimler(sorgu, con)
        if llm:
            llm_bir = llm_gereksinimler(sorgu)
            if llm_bir:
                log(f"ets: LLM birimleri kabul edildi (n={len(llm_bir)})")
                # E18: LLM birimleri deterministik referent bilgisini devralır
                _referent_devri(llm_bir, birimler)
                birimler = llm_bir

        # 2.4 B2 (TagRAG tag-chain routing): 2+ nesne biriminin ortak baskin
        # toplulugu varsa havuzu o topluluga daralt (cross-entity routing sinyali;
        # hub gurusunu azaltir). Cok kucuk toplulukta daraltma yapma.
        nesneler = [
            b["deger"] for b in birimler if b["tip"] == "nesne" and b.get("deger")
        ]
        if len(nesneler) >= 2:
            import krag_graphrag as _gr

            bolge = _gr.tagchain_bolge(con, nesneler)
            if bolge:
                r = con.execute(
                    "SELECT kayit_idler FROM bellek_topluluklar " "WHERE topluluk_no=?",
                    (bolge,),
                ).fetchone()
                if r and r[0]:
                    bolge_ids = set(int(x) for x in r[0].split(",") if x)
                    if len(bolge_ids) >= 3:
                        # Havuzda zaten olanlar + toplulugun kayitlari (union).
                        # Cevap toplulukta ama BM25 token'lari eslesmemis olabilir.
                        eksik = bolge_ids - set(adaylar)
                        if eksik:
                            for rid in sorted(eksik, reverse=True):
                                adaylar[rid] = {
                                    "skor": 0.3,
                                    "kanallar": ["tagchain"],
                                }
                            log(
                                f"ets: B2 tag-chain → topluluk {bolge} "
                                f"({len(bolge_ids)} kayit) havuza {len(eksik)} kayit ekledi"
                            )

        # 2.5 Vektör modu: birim embed'leri (kapı: cos ≥ τ_unit).
        # (query_vec + aday kumesi 1.5'te hazırlandı — saf cosine search.)
        unit_vecs: dict[str, list[float]] | None = None
        if vektor and query_vec is not None:
            unit_degerler = [
                b["deger"] for b in birimler if b["tip"] == "nesne" and b.get("deger")
            ]
            unit_degerler = list(dict.fromkeys(unit_degerler))
            if unit_degerler:
                # Dalga 1.2: birim embed de daemon'dan (in-process kırık).
                uv = _embed_daemon(unit_degerler)
                if uv is None:
                    raise SystemExit(
                        "[HATA] birim embed alınamadı (daemon :8091) → vektör modu ölçülemez"
                    )
                unit_vecs = dict(zip(unit_degerler, uv))
        _asama("birimler")  # 6.4: gereksinim birimleri + tag-chain + unit embed

        # 3. Seçim
        sonuc = secim(
            adaylar,
            birimler,
            con,
            query_vec=query_vec,
            unit_vecs=unit_vecs,
            sorgu=sorgu,
            ppr_boost_map=ppr_boost_map,
        )

        # 3.5 (4.4) Katman genişletmesi: çok katmanlı sorgularda ≥3 tip garanti
        import krag_fihrist as _kf

        sonuc["kume"] = _kf.katman_genisletme(con, sonuc["kume"], adaylar)

        # 3.6 (Dalga 3 #1, 21 Eki): duplicate_of collapse — kopya→asil.
        # Secim sonrasi, cikti oncesi (secim mantigina dokunmaz). Once collapse
        # (kanonik versiyon), sonra supersession (guncel durum) → en dusuk stale
        # (olcum: stale 28.7→12.1%, kopya 3/455 0.7%, recall 10/10).
        sonuc["kume"] = duplicate_collapse(con, sonuc["kume"])

        # 3.7 (Dalga 3 #2, 21 Eki): DB-farkinda supersession — historical→active.
        # Kumedeki historical'leri ayni konunun en yeni active'ine indir (stale ↓).
        sonuc["kume"] = supersession_kume(con, sonuc["kume"])
        _asama("secim")  # 6.4: secim + katman + collapse + supersession

        # 4. Zincir + çelişki denetimi
        zincir = zincir_denetimi(sonuc["kume"], birimler, con)
        celiskiler = celiskii_denetimi(sonuc["kume"], con)
        _asama("zincir")  # 6.4: zincir + celiskii denetimi
        if celiskiler:
            for celiski in celiskiler:
                log(f"ets: celiskii={celiski}")

        # 5. Çıktı (S3 temsili + provenance alanları)
        kume_out = []
        for rid in sonuc["kume"]:
            e = adaylar.get(rid, {"skor": 0.0, "kanallar": ["?"]})
            r = con.execute(
                "SELECT status, tarih, memory_type FROM bellek WHERE id=?",
                (rid,),
            ).fetchone()
            kume_out.append(
                {
                    "id": rid,
                    "s3": s3_temsil(con, rid),
                    "skor": round(e["skor"], 4),
                    "kanallar": e["kanallar"],
                    "cross_doğrulama": e.get("cross_doğrulama", False),
                    "status": r["status"] if r else "?",
                    "memory_type": r["memory_type"] if r else None,
                }
            )

        sonuc.update(
            {
                "sorgu": sorgu,
                "kume": kume_out,
                "zincir": zincir,
                "celiskiler": celiskiler,
                "uyarilar": (
                    sonuc.get("karşılanamayan")
                    and [
                        f"karşılanamayan birim: {b['tip']}={b['deger'][:40]}"
                        for b in sonuc["karşılanamayan"]
                    ]
                    or []
                )
                + ([zincir["uyari"]] if zincir.get("uyari") else []),
                "düşük_güven": sonuc["mod"] == "deterministik" and bool(birimler),
            }
        )

        # B3 (11 Eki): Çok-granüllü adaptif seçim (MemGAS).
        # Geniş sorgu (tree kanalı) → özet granülü; spesifik → claim granülü.
        # Topluluk özetleri (bellek_topluluklar.ozet) 4B modelle dolacak (BLOCKED);
        # o zamana kadar basit özet = konunun aktif kayıtlarının başlık+tarih listesi.
        if kanal == "tree" and sonuc["kume"]:
            sonuc["granül"] = "özet"
            satirlar = []
            for e in sonuc["kume"]:
                r = con.execute(
                    "SELECT baslik, tarih FROM bellek WHERE id=?", (e["id"],)
                ).fetchone()
                if r:
                    satirlar.append(f"- {r['tarih']} {r['baslik']}")
            sonuc["konu_ozeti"] = "\n".join(satirlar)
        else:
            sonuc["granül"] = "claim"

        # 6.4: asama zamanlamasi ciktiya (debuggability; ms)
        _asama("cikti")  # 6.4: S3 + provenance + granul
        sonuc["asama_sureleri_ms"] = {
            k: round(v * 1000, 1) for k, v in _asama_sure.items()
        }
        return sonuc
    finally:
        con.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="K-RAG V2 ETS küme seçimi")
    p.add_argument("--sorgu", required=True)
    p.add_argument(
        "--kanal",
        default="bm25",
        choices=["bm25", "graph", "ppr", "temporal", "tree", "tag", "olay"],
    )
    p.add_argument(
        "--hedef",
        default=None,
        help="graph: seed id; temporal/tree: konu; tag: entity; olay: sorgu metni",
    )
    p.add_argument("--top", type=int, default=50)
    p.add_argument(
        "--llm", action="store_true", help="LLM gereksinim ayrıştırması (8080)"
    )
    p.add_argument(
        "--vektor",
        action="store_true",
        help="vektör modu: 8080 embed + τ_req (embed penceresi; chat modda KULLANMA)",
    )
    p.add_argument("--json", action="store_true", help="yalnız JSON yaz")
    a = p.parse_args()

    sonuc = ets_sorgu(a.sorgu, a.kanal, a.hedef, a.top, a.llm, vektor=a.vektor)

    if not a.json:
        print()
        print("=" * 70)
        print(f"ETS SONUÇ — mod={sonuc.get('mod')}")
        print("=" * 70)
        for k in sonuc.get("kume", []):
            cross = " [cross]" if k.get("cross_doğrulama") else ""
            print(
                f"  {k['s3']}{cross}  (skor={k['skor']}, kanal={','.join(k['kanallar'])})"
            )
        for u in sonuc.get("uyarilar", []):
            print(f"  UYARI: {u}")
        if sonuc.get("celiskiler"):
            print(f"  ÇELİŞKİ: {sonuc['celiskiler']}")
        print(
            json.dumps(
                {k: v for k, v in sonuc.items() if k != "kume"},
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )
