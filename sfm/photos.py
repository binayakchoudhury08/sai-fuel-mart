"""Default photos (free Unsplash licence, served by Unsplash's CDN). Every place that shows one also has a
navy gradient underneath, so the page still looks right offline; owners can put their own pump photo in
Settings → Photos, which always wins."""

_U = "https://images.unsplash.com/photo-{}?auto=format&fit=crop&q=70&w={}"
STOCK = {
    "nozzles": "1654334036171-e01e52b2ce8e",   # petrol pump nozzles — engin akyurt
    "refuel":  "1646836724019-0e0f16757c93",   # filling a car — Marek Studzinski
    "night":   "1589025113536-2cdce31947ac",   # fuel station at night — Unsplash
    "truck":   "1621295971452-575871f09160",   # truck at the pump — Frames For Your Heart
    "tanker":  "1649372708980-1efce0ffb7bb",   # tanker truck — Unsplash
    "neon":    "1650237088798-847b38ef25e5",   # forecourt at night — Shihab Chowdhury
}


def photo(key, w=1600):
    return _U.format(STOCK.get(key, STOCK["nozzles"]), w)
