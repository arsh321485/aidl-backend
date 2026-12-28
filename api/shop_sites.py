"""The shops' own websites, for the "Use it on …" link under a voucher code (rewards.py).

Many coupon websites (the Gulf ones, Coupons.com, CupoNation, SPOT.ph) don't say where a shop's website is, so
the rewards agent can't save a link with the code. These are used then: the country's own shop when it has one,
else the shop's main website (""). Always the shop itself, never an affiliate link. Checked on 2026-12-28.

`manage.py fetch_reward_codes` lists the shops that still have no link: add them here.
"""

from __future__ import annotations

import re

# Shop name → {country code: website, "": its website for every other country}. A shop with no "" gets a link
# only in the countries listed.
SITES: dict[str, dict[str, str]] = {
    "Acer": {"BR": "https://br-store.acer.com"},
    "Adidas": {"AE": "https://www.adidas.ae", "SA": "https://www.adidas.sa", "": "https://www.adidas.com"},
    "Air India": {"": "https://www.airindia.com"},
    "AliExpress": {"": "https://www.aliexpress.com"},
    "Amazon": {"EG": "https://www.amazon.eg"},
    "Amtrak": {"": "https://www.amtrak.com"},
    "Arzopa": {"": "https://www.arzopa.com"},
    "ASOS": {"": "https://www.asos.com"},
    "ASUS": {"SG": "https://www.asus.com/sg/"},
    "Avis": {"": "https://www.avis.com"},
    "Away Travel": {"": "https://www.awaytravel.com"},
    "Bath & Body Works": {"AE": "https://www.bathandbodyworks.ae", "KW": "https://www.bathandbodyworks.com.kw",
                          "BH": "https://www.bathandbodyworks.com.bh"},
    "Benetton": {"": "https://www.benetton.com", "IT": "https://it.benetton.com"},
    "Blibli": {"": "https://www.blibli.com"},
    "Bloomingdale's": {"AE": "https://www.bloomingdales.ae", "KW": "https://www.bloomingdales.com.kw"},
    "Boohoo": {"": "https://www.boohoo.com"},
    "Boulanger": {"": "https://www.boulanger.com"},
    "Budget Rent a Car": {"": "https://www.budget.com"},
    "Calvin Klein": {"IT": "https://www.calvinklein.it"},
    "Camper": {"": "https://www.camper.com"},
    "Cdiscount": {"": "https://www.cdiscount.com"},
    "Celebrity Cruises": {"": "https://www.celebritycruises.com"},
    "Charles & Keith": {"": "https://www.charleskeith.com"},
    "CheapOair": {"": "https://www.cheapoair.com"},
    "Christy Ng": {"": "https://www.christyng.com"},
    "City Beach": {"": "https://www.citybeach.com"},
    "Clearly": {"NZ": "https://www.clearly.co.nz"},
    "Crocs": {"AE": "https://www.crocs.ae", "SA": "https://www.crocs.sa", "BH": "https://www.crocs.bh"},
    "Dangerfield": {"": "https://www.dangerfield.com.au"},
    "Daniel Wellington": {"": "https://www.danielwellington.com"},
    "Decathlon": {"EG": "https://www.decathlon.eg"},
    "DeFacto": {"": "https://www.defacto.com"},
    "Desigual": {"": "https://www.desigual.com"},
    "Dyson": {"SG": "https://www.dyson.com.sg", "BH": "https://www.dyson.com.bh"},
    "ECHT": {"": "https://www.echt.com.au"},
    "Emirates": {"": "https://www.emirates.com"},
    "escarpe": {"": "https://www.escarpe.it"},
    "ESET": {"PL": "https://sklep.eset.pl"},
    "Etihad Airways": {"": "https://www.etihad.com"},
    "Farfetch": {"": "https://www.farfetch.com"},
    "Foodpanda": {"PH": "https://www.foodpanda.ph"},
    "Foot Locker": {"EG": "https://www.footlocker.com.eg"},
    "Forever New": {"": "https://www.forevernew.com.au"},
    "Gramedia.com": {"": "https://www.gramedia.com"},
    "Great Wolf Lodge": {"": "https://www.greatwolf.com"},
    "Groupon": {"FR": "https://www.groupon.fr"},
    "Grupo Xcaret": {"": "https://www.xcaret.com"},
    "Havaianas": {"ID": "https://www.havaianas.co.id"},
    "Homary": {"DE": "https://de.homary.com"},
    "iHerb": {"": "https://www.iherb.com"},
    "IKEA": {"ES": "https://www.ikea.com/es/es/"},
    "iPlace": {"": "https://www.iplace.com.br"},
    "JetBlue": {"": "https://www.jetblue.com"},
    "Kappa": {"": "https://www.kappa.com"},
    "KKday": {"": "https://www.kkday.com"},
    "Klook": {"": "https://www.klook.com"},
    "lastminute.com": {"": "https://www.lastminute.com"},
    "Lenovo": {"BR": "https://www.lenovo.com/br/pt/", "FR": "https://www.lenovo.com/fr/fr/",
               "IT": "https://www.lenovo.com/it/it/"},
    "Level Shoes": {"": "https://www.levelshoes.com"},
    "Love Bonito": {"": "https://www.lovebonito.com"},
    "MadeiraMadeira": {"": "https://www.madeiramadeira.com.br"},
    "MAPCLUB": {"": "https://www.mapclub.com"},
    "Marks & Spencer": {"KW": "https://www.marksandspencer.com.kw", "BH": "https://www.marksandspencer.bh"},
    "Matahari.com": {"": "https://www.matahari.com"},
    "Max Fashion": {"": "https://www.maxfashion.com"},
    "Mercado Libre": {"MX": "https://www.mercadolibre.com.mx"},
    "Motivi": {"": "https://www.motivi.com"},
    "Motorola": {"BR": "https://www.motorola.com.br"},
    "Nencini Sport": {"": "https://www.nencinisport.it"},
    "Nice One": {"": "https://niceonesa.com"},
    "Nike": {"BR": "https://www.nike.com.br", "MY": "https://www.nike.com/my/", "PH": "https://www.nike.com/ph/"},
    "Noon": {"": "https://www.noon.com"},
    "OneTravel": {"": "https://www.onetravel.com"},
    "Ounass": {"AE": "https://www.ounass.ae", "SA": "https://saudi.ounass.com", "KW": "https://kuwait.ounass.com",
               "BH": "https://bahrain.ounass.com", "QA": "https://www.ounass.qa", "": "https://www.ounass.com"},
    "Pedro": {"": "https://www.pedroshoes.com"},
    "Petal & Pup": {"": "https://petalandpup.com"},
    "Pichau": {"": "https://www.pichau.com.br"},
    "Pizza Hut": {"PH": "https://www.pizzahut.com.ph"},
    "Pomelo": {"": "https://www.pomelofashion.com"},
    "PUMA": {"ID": "https://id.puma.com", "MY": "https://my.puma.com", "PH": "https://ph.puma.com"},
    "Qatar Airways": {"": "https://www.qatarairways.com"},
    "R&B": {"": "https://www.randbfashion.com"},
    "Riva Fashion": {"": "https://www.rivafashion.com"},
    "Samsung": {"BR": "https://www.samsung.com/br/", "PH": "https://www.samsung.com/ph/"},
    "SHEIN": {"": "https://www.shein.com"},
    "Shopee": {"SG": "https://shopee.sg"},
    "Showpo": {"": "https://www.showpo.com"},
    "Sinsay": {"IT": "https://www.sinsay.com/it/it/"},
    "Sun & Sand Sports": {"": "https://www.sssports.com"},
    "Swarovski": {"": "https://www.swarovski.com"},
    "Temu": {"": "https://www.temu.com"},
    "Terabyte": {"": "https://www.terabyteshop.com.br"},
    "Tommy Hilfiger": {"IT": "https://it.tommy.com"},
    "Traveloka": {"": "https://www.traveloka.com"},
    "Trendyol": {"": "https://www.trendyol.com"},
    "Ubaldi.com": {"": "https://www.ubaldi.com"},
    "Udemy": {"": "https://www.udemy.com"},
    "Under Armour": {"ID": "https://www.underarmour.co.id", "MY": "https://www.underarmour.com.my",
                     "PH": "https://www.underarmour.com.ph"},
    "UNIQLO": {"SG": "https://www.uniqlo.com/sg/en/"},
    "VistaPrint": {"NZ": "https://www.vistaprint.co.nz"},
    "Vodien": {"": "https://www.vodien.com"},
    "Vogacloset": {"": "https://www.vogacloset.com"},
    "Waffarha": {"": "https://waffarha.com"},
    "White & Co.": {"": "https://www.whiteandco.com.au"},
    "White Fox": {"": "https://whitefoxboutique.com"},
    "Wolt": {"": "https://wolt.com"},
    "Zalora": {"PH": "https://www.zalora.com.ph", "SG": "https://www.zalora.sg"},
}


def _key(name: str) -> str:
    """"Marks & Spencer" and "Marks and Spencer", "Zalora" and "ZALORA" are the same shop."""
    return re.sub(r"[^\w]+", "", (name or "").lower().replace("&", "and"))


_BY_KEY = {_key(name): sites for name, sites in SITES.items()}


def site(brand: str, country: str = "") -> str:
    """The shop's website for that country; "" when we don't know it."""
    sites = _BY_KEY.get(_key(brand), {})
    return sites.get(country) or sites.get("", "")
