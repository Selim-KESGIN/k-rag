#!/usr/bin/env python3
"""Demo seed — sentetik "Atlas" projesi kayıtları (kişisel veri YOK).

Kurulumdan sonra bir kez çalıştırılır:

    python -m krag.cli ...       # CLI'yi config.toml ile kullanır
    python demo/seed.py          # 24 sentetik kayıt basar (DB boşsa)

Seed gerçek yazma yolunu (CLI `ekle`) kullanır → tree/graph/entity katmanları
üretimdeki gibi kurulur. Vektör katmanı embed daemon (:8091) açıksa otomatik
dolar; kapalıysa deterministik (BM25) mod yine de çalışır.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from krag import krag_pg  # noqa: E402

# Entity bootstrap: deterministik çıkarım YALNIZ bu tabloda tanımlı adları
# kabul eder (uydurma entity yok) — demo için tohumlanır.
ENTITELER = [
    "Atlas motoru",
    "Atlas arayüzü",
    "PostgreSQL",
    "pgvector",
    "SQLite",
    "MCP",
    "VRAM",
    "BM25",
    "hibrit arama",
    "zaman-durum",
    "konsolidasyon",
    "benchmark",
]

# (konu, tip, baslik, metin, etiket, tarih)
KAYITLAR: list[tuple[str, str, str, str, str | None, str]] = [
    (
        "atlas-projesi",
        "karar",
        "Atlas motoru v1 kararı (1 Oca): depolama SQLite ile başladı",
        "Kullanıcı kararı: Atlas motoru v1 tek dosyalık SQLite ile başlayacak; "
        "vektör yok, BM25 yeterli. Erken aşama için dış bağımlılık istenmiyor.",
        None,
        "2026-01-01T09:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas motoru v2 kararı (10 Şub): SQLite'den PostgreSQL'e geçiş",
        "Atlas motoru v2: eşzamanlı okuma + Türkçe FTS ihtiyacı ölçüldü; "
        "PostgreSQL + pgvector tek depolama motoru oldu. SQLite arşivde kaldı.",
        None,
        "2026-02-10T14:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas motoru önbellek kararı (20 Şub): önbellek KAPATILDI",
        "Atlas motoru önbellek (cache) katmanı VRAM ölçümüyle kapatıldı: "
        "3.1 GB yer kaplıyor, isabet oranı %12. Kazanç/maliyet negatif.",
        None,
        "2026-02-20T11:30",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas motoru önbellek kararı güncellendi (25 Şub): RAFTA",
        "Atlas motoru önbellek RAFTA'ya alındı: kod durur, varsayılan yol "
        "deterministik. İleride GPU bütçesi açılırsa yeniden değerlendirilir.",
        None,
        "2026-02-25T16:00",
    ),
    (
        "atlas-projesi",
        "tespit",
        "Atlas motoru benchmark: 40 sorguda Top-5 %82",
        "Sabit benchmark seti (40 sorgu) üzerinde Atlas motoru Top-5 isabet "
        "orani %82 ölçüldü; BM25 tek başına %61, hibrit + graf %82.",
        None,
        "2026-02-26T10:00",
    ),
    (
        "atlas-projesi",
        "ders",
        "Ders: benchmark seti sabitlenmeden sürüm kıyaslaması yapılmaz",
        "Atlas motoru v1→v2 kıyaslamasında sorgu seti ortada değişti; iki "
        "koşum karşılaştırılamaz oldu. Kural: önce set sabitlenir, sonra koşu.",
        None,
        "2026-02-27T09:00",
    ),
    (
        "atlas-projesi",
        "durum",
        "Atlas motoru v2 canlı durum (1 Mar): indeks 1200 kayıt",
        "Atlas motoru v2 üretimde: 1200 kayıt indeksli, BM25 + vektör kanalı "
        "açık, p95 sorgu gecikmesi 210 ms ölçüldü.",
        None,
        "2026-03-01T08:00",
    ),
    (
        "atlas-projesi",
        "olay",
        "toplanti: Atlas motoru entegrasyon toplantısı (4 Mar)",
        "Ekip toplantısı: MCP arayüzü önceliklendirildi; CLI ilk sürüm hedefi "
        "Nisan sonu. Eylem maddeleri kayıt altına alındı.",
        None,
        "2026-03-04T15:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas arayüzü açık kaynak olacak (5 Mar)",
        "Atlas arayüz kütüphanesi MIT lisansıyla açık kaynak edilecek; "
        "topluluk katkıları bekleniyor.",
        None,
        "2026-03-05T10:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas arayüzü kapalı kaynak: lisans değişikliği (12 Mar)",
        "Ticari planlama değişikliği: Atlas arayüzü kapalı kaynak; mevcut "
        "ağaçlar MIT kalır, yeni sürümler lisanslı.",
        "celiskii",
        "2026-03-12T13:00",
    ),
    (
        "atlas-projesi",
        "durum",
        "Atlas v3 planlaması (15 Mar): hibrit arama taslağı",
        "Atlas v3 taslağı: BM25 + vektör + graf kanalları tek yanıt kümesinde "
        "birleştirilecek; zaman-duyarlılık (bitemporal) hedefte.",
        "historical",
        "2026-03-15T11:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas v3 kararı (20 Mar): hibrit arama KAPANDI — nihai durum",
        "Atlas v3 hibrit arama kapandı: üç kanal (BM25+vektör+graf) tek "
        "cümlede birleşiyor; zaman-duyarlı sorgular destekli.",
        None,
        "2026-03-20T17:00",
    ),
    (
        "atlas-projesi",
        "tespit",
        "Atlas zaman tüneline erişim: 6 aylık sorgu 180 ms",
        "Bitemporal kesit sorgusu (as_of=6 ay önce) 180 ms; güncel kesit "
        "210 ms ile aynı mertebede.",
        None,
        "2026-03-22T14:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas konsolidasyon politikası (1 Nis): haftalık özdenetim",
        "Atlas bellek konsolidasyonu haftalık koşacak: bayat durum kayıtları "
        "historical'a düşürülecek, çiftler birleştirilecek.",
        None,
        "2026-04-01T09:00",
    ),
    (
        "atlas-projesi",
        "durum",
        "Atlas konsolidasyon koşusu 1 (8 Nis): 3 bayat kayıt işaretlendi",
        "İlk konsolidasyon: 3 durum kaydı historical, 1 çift birleşti; "
        "kayıt sayısı 1200 → 1198.",
        None,
        "2026-04-08T10:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas MCP sunucusu kararı (15 Nis): stdio modu varsayılan",
        "Atlas MCP sunucusu stdio modunda varsayılan; uzak mod opsiyonel. "
        "Araç yüzeyi CLI ile birebir aynı.",
        None,
        "2026-04-15T11:00",
    ),
    (
        "atlas-projesi",
        "tespit",
        "Atlas entity grafi: 140 entity, 610 kenar",
        "Graf envanteri: 140 entity, 610 kenar; hub filtresi P90 derece "
        "üzerinden çalışıyor.",
        None,
        "2026-04-20T16:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas v4 kararı (2 May): zaman-durum komutu GA",
        "Atlas v4: zaman-durum (point-in-time) sorguları genel kullanıma "
        "açıldı; tüm kanallar as_of parametresiyle tutarlı.",
        None,
        "2026-05-02T10:00",
    ),
    (
        "atlas-projesi",
        "ders",
        "Ders: etiket atamada geç kalma, sorguda kaybedersin",
        "Etiketsiz kayıtlar temporal kanalda zayıf kaldı; etiketleme yazım "
        "anında yapılmalı, toplu düzeltme pahalı.",
        None,
        "2026-05-10T09:00",
    ),
    (
        "atlas-projesi",
        "durum",
        "Atlas v4 canlı durum (20 May): 1500 kayıt, p95 190 ms",
        "Atlas v4 üretimde: 1500 kayıt, p95 190 ms; konsolidasyon haftalık "
        "koşuyor.",
        None,
        "2026-05-20T08:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas benchmark politikası (1 Haz): her sürümde sabit set",
        "Her sürüm adayı sabit 40-sorgu setiyle ölçülecek; set değişirse "
        "skorlar raporlanmaz.",
        None,
        "2026-06-01T11:00",
    ),
    (
        "atlas-projesi",
        "tespit",
        "Atlas v4.1: hibrit kanal Top-5 %86",
        "Sabit set üzerinde Atlas v4.1 Top-5 %86 (+4 puan); en büyük kazanç "
        "zaman-duyarlı sorgularda.",
        None,
        "2026-06-10T15:00",
    ),
    (
        "atlas-projesi",
        "karar",
        "Atlas yol haritası (15 Haz): benchmark + çoklu embedder",
        "Sıradaki: standart bellek benchmark uyarlaması ve değiştirilebilir "
        "embedding modeli arayüzü.",
        None,
        "2026-06-15T14:00",
    ),
    (
        "atlas-projesi",
        "durum",
        "Atlas motoru mevcut durum (1 Tem): v4.1 stabil",
        "Atlas motoru v4.1 stabil; açık uç yok. Önbellek RAFTA, konsolidasyon "
        "haftalık, MCP stdio varsayılan.",
        None,
        "2026-07-01T09:00",
    ),
]


def _sifirla_ve_tohumla() -> None:
    """--reset: demo tablolarını temizle; ardından entity tohumlarını bas."""
    con = krag_pg.pg_baglanti()
    for tablo in (
        "bellek",
        "bellek_vektor",
        "fihrist",
        "varliklar",
        "kenarlar",
        "entiteler",
        "entity_kenarlari",
        "entity_bolge",
        "bolgeler",
        "bolge_birimi",
        "olaylar",
        "bellek_topluluklar",
    ):
        try:
            con.execute(f"TRUNCATE TABLE {tablo} RESTART IDENTITY CASCADE")
        except Exception as e:  # noqa: BLE001 — tablo yoksa sorun değil
            print(f"  (atlandı: {tablo}: {type(e).__name__})")
    for ad in ENTITELER:
        con.execute("INSERT INTO entiteler (bellek_id, ad, turum) VALUES (NULL, ?, 'demo')", (ad,))
    con.commit()
    con.close()
    print(f"TOHUM: {len(ENTITELER)} entity + tablolar temizlendi")


def _entity_backfill() -> None:
    """entity_kenarlari backfill: ortak entity'li kayitlari eslestir.

    Uretim yolu artan (incremental) calisir: kenarlar yalnizca HALA linked
    kayitlarla kurulur — ilk kayit icin backfill sarttir (bootstrap)."""
    from itertools import combinations

    con = krag_pg.pg_baglanti()
    n = 0
    for ad in ENTITELER:
        ids = [
            r[0]
            for r in con.execute(
                "SELECT id FROM bellek WHERE (baslik || ' ' || metin) ~* ? ORDER BY id",
                (rf"(^|[^0-9A-Za-z_]){re.escape(ad)}([^0-9A-Za-z_]|$)",),
            )
        ]
        for a, b in combinations(ids, 2):
            con.execute(
                "INSERT INTO entity_kenarlari (kaynak_bid, hedef_bid, ortak_entity) "
                "VALUES (?, ?, ?)",
                (a, b, ad),
            )
            n += 1
    con.commit()
    con.close()
    print(f"BACKFILL: {n} entity kenari")


def _zincir_kenarlari() -> None:
    """Supersedes zincir kenarlari (bellek_kenarlari): karar evrimini baglar.

    ETS T2 (zincir genisletme) bu kenarlari izler — entity eslesmesi degil."""
    con = krag_pg.pg_baglanti()

    def _id(parola: str) -> int:
        row = con.execute(
            "SELECT id FROM bellek WHERE baslik LIKE ? ORDER BY id LIMIT 1",
            (f"%{parola}%",),
        ).fetchone()
        assert row is not None, f"demo kayit bulunamadi: {parola!r}"
        return int(row[0])

    zincirler = [
        ("Atlas motoru v1 kararı", "Atlas motoru v2 kararı", "supersedes"),
        ("Atlas motoru önbellek kararı (20 Şub)", "önbellek kararı güncellendi", "supersedes"),
    ]
    for a, b, tip in zincirler:
        con.execute(
            "INSERT INTO bellek_kenarlari (from_id, to_id, rel_type, valid_from) "
            "VALUES (?, ?, ?, '2026-01-01T00:00')",
            (_id(a), _id(b), tip),
        )
    con.commit()
    con.close()
    print(f"ZİNCİR: {len(zincirler)} supersedes kenarı")


def main() -> int:
    if "--reset" in sys.argv:
        _sifirla_ve_tohumla()
    proj = Path(__file__).resolve().parent.parent
    for konu, tip, baslik, metin, etiket, tarih in KAYITLAR:
        komut = [
            sys.executable,
            "-m",
            "krag.cli",
            "ekle",
            "--konu",
            konu,
            "--tip",
            tip,
            "--baslik",
            baslik,
            "--metin",
            metin,
            "--tarih",
            tarih,
            "--omur",
            "0",
            "--kaynak",
            "demo-seed",
        ]
        if etiket:
            komut += ["--etiket", etiket]
        r = subprocess.run(komut, capture_output=True, text=True, timeout=300, cwd=proj)
        if r.returncode != 0:
            print(f"BAŞARISIZ: {baslik}\n{r.stdout}\n{r.stderr}", file=sys.stderr)
            return 1
        print(f"EKLENDI: {baslik}")
    _entity_backfill()
    _zincir_kenarlari()
    print(f"\nDEMO SEED TAMAM: {len(KAYITLAR)} kayıt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
