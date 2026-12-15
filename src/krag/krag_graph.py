"""K-RAG V2: Graph kanalı (entity_kenarlari BFS + entity IDF ağırlığı).

FAZ 3, madde 1.1. İki graph ayrımı:
- Ana traversi = entity_kenarlari (38,750 kenar, otomatik)
- Zincir kontrolü = bellek_kenarlari (694 kenar, elle)

15 Ara (b): E15 binary hub filtresi → SÜREKLİ entity IDF ağırlığına çevrildi:
w = 1/log(2+derece). Nadir entity (derece 1) = 1.0 tam ağırlık; hub entity
(derece 400+) ≈ 0.14 düşük ağırlık — graph'tan atılmaz ama havuzu domine
etmez. Hub entity'ler (derece > hub_threshold) yalnız en yeni HUB_KOMSU_LIMIT
komşuyla travers edilir (havuz patlaması koruması).
"""

import math
import sqlite3
from collections import defaultdict

import krag_pg  # noqa: E402
import krag_sabitler as ks  # noqa: E402

# KRAG_DB env override (Adım 4, hukuk K kolu) — tek kaynak ks.db_yolu();
# varsayılan = proje bellek.db (mevcut 107 test bu varsayılanla koşar).
DB_PATH = ks.db_yolu()
DEFAULT_HUB_THRESHOLD = 61  # 15 Ara A/B: P90 derece (1637 entity; P50=7 P90=61 P95=88 P99=197). Eski 20 = P68.2 (2159-kayit donemi, M137 bayatlama)
HUB_KOMSU_LIMIT = 50  # hub entity için en yeni N komşu (patlama koruması)


def _conn() -> sqlite3.Connection:
    con = krag_pg.baglanti()
    return con


def get_entity_degrees(con: sqlite3.Connection) -> dict[str, int]:
    """Her entity'nin toplam derecesini hesapla (kaynak + hedef)."""
    cur = con.cursor()
    # Her entity için farklı komşu sayısı (kaynak UNION hedef)
    rows = cur.execute("""
        SELECT ortak_entity, COUNT(DISTINCT node) as derece FROM (
            SELECT ortak_entity, kaynak_bid as node FROM entity_kenarlari
            UNION
            SELECT ortak_entity, hedef_bid as node FROM entity_kenarlari
        ) GROUP BY ortak_entity
    """).fetchall()
    return {r["ortak_entity"]: r["derece"] for r in rows}


def get_seed_entities(con: sqlite3.Connection, seed_id: int) -> list[str]:
    """Seed kaydın entity'lerini getir."""
    cur = con.cursor()
    rows = cur.execute(
        """
        SELECT DISTINCT ortak_entity FROM entity_kenarlari
        WHERE kaynak_bid=? OR hedef_bid=?
    """,
        (seed_id, seed_id),
    ).fetchall()
    return [r["ortak_entity"] for r in rows]


