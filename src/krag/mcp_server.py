"""K-RAG V3 MCP sunucusu (Dalga 8.1, 21 Eki).

krag_v3 CLI komutlarini MCP araclari olarak sarmalar (stdio; OpenCode local MCP).
Her arac = test edilmis krag_v3 komutu (subprocess; mevcut kod yeniden kullanilir).
Model, araclari + input semasini MCP tools/list uzerinden gorur.

Kayit (global): kayit ornegi: INSTALL.md -> MCP server bolumu
"""

import asyncio
import json
import sys
from typing import Optional

try:  # mcp >= 1.x FastMCP'yi mcp.server'dan yeniden ihraç eder; bazı
    # surumler yalniz mcp.server.fastmcp alt modülünde — ikisi de kabul
    from mcp.server import FastMCP  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP

# Worker = bu paketin CLI'si (pip install -e . varsayilir; `python -m krag.cli`).
PY = sys.executable
CLI_ARGS = ["-m", "krag.cli"]

mcp = FastMCP(
    "krag",
    instructions=(
        "K-RAG V3 bellek sistemi (PG @5437 krag_v3). Kural (f13): her sorgu TEK sisteme. "
        "Sorgu: krag_sorgu (hybrid, ana) / krag_atomic (hizli 6.7) / krag_reasoning (7.2 kanitli). "
        "Yazma: bellek_ekle / bellek_degistir / bellek_sil. Yonetim (salt okunur): bellek_panel / "
        "bellek_baslangic / bellek_controller / bellek_dogrula / bellek_kb_route / bellek_konsolidasyon. "
        "Detay: krag_help. Yanlis/eksik parametre → schema hatasi doner."
    ),
)


# Kalici bellek.py worker'i (MCP yavaslatma duzeltmesi, 22 Eki): bir kez baslar,
# interpreter+import bir kez; her tool cagrisi stdin'e JSON, stdout'dan JSON.
_worker_proc: Optional[asyncio.subprocess.Process] = None
# Tek-worker kilit (MCP concurrency curesi, 3 Kasim 2026): ayni anda YALNIZCA
# bir _run cagrisi worker stdin/stdout'una dokunabilir; paralel araclari
# cagrilarindan (orn: ayni blokta iki krag araci) readuntil cakisimasi ve
# hattin kaymasi (off-by-one) korur.
_worker_lock: Optional[asyncio.Lock] = None


def _lock() -> asyncio.Lock:
    """Worker erisim kilidini gec olustur (ilk _run'da, asenkron baglamda)."""
    global _worker_lock
    if _worker_lock is None:
        _worker_lock = asyncio.Lock()
    return _worker_lock


