"""Message rendering. Payloads contain run metadata only (no row data); every value is escaped for its target format."""
from __future__ import annotations

import html

COLORS = {"error": "attention", "warning": "warning", "success": "good", "info": "accent"}
HEX = {"error": "#b42318", "warning": "#a15c00", "success": "#1a7f4b", "info": "#1f5fbf"}
ICON = {"error": "✖", "warning": "▲", "success": "✔", "info": "●"}


def subject(p: dict) -> str:
    return " ".join(f"[UDI] {p['title']}".split())[:200]  # single line: no header injection


def to_text(p: dict) -> str:
    lines = [f"{ICON.get(p.get('severity'), '')} {p['title']}", ""]
    lines += [f"{k}: {v}" for k, v in p.get("facts", [])]
    if p.get("details"):
        lines += ["", *[f"- {d}" for d in p["details"]]]
    if p.get("link"):
        lines += ["", f"Open in UDI: {p['link']}"]
    lines += ["", f"Event: {p['event']} at {p.get('at', '')}"]
    return "\n".join(lines)


def to_html(p: dict) -> str:
    e = html.escape
    color = HEX.get(p.get("severity"), HEX["info"])
    rows = "".join(f"<tr><td style='padding:2px 12px 2px 0;color:#66707d'>{e(str(k))}</td><td>{e(str(v))}</td></tr>" for k, v in p.get("facts", []))
    det = "".join(f"<li>{e(d)}</li>" for d in p.get("details", []))
    link = f"<p><a href='{e(p['link'], quote=True)}'>Open in UDI</a></p>" if p.get("link", "").startswith(("http://", "https://")) else ""
    return (f"<div style='font-family:Segoe UI,Arial,sans-serif;font-size:14px'><h2 style='color:{color};margin:0 0 8px'>{e(p['title'])}</h2>"
            f"<table>{rows}</table>{'<ul>' + det + '</ul>' if det else ''}{link}"
            f"<p style='color:#66707d;font-size:12px'>{e(p['event'])} · {e(str(p.get('at', '')))}</p></div>")


def to_teams_card(p: dict) -> dict:
    """Adaptive Card in the envelope accepted by Teams Workflows (Power Automate) webhooks."""
    body: list[dict] = [{"type": "TextBlock", "text": p["title"], "weight": "Bolder", "size": "Medium", "wrap": True,
                         "color": COLORS.get(p.get("severity"), "accent")}]
    if p.get("facts"):
        body.append({"type": "FactSet", "facts": [{"title": str(k), "value": str(v)} for k, v in p["facts"]]})
    for d in p.get("details", [])[:10]:
        body.append({"type": "TextBlock", "text": f"• {d}", "wrap": True, "size": "Small", "spacing": "None"})
    card: dict = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4", "body": body}
    if p.get("link", "").startswith(("http://", "https://")):
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open in UDI", "url": p["link"]}]
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}
