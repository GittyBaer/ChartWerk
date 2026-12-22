"""Deutsche Börse: MiFIR-Delayed-Dateien für Xetra, Börse Frankfurt, Tradegate und Eurex.

Eine Datei pro Minute, gz-komprimiertes JSON (eine Meldung pro Zeile), 15 Minuten verzögert.
Xetra enthält das Orderbuch mit bis zu 5 Stufen pro Seite; Meldungen mit retail (früher retailFlag)
gehören zum getrennten Retail-Buch.

Seit November 2026 gilt ein neues Format: messageId ist eine laufende Kennung statt "pretrade"/"posttrade",
Kurse und Mengen stehen je Stufe unter side.BUYI / side.SELL, und jede Meldung zeigt das ganze Buch
(fehlende Seite = leer). Eurex liefert Abschlüsse weiter mit messageId "posttrade". Das alte Format
(Teil-Updates, oft nur eine Seite) bleibt lesbar, weil abgelegte Rohdateien es enthalten.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Iterator
from zoneinfo import ZoneInfo

from ..modell import KAUF, VERKAUF, BuchSeite, Ereignis, Quote, Trade, ns_aus_iso
from ..netz import holen, holen_json
from .basis import Quelle

BASIS = "https://mfs.deutsche-boerse.com/api/"
BERLIN = ZoneInfo("Europe/Berlin")
# Handelsphasen (RTS 1), in denen Xetra eine Auktion sammelt: Das Buch ist dann gekreuzt und nicht handelbar.
AUKTIONSPHASEN = {"SOAU", "SCAU", "SIAU", "UAUC", "ODAU", "UDUC"}


def _stufen(liste: list[dict], seite: str) -> list[tuple[float, float, int | None]]:
    """Stufen einer Seite im neuen Format, beste zuerst. Das Retail-Buch kommt unsortiert und nennt Preise mehrfach
    (je Quote): gleiche Preise werden zusammengezählt. Preis 0 = Marktorder in der Auktion, keine Preisstufe."""
    je_preis: dict[float, tuple[float, int | None]] = {}
    for s in liste:
        preis, menge, orders = s.get("price"), s.get("quantity"), s.get("aggregatedNumberOfOrdersAndQuotes")
        if not preis or preis < 0 or not menge:
            continue
        m, o = je_preis.get(preis, (0, None))
        je_preis[preis] = (m + menge, o if orders is None else (o or 0) + orders)
    return [(p, *je_preis[p]) for p in sorted(je_preis, reverse=seite == KAUF)]


def _modus(ts: int, retail: bool) -> str:
    """Ersatz für mmtTradingMode, das im neuen Format fehlt: "4" Retail-Handel außerhalb der Hauptsitzung,
    "K" reguläres Buch ab 17:30 Uhr (Schlussauktion), sonst "2". Eröffnungs- und Mittagsauktion sowie
    Volatilitätsunterbrechungen sind am einzelnen Abschluss nicht mehr erkennbar und zählen als "2"."""
    d = datetime.fromtimestamp(ts // 1_000_000_000, timezone.utc).astimezone(BERLIN)
    if (d.hour, d.minute) >= (17, 30):
        return "4" if retail else "K"
    return "4" if retail and d.hour < 9 else "2"


class DeutscheBoerse(Quelle):
    def __init__(self, name, kuerzel, mic, titel, inhalt, tiefe, arten=("pretrade", "posttrade")):
        super().__init__(
            name=name, titel=titel, region="DE", inhalt=inhalt, tiefe=tiefe,
            abrufbar="etwa 2 Tage", arten=arten,
            lizenz="kostenlos, solange die Daten nicht kommerzialisiert werden; KI-Nutzung braucht laut DBAG eine Non-Display-Lizenz",
            info_url="https://www.mds.deutsche-boerse.com/mds-en/real-time-data/Delayed-data",
        )
        self.kuerzel, self.mic = kuerzel, mic

    def dateien(self, art: str) -> list[str]:
        return holen_json(f"{BASIS}{self.kuerzel}-{art}")["CurrentFiles"]

    def lesen(self, datei: str, art: str) -> Iterator[Ereignis]:
        for zeile in holen(BASIS + "download/" + datei).splitlines():
            if zeile.startswith(b"{"):
                yield from self.umwandeln(json.loads(zeile))

    def umwandeln(self, d: dict) -> Iterator[Ereignis]:
        isin = d["instrumentIdentificationCode"]
        venue = d.get("venueOfExecution") or self.mic
        ts_pub = ns_aus_iso(d["publicationDateAndTime"]) if "publicationDateAndTime" in d else None
        if "tradingDateAndTime" in d:
            ts = ns_aus_iso(d["tradingDateAndTime"])
            extra = {k: v for k, v in d.items() if k.startswith("mmt") or k in ("tradingSystem", "notionalAmount", "flags", "retail")}
            if self is XETRA and "mmtTradingMode" not in d:
                extra["mmtTradingMode"] = _modus(ts, bool(d.get("retail")))
            yield Trade(
                self.name, venue, isin, ts,
                float(d.get("price", 0)), float(d.get("quantity", 0)), d.get("priceCurrency", ""),
                ts_pub, d.get("transactionIdentificationCode", ""), extra,
            )
            return
        if "side" in d:
            yield from self._buch(d, isin, ts_pub)
            return
        ts = ns_aus_iso(d["updateDateAndTime"])
        buch = "retail" if d.get("retailFlag") else "regulaer"
        tiefe = False
        for seite, preise, orders in ((KAUF, "mdBidMktDepthGroup1", "aggregatedNumberOfOrdersAndQuotesBid"),
                                      (VERKAUF, "mdAskMktDepthGroup1", "aggregatedNumberOfOrdersAndQuotesAsk")):
            if preise in d:
                tiefe = True
                anz = [o.get("noOfOrders") for o in d.get(orders, [])]
                stufen = [(s["price"], s["quantity"], anz[i] if i < len(anz) else None)
                          for i, s in enumerate(d[preise])]
                yield BuchSeite(self.name, venue, isin, ts, seite, stufen, buch, ts_pub)
        if tiefe:
            return
        # Level 1: Xetra/Frankfurt nennen es bestBid, Tradegate bid
        bid, ask = d.get("bestBid", d.get("bid")), d.get("bestAsk", d.get("ask"))
        if bid is not None or ask is not None:
            yield Quote(self.name, venue, isin, ts, bid, d.get("bestBidQty", d.get("bidQty")),
                        ask, d.get("bestAskQty", d.get("askQty")), d.get("priceCurrency", ""), ts_pub,
                        {"buch": buch, "phase": d.get("tradingSystemPhase")})

    def _buch(self, d: dict, isin: str, ts: int) -> Iterator[Ereignis]:
        """Buchmeldung im neuen Format. Zeit ist die Veröffentlichung: updateDateAndTime steht je Stufe und verrät
        nicht, wann eine Stufe entfallen ist. Der Platz ist der MIC der Quelle, nicht das Segment (XETA, XETB …)."""
        kauf, verkauf = (_stufen(d["side"].get(k) or [], s) for k, s in (("BUYI", KAUF), ("SELL", VERKAUF)))
        phase, buch = d.get("tradingSystemPhase"), "retail" if d.get("retail") else "regulaer"
        if self is not XETRA:                              # Tradegate, Frankfurt: nur der beste Kurs
            if kauf or verkauf:
                (bid, bid_menge, _), (ask, ask_menge, _) = (s[0] if s else (None, None, None) for s in (kauf, verkauf))
                yield Quote(self.name, self.mic, isin, ts, bid, bid_menge, ask, ask_menge, d.get("priceCurrency", ""), ts,
                            {"buch": buch, "phase": phase})
            return
        if buch == "regulaer" and phase in AUKTIONSPHASEN:
            kauf = verkauf = []
        yield BuchSeite(self.name, self.mic, isin, ts, KAUF, kauf, buch, ts)
        yield BuchSeite(self.name, self.mic, isin, ts, VERKAUF, verkauf, buch, ts)


XETRA = DeutscheBoerse("xetra", "DETR", "XETR", "Xetra (Deutsche Börse)",
                       "Orderbuch und Abschlüsse, rund 5.000 Werte", "5 Stufen mit Orderanzahl")
FRANKFURT = DeutscheBoerse("frankfurt", "DFRA", "XFRA", "Börse Frankfurt",
                           "Kurse und Abschlüsse, rund 28.000 Werte", "bester Kurs")
TRADEGATE = DeutscheBoerse("tradegate", "DGAT", "XGAT", "Tradegate",
                           "Kurse und Abschlüsse, rund 16.000 Werte", "bester Kurs")
EUREX = DeutscheBoerse("eurex", "DEUR", "XEUR", "Eurex (Derivate)",
                       "Abschlüsse in Optionen und Futures", "–", arten=("posttrade",))
