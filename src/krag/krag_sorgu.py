#!/usr/bin/env python3
"""FAZ 6: Fihrist prompt yolu — uçtan uca sorgu zinciri (5.2 T4/T5).

Zincir (plan madde 5.2 + hukuk_soru.py referans deseni):
    router (sorgu tipi) → ETS küme seçimi → S3 fihrist enjeksiyonu (context)
    → LLM cevabı → [gerekirse] verbatim çekme (DB'den; ETS ikinci aşaması)

Kabul testleri:
  T4: "K-RAG V1 hangi durumda askıya alındı?" → kümede id=1396; model gerekçeyi
      FİHRİSTTEN verir (S3 temsili yeterlidir, tam metin GEREKMEDEN).
  T5: "id=1308'in tam metnini göster" → model fihristten kaydın varlığını bilir
      → DB'den tam metin çeker (iki aşamalı yol kanıtı).

Kullanım:
    /home/gm/_python_venv/bin/python lib/krag_sorgu.py "soru" [--no-llm] [--json]

  --no-llm: LLM çağrısı YAPILMAZ; zincirin ilk üç katmanı (router → ETS → S3
            enjeksiyonu) deterministik olarak ölçülür ve JSON artefakt yazılır.
            (8080 chat modu ajan aktifken işgalde olabilir — toplu LLM yükü
            kullanıcı terminalinden, kural gereği.)
"""

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ / "lib"))

import krag_ets as ets  # noqa: E402
import krag_fihrist as kf  # noqa: E402
import krag_pg  # noqa: E402
import krag_router as kr  # noqa: E402
import krag_sabitler as ks  # noqa: E402

CHAT_URL = ks.CHAT_URL
# E-09 (23 Eyl): model adı TEK KAYNAK — llama-server'ın /v1/models çıktısından
# canlı okunur (krag_sabitler.model_adi); 'default' alias'ı da çalışır ama açık
# isim = sürüm değişikliğinde sessiz hata YOK.
MODEL = ks.model_adi()

SYSTEM_PROMPT = (
    "Sen bir bellek asistanısın. Aşağıda hafıza fihristi (S3 formatı: "
    "'id tip-kodu|konu|başlık≤50') ve gerekirse seçili kayıtların TAM METİNİ "
    "verilir. Kurallar:\n"
    "1) Cevabını VERDİĞİM bilgiden ver; fihristte/metinde OLMAYAN şeyi uydurma.\n"
    "2) Her iddiayı kaynak id ile destekle (örn. [id=1396]).\n"
    "3) Tam metin istenirse ve verilmediyse, fihristten kaydın varlığını söyle "
    "ve verbatim çekme talimatı üret: VERBATIM:id=<id>\n"
    "4) Kısaca cevapla (≤150 kelime)."
)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr)


def _conn() -> sqlite3.Connection:
    # KRAG_DB env override (Adım 4, hukuk K kolu) — tek kaynak ks.db_yolu()
    con = krag_pg.baglanti()
    return con


def fihrist_blok(con: sqlite3.Connection, kume_ids: list[int]) -> str:
    """S3 enjeksiyon bloğu: küme üyelerinin S3 satırları (dondurulmuş format)."""
    satirlar = []
    for rid in kume_ids:
        r = con.execute(
            "SELECT id, tip, konu, baslik FROM bellek WHERE id=?", (rid,)
        ).fetchone()
        if r is None:
            continue
        kod = kf.TIP_KODU.get(r["tip"], "?")
        satirlar.append(f"{r['id']} {kod}|{r['konu']}|{r['baslik'][:50]}")
    return "\n".join(satirlar)


def verbatim_cikar(cevap: str) -> list[int]:
    """LLM cevabındaki VERBATIM:id=<id> talimatlarını çıkar (T5 ikinci aşama)."""
    return [int(m) for m in re.findall(r"VERBATIM:\s*id\s*=\s*(\d+)", cevap)]


