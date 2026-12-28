"""Coupon and deal websites by country, for the rewards page (rewards.py).

From the AIDL team's sheet "Free voucher and coupon code websites by country" (2026-12-16). Left out:
sites that sell paid vouchers, cashback sites (they need a sign-up), app-only entries with no
website, and sites not meant for our users (tourist-only, salons, grocery). Rows for several
countries are split, so each country gets them. Country codes are ISO 3166 ("IN", "IT");
"*" = every country.

The rewards page shows a person's own country's sites under their voucher codes, then the
"*" ones; a country with no codes yet still gets these.
"""

from __future__ import annotations

# The countries people can pick on the rewards page (their codes are what RewardOffer.countries holds).
COUNTRIES = {
    "AE": "United Arab Emirates", "AT": "Austria", "AU": "Australia", "BD": "Bangladesh", "BH": "Bahrain",
    "BR": "Brazil", "CA": "Canada", "CN": "China", "DE": "Germany", "EG": "Egypt", "ES": "Spain",
    "FR": "France", "GB": "United Kingdom", "GR": "Greece", "HK": "Hong Kong", "ID": "Indonesia", "IE": "Ireland",
    "IN": "India", "IQ": "Iraq", "IT": "Italy", "JO": "Jordan", "JP": "Japan", "KR": "South Korea",
    "KW": "Kuwait", "LB": "Lebanon", "LK": "Sri Lanka", "MA": "Morocco", "MX": "Mexico", "MY": "Malaysia",
    "NL": "Netherlands", "NP": "Nepal", "NZ": "New Zealand", "OM": "Oman", "PH": "Philippines",
    "PK": "Pakistan", "PL": "Poland", "QA": "Qatar", "SA": "Saudi Arabia", "SE": "Sweden",
    "SG": "Singapore", "TH": "Thailand", "TW": "Taiwan", "US": "United States", "VN": "Vietnam",
    "ZA": "South Africa",
}

