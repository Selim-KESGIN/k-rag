"""K-RAG V2 — Birim test katmanı (ADIM 3 / E-08).

Kod davranışını girdi/çıktıyla test eder (artefakt denetimi değil).
E-01/E-07/E-10 bulguları için regresyon çapaları içerir.

Çalıştırma: python tests/birim_test.py
"""

import re
import subprocess
import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ / "src"))

from krag import config as cfg  # noqa: E402
from krag import krag_ets as ets  # noqa: E402
from krag import krag_fihrist as kf  # noqa: E402
from krag import krag_graph as kg  # noqa: E402
from krag import krag_pg  # noqa: E402
from krag import krag_router as kr  # noqa: E402
from krag import krag_temporal as kt  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def denetle(ad: str, kosul: bool) -> None:
    (PASS if kosul else FAIL).append(ad)
    print(f"  {'PASS' if kosul else 'FAIL'}: {ad}")


# PG = tek kaynak (docker compose; KRAG_PG_* ile port/kullanici/sifre).
# Demo seed (demo/seed.py) atlasindaki sentetik "Atlas" projesi uzerinde
# kosar; testler salt-okunurdur.
con = krag_pg.pg_baglanti()


def _demo_id(parola: str) -> int:
    """Demo kaydin ID'sini baslik anahtar kelimesiyle bul (seed deterministik)."""
    row = con.execute(
        "SELECT id FROM bellek WHERE baslik LIKE ? ORDER BY id LIMIT 1",
        (f"%{parola}%",),
    ).fetchone()
    assert row is not None, f"demo kayit bulunamadi: {parola!r}"
    return int(row[0])


ID_RAF = _demo_id("önbellek kararı güncellendi")
ID_KAP = _demo_id("önbellek kararı (20 Şub)")

# ----------------------------------------------------------------------
# ROUTER — kural önceliği + istisnalar (gerçek DB; llm=False)
# ----------------------------------------------------------------------
print("ROUTER")
r = kr.route("Atlas motoru ile bağlantılı diğer kayıtlar neler?", llm=False)
denetle("R2: ilişki + entity → graph", r["tip"] == "graph" and r["kural"] == "R2")
denetle("R2: entity listesi dolu", len(r["entityler"]) >= 1)

r = kr.route("Atlas motoru kararı ne zaman alındı?", llm=False)
denetle("R3: zaman + entity → temporal", r["tip"] == "temporal" and r["kural"] == "R3")

r = kr.route("Atlas motoru önbellek kapandı mı?", llm=False)
denetle(
    "R1→R4 istisna: durum sorusu → centroid",
    r["tip"] == "centroid" and r["kural"] == "R4",
)
denetle("R1 istisnasında düşük_güven YOK (deterministik kural)", r["düşük_güven"] is False)

r = kr.route("atlas-projesi konusunda ne var?", llm=False)
denetle("R5: konu + üst-düzey → tree", r["tip"] == "tree" and r["kural"] == "R5")
denetle("R5: konu_adı dolu", r["konu_adı"] is not None)

r = kr.route("önceki durum neden önemliydi ve şimdi ne değişti ve neden", llm=False)
denetle(
    "E-02 S1: çok-parça → R6 adayı → llm=False'da R4 fallback + düşük_güven",
    r["tip"] == "centroid" and r["kural"] == "R4" and r["düşük_güven"] is True,
)

r = kr.route("fihrist eşiği nedir?", llm=False)
denetle(
    "E-02: basit cümle hâlâ R4 (yanlış R6 yok)",
    r["kural"] == "R4" and r["düşük_güven"] is False,
)

# EntityMatcher: iç içe kontrol + Türkçe word boundary
m = kr.EntityMatcher(["K-RAG", "K-RAG V1", "ba"])
bulunan = m.match("K-RAG V1'in durumu ne?")
denetle(
    "EntityMatcher: uzun ad kazandı, 'ba' → 'bağlantı' YANLIŞ eşleşme yok",
    "k-rag v1" in [b.lower() for b in bulunan] and "ba" not in [b.lower() for b in bulunan],
)

# ----------------------------------------------------------------------
# ETS — pool + seçim (E-01 / E-10 regresyon çapaları)
# ----------------------------------------------------------------------
print("ETS")

# E-01: graph havuzu — int seed ve string entity; çökme YOK
pool_int = ets.pool_graph(con, ID_RAF)
denetle(
    "E-01: pool_graph(int seed) çalışır + seed havuzda",
    ID_RAF in pool_int and len(pool_int) > 1,
)

