"""K-RAG V2: Router — sorgu türü sınıflandırma (kaçış kapısı yok).

FAZ 4, madde 2. Sınıflandırma kuralları (deterministik, ölçülebilir):
  R1 tam entity adı (entiteler birebir)        → tag chain
  R2 ilişki fiili/isimi                         → graph
  R3 zaman ifadesi                              → temporal
  R4 cümle formu, entity yok                    → centroid cosine
  R5 üst-düzey istek (özet/ne var/envanter)     → tree root-leaf
  R6 kalan → LLM-router (8080, reasoning AÇIK)  → JSON {tip, gerekce, kanallar[]}

Priority (kodda dondurulmuş): R5 > R2 > R3 > R1 > R4/R6
  Gerekçe: çok sinyalli sorguda en güçlü yapısal sinyal kazanır.
  - "ne var/özet/envanter" üst-düzeydir, entity içerse bile navigasyon ister (R5)
  - ilişki fiili + entity = graph seed'i hazır (R2)
  - zaman ifadesi + entity/konu = temporal kesit (R3)
  - yalnız entity = tag chain (R1)
  - entity yok, basit cümle = centroid (R4); çok-parçalı/ambigu = LLM (R6)

R6 çıktısı parse edilemezse → R4 fallback + "düşük güven" rozeti (2. deneme YOK).
"""

import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

LOG_PATH = Path(__file__).resolve().parent.parent / "tmp" / "router.log"
import krag_pg  # noqa: E402
import krag_sabitler as ks  # noqa: E402

# KRAG_DB env override (Adım 4, hukuk K kolu) — tek kaynak ks.db_yolu();
# varsayılan = proje bellek.db (mevcut 107 test bu varsayılanla koşar).
DB_PATH = ks.db_yolu()

CHAT_URL = ks.CHAT_URL

# --- Dondurulmuş pattern'lar (ölçülebilir; değişiklik = D-liste) ---

RELATION_PATTERNS = [
    r"ilgili",
    r"bağlantı",
    r"baglanti",
    r"zincir",
    r"neden sonra",
    r"hangi karar verdi",
    r"ilişkisi",
    r"iliskisi",
    r"sonras?",  # "sonra"/"sonrası" (≠"sonraki")
    r"kimden türedi",
    r"kime atıf",
    r"kime atif",
    r"geçersiz kıldı",
    r"gecersiz kildi",
    r"düzeltti",
    r"duzeltti",
]
# D-LİSTE (2026-09-22): "önceki durum" listeden ÇIKARILDI — çok-parçalı içerik
# sorgularında ("...ve önceki durum neydi?") sahte R2 ateşliyordu (ölçüldü:
# G51/G52 graph'a sapıyordu). Durum-sorgulama anlamı ETS tema/durum birimlerinde.

# R1 istisnası: entity + içerik-soru işareti → entity KONUSUDUR, soru İÇERİK ister → R4.
# ("VRAM guard değeri ne kadar?" gibi saf kayıt-bakışta "ne kadar" YALNIZ başlıktaki
#  "değeri" ile ayrılır — dar liste; genişletme = D-liste.)
CONTENT_MARKERS = [
    r"neden",
    r"nasıl",
    r"nasil",
    r"nedir",
    r"etkisi",
    r"faydası",
    r"faydasi",
    r"farkı",
    r"farki",
    r"\bkaç\b",
    r"kac\b",
    r"yarıy",
    r"yariy",
    r"sürdü",
    r"surdü",
    # FAZ 6 T4 ölçümü (23 Eyl): "hangi durumda/durumda" = durum-içerik sorusu —
    # entity konudur, cevap durum kaydının içeriğindedir → R4 (ETS kanıt kümesi).
    r"\bhangi\b",
    r"durumda",
]

# Durum-soru formu (R1 istisnası + ETS durum birimiyle senkron):
# durum fiili + evet/hayır işareti ("mı/mi/mu/mü" — cümle sonu VEYA "X mı yoksa Y mi?")
DURUM_FIIL_ROLLER = [
    "kapandı",
    "kapatildi",
    "çalışıyor",
    "bitti",
    "tamamlandı",
    "açık",
    "kapalı",
    "askıda",
    "alındı",
    "alindi",
    "kaldı",
    "yapıldı",
    "kuruldu",
    "değişti",
    "degisti",
]
DURUM_SORU_ISARET = re.compile(r"\b(mı|mi|mu|mü)\b", re.IGNORECASE)

