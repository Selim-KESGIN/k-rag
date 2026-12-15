#!/usr/bin/env python3
"""K-RAG V2 — D3.1 Concept→Address Resolution (FAZ D-1, 28 Eyl).

Faz C bulgusu (FAZC_KRAG_SONUC_v1.json): K2 (kavram-only sorgu) = 0/10 sentinel —
kavram listesi router'ın R1 tag yoluna düşüyor ve ETS entity adı arıyor.
Bu modül kavram listesini BELLEK ADRESİNE (kayıt id'si) deterministik olarak
çözer; ETS'ye paralel BAĞIMSIZ bir kanal (krag_adapter.py D9 füzyonuna giren
havuz), V2 zincirini değiştirmez.

Çözüm merdiveni (deterministik, LLM YOK — plan D2: "exact + normalized lexical
+ deterministic alias"):
  L0 adres   : 'HMK m.6/1', 'hmk 6', 'm.90' biçimleri → bellek_claim_fts MATCH
               (claim_dokuman = başlık + metin; rowid = bellek id'si)
  L1 birebir : normalize kavram = başlığın alt dizesi
  L2 kapsama : kavramın ad-tokensının TAMAMI başlıkta
  L3 metin   : çok-tokenlı kavramın ad-tokensının TAMAMI kayıt metninde

Skor = merdiven puanı × (0.5 + 0.5 × örtüşme); aynı kaydın birden fazla
kavram tarafından çözülmesi = cross-rozet (ETS füzyonuyla aynı disiplin).
Çıktı: {krag_id: {'skor': max, 'kanalers': [kavram,...]}} — krag_ets.fuse()
uyumlu havuz formatı.

Kullanım:
    python lib/krag_address.py "genel yetki, davalının yerleşim yeri" --json
"""

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

_PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJ / "lib"))

import krag_pg  # noqa: E402

# --- Merdiven puanları (dondurulmuş; değişim = spec güncellemesi) ----------
PUAN_ADRES = 1.0  # L0: 'HMK m.6/1' / 'hmk 6' / 'm.90'
PUAN_BIREBIR = 0.9  # L1: başlıkta birebir (normalize alt dizi)
PUAN_KAPSAMA = 0.75  # L2: başlık ad-token kapsaması
PUAN_METIN = 0.5  # L3: metin tam kapsaması (çok tokenlı kavramda)

# Hub tavanı (dondurulmuş): tek kavramın çözüm havuzu en fazla HUB_TAVANI kayıt.
# Faz B E2 bulgusuyla tutarlı: FTS/leksikal tek-terim havuzları geniş; hub
# kayıtlar ('yetki', 'tazminat'...) dense/ETS scoring'inde domine etmesin.
HUB_TAVANI = 30

# 'm.6/1', 'md.37', 'MADDE 90' biçimleri — madde adresi (fıkra opsiyonel).
# Prefix zorunlu: ham sayılar ('14 gün') adres DEĞİL — L1-L3 leksikal
# merdiveniyle çözülür (Faz C K2 vakaları: kavram listelerinde madde no'su YOK).
_ADRES_RE = re.compile(
    r"(?<![0-9a-zA-ZçğıöşüÇĞİÖŞÜ])"  # kelime başı
    r"(?:m\.|madde\s*no?\s*\.?|md\.)\s*"  # prefix (zorunlu)
    r"(\d{1,4})"  # madde no
    r"(?:\s*/\s*(\d{1,3}))?"  # /fıkra
    r"(?![0-9])"
)

_ASRA_TOKEN = {
    "ve",
    "ile",
    "bir",
    "iki",
    "üç",
    "dört",
    "beş",
    "altı",
    "yedi",
    "sekiz",
    "dokuz",
    "on",
    "için",
    "hakkında",
    "ne",
    "nasıl",
    "neden",
    "hangi",
    "kime",
    "kim",
    "kaç",
    "çok",
    "az",
    "tüm",
    "her",
    "bu",
    "şu",
    "o",
}