pool_str = ets.pool_graph(con, "Atlas motoru")
denetle(
    "E-01: pool_graph(string entity) çalışır (ValueError YOK)",
    isinstance(pool_str, dict),
)
denetle(
    "E-01: string seed en yeni aktif kayda çözüldü",
    all(isinstance(k, int) for k in pool_str),
)

pool_yok = ets.pool_graph(con, "olmayan-entity-xyz")
denetle("E-01: çözülmez entity → boş havuz (çökme yok)", pool_yok == {})

# E-10: temporal havuz — en yeni = 1.0
pool_t = ets.pool_temporal(con, "atlas-projesi")
if pool_t:
    en_yeni = max(pool_t, key=pool_t.get)
    en_eski = min(pool_t, key=pool_t.get)
    denetle("E-10: temporal havuzda en yeni skor 1.0", pool_t[en_yeni] == 1.0)
    denetle("E-10: en eski skor < en yeni", pool_t[en_eski] < pool_t[en_yeni])
else:
    denetle("E-10: temporal havuz (atlas-projesi dolu)", False)

# Seçim döngüsü: karşılanamayan birim → uyarı; durum birimi T6
# (PG = tek kaynak; fixture kayıtlar SQLite arşivine özgüydü — PG'de aynı
#  sorgu geçerli bir küme üretir, çelişki denetimi çalışır)
sonuc = ets.ets_sorgu("Atlas motoru önbellek kapandı mı?", kanal="bm25", top=50)
kume = [k["id"] for k in sonuc["kume"]]
denetle("T6: durum sorusu → küme non-empty (PG)", len(kume) >= 1)
denetle("T6: celiskii denetimi çalıştı (alan mevcut)", "celiskiler" in sonuc)

sonuc = ets.ets_sorgu(
    "Atlas motoru neden RAFTA'ya alındı ve önceki durum neydi?", kanal="bm25", top=50
)
kume = [k["id"] for k in sonuc["kume"]]
denetle("T1: çok-parçalı → küme non-empty (PG)", len(kume) >= 1)

# Küme kabul kapısı (16 Ara): abstention + reason code. krag_ets eşiği
# çağrı-anı config'dan okur; test config özniteligiyle oynar.
eski_esik = cfg.KUME_MIN_SKOR
cfg.KUME_MIN_SKOR = 1.0001
_s = ets.ets_sorgu("Atlas motoru önbellek kapandı mı?", kanal="bm25", top=50)
denetle(
    "T7: küme-eşik kapısı (eşik>1) → boş küme + reason 'abstention-esik-alti'",
    not _s["kume"] and _s.get("bos_nedeni") == "abstention-esik-alti",
)
cfg.KUME_MIN_SKOR = 0.0
_s2 = ets.ets_sorgu("Atlas motoru önbellek kapandı mı?", kanal="bm25", top=50)
denetle(
    "T7b: kapı kapalı (0.0) → küme yine dolu (geriye-dönük uyum)",
    len(_s2["kume"]) >= 1,
)
cfg.KUME_MIN_SKOR = eski_esik

# Zincir (T2/K6): seed=1304 → 1302+1303
sonuc = ets.ets_sorgu("zinciri ne?", kanal="graph", hedef=ID_RAF, top=50)
kume = [k["id"] for k in sonuc["kume"]]
denetle(
    "T2: zincir sorusu → önbellek zinciri (KAPATILDI+RAFTA) kümede",
    ID_KAP in kume and ID_RAF in kume,
)

# Hard cap
sonuc = ets.ets_sorgu("Atlas motoru", kanal="graph", hedef=ID_RAF, top=50)
denetle("Hard cap (E1=50): küme ≤ 50", len(sonuc["kume"]) <= ets.HARD_CAP)

# ----------------------------------------------------------------------
# GRAPH — hub filtresi + zincir kontrolü (E-07)
# ----------------------------------------------------------------------
print("GRAPH")
# T4: seed entity'siz → no_match (15 Ara: sabit 1339 yeniden-çekimle entity
# kazandı — seed dinamik seçilir; tüm kayıtlar entity'liyse test geçersiz)
_seed_es = con.execute(
    "SELECT id FROM bellek WHERE status='active' AND id NOT IN "
    "(SELECT kaynak_bid FROM entity_kenarlari UNION SELECT hedef_bid FROM entity_kenarlari) "
    "ORDER BY id DESC LIMIT 1"
).fetchone()
if _seed_es:
    r = kg.bfs_1hop(con, _seed_es[0], hub_threshold=20)
    denetle("T4: seed entity'siz → no_match=True", r["no_match"] is True)