def llm_cevapla(fihrist_b: str, verbatim_metinler: dict[int, str], sorgu: str) -> str:
    """8080 chat sunucusuna tek istek (reasoning mod; ajan aktifken kullanıcının
    onayıyla — deterministik test için --no-llm)."""
    user = f"KULLANICI SORGUSU:\n{sorgu}\n\nFİHRİST (S3):\n---\n{fihrist_b}\n---"
    if verbatim_metinler:
        parcalar = []
        for rid, metin in sorted(verbatim_metinler.items()):
            parcalar.append(f"[id={rid}] TAM METİN:\n{metin}")
        user += "\n\nTAM METİNLER (DB'den çekildi):\n" + "\n---\n".join(parcalar)
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
        "max_tokens": 2048,
        "temperature": 0.0,
        "stream": False,
    }
    req = urllib.request.Request(
        CHAT_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        d = json.loads(resp.read())
    return d["choices"][0]["message"].get("content") or ""


def main() -> int:
    p = argparse.ArgumentParser(description="K-RAG V2 FAZ 6: fihrist prompt yolu")
    p.add_argument("sorgu", help="doğal dil sorgusu")
    p.add_argument(
        "--no-llm",
        action="store_true",
        help="LLM çağrısı yapma; router→ETS→S3 zincirini ölç + artefakt yaz",
    )
    p.add_argument("--json", default=None, help="artefakt çıktısı (JSON)")
    a = p.parse_args()

    t0 = time.time()
    con = _conn()
    try:
        # 1) Router (sorgu tipi)
        rota = kr.route(a.sorgu, llm=False)
        log(
            f"router: tip={rota['tip']} kural={rota['kural']} konu={rota['konu_adı']!r}"
        )

        # 2) ETS küme seçimi (katman genişletmesi dahil)
        # Tip bazında HEDİF SÖZLEŞMESİ (E-01 / ADIM 1 — dokümante):
        #   graph (R2)  → entity ADI (ETS seed'i en yeni aktif kayda çözer; int id de geçerli)
        #   tag   (R1)  → entity ADI
        #   temporal(R3)/tree(R5) → KONU ADI (router konu_adı)
        #   centroid    → None (BM25 havuzu)
        kanal = (
            rota["tip"]
            if rota["tip"] in ("bm25", "graph", "temporal", "tree", "tag")
            else "bm25"
        )
        entityler: list[str] = rota.get("entityler") or []
        if kanal in ("graph", "tag"):
            hedef = entityler[0] if entityler else None
        elif kanal in ("temporal", "tree"):
            hedef = rota.get("konu_adı")
        else:
            hedef = None
        sonuc = ets.ets_sorgu(a.sorgu, kanal=kanal, hedef=hedef, top=50)
        kume_ids = [k["id"] for k in sonuc["kume"]]
        log(f"ets: küme={kume_ids} (n={len(kume_ids)})")

        # 3) S3 enjeksiyon bloğu (dondurulmuş format — id=1409)
        fihrist_b = fihrist_blok(con, kume_ids)
        if not fihrist_b.strip():
            log("HATA: S3 enjeksiyon bloğu boş")
            return 1
        log(f"s3 blok: {len(kume_ids)} satır, {len(fihrist_b)} char")

        zincir = {
            "sorgu": a.sorgu,
            "router": {
                "tip": rota["tip"],
                "kural": rota["kural"],
                "konu": rota["konu_adı"],
            },
            "ets": {
                "kume": kume_ids,
                "uyarilar": sonuc.get("uyarilar", []),
                "celiskiler": sonuc.get("celiskiler", []),
                "düşük_güven": sonuc.get("düşük_güven"),
            },
            "s3_enjeksiyon": {
                "satir_sayisi": len(kume_ids),
                "char": len(fihrist_b),
                "blok": fihrist_b,
            },
            "zaman_ms": int((time.time() - t0) * 1000),
        }

        if a.no_llm:
            zincir["llm"] = "ATLANDI (--no-llm; deterministik zincir ölçümü)"
            print(json.dumps(zincir, indent=2, ensure_ascii=False, default=str))
            return 0

        # 4) LLM cevabı (fihrist yalnız — T4: tam metin GEREKMEDEN)
        t1 = time.time()
        cevap = llm_cevapla(fihrist_b, {}, a.sorgu)
        zincir["llm"] = {"cevap": cevap, "süre_ms": int((time.time() - t1) * 1000)}

        # 5) T5 ikinci aşama: LLM verbatim istedi → DB'den çek → ikinci çağrı
        istenen = verbatim_cikar(cevap)
        if istenen:
            log(f"verbatim isteği: {istenen} → DB'den çekiliyor")
            metinler = {
                rid: con.execute(
                    "SELECT metin FROM bellek WHERE id=?", (rid,)
                ).fetchone()["metin"]
                for rid in istenen
                if con.execute("SELECT 1 FROM bellek WHERE id=?", (rid,)).fetchone()
            }
            t2 = time.time()
            cevap2 = llm_cevapla(fihrist_b, metinler, a.sorgu)
            zincir["llm"]["verbatim_ikinci_asama"] = {
                "istenen_ids": istenen,
                "cekilen_ids": list(metinler),
                "cevap": cevap2,
                "süre_ms": int((time.time() - t2) * 1000),
            }
            zincir["llm"]["cevap"] = cevap2

        print("=" * 70)
        print(f"SORU: {a.sorgu}")
        print(
            f"ZİNCİR: router({zincir['router']['kural']}) → ETS(n={len(kume_ids)}) → S3({len(fihrist_b)} char) → LLM"
        )
        print("=" * 70)
        print(zincir["llm"]["cevap"])

        if a.json:
            out = PROJ / a.json
            out.write_text(
                json.dumps(zincir, ensure_ascii=False, indent=2, default=str)
            )
            log(f"artefakt yazıldı: {out}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