def bfs_1hop(
    con: sqlite3.Connection, seed_id: int, hub_threshold: int = DEFAULT_HUB_THRESHOLD
) -> dict:
    """Seed'den 1-hop komşuluk (entity IDF ağırlıklı).

    Döndürür: {
        'komşular': {id: [entity, ...], ...},
        'agirliklar': {id: w, ...},  # IDF tarzı: w = 1/log(2+derece)
        'kullanılan_entity': [(entity, derece), ...],
        'atlanmış_hub': [(entity, derece), ...],  # bilgilendirme (yine travers)
        'seed_entity_sayisi': int,
    }
    """
    degrees = get_entity_degrees(con)
    seed_ents = get_seed_entities(con, seed_id)

    if not seed_ents:
        return {
            "komşular": {},
            "agirliklar": {},
            "kullanılan_entity": [],
            "atlanmış_hub": [],
            "seed_entity_sayisi": 0,
            "no_match": True,
        }

    komşular: dict[int, list[str]] = defaultdict(list)
    agirliklar: dict[int, float] = {}
    kullanılan, atlanan = [], []

    for ent in seed_ents:
        derece = degrees.get(ent, 0) or 0
        w = 1.0 / math.log(2 + derece)  # IDF tarzı: nadir=1.0, hub→düşük
        if derece > hub_threshold:
            atlanan.append((ent, derece))  # bilgilendirme; düşük ağırlıkla travers
        kullanılan.append((ent, derece))

        # Aynı entity'ye sahip komşuları bul (seed hariç). Hub entity'lerde
        # yalnız en yeni HUB_KOMSU_LIMIT komşu (havuz patlaması koruması).
        cur = con.cursor()
        if derece > hub_threshold:
            sql = (
                "SELECT u.nid FROM ("
                "SELECT kaynak_bid as nid FROM entity_kenarlari "
                "WHERE ortak_entity=? AND kaynak_bid!=? "
                "UNION "
                "SELECT hedef_bid as nid FROM entity_kenarlari "
                "WHERE ortak_entity=? AND hedef_bid!=?"
                ") u JOIN bellek b ON b.id = u.nid "
                "ORDER BY b.tarih DESC, b.id DESC LIMIT ?"
            )
            params: tuple = (ent, seed_id, ent, seed_id, HUB_KOMSU_LIMIT)
        else:
            sql = """
                SELECT kaynak_bid as nid FROM entity_kenarlari
                WHERE ortak_entity=? AND kaynak_bid!=?
                UNION
                SELECT hedef_bid as nid FROM entity_kenarlari
                WHERE ortak_entity=? AND hedef_bid!=?
            """
            params = (ent, seed_id, ent, seed_id)
        for row in cur.execute(sql, params):
            nid = row["nid"]
            if ent not in komşular[nid]:
                komşular[nid].append(ent)
            agirliklar[nid] = max(agirliklar.get(nid, 0.0), w)

    return {
        "komşular": dict(komşular),
        "agirliklar": agirliklar,
        "kullanılan_entity": kullanılan,
        "atlanmış_hub": atlanan,
        "seed_entity_sayisi": len(seed_ents),
        "no_match": False,
    }


def zincir_kontrolu(con: sqlite3.Connection, aday_ids: list[int]) -> dict:
    """bellek_kenarlari ile zincir kontrolü (ETS T2).

    Aday kümede kesintisiz derived_from/supersedes yolu var mı?
    Döndürür: {'zincirler': [(a, b, tip), ...], 'kopuk': bool}
    """
    cur = con.cursor()
    zincirler = []
    for i, a in enumerate(aday_ids):
        for b in aday_ids[i + 1 :]:
            row = cur.execute(
                """
                SELECT from_id, to_id, rel_type FROM bellek_kenarlari
                WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?)
                LIMIT 1
            """,
                (a, b, b, a),
            ).fetchone()
            if row:
                zincirler.append((row["from_id"], row["to_id"], row["rel_type"]))

    return {
        "zincirler": zincirler,
        "kopuk": len(zincirler) == 0,
    }


