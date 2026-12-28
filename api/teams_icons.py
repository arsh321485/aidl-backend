"""The line icons and road signs on AIDL's Teams pages (the same drawings as on the cards). Inline SVG, so the pages
load nothing from outside."""

from django.utils.safestring import SafeString, mark_safe

_ICONS = {
    'key': '<circle cx="8" cy="12" r="4"/><path d="M12 12h9M18 12v4M21 12v3"/>',
    'doc': '<path d="M6 2h8l5 5v15H6zM14 2v5h5M9 12h7M9 16h7"/>',
    'search': '<circle cx="10" cy="10" r="6.5"/><path d="M15 15l6 6"/>',
    'mail': '<path d="M2 5h20v14H2zM2 6l10 8L22 6"/>',
    'bell': '<path d="M5 17V11a7 7 0 0 1 14 0v6l2 2H3zM10 22h4"/>',
    'person': '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-5 4-7 8-7s8 2 8 7"/>',
    'pill': '<path d="M4.5 13.5 13.5 4.5a4.2 4.2 0 0 1 6 6l-9 9a4.2 4.2 0 0 1-6-6zM9 9l6 6"/>',
    'steth': '<path d="M6 3H4v6a5 5 0 0 0 10 0V3h-2M9 14v2a5 5 0 0 0 10 0v-3"/><circle cx="19" cy="10.5" r="2.5"/>',
    'list': '<path d="M3 6l2 2 3-4M3 13l2 2 3-4M3 20l2 2 3-4M12 6h9M12 13h9M12 20h9"/>',
    'mic': '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v4M8 22h8"/>',
    'lock': '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3M12 15v2"/>',
    'robot': '<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 8V4M9 13v1.500M15 13v1.500M9 17h6M1.5 12v4M22.5 12v4"/><circle cx="12" cy="3" r="1"/>',
    'hook': '<path d="M16 3v11a5 5 0 0 1-10 0v-2l3 3M16 3a1.5 1.5 0 1 0 .1 0"/>',
    'help': '<circle cx="12" cy="12" r="9.5"/><path d="M9 9.500a3 3 0 1 1 4 2.800c-1 .5-1 1.2-1 2.200M12 17.500v.5"/>',
    'pulse': '<path d="M12 21C5 16 2 12 2 8a5 5 0 0 1 10-1.5A5 5 0 0 1 22 8c0 4-3 8-10 13zM5 11h4l1.5-3 3 6 1.5-3h4"/>',
    'hand': '<path d="M7 13V6a1.5 1.5 0 0 1 3 0v5V4a1.5 1.5 0 0 1 3 0v7V5a1.5 1.5 0 0 1 3 0v7-4a1.5 1.5 0 0 1 3 0v7c0 4-3 6-6 6-4 0-5-2-9-8 1-1.5 2-1 3 0z"/>',
    'chat': '<path d="M3 4h18v12H11l-5 5v-5H3zM8 9h8M8 12h5"/>',
    'chip': '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4M10 10h4v4h-4z"/>',
    'shield': '<path d="M12 2l8 3v6c0 6-4 9-8 11-4-2-8-5-8-11V5zM8.5 12l2.5 2.5 4.5-5"/>',
    'alert': '<path d="M12 3l10 18H2zM12 10v5M12 18v.5"/>',
    'scales': '<path d="M12 3v18M7 21h10M4 7h16M4 7l-3 7h6zM20 7l-3 7h6z"/>',
    'shake': '<path d="M2 8l4-2 6 2 6-2 4 2v7l-3 1-6 5-7-6-4-1zM12 8l-4 4c2 2 4 0 5-1l6 5"/>',
    'pen': '<path d="M4 20l1-5L16 4l4 4L9 19zM13 7l4 4"/>',
    'building': '<path d="M5 22V3h10v19M15 9h5v13M2 22h20M8 7h1M11 7h1M8 11h1M11 11h1M8 15h1M11 15h1"/>',
    'people': '<circle cx="8" cy="8" r="3.5"/><circle cx="17" cy="9" r="2.8"/><path d="M2 20c0-4 3-6 6-6s6 2 6 6M16 14c3 0 6 1.5 6 5"/>',
    'code': '<path d="M8 6l-6 6 6 6M16 6l6 6-6 6M14 3l-4 18"/>',
    'flag': '<path d="M5 22V3M5 4h13l-3 4 3 5H5"/>',
    'laptop': '<path d="M5 4h14v11H5zM2 19h20l-2-4H4z"/>',
    'eye': '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    'check': '<circle cx="12" cy="12" r="9.5"/><path d="M7.5 12.500l3 3 6-7"/>',
    'cross': '<circle cx="12" cy="12" r="9.5"/><path d="M8.5 8.500l7 7M15.5 8.500l-7 7"/>',
    'light': '<rect x="7" y="1.5" width="10" height="18" rx="3"/><circle cx="12" cy="5.5" r="1.6"/><circle cx="12" cy="10.5" r="1.6"/><circle cx="12" cy="15.5" r="1.6"/><path d="M12 19.5v3M4 5h3M4 11h3M17 5h3M17 11h3"/>',
    'book': '<path d="M12 6c-3-2-6-2-10-2v15c4 0 7 0 10 2 3-2 6-2 10-2V4c-4 0-7 0-10 2zM12 6v15"/>',
    'clock': '<circle cx="12" cy="12" r="9.5"/><path d="M12 6v6l4 3"/>',
    'home': '<path d="M3 12l9-8 9 8M6 10v10h12V10M10 20v-6h4v6"/>',
    'globe': '<circle cx="12" cy="12" r="9.5"/><path d="M2.5 12h19M12 2.500c4 4 4 15 0 19M12 2.500c-4 4-4 15 0 19"/>',
    'phone': '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    'card': '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M2 10h20M6 15h4"/>',
    'wheel': '<circle cx="12" cy="12" r="9.5"/><circle cx="12" cy="12" r="2.5"/><path d="M3 10c6-2 12-2 18 0M12 14.500V21"/>',
    'scan': '<path d="M3 7V3h4M17 3h4v4M21 17v4h-4M7 21H3v-4M12 7v10M8 9q4 2 8 0M8 12.5q4 2 8 0M9 16q3 1.5 6 0"/>',
    'gear': '<circle cx="12" cy="12" r="3.5"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4M5 5l3 3M16 16l3 3M19 5l-3 3M8 16l-3 3"/>',
    'box': '<path d="M12 2l9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10"/>',
}
# policy_cards.sign_of: 0 never do this, 1 check first, 2 this applies to you, 3 ask or tell someone, 4 do this
_SIGNS = (
    '<path d="M19 3h22l16 16v22L41 57H19L3 41V19z" fill="#e23a2e" stroke="#14140f" stroke-width="3"/><text x="30" y="35" font-size="13" fill="#fff" font-family="Bungee,Arial Black,sans-serif" text-anchor="middle">STOP</text>',
    '<path d="M30 6 56 52H4z" fill="#fff" stroke="#e23a2e" stroke-width="5" stroke-linejoin="round"/><text x="30" y="46" font-size="25" font-family="Bungee,Arial Black,sans-serif" text-anchor="middle">!</text>',
    '<path d="M4 8h52L30 54z" fill="#fff" stroke="#e23a2e" stroke-width="5" stroke-linejoin="round"/><text x="30" y="27" font-size="12" font-family="Bungee,Arial Black,sans-serif" text-anchor="middle">YOU</text>',
    '<circle cx="30" cy="30" r="26" fill="#6fb3e0" stroke="#14140f" stroke-width="3"/><text x="30" y="42" font-size="32" fill="#14140f" font-family="Bungee,Arial Black,sans-serif" text-anchor="middle">?</text>',
    '<path d="M3 13h54v34H3z" fill="#6fb3e0" stroke="#14140f" stroke-width="3"/><path d="M10 26h24v-7l16 11-16 11v-7H10z" fill="#fff"/>',
)
SIGN_TEXT = ("Never do this", "Check first", "This applies to you", "Ask or tell someone", "Do this")
_COMPANY_TOPICS = {"C01": "chip", "C02": "lock", "C03": "person", "C04": "shield", "C05": "search", "C06": "alert",
                   "C07": "scales", "C08": "shake", "C09": "bell", "C10": "pen", "C11": "robot", "C12": "building",
                   "C13": "people", "C14": "code", "C15": "flag"}


def icon(name: str) -> SafeString:
    """One of our own drawings; an unknown name draws the question mark, so nothing typed ever reaches the page."""
    return mark_safe('<svg class="ico" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" '
                     'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
                     + _ICONS.get(name, _ICONS["help"]) + "</svg>")


def topic_icon(topic: dict) -> SafeString:
    return icon(topic.get("icon") or _COMPANY_TOPICS.get(topic["code"], "chip"))


def sign(number: int) -> SafeString:
    return mark_safe('<svg class="sign" viewBox="0 0 60 60" role="img" aria-label="' + SIGN_TEXT[number] + '">'
                     + _SIGNS[number] + "</svg>")