async def _get_worker() -> asyncio.subprocess.Process:
    """Kalici worker'ini temin et (ilk cagrista baslat; kapandiysa yeniden)."""
    global _worker_proc
    if _worker_proc is None or _worker_proc.returncode is not None:
        _worker_proc = await asyncio.create_subprocess_exec(
            PY,
            *CLI_ARGS,
            "worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    return _worker_proc


# MCP cikti siniri (2026-11-03 kullanici onayli; a04 kurali): 4096 uzeri raporlarda
# en bas 6000 + en son 1000 kalir; aradaki kismi kullanildi (kullanici onayli, 3 Kasim 2026).
# Detay icin MCP araci: bellek_kayit_oku <no>.
_MCP_LIMIT = 7000
_MCP_HEAD = 6000
_MCP_TAIL = 1000


def _sindir(cikti: str) -> str:
    """Buyuk CLI ciktilarini bas+kuyruk olarak inceltir; kucuk ciktilari degistirmez."""
    if len(cikti) <= _MCP_LIMIT:
        return cikti
    atlanan = len(cikti) - _MCP_HEAD - _MCP_TAIL
    return (
        cikti[:_MCP_HEAD]
        + f"\n[...aradaki kisim kullanildi ({atlanan} karakter, cogu ID indeksi) — "
        f"kayit oku: bellek_kayit_oku <no>...]\n" + cikti[-_MCP_TAIL:]
    )


async def _run(cmd_args: list[str], timeout: int = 300) -> str:
    """Kilitli giris: her cagri worker'a TEK TEK girer (concurrency curesi)."""
    async with _lock():
        return await _run_bot(cmd_args, timeout)


async def _run_bot(cmd_args: list[str], timeout: int = 300) -> str:
    """Kalici worker'a JSON komut gonder; TAM rapor string donder.

    Worker bir kez baslatilir (interpreter+import bir kez); her tool cagrisi
    stdin'e JSON yazar. Cevap framingle gelir: bir header satiri
    ({"exit", "stderr", "chunks": N}) + N adet data satiri ({"stdout": parca}).
    _run header + data satirlarini sirayla okur ve tam raporu
    olusturur. Worker kapandiysa yeniden baslar.
    """
    try:
        proc = await _get_worker()
        assert proc.stdin is not None
        assert proc.stdout is not None
        proc.stdin.write((json.dumps(cmd_args) + "\n").encode())
        await proc.stdin.drain()
        ham_satir = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
        d = json.loads(ham_satir)
        parcalar: list[str] = [d.get("stdout", "") or ""]
        n = int(d.get("chunks", 0) or 0)
        for _ in range(n):
            veri_satir = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
            if not veri_satir:
                break
            d2 = json.loads(veri_satir)
            parcalar.append(d2.get("stdout", "") or "")
    except asyncio.TimeoutError:
        return f"HATA: komut {timeout} sn icinde bitmedi (zaman asimi)"
    except AssertionError:
        return "HATA: worker stdin/stdout hazir degil"
    except json.JSONDecodeError as e:
        return f"HATA: worker yaniti gecersiz JSON: {e}"
    except Exception as e:  # noqa: BLE001
        return f"HATA: worker cagrisi basarisiz ({type(e).__name__}: {e})"
    if not ham_satir:
        return "HATA: worker kapandi (ciktisi alinamadi)"
    stdout = "".join(parcalar)
    stderr = d.get("stderr", "") or ""
    if d.get("exit", 0) != 0 and stderr:
        return _sindir(f"CIKTI (exit {d.get('exit')}):\n{stdout}\nHATA:\n{stderr}")
    return _sindir(stdout) or "(cikti bos)"


def _opt(args: list[str], bayrak: str, deger: object) -> list[str]:
    """Opsiyonel bayrak+deger ekler (deger None ise atlar)."""
    if deger is not None:
        args.append(f"--{bayrak}")
        args.append(str(deger))
    return args


def _resolve_id(id_val: Optional[int], kayit_id_val: Optional[int]) -> int:
    """id (birincil; bellek_ekle ciktilariyla tutarli) veya kayit_id (alias) → tek kayit id.

    En az biri zorunlu; ikisi de verilirse id birincil. f14: parametre adini konvansiyondan
    varsayma — bellek_ekle 'id' dondurur, degistir/sil 'id' veya 'kayit_id' kabul eder.
    """
    kid = id_val if id_val is not None else kayit_id_val
    if kid is None:
        raise ValueError("'id' veya 'kayit_id' parametresinden en az biri gerekli")
    return int(kid)


@mcp.tool()
async def krag_help() -> str:
    """Tum krag_v3 komutlarinin listesi + kisa aciklama (yardim)."""
    return await _run(["--help"], timeout=60)


@mcp.tool()
async def krag_sorgu(
    sorgu: str,
    as_of: Optional[str] = None,
    memory_type: Optional[str] = None,
    no_llm: bool = False,
) -> str:
    """K-RAG V3 ana hybrid retrieval. Sorgu → ilgili kayıt kümeleri (id + skor + baslik)."""
    a = ["krag"]
    a.append(sorgu)
    _opt(a, "as-of", as_of)
    _opt(a, "memory-type", memory_type)
    if no_llm:
        a.append("--no-llm")
    return await _run(a)


@mcp.tool()
async def krag_atomic(sorgu: str, top_k: int = 50, hops: int = 1, out_k: int = 20) -> str:
    """K-RAG V3 atomic SQL retrieval (6.7; tek SQL vektor+graf+temporal; ~22ms)."""
    a = [
        "krag-atomic",
        sorgu,
        "--top-k",
        str(top_k),
        "--hops",
        str(hops),
        "--out-k",
        str(out_k),
    ]
    return await _run(a)


@mcp.tool()
async def krag_reasoning(sorgu: str, top: int = 15) -> str:
    """K-RAG V3 reasoning agent (7.2): retrieval + LLM chain-of-thought + verification (6.6). Kanitli yanit + kaynak id."""
    a = ["reasoning", sorgu, "--top", str(top)]
    return await _run(a)


@mcp.tool()
async def bellek_ekle(
    konu: str,
    tip: str,
    baslik: str,
    metin: str,
    etiket: Optional[str] = None,
    tarih: Optional[str] = None,
    omur: Optional[int] = None,
    kaynak: Optional[str] = None,
) -> str:
    """Kayit ekle (ekle; cascade: bellek + graph + vektor + olay). tip: durum|tespit|karar|ders|olay."""
    a = ["ekle", "--konu", konu, "--tip", tip, "--baslik", baslik, "--metin", metin]
    _opt(a, "etiket", etiket)
    _opt(a, "tarih", tarih)
    _opt(a, "omur", omur)
    _opt(a, "kaynak", kaynak)
    return await _run(a)


@mcp.tool()
async def bellek_degistir(
    id: Optional[int] = None,
    kayit_id: Optional[int] = None,
    baslik: Optional[str] = None,
    metin: Optional[str] = None,
    konu: Optional[str] = None,
    tip: Optional[str] = None,
    status: Optional[str] = None,
    tarih: Optional[str] = None,
    guven: Optional[float] = None,
) -> str:
    """Kayit degistir (7.1 cascade; icerik→re-embed, metadata→UPDATE; yedek). id veya kayit_id (alias)."""
    a = ["degistir", str(_resolve_id(id, kayit_id))]
    _opt(a, "baslik", baslik)
    _opt(a, "metin", metin)
    _opt(a, "konu", konu)
    _opt(a, "tip", tip)
    _opt(a, "status", status)
    _opt(a, "tarih", tarih)
    _opt(a, "guven", guven)
    return await _run(a)


@mcp.tool()
async def bellek_sil(
    id: Optional[int] = None,
    kayit_id: Optional[int] = None,
    hard: bool = False,
) -> str:
    """Kayit sil (7.1; soft default status=deleted+valid_to, --hard cascade; yedek). id veya kayit_id (alias)."""
    a = ["sil", str(_resolve_id(id, kayit_id))]
    if hard:
        a.append("--hard")
    return await _run(a)


@mcp.tool()
async def bellek_kayit_oku(kayit_id: int) -> str:
    """Kayit oku (tam no; SALT OKUNUR): header + tam metin (buyukse _sindir ile bas+kuyruk).

    Panel/baslangic raporlarindaki veya krag_sorgu sonuclarindaki
    kayit numarasi ile kullanilir; detay okuma bu yoldan yapilir (f09).
    """
    a = ["liste", "--id", str(kayit_id), "-d"]
    return await _run(a, timeout=120)


@mcp.tool()
async def bellek_panel(esik: int = 5, odak_gun: int = 30) -> str:
    """9 katmanli bellek paneli (salt okunur; rota + fokus + son olay/karar + kural + kalite)."""
    a = ["panel", "--esik", str(esik), "--odak-gun", str(odak_gun)]
    return await _run(a)


@mcp.tool()
async def bellek_baslangic(hat: Optional[str] = None) -> str:
    """Oturum baslangic cizelgesi (kural envanteri + son durum; salt okunur; f11)."""
    a = ["baslangic"]
    if hat is not None:
        a.append(hat)
    return await _run(a)


@mcp.tool()
async def bellek_controller(leak: bool = False) -> str:
    """Memory Controller (7.3; salt okunur): yasam donusu + intentional forgetting + kalite + version kurali."""
    a = ["controller"]
    if leak:
        a.append("--leak")
    return await _run(a)


@mcp.tool()
async def bellek_dogrula(ids: list[int]) -> str:
    """Dogrulama katmani (6.6): kume (kayit id) icin claim-evidence + celiskii (desteklenen/doğrulanamayan/çelişen)."""
    a = ["dogrula"] + [str(i) for i in ids]
    return await _run(a)


@mcp.tool()
async def bellek_kb_route(sorgu: str) -> str:
    """Cappsraz-KB yonlendirme (7.6; salt okunur): sorgu hukuk mu yoksa bellek mi? KB envanteri + karar."""
    a = ["kb-route", sorgu]
    return await _run(a)


@mcp.tool()
async def bellek_konsolidasyon(uygula: bool = False) -> str:
    """Hafiza konsolidasyonu (7.1 batch): duplicate→historical (dry-run; --uygula ile apply)."""
    a = ["konsolidasyon"]
    if uygula:
        a.append("--uygula")
    return await _run(a)


if __name__ == "__main__":
    mcp.run()