def ppr_rank(
    con: sqlite3.Connection,
    seed_id: int,
    alpha: float = 0.85,
    max_iter: int = 50,
    tol: float = 1e-6,
    top_n: int = 20,
) -> dict[int, float]:
    """B7 PPR (Personalized PageRank) — seed'den kişiselleştirilmiş graph sıralaması.

    BFS (1-hop/N-hop) yerine TÜM graph'ı dikkate alır; power iteration ile
    seed'e yakınlık + graph yapısı (ortak entity + ledger kenarları) birleşir.
    Teleport = seed (alpha) + uniform (1-alpha). Döndürür: {record_id: ppr_skor}.
    """
    # 1. Graph'ı yükle (adjacency: record → set(record))
    adj: dict[int, set[int]] = defaultdict(set)
    # entity_kenarlari: ortak entity üzerinden record-record kenarları
    rows = con.execute("SELECT kaynak_bid, hedef_bid FROM entity_kenarlari").fetchall()
    for r in rows:
        if r["kaynak_bid"] is None or r["hedef_bid"] is None:
            continue
        k, h = int(r["kaynak_bid"]), int(r["hedef_bid"])
        adj[k].add(h)
        adj[h].add(k)
    # bellek_kenarlari: ledger kenarları (derived_from/supersedes/corrects/contradicts)
    rows = con.execute("SELECT from_id, to_id FROM bellek_kenarlari").fetchall()
    for r in rows:
        if r["from_id"] is None or r["to_id"] is None:
            continue
        k, h = int(r["from_id"]), int(r["to_id"])
        adj[k].add(h)
        adj[h].add(k)

    # 2. Node seti (tüm record'lar)
    nodes = set(adj.keys())
    if seed_id not in nodes:
        nodes.add(seed_id)
    n = len(nodes)
    if n == 0:
        return {}

    # 3. Power iteration (PPR)
    #    r = alpha * (M^T * r) + (1 - alpha) * e_seed
    #    M = transition matrix (M[i][j] = 1/outdeg(j) if j→i else 0)
    #    M^T * r: her node'un skorunu komşularına dağıt
    r = {node: 1.0 / n for node in nodes}  # başlangıç: uniform
    e_seed = {node: (1.0 if node == seed_id else 0.0) for node in nodes}

    for _ in range(max_iter):
        r_new: dict[int, float] = {}
        # M^T * r: her node'un skorunu komşularına eşit dağıt
        for node in nodes:
            out = adj.get(node, set())
            if not out:
                continue
            pay = r[node] / len(out)
            for nb in out:
                r_new[nb] = r_new.get(nb, 0.0) + pay
        # Teleport: alpha * (M^T * r) + (1 - alpha) * e_seed
        for node in nodes:
            r_new[node] = alpha * r_new.get(node, 0.0) + (1 - alpha) * e_seed[node]
        # Yakınsama kontrolü
        diff = sum(abs(r_new[node] - r[node]) for node in nodes)
        r = r_new
        if diff < tol:
            break

    # 4. Top-N (skor sıralı)
    sirali = sorted(r.items(), key=lambda x: -x[1])
    return dict(sirali[:top_n])


def graph_query(
    seed_id: int, hop: int = 1, hub_threshold: int = DEFAULT_HUB_THRESHOLD
) -> dict:
    """CLI/API giriş noktası: graph sorgusu.

    Döndürür: {
        'seed': id,
        'hop': n,
        'sonuc': bfs_1hop çıktısı (hop=1) veya genişletilmiş (hop>1),
        'zincir': zincir_kontrolu çıktısı,
        'hub_esik': threshold,
    }
    """
    con = _conn()
    try:
        if hop == 1:
            sonuc = bfs_1hop(con, seed_id, hub_threshold)
        else:
            # N-hop: 1-hop'tan genişlet (iteratif)
            sonuc = bfs_1hop(con, seed_id, hub_threshold)
            mevcut_komşular = set(sonuc["komşular"].keys())
            for _ in range(hop - 1):
                yeni_komşular: dict[int, list[str]] = defaultdict(list)
                yeni_agirliklar: dict[int, float] = {}
                for nid in list(mevcut_komşular):
                    alt = bfs_1hop(con, nid, hub_threshold)
                    if not alt["no_match"]:
                        for k, ents in alt["komşular"].items():
                            if k != seed_id and k not in mevcut_komşular:
                                yeni_komşular[k] = ents
                                yeni_agirliklar[k] = alt.get("agirliklar", {}).get(
                                    k, 1.0
                                )
                for k, ents in yeni_komşular.items():
                    sonuc["komşular"][k] = ents
                    sonuc.setdefault("agirliklar", {})[k] = yeni_agirliklar[k]
                    mevcut_komşular.add(k)

        # Zincir kontrolü (tüm komşular + seed)
        tum_ids = [seed_id] + list(sonuc["komşular"].keys())
        zincir = zincir_kontrolu(con, tum_ids)

        return {
            "seed": seed_id,
            "hop": hop,
            "sonuc": sonuc,
            "zincir": zincir,
            "hub_esik": hub_threshold,
        }
    finally:
        con.close()


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("Kullanım: python krag_graph.py <seed_id> [--hop N] [--hub N]")
        sys.exit(1)

    seed = int(sys.argv[1])
    hop = 1
    hub = DEFAULT_HUB_THRESHOLD
    args = sys.argv[2:]
    i = 0
    while i < len(args):
        if args[i] == "--hop":
            hop = int(args[i + 1])
            i += 2
        elif args[i] == "--hub":
            hub = int(args[i + 1])
            i += 2
        else:
            i += 1

    result = graph_query(seed, hop, hub)
    print(json.dumps(result, indent=2, ensure_ascii=False))
