import json

from app import config, net
from app.bots import brief

INSIDER = {"kind": "insider_buy", "score": 87, "url": "https://www.sec.gov/Archives/x.htm", "title": "t",
           "parts": {"size": 20, "role": 15, "liked": 5}, "ai": {"why": "CEO buying <b>big</b> after a drop"},
           "facts": {"ticker": "NWIC", "issuer": "Newco & Sons", "owner": "Jane Doe", "officer_title": "CEO",
                     "role": "officer", "usd": 2_500_000, "shares": 10000, "shares_after": 90000,
                     "pct_increase": 12.5, "avg_price": 250, "tx_date": "2026-12-10", "filed": "2026-12-11"}}
CONGRESS = {"kind": "congress_buy", "score": 81, "url": "https://efdsearch.senate.gov/x", "title": "t", "parts": {},
            "ai": None, "facts": {"chamber": "senate", "member": "John Smith", "state": "TX", "ticker": "NVDA",
                                  "owners": ["Spouse"], "amount_label": "$15,001 - $50,000", "tx_date": "2026-11-01",
                                  "filed": "2026-12-01", "lag_days": 30}}
WHALE = {"kind": "whale_cluster", "score": 92, "url": "https://polymarket.com/event/x", "title": "t",
         "parts": json.dumps({"wallets": 20}), "ai": "{}",
         "facts": json.dumps({"wallets": 4, "span_min": 12, "wallet_names": ["a", "b"], "usd": 48000,
                              "outcome": "Yes", "title": "Will it rain?", "avg_price": 0.41})}


def test_card_layout_and_escaping():
    text, url, label = brief.telegram_card(INSIDER)
    lines = text.split("\n")
    assert lines[0] == "🟢 <b>INSIDER BUY</b> · <b>NWIC</b>"
    assert lines[1] == "🟩" * 9 + "⬜ <b>87</b>/100" and lines[2] == ""
    assert "👤 <b>Jane Doe</b>, CEO" in text and "Newco &amp; Sons" in text
    assert "<b>$2.50M</b> · 10,000 shares · +12.5% to holding" in text
    assert "💡 <i>CEO buying &lt;bbig&lt;/b after a drop</i>" in text
    assert lines[-1] == "⭐ <b>Liked before</b> · +5 points"
    assert url == INSIDER["url"] and label == "📄 Open the Form 4"


def test_card_for_congress_and_whales():
    text, _, label = brief.telegram_card(CONGRESS)
    assert text.startswith("🏛️ <b>CONGRESS BUY</b> · <b>NVDA</b>") and "Sen. John Smith (TX)" in text
    assert "30 days later" in text and label == "📄 Open the disclosure"
    text, _, label = brief.telegram_card(WHALE)
    assert "❓ <b>Will it rain?</b>" in text and "<b>$48K</b> on “Yes” · 41¢ avg" in text
    assert "Scored on number of top wallets" in text and label == "📈 Open the market"


async def test_alert_sends_card_with_link_button(monkeypatch):
    sent = []

    class R:
        def json(self):
            return {"ok": True, "result": {}}

    async def fake(method, url, **kw):
        sent.append(kw["json"])
        return R()

    monkeypatch.setattr(net, "request", fake)
    config.set_many({"telegram_bot_token": "123456789:AAE" + "z" * 32, "telegram_chat_id": "222"})
    assert await brief.alert(INSIDER)
    p = sent[0]
    assert p["parse_mode"] == "HTML" and p["text"].startswith("🟢 <b>INSIDER BUY</b>")
    assert p["reply_markup"] == {"inline_keyboard": [[{"text": "📄 Open the Form 4", "url": INSIDER["url"]}]]}