else:
    denetle(
        "T4: seed entity'siz → no_match=True (ATLANDI: entity'siz kayıt kalmadı)",
        True,
    )

deg = kg.get_entity_degrees(con)
hub = max(deg, key=deg.get) if deg else None
denetle(
    "Hub filtresi: en yüksek dereceli entity listelenir (demo ölçeğinde)",
    hub is not None and deg[hub] >= 5,
)

# E-07: zincir_kontrolu — kenar YOKSA kopuk=True; varken bileşen kontrolü
z = kg.zincir_kontrolu(con, [ID_KAP, ID_RAF])
denetle("Zincir: önbellek zinciri kenarları bulundu", len(z["zincirler"]) >= 1)
z2 = kg.zincir_kontrolu(con, [1, 999999])
# 1 ve 1410 arasında kenar yoksa kopuk=True (kenar yok = kopuk)
denetle("E-07: kenarsız çift → kopuk=True", z2["kopuk"] is True)

# ----------------------------------------------------------------------
# TEMPORAL — kesit + historical eleme
# ----------------------------------------------------------------------
print("TEMPORAL")
r = kt.kesit(con, konu="atlas-projesi")  # "şimdi"
denetle(
    "T3: 'şimdi' kesitinde historical YOK",
    all(k["status"] == "active" for k in r["kesit"]),
)

# naive tarih formatı doğrulama
t = kt.parse_tarih("2026-09-17")
denetle("parse_tarih: 'YYYY-MM-DD' geçerli", t is not None)
t2 = kt.parse_tarih("değil-tarih")
denetle("parse_tarih: geçersiz → None", t2 is None)

# ----------------------------------------------------------------------
# FIHRİST — S3 + bölge + granül
# ----------------------------------------------------------------------
print("FIHRIST")
s3 = kf.fihrist_s3(con)
# 15 Ara (M125): birebir-karsilastirma HER içerik degisikliginde kiriliyordu
# (baseline uretildikten sonraki ilk ekle/degistir test'i kırıyordu — iki kez
# olculdu). Testin AMACI FORMAT regresyonu; o halde format degismezlikleri
# dogrulansin: (a) baslik satirlari '# konu (n)', (b) satir bicimi
# 'id tipKodu(1harf) başlık≤50', (c) bos satir yok, (d) bos degil.
_satirlar = s3.splitlines()
_deneme = [s for s in _satirlar if s and not s.startswith("#")]
# Dondurulmus format (id=1409): 'id TIP-KODU(büyük 1 harf) başlık≤50'
_format_ok = bool(_deneme) and all(
    re.match(r"^\d+ [A-Z?] .", s) and len(s) <= 60 for s in _deneme[:200]
)
_baslik_ok = all(re.match(r"^# .+ \(\d+\)$", s) for s in _satirlar if s.startswith("#"))
denetle("S3: format — satır biçimi 'id tip başlık≤60' (M125 invariant)", _format_ok)
denetle("S3: format — konu başlığı '# ad (n)' (M125 invariant)", _baslik_ok)
denetle("S3: içerik boş değil (M125 invariant)", len(_deneme) > 10)

bolgeler = [r["ad"] for r in con.execute("SELECT ad FROM bolgeler")]
if bolgeler:
    uye = kf.bolge_uyeligi(con, bolgeler[0])
    denetle("Bölge üyeliği: ilk bölge canlı hesaplanır (liste döner)", isinstance(uye, list))

denetle(
    "Granül matrisi: R4 = ['fihrist'] (dondurulmuş)",
    kf.granul_siralama(kf.granul_matrisi(), "R4") == ["fihrist"],
)

# ----------------------------------------------------------------------
# YAZMA YOLU — madde 1.4 (ADIM 5): entity çıkarımı + varyant birleştirme
# ----------------------------------------------------------------------
print("YAZMA")
from krag import krag_yazma as ky  # noqa: E402

bulunan = ky.entity_cikar_deterministik(
    con, "Atlas motoru önbellek VRAM kullanımı", "Test başlığı Atlas motoru"
)
# Varyant birleştirme: 'pagedkv'/'PAGEDKV'/'PagedKV' tek form olmalı
lower_kume = {b.lower() for b in bulunan}
denetle(
    "Varyant birleştirme: her entity en fazla 1 form (lower bazında)",
    len(bulunan) == len(lower_kume),
)
denetle(
    "Entity çıkarımı: Atlas motoru metni → mevcut DB entity adıyla",
    any(b.lower() == "atlas motoru" for b in bulunan),
)
# T3: V2 5120/pmem/8080-embed yolu temizlendi (15 Ara, id=21469 kapsami);
# aktif embed boyutu 1024 (selimkeskin/daemon :8091). Regresyon: eski yol donmemeli.
denetle(
    "T3: V2 5120 yolu temizlendi; aktif embed boyutu 1024 (selimkeskin)",
    not hasattr(ky, "centroid_uret") and ets.EXPECTED_DIM == 1024,
)
denetle(
    "T4: hub eşiği E15=20 sabit (log uyarısı mekanizması)",
    ky.HUB_ESIK == 20,
)

# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
# D3.2 DÜZELTME — çok-kavram tespiti regresyon çapaları (03 Eki ölçümü)
# Kök neden: eski kural `any(len(p.split())>=3)` virgülsüz sorguda parça=TAM SORU →
# ≥3 kelimelik her R1 sorusu R4'e düşüyordu; gold-60 yanlış tip 1/60→7/60.
# ----------------------------------------------------------------------
print("D3.2 DÜZELTME")
denetle(
    "cok_kavram_mi: tekil ≥3-token + BİREBİR entity → False (R1 korunur)",
    kr.cok_kavram_mi("Atlas motoru kararı neydi?", ["Atlas motoru"]) is False,
)
denetle(
    "cok_kavram_mi: virgülle ayrılmış ≥2 kavram → True",
    kr.cok_kavram_mi("genel yetki, davalının yerleşim yeri mahkemesi", []) is True,
)
denetle(
    "cok_kavram_mi: tekil 3-token + entity YOK → True (adres merdiveni)",
    kr.cok_kavram_mi("haczedilemeyen mal türleri nelerdir", []) is True,
)
r = kr.route("Atlas motoru kararı neydi?", llm=False)
denetle(
    "route: 'Atlas motoru kararı neydi?' → R1 tag (regresyon çapası; eski: centroid/R4)",
    r["tip"] == "tag" and r["kural"] == "R1",
)
r = kr.route("Atlas motoru benchmark skoru ne kadar?", llm=False)
denetle(
    "route: 'Atlas motoru benchmark skoru ne kadar?' → R1 tag (regresyon çapası)",
    r["tip"] == "tag" and r["kural"] == "R1",
)
birimler = ets.parse_gereksinimler("Atlas motoru kararı neydi?", con)
denetle(
    "parse_gereksinimler: birebir entity içeren tekil sorguda nesne birimi VAR (eski: bastırılmış)",
    any(b["tip"] == "nesne" and b["deger"].lower().startswith("atlas motoru") for b in birimler),
)

# ----------------------------------------------------------------------
# CLI SMOKE (M135, 15 Ara): komutlarin kendisi PG'de patlamasın — projeler
# 2 ay boyunca LIKE '%%' + None-guard bug'ıyla bozuktu çünkü hiçbir test CLI
# yolunu koşmuyordu. Subprocess = argparse + SQL + çıktı zincirinin tamamı.
# ----------------------------------------------------------------------
print("CLI SMOKE")


for komut, ad in [
    (["projeler"], "projeler (SQL + durum/capa türetme)"),
    (["projeler", "--olaylar"], "projeler --olaylar (olay birleşimi)"),
    (["belgeler"], "belgeler (envanter)"),
    (["zaman", "--son", "2"], "zaman (olay çizelgesi)"),
    (["controller"], "controller (yaşam döngüsü)"),
    (["ara", "konsolidasyon"], "ara (BM25 araması)"),
    (["liste", "atlas-projesi"], "liste (sınıf görünümü)"),
    (["krag", "Atlas motoru kararı"], "krag (deterministik ETS)"),
    (["zincir", str(ID_RAF)], "zincir (üretim DAG)"),
    (["claim-evidence", str(ID_KAP)], "claim-evidence (CEB)"),
    (["dogrula", str(ID_RAF), str(ID_KAP)], "dogrula (yanıt doğrulama)"),
    (["kb-route", "Atlas motoru nedir"], "kb-route (çapraz-KB)"),
    (["zaman-durum", "atlas-projesi"], "zaman-durum (point-in-time)"),
    (["konsolidasyon"], "konsolidasyon (dry-run)"),
    (["istatistik"], "istatistik"),
]:
    proc = subprocess.run(
        [sys.executable, "-m", "krag.cli", *komut],
        capture_output=True,
        text=True,
        timeout=120,
    )
    denetle(f"CLI smoke: {ad} → exit 0", proc.returncode == 0)

print(f"\nSONUÇ: {len(PASS)} PASS, {len(FAIL)} FAIL" + (f" → {FAIL}" if FAIL else ""))
con.close()
sys.exit(1 if FAIL else 0)