TIME_PATTERNS = [
    r"ne zaman",
    r"tarih",
    r"geçerli",
    r"gecerli",
    r"o gün",
    r"o gun",
    r"artık",
    r"artik",
    r"şu an ne",
    r"su an ne",
    r"hangi tarihte",
    r"o tarihte",
    r"zamanında",
    r"zamaninda",
    r"ne durumda(ymı|yım|sın|sınız|dı|di)?\s*$",  # "şu an ne durumda?"
    # "17 Eyl'de X neydi?" — tarih + lokatif (spesifik; tek başına 'neydi' geniş)
    r"\b\d{1,2}\s+(oca|şub|mar|nis|may|haz|tem|a?gu|eyl|eki|kas|ara)[a-zçğışüö]*['’]?\s*(de|da)\b",
]

TOPLEVEL_PATTERNS = [
    r"\bne var\b",
    r"özet",
    r"ozet",
    r"\binventar",
    r"liste",  # özetle/özeti/listesi ön ekli
    r"hangi konularda",
    r"konusunda neler",
    r"envanter",
    r"ne biliyorsun",
]

# R6: LLM-router prompt (çıkış şeması donduruldu)
R6_SYSTEM_PROMPT = """K-RAG bellek router'ısın. Sorguyu bir türe sınıflandır.

Tipler ve tanımları:
- "tag": sorguda bellekteki BİREBİR bir nesne/entity adı var (dosya, proje, sistem adı)
- "graph": kayıtlar ARASINDAKİ İLİŞKİ soruluyor (zincir, türeme, geçersiz kılma, bağlantı, "neden sonra")
- "temporal": ZAMAN soruluyor (ne zaman, hangi tarihte, o gün ne geçerli, şu an ne durumda)
- "centroid": SEMANTİK bilgi sorusu — bellekteki bir kavramın içeriği/kararı/dersi (en sık tip)
- "tree": ÜST-DÜZEY navigasyon (bir konuda ne var, özet, envanter, "hangi konularda çalıştık")

Kurallar:
1. Yalnızca verilen JSON şemasını üret, başka metin YOK.
2. Şema: {"tip": "...", "gerekce": "tek cümle", "kanallar": ["ana_kanal", "destek_kanali?"]}
3. kanallar değerleri: "tag_chain" | "graph" | "temporal" | "centroid" | "tree"
4. Emin değilsen "centroid" seç (güvenli varsayılan).

Sorgu: {sorgu}"""