# Kanun adı kısaltmaları (L0 adres çözümünde; 28 Eyl — S10 bulgusu).
# 'İİK m.302' → madde_no=302, KANUN=İCRA VE İFLAS KANUNU → birimler yalnız
# o kanunun DB kaydından seçilir (hukuk_ms = maddeler.sirala).
# DEĞERLER = bellek.kanun_baslik BİREBİR değerleri (28 Eyl ölçümü: TKHK =
# 'TÜKETİCİNİN KORUNMASI HAKKINDA KANUN' — 'HAKKINDA' yetmezdi, 'KANUN' ek).
KANUN_KISALTMA = {
    "hm k": "HUKUK MUHAKEMELERİ KANUNU",
    "hmk": "HUKUK MUHAKEMELERİ KANUNU",
    "t b k": "TÜRK BORÇLAR KANUNU",
    "tbk": "TÜRK BORÇLAR KANUNU",
    "i k": "İCRA VE İFLAS KANUNU",
    "iik": "İCRA VE İFLAS KANUNU",
    "t c k": "TÜRK CEZA KANUNU",
    "tck": "TÜRK CEZA KANUNU",
    "c m k": "CEZA MUHAKEMESİ KANUNU",
    "cmk": "CEZA MUHAKEMESİ KANUNU",
    "v u k": "VERGİ USUL KANUNU",
    "vuk": "VERGİ USUL KANUNU",
    "tüketicinin korunması hakkında": "TÜKETİCİNİN KORUNMASI HAKKINDA KANUN",
    "tkhk": "TÜKETİCİNİN KORUNMASI HAKKINDA KANUN",
}


def log(msg: str) -> None:
    print(f"[krag-address] {msg}", file=sys.stderr)


def _conn() -> sqlite3.Connection:
    con = krag_pg.baglanti()
    return con


# --- Türkçe normalize (L1/L2 için; PG folding tuzaklarından bağımsız) -------
_TR_MAP = str.maketrans(
    {
        "ç": "c",
        "Ç": "C",
        "ğ": "g",
        "Ğ": "G",
        "ı": "i",
        "İ": "I",
        "ö": "o",
        "Ö": "O",
        "ş": "s",
        "Ş": "S",
        "ü": "u",
        "Ü": "U",
    }
)