# (name, link, countries, type, note)
SITES: list[tuple[str, str, tuple[str, ...], str, str]] = [
    ('PayPal Honey', 'https://joinhoney.com', ('*',), 'Auto-apply extension', 'Free browser extension; tests known codes at checkout on supported stores in many countries.'),
    ('DontPayFull', 'https://dontpayfull.com', ('*',), 'Coupon codes', 'Country pages for 25+ markets incl. US, UK, Canada, Australia, Ireland, New Zealand.'),
    ('Wethrift', 'https://wethrift.com', ('*',), 'Coupon codes', 'Team-curated codes with per-country pages (e.g. New Zealand, South Africa stores).'),
    ('Picodi', 'https://picodi.com', ('*',), 'Coupon codes', "Separate country editions (e.g. /za, /it) with 'verified' labels; some cashback."),
    ('Pepper network', 'https://pepper.com', ('*',), 'Deal community', 'Group behind hotukdeals, mydealz, Dealabs, Chollometro, Promodescuentos and more (see country rows).'),
    ('iPrice', 'https://ipricegroup.com', ('HK', 'ID', 'MY', 'PH', 'SG', 'TH', 'VN'), 'Coupon codes', 'Price comparison + coupons for MY, ID, SG, TH, VN, PH, HK.'),
    ('RetailMeNot', 'https://retailmenot.com', ('US',), 'Coupon codes', 'One of the largest US code databases; free browser extension.'),
    ('Slickdeals', 'https://slickdeals.net', ('US',), 'Deal community', 'Members post and vote on deals and codes.'),
    ('Coupons.com', 'https://coupons.com', ('US',), 'Coupon codes', 'Strong on grocery digital coupons plus online promo codes.'),
    ('CouponFollow', 'https://couponfollow.com', ('US',), 'Coupon codes', "Sidekick' Chrome extension and mobile app."),
    ('Capital One Shopping', 'https://capitaloneshopping.com', ('US',), 'Auto-apply extension', 'Free for anyone; no Capital One account needed.'),
    ('Offers.com', 'https://offers.com', ('US',), 'Coupon codes', 'Large code directory.'),
    ('CouponBirds', 'https://couponbirds.com', ('US',), 'Coupon codes', 'Community-ranked codes; mobile app.'),
    ('Pepper Deals', 'https://pepperdeals.com', ('US',), 'Deal community', "Pepper's US site, launched April 2025."),
    ('Hip2Save', 'https://hip2save.com', ('US',), 'Deal community', 'Deal alerts and promo codes for big retailers.'),
    ('RedFlagDeals', 'https://redflagdeals.com', ('CA',), 'Deal community', "Canada's main community deal forum."),
    ('Hot Canada Deals', 'https://hotcanadadeals.ca', ('CA',), 'Coupon codes', 'Codes, printable coupons and free samples.'),
    ('Flipp', 'https://flipp.com', ('CA',), 'Local deals & vouchers', 'Digital grocery/retail flyers in one app.'),
    ('Promodescuentos', 'https://promodescuentos.com', ('MX',), 'Deal community', "Mexico's largest deal community (Pepper network); free app."),
    ('Pelando', 'https://pelando.com.br', ('BR',), 'Deal community', 'Community-shared deals and coupons; now merged with Promobit.'),
    ('Cuponeria', 'https://cuponeria.com.br', ('BR',), 'Coupon codes', 'Online codes plus in-store coupons via app.'),
    ('Cupom Online', 'https://cupomonline.com.br', ('BR',), 'Coupon codes', 'Large Brazilian code directory.'),
    ('VoucherCodes', 'https://vouchercodes.co.uk', ('GB',), 'Coupon codes', 'Hand-tested codes; offers a voucher if a listed code fails.'),
    ('hotukdeals', 'https://hotukdeals.com', ('GB',), 'Deal community', "UK's largest deal-sharing community; also exclusive codes."),
    ('MyVoucherCodes', 'https://myvouchercodes.co.uk', ('GB',), 'Coupon codes', 'Long-running UK code site.'),
    ('Groupon UK discount codes', 'https://www.groupon.co.uk/discount-codes', ('GB',), 'Coupon codes', 'Free code pages, separate from paid Groupon deals.'),
    ('NetVoucherCodes', 'https://netvouchercodes.co.uk', ('GB',), 'Coupon codes', 'UK code directory.'),
    ('Voucherbox', 'https://voucherbox.co.uk', ('GB',), 'Coupon codes', 'UK code directory.'),
    ('MoneySavingExpert deals', 'https://www.moneysavingexpert.com/deals/discount-voucher-codes', ('GB',), 'Coupon codes', 'Editorial picks of current codes and freebies.'),
    ('Latest Deals', 'https://latestdeals.co.uk', ('GB',), 'Deal community', 'Community deals and codes.'),
    ('Irish Times Discounts', 'https://www.irishtimes.com/discounts', ('IE',), 'Coupon codes', 'Hand-selected Irish retailer codes.'),
    ('DontPayFull Ireland', 'https://www.dontpayfull.com/browse/ireland', ('IE',), 'Coupon codes', 'Irish store codes, staff/community verified.'),
    ('mydealz', 'https://mydealz.de', ('DE',), 'Deal community', "Germany's largest deal community (Pepper network); codes section."),
    ('Sparwelt', 'https://sparwelt.de', ('DE',), 'Coupon codes', 'Major German Gutschein portal since 2008; also cashback.'),
    ('Gutscheinsammler', 'https://gutscheinsammler.de', ('DE',), 'Coupon codes', 'German code directory.'),
    ('Gutscheine.de', 'https://gutscheine.de', ('DE',), 'Coupon codes', 'German code directory.'),
    ('Preisjäger', 'https://preisjaeger.at', ('AT',), 'Deal community', 'Austrian deal community (Pepper network).'),
    ('Dealabs', 'https://dealabs.com', ('FR',), 'Deal community', "France's main deal community; expert-checked codes section."),
    ('Ma-Reduc', 'https://ma-reduc.com', ('FR',), 'Coupon codes', 'Thousands of codes by brand.'),
    ('Radins.com', 'https://radins.com', ('FR',), 'Coupon codes', 'Codes, deals and freebies.'),
    ('Chollometro', 'https://chollometro.com', ('ES',), 'Deal community', 'Spanish deal community (Pepper network).'),
    ('Pepper.it', 'https://pepper.it', ('IT',), 'Deal community', 'Italian deal community (Pepper network).'),
    ('Codicisconto', 'https://codicisconto.com', ('IT',), 'Coupon codes', 'Large Italian code directory.'),
    ('Discoup', 'https://discoup.com', ('IT',), 'Coupon codes', 'Verified and exclusive codes.'),
    ('Focus Codici Sconto', 'https://www.focus.it/codice-sconto', ('IT',), 'Coupon codes', 'Publisher-run code pages (Mondadori).'),
    ('Topnegozi', 'https://topnegozi.it', ('IT',), 'Coupon codes', 'Manually tested codes, sale calendars.'),
    ('Kouponakis', 'https://kouponakis.gr', ('GR',), 'Coupon codes', 'Greek store codes with end dates.'),
    ('Pepper NL', 'https://nl.pepper.com', ('NL',), 'Deal community', 'Dutch deal community and codes.'),
    ('KuponCode', 'https://kuponcode.pl', ('PL',), 'Coupon codes', 'Polish store codes with the date each was checked.'),
    ('Pepper.pl', 'https://pepper.pl', ('PL',), 'Deal community', 'Polish deal community and codes.'),
    ('Pepperdeals.se', 'https://pepperdeals.se', ('SE',), 'Deal community', 'Swedish Pepper site (launched 2023).'),
    ('Almowafir', 'https://almowafir.com', ('AE', 'EG', 'KW', 'SA'), 'Coupon codes', 'Arabic/English codes with bot-tested validity; Chrome auto-apply extension.'),
    ('ClicFlyer', 'https://clicflyer.com', ('AE', 'BH', 'EG', 'KW', 'OM', 'QA', 'SA'), 'Coupon codes', 'Retail flyers plus coupon codes, with separate country pages (e.g. Egypt, Kuwait, Oman); also covers South Africa.'),
    ('AllCouponat (كل الكوبونات)', 'https://allcouponat.com', ('AE', 'BH', 'EG', 'JO', 'KW', 'OM', 'QA', 'SA'), 'Coupon codes', 'Arabic/English codes for 1,000+ stores; copy a code without signing up.'),
    ('Picodi UAE', 'https://www.picodi.com/ae', ('AE',), 'Coupon codes', 'UAE edition of Picodi; verified codes for local and international stores.'),
    ('Picodi Saudi Arabia', 'https://www.picodi.com/sa', ('SA',), 'Coupon codes', 'Saudi edition of Picodi.'),
    ('Coupon.sa', 'https://coupon.sa', ('SA',), 'Coupon codes', 'Saudi-focused code site.'),
    ('Coupon.com.eg', 'https://coupon.com.eg', ('EG',), 'Coupon codes', 'Egypt-focused coupon and promo-code site.'),
    ('Jumia Maroc coupons', 'https://www.jumia.ma/mlp-nouveaux-clients/', ('MA',), 'Coupon codes', "The retailer's own coupon page, incl. a first-order code for new customers. Few independent code sites serve Morocco."),
    ('Picodi South Africa', 'https://www.picodi.com/za', ('ZA',), 'Coupon codes', 'Local stores such as Mr Price, Checkers and Game.'),
    ('ClicFlyer South Africa', 'https://clicflyer.com/coupons/en/south-africa', ('ZA',), 'Coupon codes', 'South African store codes.'),
    ('GrabOn', 'https://grabon.in', ('IN',), 'Coupon codes', '46,000+ active coupons across 3,500+ merchants; app.'),
    ('FreeKaaMaal', 'https://freekaamaal.com', ('IN',), 'Deal community', 'User-posted deals and codes.'),
    ('DesiDime', 'https://desidime.com', ('IN',), 'Deal community', 'Indian deal community forum.'),
    ('CouponzGuru', 'https://couponzguru.com', ('IN',), 'Coupon codes', 'Large Indian code directory.'),
    ('DealsMagnet', 'https://dealsmagnet.com', ('IN',), 'Deal community', 'Deals and coupons app.'),
    ('Picodi Pakistan', 'https://www.picodi.com/pk', ('BD', 'LK', 'NP', 'PK'), 'Coupon codes', 'Codes for Daraz in all four countries, plus iShopping, Amazon and others.'),
    ('OzBargain', 'https://ozbargain.com.au', ('AU',), 'Deal community', "Australia's main community deal site; free."),
    ('TopBargains', 'https://topbargains.com.au', ('AU',), 'Deal community', 'Australian bargain site.'),
    ('Marie Claire discount codes', 'https://www.marieclaire.com.au/discount-codes', ('AU',), 'Coupon codes', 'Publisher-run verified codes.'),
    ('CouponCodes.nz', 'https://couponcodes.nz', ('NZ',), 'Coupon codes', 'NZ stores (PB Tech, Mighty Ape, The Warehouse, etc.).'),
    ('Cheapcheaplah', 'https://cheapcheaplah.com', ('SG',), 'Coupon codes', 'Singapore deals blog, popular for grocery coupons and promos.'),
    ('Picodi Malaysia', 'https://www.picodi.com/my', ('MY',), 'Coupon codes', 'Verified codes for Lazada, Shopee and local brands.'),
    ('Rappler Coupons', 'https://coupons.rappler.com', ('PH',), 'Coupon codes', "News publisher's code site: Shopee, Lazada, Zalora, GrabFood, Agoda; sale-day (9.9, 10.10) pages."),
    ('SPOT.ph Coupons', 'https://coupons.spot.ph', ('PH',), 'Coupon codes', 'Publisher-run code pages (e.g. Klook travel offers).'),
    ('Picodi Philippines', 'https://www.picodi.com/ph', ('PH',), 'Coupon codes', 'Philippine edition of Picodi.'),
    ('CupoNation Indonesia', 'https://cuponation.co.id', ('ID',), 'Coupon codes', 'Coupon portal from Global Savings Group (now Atolls).'),
    ('Funliday Coupons', 'https://www.funliday.com/hk/coupons', ('HK', 'TW'), 'Coupon codes', 'Travel booking codes (e.g. Trip.com) with step-by-step use in Chinese.'),
    ('Ppomppu (뽐뿌)', 'https://www.ppomppu.co.kr', ('KR',), 'Deal community', "Korea's long-running (2005) hot-deal community; users share coupons and sales."),
    ('SMZDM (什么值得买)', 'https://smzdm.com', ('CN',), 'Deal community', "China's biggest deal and coupon community."),
    ('Hot Pepper Gourmet', 'https://hotpepper.jp', ('JP',), 'Local deals & vouchers', 'Free restaurant coupons applied when booking.'),
    ('Jalan', 'https://jalan.net', ('JP',), 'Local deals & vouchers', 'Travel/hotel discount coupons.'),
]


def for_country(code: str) -> list[dict]:
    """The country's own sites first, then the ones for every country."""
    def row(s):
        return {"name": s[0], "link": s[1], "type": s[3], "note": s[4]}

    own = [row(s) for s in SITES if code and code in s[2]]
    return own + [row(s) for s in SITES if "*" in s[2]]