def _conn() -> sqlite3.Connection:
    con = krag_pg.baglanti()
    return con


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    LOG_PATH.parent.mkdir(exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")


def get_entities(con: sqlite3.Connection) -> list[str]:
    """entiteler tablosundan farklı entity adları (R1 birebir eşleşme için)."""
    rows = con.execute("SELECT DISTINCT ad FROM entiteler").fetchall()
    return [r["ad"] for r in rows if r["ad"] and len(r["ad"]) >= 2]


def get_konular(con: sqlite3.Connection) -> list[str]:
    rows = con.execute("SELECT DISTINCT konu FROM bellek").fetchall()
    return [r["konu"] for r in rows if r["konu"]]


class EntityMatcher:
    """Entity adlarını sorguda birebir (word-boundary) bulur."""

    # Türkçe harfler DE kelime parçası: yoksa "ba" → "bağlantılı" içinde YANLIŞ
    # eşleşir (ASCII-only lookaround ğ/ş/ü'yi kelime dışı sayar).
    _WORD = r"0-9A-Za-zÇĞİÖŞÜçğıöşü_"

    def __init__(self, entities: list[str]):
        self.found: list[tuple[str, int]] = []  # (entity, konum)
        # Uzun olanlar önce (kısa ad uzunun içine düşmesin)
        self.patterns = []
        for e in sorted(set(entities), key=len, reverse=True):
            esc = re.escape(e)
            # Word boundary: entity başı/sonu kelime dışı karakter (tire DE kelime parçası:
            # "RAG" → "K-RAG" içinde YANLIŞ eşleşmesin)
            self.patterns.append(
                (
                    e,
                    re.compile(
                        rf"(?<![{self._WORD}]){esc}(?![{self._WORD}])", re.IGNORECASE
                    ),
                )
            )

    def match(self, text: str) -> list[str]:
        self.found = []
        seen = set()
        for e, pat in self.patterns:
            m = pat.search(text)
            if m and e.lower() not in seen:
                # İç içe kontrol: daha uzun bir entity'nin parçası mı?
                parca = False
                for f, _ in self.found:
                    if f.lower() != e.lower() and e.lower() in f.lower():
                        parca = True
                        break
                if not parca:
                    self.found.append((e, m.start()))
                    seen.add(e.lower())
        return [e for e, _ in self.found]


def _has_any(text: str, patterns: list[str]) -> str | None:
    """İlk eşleşen pattern'ı döndür (None = yok)."""
    for p in patterns:
        if re.search(p, text, re.IGNORECASE):
            return p
    return None


def cok_kavram_mi(sorgu: str, entityler: list[str] | None = None) -> bool:
    """D3.2 çok-kavram tespiti — TEK KAYNAK (router + krag_ets aynı fonksiyonu kullanır).

    True → sorgu R4/adres merdivenine gider; ETS entity birimleri üretilmez.
      - ≥2 virgül/semikolon parçası: hukuk F3 rewrite standardı — ölçülü (id=1597;
        10 sentinel'in TAMAMI bu daldan geçer, SENTINEL_rewrites.txt).
      - tekil ≥3-token kavram VE sorguda BİREBİR entity YOK: K2 kavram-only vakası.

    DÜZELTME (03 Eki ölçümü): eski kural `any(len(p.split()) >= 3)` virgülsüz
    sorguda parça = TAM SORU idi → ≥3 kelimelik her R1 sorusu ('PagedKV pool kararı
    neydi?') R4'e düşüyordu; gold-60 yanlış tip 1/60 → 7/60 (kriter ≤3 FAIL).
    Birebir entity içeren tekil sorgu = R1 tag'ın kendisi → demote YOK.
    """
    parcalar = [p.strip() for p in re.split(r"[,;]", sorgu) if len(p.strip()) >= 3]
    if len(parcalar) >= 2:
        return True
    if len(parcalar) == 1 and len(parcalar[0].split()) >= 3 and not entityler:
        return True
    return False


def llm_router(sorgu: str) -> dict | None:
    """R6: 8080 LLM-router (reasoning AÇIK). Parse hatası → None (R4 fallback)."""
    prompt = R6_SYSTEM_PROMPT.replace("{sorgu}", sorgu)
    payload = {
        "model": ks.model_adi(),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        # Reasoning AÇIK: düşünce token'ları da bu bütçeden yer.
        # 4096 (reasoning kapasitesi) + 512 (JSON çıktı) = 4608
        "max_tokens": 4608,
    }
    log(f"R6: LLM çağrısı — sorgu={sorgu[:80]!r}")
    t0 = time.time()
    try:
        req = urllib.request.Request(
            CHAT_URL,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read())
        content = result["choices"][0]["message"]["content"]
        sure = time.time() - t0
        log(f"R6: yanıt {sure:.1f} sn, {len(content)} char")

        # JSON çıkar (reasoning bloğu varsa son JSON'u bul)
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            log(f"R6: JSON bulunamadı → R4 fallback. Yanıt: {content[:200]!r}")
            return None
        out = json.loads(m.group(0))

        # Şema doğrulaması (dondurulmuş)
        tip = out.get("tip")
        kanallar = out.get("kanallar", [])
        if tip not in ("tag", "graph", "temporal", "centroid", "tree"):
            log(f"R6: geçersiz tip={tip!r} → R4 fallback")
            return None
        valid_k = {"tag_chain", "graph", "temporal", "centroid", "tree"}
        kanallar = [k for k in kanallar if k in valid_k] or ["centroid"]
        log(
            f"R6: tip={tip}, kanallar={kanallar}, gerekce={str(out.get('gerekce',''))[:80]!r}"
        )
        return {"tip": tip, "gerekce": out.get("gerekce", ""), "kanallar": kanallar}

    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode()[:200]
        except Exception:
            pass
        log(f"R6: HTTP {e.code} — {body} → R4 fallback")
        return None
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        log(f"R6: parse/şema hatası: {type(e).__name__}: {e} → R4 fallback")
        return None
    except Exception as e:
        log(f"R6: ulaşılamadı: {type(e).__name__}: {e} → R4 fallback (8080 KAPALI?)")
        return None


def route(sorgu: str, llm: bool = True) -> dict:
    """Ana giriş: sorguyu tipine göre sınıflandır.

    llm=False → R6 LLM çağrısı YAPILMAZ (deterministik baseline; 8080'e sıfır yük),
    R6'ya düşenler doğrudan R4 fallback + düşük güven rozeti alır.

    Döndürür: {
        'tip': 'tag'|'graph'|'temporal'|'centroid'|'tree',
        'kural': 'R1'..'R6',
        'entityler': [str, ...],      # sorguda bulunan birebir entity adları
        'zaman_ifadesi': str|None,
        'konu_adı': str|None,         # sorguda geçen konu adı
        'gerekce': str,               # R6'da LLM gerekcesi
        'düşük_güven': bool,          # R4 fallback rozeti
    }
    """
    con = _conn()
    try:
        entities = get_entities(con)
        konular = get_konular(con)
    finally:
        con.close()

    matcher = EntityMatcher(entities)
    bulunan_entityler = matcher.match(sorgu)
    zaman = _has_any(sorgu, TIME_PATTERNS)
    iliski = _has_any(sorgu, RELATION_PATTERNS)
    ustduzey = _has_any(sorgu, TOPLEVEL_PATTERNS)
    konu_adi = next(
        (
            k
            for k in konular
            if re.search(
                rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", sorgu, re.IGNORECASE
            )
        ),
        None,
    )

    sonuc = {
        "tip": "centroid",
        "kural": "R4",
        "entityler": bulunan_entityler,
        "zaman_ifadesi": zaman,
        "konu_adı": konu_adi,
        "gerekce": "",
        "düşük_güven": False,
    }

    # --- R5: üst-düzey istek (entity yoksa VEYA entity'ler YALNIZCA konu adı ise) ---
    konu_adi_kumesi = set(k.lower() for k in konular)
    entityler_sadece_konu = bulunan_entityler and all(
        e.lower() in konu_adi_kumesi for e in bulunan_entityler
    )
    if ustduzey and (not bulunan_entityler or entityler_sadece_konu):
        sonuc.update(tip="tree", kural="R5", gerekce=f"üst-düzey pattern: {ustduzey}")
        log(f"route: R5 tree — {sorgu[:60]!r}")
        return sonuc

    # --- R2: ilişki + (entity veya konu) → graph ---
    if iliski and (bulunan_entityler or konu_adi):
        sonuc.update(tip="graph", kural="R2", gerekce=f"ilişki pattern: {iliski}")
        log(f"route: R2 graph — entity={bulunan_entityler}, {sorgu[:60]!r}")
        return sonuc

    # --- R3: zaman + (entity veya konu) → temporal ---
    if zaman and (bulunan_entityler or konu_adi):
        sonuc.update(tip="temporal", kural="R3", gerekce=f"zaman pattern: {zaman}")
        log(f"route: R3 temporal — {sorgu[:60]!r}")
        return sonuc

    # --- R1: tam entity adı → tag chain ---
    # İSTİSNA (dondurulmuş): entity + içerik-soru işareti VEYA durum-soru formu
    # → entity konudur, soru içeriği/durumu sorar → R4 centroid (ETS durumu
    # kanıt kümesiyle çözer; tag chain yalnız NAVİGASYON içindir).
    icerik_isareti = _has_any(sorgu, CONTENT_MARKERS)
    durum_fiil = next(
        (
            f
            for f in DURUM_FIIL_ROLLER
            if re.search(rf"\b{re.escape(f)}\b", sorgu, re.I)
        ),
        None,
    )
    durum_soru_formu = bool(durum_fiil and DURUM_SORU_ISARET.search(sorgu))
    if bulunan_entityler:
        if icerik_isareti or durum_soru_formu:
            # 15 Ara mypy fix: + dizimi yerine f-string (None degil truthy
            # dallari kullanilir; davranis birebir ayni)
            if durum_soru_formu:
                gerekce = f"entity+durum-soru ({durum_fiil}) → R4"
            else:
                gerekce = f"entity+içerik-işareti ({icerik_isareti}) → R4"
            sonuc.update(tip="centroid", kural="R4", gerekce=gerekce)
            log(f"route: R1→R4 istisna — entity={bulunan_entityler}, {sorgu[:60]!r}")
            return sonuc
        # D3.2 (FAZ D-1, 28 Eyl): çok-kavram sorgusu → R4 centroid (adres
        # çözümü). Faz C bulgusu: K2 (kavram-only) = 0/10 sentinel — R1 tag
        # yoluna düşen kavramlar entity adı olarak aranıyordu; tekil entity
        # havuzu (8 kayıt) gold'u yakalayamıyordu. Kurallı kural = cok_kavram_mi()
        # (TEK KAYNAK): ≥2 virgül/semikolon parçası VEYA tekil ≥3-token kavram +
        # birebir entity YOK → R4 (adres merdiveni L0-L3 ile çözer). 03 Eki
        # düzeltmesi: birebir entity içeren TEKİL sorgu artık demote edilmez —
        # eski kural her ≥3-kelimelik soruyu R1'den düşürüyordu (gold-60 ölçümü).
        cok_kavram = cok_kavram_mi(sorgu, bulunan_entityler)
        if cok_kavram:
            gerekce = "çok-kavram → R4 adres (D3.2)"
            sonuc.update(tip="centroid", kural="R4", gerekce=gerekce)
            log(f"route: R1→R4 D3.2 — {sorgu[:60]!r}")
            return sonuc
        sonuc.update(
            tip="tag", kural="R1", gerekce=f"birebir entity: {bulunan_entityler}"
        )
        log(f"route: R1 tag — entity={bulunan_entityler}")
        return sonuc

    # --- R5 (ikinci kontrol): konu adı + üst-düzey ---
    if ustduzey and konu_adi:
        sonuc.update(tip="tree", kural="R5", gerekce=f"konu+üst-düzey: {konu_adi}")
        log(f"route: R5 tree (konu) — {sorgu[:60]!r}")
        return sonuc

    # --- R4 vs R6: entity yok, basit cümle mi? ---
    # ADIM 2 (E-02): R6 tetikleyicisi genişletildi — plan tanımı "çok-parçalı /
    # ambigu" (dondurulmuş sinyaller, değişiklik = D-liste):
    #   S1 çok-parça: ≥2 bağlaç VEYA >1 soru işareti (eski kural)
    #   S2 çok birim:  bilgi gereksinimi birimleri ≥3 (zaman+tip+tema/ilişki...)
    #   S3 belirsizlik: ≥2 farklı yapısal sinyal türü AYNI anda (zaman+ilişki,
    #       zaman+üst-düzey, ilişki+üst-düzey) — deterministik kuralların
    #       tek-tiple karar verememesi = ambiguity tanımı.
    baglacsay = len(re.findall(r"\b(ve|hem|ile|ikisi)\b", sorgu, re.IGNORECASE))
    cok_parca = baglacsay >= 2 or sorgu.count("?") > 1
    cok_birim = (zaman is not None) + (iliski is not None) + (
        ustduzey is not None
    ) + bool(bulunan_entityler) >= 3
    sinyaller = sum(x is not None for x in (zaman, iliski, ustduzey))
    belirsiz = sinyaller >= 2
    if not (cok_parca or cok_birim or belirsiz):
        sonuc.update(tip="centroid", kural="R4", gerekce="cümle formu, entity yok")
        log(f"route: R4 centroid — {sorgu[:60]!r}")
        return sonuc
    sonuc["gerekce"] = f"R6 adayı (S1={cok_parca}, S2={cok_birim}, S3={belirsiz})"

    # --- R6: LLM-router (reasoning AÇIK) ---
    if not llm:
        log(f"route: llm=OFF → R4 fallback (düşük güven) — {sorgu[:60]!r}")
        r6 = None
    else:
        r6 = llm_router(sorgu)
    if r6:
        tip_map = {
            "tag": "tag",
            "graph": "graph",
            "temporal": "temporal",
            "centroid": "centroid",
            "tree": "tree",
        }
        sonuc.update(tip=tip_map[r6["tip"]], kural="R6", gerekce=r6["gerekce"])
        sonuc["kanallar"] = r6["kanallar"]
        return sonuc

    # R6 başarısız → R4 fallback
    sonuc.update(
        tip="centroid",
        kural="R4",
        gerekce="R6 başarısız → R4 fallback",
        düşük_güven=True,
    )
    log(f"route: R6→R4 fallback (düşük güven) — {sorgu[:60]!r}")
    return sonuc


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print('Kullanım: python krag_router.py "<sorgu>"')
        sys.exit(1)

    s = " ".join(sys.argv[1:])
    print(json.dumps(route(s), indent=2, ensure_ascii=False))