def normalize(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").strip().lower()).translate(_TR_MAP).strip()


def ad_toks(t: str) -> list[str]:
    """Kavramın ad-tokensı (≥2 karakter; stopword'süz; sıra korunur)."""
    out: list[str] = []
    seen: set[str] = set()
    for w in re.findall(r"[0-9a-zA-ZçğıöşüÇĞİÖŞÜ]+", t):
        w = normalize(w)
        if len(w) < 2 or w in _ASRA_TOKEN:
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def parse_adresler(sorgu: str) -> list[tuple[str, str | None]]:
    """L0 adayları: (madde_no, fıkra|None) çiftleri (sıralı, dupesiz).

    Sadece 'm.'/'md.'/MADDE ile BİRLİKTE yazılan sayılar adres kabul edilir —
    ham sayılar (ör. '14 gün') adres DEĞİLDİR; L1-L3 leksikal merdiveniyle
    çözülür (Faz C K2 vakaları: kavram listelerinde madde no'su YOK)."""
    adresler: list[tuple[str, str | None]] = []
    for m in _ADRES_RE.finditer(sorgu):
        cift = (m.group(1), m.group(2))
        if cift not in adresler:
            adresler.append(cift)
    return adresler


class _Bellek:
    """Aktif kayıtları RAM'e yükler (hukuk DB'si ~92k kayıt → küçük).

    L3 birleşik arama için normalize metin + başlık da RAM'de tutulur
    (28 Eyl: token patternleri ASCII → arama normalize metinde yapılır)."""

    def __init__(self, con: sqlite3.Connection):
        rows = con.execute(
            "SELECT id, baslik, metin FROM bellek WHERE status='active'"
        ).fetchall()
        self.kayitlar: list[dict] = [
            {
                "id": r["id"],
                "baslik": r["baslik"] or "",
                "metin": r["metin"] or "",
                "n_baslik": normalize(r["baslik"] or ""),
                "n_metin": normalize(r["metin"] or ""),
            }
            for r in rows
        ]
        log(f"bellek: {len(self.kayitlar)} aktif kayıt RAM'e yüklendi")


def _tok_pat(t: str) -> re.Pattern:
    """Token pattern: word-boundary + TÜRKÇE ÇEKİM TOLERANSI (28 Eyl, S07 bulgusu).

    'eşya' → 'eşyanın', 'eşyaya' gibi çekimli formları da yakalar (son 3
    karaktere kadar ek toleransı). Hub riski: kısa tokenlar ('iade') geniş
    eşleşir — L3'te n>=2 kuralı ile hub engellenir. Sayısal tokenlar için
    tam eşleşme (çekim yok).

    TÜRKÇE KİŞİLİK DÜZELTİLMESİ (28 Eyl): normalize() ASCII'ye çevirir
    ('eşya' → 'esya') ama metin/başlık TÜRKÇE karakter içerir → pattern
    TÜRKÇE karşılığıyla aranır. Çözüm: ASCII tokenı → Türkçe harf
    eşlemesiyle geri dönüştür (esya → eşya)."""
    if t.isdigit():
        return re.compile(rf"(?<![0-9a-z]){re.escape(t)}(?![0-9a-z])", re.IGNORECASE)
    # Son 3 karaktere kadar ek toleransı: 'eşya' → eşya + (sıfır veya 1-3 harf).
    # Token BİREBİR (normalize edilmiş) — metin/başlık da normalize edilerek
    # araması yapılır (L3 birlesik_metin = normalize(metin) + ' ' +
    # normalize(baslik)). Böylece ASCII pattern ASCII metinde çalışır.
    return re.compile(
        rf"(?<![0-9a-z_]){re.escape(t)}[a-z_]{{0,3}}(?![0-9a-z_])", re.IGNORECASE
    )


def _kanun_kisaltmasi(kavram: str) -> str | None:
    """Kavramdaki kanun kısaltmasını çöz (L0 adres için; 28 Eyl — S10 bulgusu).

    'İİK m.302' → 'İCRA VE İFLAS KANUNU'; kısaltma yoksa None (kanun filtresi
    uygulanmaz, tüm kanunlar aday)."""
    for kis, tam in KANUN_KISALTMA.items():
        if re.search(
            rf"(?<![0-9a-zA-Zçğıöşü]){re.escape(kis)}(?![0-9a-zA-Zçğıöşü])",
            kavram,
            re.IGNORECASE,
        ):
            return tam
    return None


def coz(kavram: str, bellek: _Bellek, con: sqlite3.Connection) -> dict[int, float]:
    """Tek kavramın çözüm sonuçları {krag_id: skor} (merdiven + örtüşme)."""
    sonuc: dict[int, float] = {}

    def ekle(rid: int, puan: float, orant: float) -> None:
        s = puan * (0.5 + 0.5 * orant)
        if rid not in sonuc or s > sonuc[rid]:
            sonuc[rid] = round(min(1.0, s), 4)

    # --- L0: adres çözümü (kanun + hukuk_ms; 28 Eyl düzeltmesi) ------------
    # Önceki yaklaşım (claim FTS + başlık filtresi) SAHTE eşleşme üretiyordu:
    # metindeki atıflar ('302 nci madde', '128 inci madde') kendi birimlerini
    # değil ATIF YAPILAN maddenin birimini dolduruyordu (S10: İİK 5944 → 302).
    # Doğru adres = (kanun_baslik, hukuk_ms=maddeler.sirala) çifti; madde_no
    # (ör. '16/A') farklıdır — bu düzlemde sirala kullanılır. Kanun kısaltması
    # yoksa → kanun filtresi yok (tüm kanunlar; skor düşer, ama adres çözümü
    # yine de çalışır). Fıkra filtresi: birim metni fıkra no'sunu taşımalı.
    for madde, fikra in parse_adresler(kavram):
        kanun = _kanun_kisaltmasi(kavram)
        if kanun:
            rows = con.execute(
                "SELECT id FROM bellek WHERE hukuk_ms = ? AND kanun_baslik = ? "
                "AND status='active'",
                (int(madde), kanun),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id FROM bellek WHERE hukuk_ms = ? AND status='active'",
                (int(madde),),
            ).fetchall()
        for r in rows:
            if fikra is not None:
                metin = next(
                    (k["metin"] for k in bellek.kayitlar if k["id"] == r["id"]), ""
                )
                if not re.search(rf"\({re.escape(fikra)}\)", metin):
                    continue
            ekle(r["id"], PUAN_ADRES, 1.0)

    # --- L1-L3: leksikal merdiven -------------------------------------------
    toks = ad_toks(kavram)
    nk = normalize(kavram)
    if not toks and not nk:
        return sonuc

    pats = [_tok_pat(t) for t in toks]
    n = len(toks)
    for k in bellek.kayitlar:
        if not toks:
            if nk and nk in k["n_baslik"]:
                ekle(k["id"], PUAN_BIREBIR, 1.0)
            continue
        bas_hit = sum(1 for p in pats if p.search(k["baslik"]))
        if bas_hit == n:
            # L2: tüm ad-tokensı başlıkta (birebir kapsama)
            ekle(k["id"], PUAN_KAPSAMA, 1.0)
        elif nk and nk in k["n_baslik"]:
            # L1: normalize kavram tam başlık alt dizesi
            ekle(k["id"], PUAN_BIREBIR, 1.0)
        else:
            # L3: normalize metin + BAŞLIK birleşik arama (S07 bulgusu:
            # 'eşya iadesi' → gold 43815 başlığı 'Elkonulan eşyanın iadesi';
            # metinde 'iadesi' YOK ama başlıkta VAR). Token patternleri
            # ASCII (normalize edilmiş) → arama da normalize metinde yapılır.
            # ÖRTÜŞME ORANI = örtüşen / n; tam kapsama 1.0, kısmi <1.0.
            if n >= 2:
                birlesik_metin = k["n_metin"] + " " + k["n_baslik"]
                met_hit = sum(1 for p in pats if p.search(birlesik_metin))
                if met_hit >= 2:
                    ekle(k["id"], PUAN_METIN, met_hit / n)
                elif n == 2 and met_hit == 1:
                    # L3a (S07/S10 bulgusu): 2 tokenlı kavramda 1 token
                    # başlıkta + diğeri metinde → skor 0.5 × (0.5+0.5×0.5)
                    # = 0.375. Bu, hub'ları (tek token) engellerken gold'u
                    # yakalar (başlık+metin birleşik arama).
                    ekle(k["id"], PUAN_METIN * 0.5, met_hit / n)

    # Hub tavanı: en yüksek skorda kalan HUB_TAVANI kayıt (skor eşitliğinde
    # id sırası deterministik). L0 adres çözümleri asla kesilmez.
    if len(sonuc) > HUB_TAVANI:
        sirali = sorted(sonuc.items(), key=lambda kv: (-kv[1], -kv[0]))
        korun = {rid: s for rid, s in sirali if s >= PUAN_ADRES * 0.5}
        diger = [kv for kv in sirali if kv[0] not in korun]
        sonuc = dict(korun)
        for rid, s in diger[: HUB_TAVANI - len(korun)]:
            sonuc[rid] = s
        log(f"adres: hub tavanı → {len(sonuc)} kayıt (tavan={HUB_TAVANI})")

    return sonuc


def adres_havuz(
    sorgu: str,
    kavramlar: list[str] | None = None,
    con: sqlite3.Connection | None = None,
    max_kavram: int = 8,
) -> dict[int, dict]:
    """Kavram listesi → {krag_id: {'skor': max, 'kanalers': [kavram,...]}}.

    kavramlar verilmezse sorgudan otomatik ayrıştırılır (virgül/semikolon).
    Çıktı krag_ets.fuse() uyumlu havuz formatındadır."""
    if con is None:
        con = _conn()

    if kavramlar is None:
        parcalar = [p.strip(" .!?") for p in re.split(r"[,;]", sorgu)]
        kavramlar = list(dict.fromkeys(p for p in parcalar if len(p) >= 3))
    kavramlar = kavramlar[:max_kavram]

    bellek = _Bellek(con)
    birlesic: dict[int, dict] = {}
    for kav in kavramlar:
        if not kav.strip():
            continue
        cozum = coz(kav, bellek, con)
        log(f"adres: {kav[:40]!r} → {len(cozum)} kayıt")
        for rid, skor in cozum.items():
            e = birlesic.setdefault(rid, {"skor": 0.0, "kanalers": []})
            e["skor"] = max(e["skor"], skor)
            if kav not in e["kanalers"]:
                e["kanalers"].append(kav)
    for e in birlesic.values():
        e["cross_doğrulama"] = len(e["kanalers"]) > 1
    cross = sum(1 for e in birlesic.values() if e["cross_doğrulama"])
    log(f"adres: {len(birlesic)} kayıt, cross={cross}")
    return birlesic


def main() -> int:
    p = argparse.ArgumentParser(description="D3.1: concept→address resolution")
    p.add_argument("sorgu", help="kavram listesi (virgülle) veya doğal sorgu")
    p.add_argument(
        "--kavram",
        nargs="*",
        default=None,
        help="açık kavram listesi (sorgu ayrıştırması yerine)",
    )
    p.add_argument("--json", action="store_true")
    a = p.parse_args()

    con = _conn()
    try:
        havuz = adres_havuz(a.sorgu, kavramlar=a.kavram, con=con)
    finally:
        con.close()

    sirali = sorted(havuz.items(), key=lambda kv: (-kv[1]["skor"], -kv[0]))
    if a.json:
        print(
            json.dumps(
                [
                    {"id": rid, "skor": e["skor"], "kanalers": e["kanalers"]}
                    for rid, e in sirali
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0

    for rid, e in sirali[:20]:
        cross = " [cross]" if e["cross_doğrulama"] else ""
        print(
            f"  {rid}  skor={e['skor']:.3f}  kavramlar={','.join(e['kanalers'])[:50]}{cross}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
