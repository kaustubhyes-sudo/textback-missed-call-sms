"""Shared building blocks for the web interface: layout, styles, small components.

Everything is server-rendered HTML with inline CSS. The only script is the live wording preview,
and it is allowed through a per-response nonce (no external files, no third-party code).
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .server import App

CSS = """
*{box-sizing:border-box}
body{margin:0;font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1b2434;background:#f3f5f9}
a{color:#1a56db}
.top{background:#0f2b46;color:#fff}
.top .in{max-width:1080px;margin:0 auto;padding:0 16px}
.brand{display:inline-block;font-weight:700;padding:14px 18px 14px 0;color:#fff;text-decoration:none}
.top nav{display:inline}
.top nav a{display:inline-block;color:#c9dcee;padding:14px 11px;text-decoration:none;border-bottom:3px solid transparent}
.top nav a.on{color:#fff;border-bottom-color:#5bc0be}
.top nav a:hover{color:#fff}
.banner{padding:9px 16px;text-align:center;font-weight:600}
.banner.test{background:#fff3cd;color:#5f4700}
.banner.live{background:#d4f0de;color:#0a3d1f}
.banner.blocked{background:#fde2e1;color:#7a1410}
.wrap{max-width:1080px;margin:0 auto;padding:6px 16px 60px}
h1{font-size:27px;margin:20px 0 4px}
h2{font-size:19px;margin:0 0 6px}
h3{font-size:16px;margin:14px 0 4px}
.lead{color:#4a5a73;margin:0 0 14px}
.card{background:#fff;border:1px solid #dbe2ec;border-radius:10px;padding:16px 18px;margin:14px 0}
.card.attn{border-left:5px solid #d97706}
.card.good{border-left:5px solid #16a34a}
.card.bad{border-left:5px solid #dc2626}
.row:after{content:"";display:table;clear:both}
.c2,.c3{float:left;padding-right:14px}
.c2{width:50%}.c3{width:33.33%}
.c2:last-child,.c3:last-child{padding-right:0}
@media(max-width:780px){.c2,.c3{float:none;width:100%;padding-right:0}.top nav a{padding:10px 8px}}
.pill{display:inline-block;padding:1px 10px;border-radius:99px;font-size:13px;font-weight:700;vertical-align:middle}
.pill.ok{background:#d4f0de;color:#0a3d1f}
.pill.fail{background:#fde2e1;color:#7a1410}
.pill.warn{background:#fff0c2;color:#5f4700}
.pill.idle{background:#e6ebf3;color:#3d4b66}
.num{font-size:30px;font-weight:700;line-height:1.1}
.cap{color:#5a6a84;font-size:14px}
label{display:block;font-weight:600;margin:13px 0 4px}
.hint{color:#5a6a84;font-size:14px;margin:3px 0 0;font-weight:400}
input[type=text],input[type=email],input[type=password],input[type=number],input[type=time],textarea,select{width:100%;padding:9px 10px;border:1px solid #b6c1d2;border-radius:8px;font:inherit;background:#fff;color:inherit}
textarea{min-height:74px;resize:vertical}
input:focus,textarea:focus,select:focus,button:focus{outline:3px solid #9dc1ff;outline-offset:1px}
.chk{display:block;font-weight:400;margin:7px 0}
.chk input{margin-right:8px}
button,.btn{display:inline-block;background:#1a56db;color:#fff;border:0;border-radius:8px;padding:9px 16px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button:hover,.btn:hover{background:#1747b3}
button.sec,.btn.sec{background:#e6ebf3;color:#1b2434}
button.sec:hover,.btn.sec:hover{background:#d6deea}
button.danger{background:#b42318}
button[disabled]{opacity:.45;cursor:not-allowed}
.acts{margin-top:14px}
.acts button,.acts .btn{margin:0 8px 8px 0}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #e5eaf2;vertical-align:top}
th{color:#4a5a73;font-weight:600;background:#f7f9fc}
.scroll{overflow-x:auto}
.flash{margin:14px 0;padding:11px 14px;border-radius:8px;font-weight:600}
.flash.ok{background:#d4f0de;color:#0a3d1f}
.flash.err{background:#fde2e1;color:#7a1410}
.phone{background:#e4e9f1;border-radius:24px;padding:14px;max-width:360px}
.bubble{background:#fff;border-radius:16px 16px 16px 4px;padding:9px 13px;margin:4px 0 2px;box-shadow:0 1px 1px rgba(0,0,0,.1);font-size:15px;white-space:pre-wrap;word-wrap:break-word}
.bubble.me{background:#1a56db;color:#fff;border-radius:16px 16px 4px 16px;margin-left:46px}
.meta{font-size:12px;color:#5a6a84;margin:0 0 8px 6px}
.locked{background:#e6ebf3;color:#3d4b66;border-radius:6px;padding:1px 7px;font-size:13px;white-space:nowrap}
ul.plain{margin:6px 0;padding-left:20px}
ul.plain li{margin:3px 0}
.ck li{list-style:none;margin:5px 0;padding-left:0}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px}
.steps{padding:0;margin:0;list-style:none}
.foot{color:#6b7a92;font-size:13px;text-align:center;margin-top:30px}
@media print{.top,.noprint,.banner,.foot{display:none!important}body{background:#fff}.card{border:1px solid #bbb;break-inside:avoid}}
"""

PREVIEW_JS = """
(function(){
  var form=document.getElementById('wording-form'); if(!form) return;
  var out=document.getElementById('preview'), probs=document.getElementById('problems');
  var token=form.getAttribute('data-csrf'), timer=null;
  function esc(t){var d=document.createElement('div');d.textContent=t;return d.innerHTML;}
  function collect(){
    var fields={};
    form.querySelectorAll('[data-field]').forEach(function(el){fields[el.getAttribute('data-field')]=el.value;});
    return {fields:fields, booking_enabled:form.querySelector('[name=booking_enabled]').checked,
            booking_url:form.querySelector('[name=booking_url]').value};
  }
  function render(data){
    var html='';
    data.previews.forEach(function(p){
      html+='<h3>'+esc(p.label)+'</h3><div class="bubble">'+esc(p.text)+'</div><div class="meta">'+
        p.segments+' text segment'+(p.segments==1?'':'s')+' &middot; '+(p.gsm?'plain characters':'special characters (costs more)')+'</div>';
    });
    out.innerHTML='<div class="phone">'+html+'</div>';
    var m='';
    data.problems.forEach(function(x){m+='<li><b>Fix:</b> '+esc(x)+'</li>';});
    data.warnings.forEach(function(x){m+='<li>Tip: '+esc(x)+'</li>';});
    probs.innerHTML=m?'<ul class="plain">'+m+'</ul>':'';
  }
  function update(){
    fetch('/api/preview',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-CSRF':token},body:JSON.stringify(collect())})
      .then(function(r){return r.json();}).then(render).catch(function(){});
  }
  form.addEventListener('input',function(){clearTimeout(timer);timer=setTimeout(update,250);});
  update();
})();
"""

NAV = (
    ("/", "Overview"),
    ("/setup", "Setup"),
    ("/wording", "Wording"),
    ("/activity", "Activity"),
    ("/report", "Report"),
    ("/settings", "Settings"),
    ("/how", "How it works"),
)


@dataclass
class Ctx:
    app: App
    csrf: str
    nonce: str
    path: str
    flash: str = ""
    flash_kind: str = "ok"

    @property
    def tz(self) -> ZoneInfo:
        return self.app.settings.dashboard_timezone


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def pill(state: str, text: str) -> str:
    return f'<span class="pill {e(state)}">{e(text)}</span>'


STATE_PILL = {"ok": ("ok", "Working"), "fail": ("fail", "Needs fixing"), "warn": ("warn", "Check"), "skip": ("idle", "Waiting")}
ICON = {"ok": "&#10004;", "fail": "&#10008;", "warn": "&#9888;", "skip": "&#8226;"}


def fmt_time(ts: float | None, ctx: Ctx, with_date: bool = True) -> str:
    if not ts:
        return ""
    when = datetime.fromtimestamp(ts, ctx.tz)
    return when.strftime("%b %d, %I:%M %p" if with_date else "%I:%M %p").replace(" 0", " ")


def fmt_date(ts: float | None, ctx: Ctx) -> str:
    return datetime.fromtimestamp(ts, ctx.tz).strftime("%B %d, %Y").replace(" 0", " ") if ts else ""


def form(ctx: Ctx, action: str, inner: str, extra_attrs: str = "", confirm: str = "") -> str:
    onsubmit = f' onsubmit="return confirm({e(repr(confirm))})"' if confirm else ""
    return (
        f'<form method="post" action="{e(action)}" {extra_attrs}{onsubmit}>'
        f'<input type="hidden" name="csrf" value="{e(ctx.csrf)}">{inner}</form>'
    )


def field(label: str, name: str, value: object = "", hint: str = "", kind: str = "text", extra: str = "") -> str:
    hint_html = f'<div class="hint">{hint}</div>' if hint else ""
    return (
        f'<label for="{e(name)}">{e(label)}</label>'
        f'<input type="{e(kind)}" id="{e(name)}" name="{e(name)}" value="{e(value)}" {extra}>{hint_html}'
    )


def textarea(label: str, name: str, value: object = "", hint: str = "", extra: str = "", rows: int = 3) -> str:
    hint_html = f'<div class="hint">{hint}</div>' if hint else ""
    return (
        f'<label for="{e(name)}">{e(label)}</label>'
        f'<textarea id="{e(name)}" name="{e(name)}" rows="{rows}" {extra}>{e(value)}</textarea>{hint_html}'
    )


def check_row(state: str, label: str, detail: str = "") -> str:
    detail_html = f'<div class="hint">{e(detail)}</div>' if detail else ""
    return f'<li><span class="pill {state if state != "skip" else "idle"}">{ICON[state]}</span> <b>{e(label)}</b>{detail_html}</li>'


def table(headers: list[str], rows: list[list[str]], empty: str = "Nothing here yet.") -> str:
    if not rows:
        return f'<p class="cap">{e(empty)}</p>'
    head = "".join(f"<th>{e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><tr>{head}</tr>{body}</table></div>'


def layout(ctx: Ctx, title: str, body: str) -> str:
    app = ctx.app
    items = (*NAV, ("/demo", "Demo")) if app.settings.dry_run else NAV
    nav = "".join(
        f'<a href="{href}"{" class=on" if (ctx.path == href) else ""}>{e(label)}</a>'
        for href, label in items
    )
    if any(b.suspended for b in app.settings.businesses):
        banner = '<div class="banner blocked">SERVICE SUSPENDED: callers hear a neutral message and no automated texts or owner alerts are sent.</div>'
    elif app.live_blocked:
        banner = (
            '<div class="banner blocked">Live mode was blocked and the service fell back to TEST MODE: '
            + e("; ".join(app.live_blocked[:2]))
            + "</div>"
        )
    elif app.settings.dry_run:
        banner = '<div class="banner test">TEST MODE: the service answers calls but sends no real texts.</div>'
    else:
        banner = '<div class="banner live">LIVE: missed calls are being texted back.</div>'
    flash = f'<div class="flash {e(ctx.flash_kind)}">{e(ctx.flash)}</div>' if ctx.flash else ""
    script = f'<script nonce="{e(ctx.nonce)}">{PREVIEW_JS}</script>' if ctx.path == "/wording" else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(title)} &middot; Missed-call text-back</title><style>{CSS}</style></head><body>"
        f'<div class="top"><div class="in"><a class="brand" href="/">Missed-call text-back</a><nav>{nav}</nav></div></div>'
        f'{banner}<div class="wrap">{flash}{body}'
        '<p class="foot">Nothing on this page is shared with anyone. Caller numbers are partly hidden.</p>'
        f"</div>{script}</body></html>"
    )
