#!/usr/bin/env python3
"""Weekly Cloudflare Web Analytics report for every site, as one HTML email.

Replaces the per-site plain-text recaps and the claude.ai "weekly traffic
recap" routines: the numbers come straight from the Cloudflare GraphQL API and
the email is rendered by this script, so the output is the same every week.

Contents:
  - week N (last full Monday-Sunday, Europe/Paris) vs week N-1:
    visits and page views per site, plus a total
  - traffic sources of week N: visits by referrer host, grouped into
    categories (direct, search, AI assistants, social, my sites, other sites),
    plus the top referring sites
  - month by month (last MONTHS calendar months, current one month-to-date):
    visits and page views per site

Env: CF_API_TOKEN, RESEND_API_KEY, REPORT_EMAIL_TO (repo variable),
optional REPORT_EMAIL_FROM / CF_ACCOUNT_ID.

Stdlib only. Usage:
  python3 weekly_stats_report.py            # fetch, render, send
  python3 weekly_stats_report.py --week-key # print the reported ISO week (e.g. 2026-W49), for dedup
  python3 weekly_stats_report.py --dry-run  # fetch and render to stdout, no email
  python3 weekly_stats_report.py --dry-run --check # API status per site only, no figures (public Actions log)
"""
import html
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "153303233ced3d9f02ed7d8345a10ed9")
REPORT_EMAIL_FROM = os.environ.get("REPORT_EMAIL_FROM", "Stats hebdo <reports@yoanngrange.com>")
MONTHS = 6

# Display name -> Cloudflare Web Analytics site_tag (not the beacon token).
SITES = [
    ("yoanngrange.com", "b96f4dda85a64d35a027162c97bac98d"),
    ("vraieforet.com", "713c41bd67324620a620e8bb6ee612b7"),
    ("simplekatorza.com", "0f653fa4e543488c97757842c7603797"),
    ("fournyl.com", "f37503946b204b62aff148564c878521"),
    # Paused for now (instances stopped); re-add when basic-map is back:
    # ("www.basic-map.com", "19479f103cc4453ba1f2fda60868255c"),
    # ("app.basic-map.com", "2146d06b00644b869773f29113a2412c"),
]

MONTH_FR = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
DAY_MONTH_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                "septembre", "octobre", "novembre", "décembre"]

QUERY = """
query($accountTag: string!, $siteTag: string!, $start: string!, $end: string!) {
  viewer {
    accounts(filter: {accountTag: $accountTag}) {
      rumPageloadEventsAdaptiveGroups(
        limit: 1
        filter: {siteTag: $siteTag, datetime_geq: $start, datetime_leq: $end}
      ) {
        count
        sum { visits }
      }
    }
  }
}
"""

SOURCES_QUERY = """
query($accountTag: string!, $siteTag: string!, $start: string!, $end: string!) {
  viewer {
    accounts(filter: {accountTag: $accountTag}) {
      rumPageloadEventsAdaptiveGroups(
        limit: 200
        orderBy: [sum_visits_DESC]
        filter: {siteTag: $siteTag, datetime_geq: $start, datetime_leq: $end}
      ) {
        sum { visits }
        dimensions { refererHost }
      }
    }
  }
}
"""

# Traffic source categories, checked in this order. A domain matches the host
# itself and its subdomains; "google.*" matches every Google country domain.
SOURCE_CATEGORIES = [
    ("Assistants IA", ["chatgpt.com", "chat.openai.com", "openai.com", "perplexity.ai", "claude.ai",
                       "gemini.google.com", "copilot.microsoft.com", "mistral.ai", "chat.mistral.ai"]),
    ("Recherche", ["google.*", "bing.com", "duckduckgo.com", "qwant.com", "ecosia.org", "yahoo.*",
                   "search.brave.com", "yandex.*", "baidu.com", "startpage.com", "lilo.org", "ecosia.com",
                   # Android apps send their package name as the referrer
                   "com.google.android.googlequicksearchbox", "com.qwant.liberty"]),
    ("Réseaux sociaux", ["facebook.com", "fb.com", "instagram.com", "linkedin.com", "lnkd.in", "t.co", "x.com",
                         "twitter.com", "reddit.com", "youtube.com", "pinterest.*", "tiktok.com", "bsky.app",
                         "threads.net", "whatsapp.com", "messenger.com", "mastodon.social", "snapchat.com",
                         "com.linkedin.android", "com.facebook.katana", "com.facebook.orca", "com.instagram.android",
                         "com.twitter.android", "com.reddit.frontpage", "com.whatsapp", "com.pinterest",
                         "com.zhiliaoapp.musically", "org.telegram.messenger", "com.google.android.youtube"]),
    ("Mes sites", [name.removeprefix("www.") for name, _ in SITES]
                  + ["basic-map.com", "fournyl.com", "vraieforet.com", "yoanngrange.com", "simplekatorza.com"]),
]
DIRECT = "Direct"
OTHER = "Autres sites"
CATEGORY_ORDER = [DIRECT, "Recherche", "Assistants IA", "Réseaux sociaux", "Mes sites", OTHER]
TOP_REFERRERS = 10


def _domain_match(host, pattern):
    if pattern.endswith(".*"):  # any TLD, e.g. google.fr, google.co.uk
        labels = host.split(".")
        base = pattern[:-2]
        # base followed only by TLD-like labels (google.fr, google.co.uk), so that
        # app package names such as com.google.android.gm don't match
        return any(labels[i] == base and i < len(labels) - 1 and all(len(x) <= 3 for x in labels[i + 1:])
                   for i in range(len(labels)))
    return host == pattern or host.endswith("." + pattern)


def source_category(host):
    host = (host or "").strip().lower().removeprefix("www.")
    if not host:
        return DIRECT
    for name, patterns in SOURCE_CATEGORIES:
        if any(_domain_match(host, pat) for pat in patterns):
            return name
    return OTHER


# ---------------------------------------------------------------- periods

def paris_midnight_utc(d):
    """UTC instant of 00:00 Europe/Paris on date d."""
    return datetime.combine(d, time(0, 0), tzinfo=PARIS).astimezone(timezone.utc)


def reported_weeks(today):
    """(start_date, end_date_exclusive) of week N (last full Mon-Sun) and week N-1."""
    this_monday = today - timedelta(days=today.weekday())
    n = (this_monday - timedelta(days=7), this_monday)
    n1 = (this_monday - timedelta(days=14), this_monday - timedelta(days=7))
    return n, n1


def recent_months(today):
    """First day of each of the last MONTHS months, oldest first; the last one is the current month."""
    firsts = []
    d = today.replace(day=1)
    for _ in range(MONTHS):
        firsts.append(d)
        d = (d - timedelta(days=1)).replace(day=1)
    return list(reversed(firsts))


def next_month(d):
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def week_key(today):
    (start, _), _ = reported_weeks(today)
    iso = start.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


# ---------------------------------------------------------------- Cloudflare

def cf_groups(query, site_tag, start_d, end_d_excl, now_utc):
    """rumPageloadEventsAdaptiveGroups between two Paris dates; end exclusive, capped at now."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = paris_midnight_utc(start_d)
    end = min(paris_midnight_utc(end_d_excl), now_utc) - timedelta(seconds=1)
    body = json.dumps({
        "query": query,
        "variables": {
            "accountTag": CF_ACCOUNT_ID,
            "siteTag": site_tag,
            "start": start.strftime(fmt),
            "end": end.strftime(fmt),
        },
    }).encode()
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/graphql",
        data=body,
        headers={
            "Authorization": f"Bearer {os.environ['CF_API_TOKEN']}",
            "Content-Type": "application/json",
            "User-Agent": "weekly-stats-report/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
    if data.get("errors"):
        raise RuntimeError(data["errors"][0].get("message", str(data["errors"]))[:200])
    accounts = data["data"]["viewer"]["accounts"]
    if not accounts:
        raise RuntimeError("compte Cloudflare introuvable")
    return accounts[0]["rumPageloadEventsAdaptiveGroups"]


def traffic(site_tag, start_d, end_d_excl, now_utc):
    """(visits, pageviews) between two Paris dates."""
    groups = cf_groups(QUERY, site_tag, start_d, end_d_excl, now_utc)
    if not groups:
        return 0, 0
    return (groups[0].get("sum") or {}).get("visits") or 0, groups[0]["count"]


def sources(site_tag, start_d, end_d_excl, now_utc):
    """{referrer host ('' = direct): visits} between two Paris dates."""
    out = {}
    for g in cf_groups(SOURCES_QUERY, site_tag, start_d, end_d_excl, now_utc):
        visits = (g.get("sum") or {}).get("visits") or 0
        if visits:
            host = ((g.get("dimensions") or {}).get("refererHost") or "").strip().lower().removeprefix("www.")
            out[host] = out.get(host, 0) + visits
    return out


def safe_call(fn, args, errors, label):
    try:
        return fn(*args)
    except urllib.error.HTTPError as e:
        errors.append(f"{label} : HTTP {e.code}")
    except Exception as e:  # network/schema/retention error: keep the rest of the report
        errors.append(f"{label} : {e}")
    return None


def safe_traffic(site_tag, start_d, end_d_excl, now_utc, errors, label):
    return safe_call(traffic, (site_tag, start_d, end_d_excl, now_utc), errors, label)


def collect(today, now_utc):
    (wn, wn1) = reported_weeks(today)
    months = recent_months(today)
    errors = []
    rows = []
    for name, tag in SITES:
        rows.append({
            "name": name,
            "week": safe_traffic(tag, *wn, now_utc, errors, f"{name} semaine N"),
            "sources": safe_call(sources, (tag, *wn, now_utc), errors, f"{name} sources"),
            "prev": safe_traffic(tag, *wn1, now_utc, errors, f"{name} semaine N-1"),
            "months": [
                safe_traffic(tag, m, next_month(m), now_utc, errors, f"{name} {m:%Y-%m}")
                for m in months
            ],
        })
    return {"weeks": (wn, wn1), "months": months, "rows": rows, "errors": errors}


# ---------------------------------------------------------------- rendering

FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
INK = "#1c1c1a"
MUTED = "#5f5e5a"
LINE = "#e2e0d8"
UP = "#1d6b3a"
DOWN = "#b3261e"


def fmt_n(n):
    return "—" if n is None else f"{n:,}".replace(",", " ")


def delta(cur, prev):
    """(text, color) for week-over-week change."""
    if cur is None or prev is None:
        return "—", MUTED
    if prev == 0:
        return ("nouveau", UP) if cur > 0 else ("=", MUTED)
    pct = round(100 * (cur - prev) / prev)
    if pct == 0:
        return "=", MUTED
    return (f"+{pct} %", UP) if pct > 0 else (f"−{abs(pct)} %", DOWN)


def fr_day(d):
    return f"{d.day} {DAY_MONTH_FR[d.month - 1]}"


def th(text, align="right"):
    return (f'<th style="padding:6px 8px; text-align:{align}; font-size:12px; font-weight:600; '
            f'color:{MUTED}; border-bottom:1px solid {LINE}; white-space:nowrap;">{text}</th>')


def td(text, align="right", bold=False, color=INK, top_border=False):
    weight = "600" if bold else "400"
    border = f" border-top:1px solid {LINE};" if top_border else ""
    return (f'<td style="padding:6px 8px; text-align:{align}; font-size:13px; font-weight:{weight}; '
            f'color:{color}; white-space:nowrap;{border}">{text}</td>')


def table(head, body_rows):
    return ('<div style="overflow-x:auto;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border-collapse:collapse; margin:0 0 24px;">'
            f"<tr>{''.join(head)}</tr>{''.join(body_rows)}</table></div>")


def h2(text):
    return f'<p style="margin:0 0 8px; font-size:15px; font-weight:600; color:{INK};">{text}</p>'


def p(text, size=14, color=INK):
    return f'<p style="margin:0 0 16px; font-size:{size}px; line-height:1.6; color:{color};">{text}</p>'


def sum_of(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def pick(row, key, i):
    v = row[key]
    return None if v is None else v[i]


def render(data, today):
    (wn, wn1) = data["weeks"]
    rows = data["rows"]
    iso = wn[0].isocalendar()[1]
    last_day = wn[1] - timedelta(days=1)

    # Week N vs N-1
    week_rows = []
    for r in rows:
        v, pv = pick(r, "week", 0), pick(r, "week", 1)
        dv, cv = delta(v, pick(r, "prev", 0))
        dp, cp = delta(pv, pick(r, "prev", 1))
        week_rows.append("<tr>" + td(html.escape(r["name"]), "left") + td(fmt_n(v)) + td(dv, color=cv)
                         + td(fmt_n(pv)) + td(dp, color=cp) + "</tr>")
    tot_n = [sum_of(pick(r, "week", i) for r in rows) for i in (0, 1)]
    tot_n1 = [sum_of(pick(r, "prev", i) for r in rows) for i in (0, 1)]
    dv, cv = delta(tot_n[0], tot_n1[0])
    dp, cp = delta(tot_n[1], tot_n1[1])
    week_rows.append("<tr>" + td("Total", "left", True, top_border=True)
                     + td(fmt_n(tot_n[0]), bold=True, top_border=True) + td(dv, bold=True, color=cv, top_border=True)
                     + td(fmt_n(tot_n[1]), bold=True, top_border=True) + td(dp, bold=True, color=cp, top_border=True)
                     + "</tr>")
    week_table = table([th("Site", "left"), th("Visites"), th("vs S-1"), th("Pages vues"), th("vs S-1")], week_rows)

    # Month by month, one table per metric
    last = len(data["months"]) - 1
    month_heads = [th("Site", "left")] + [
        th(MONTH_FR[m.month - 1] + ("*" if i == last else "")) for i, m in enumerate(data["months"])
    ]

    def month_table(k):
        body = []
        for r in rows:
            cells = [None if m is None else m[k] for m in r["months"]]
            body.append("<tr>" + td(html.escape(r["name"]), "left") + "".join(td(fmt_n(c)) for c in cells) + "</tr>")
        totals = [sum_of(None if r["months"][i] is None else r["months"][i][k] for r in rows)
                  for i in range(len(data["months"]))]
        body.append("<tr>" + td("Total", "left", True, top_border=True)
                    + "".join(td(fmt_n(t), bold=True, top_border=True) for t in totals) + "</tr>")
        return table(month_heads, body)

    # Traffic sources of week N
    site_names = [r["name"] for r in rows]
    cat_by_site = {}
    referrers = {}
    for r in rows:
        if r["sources"] is None:
            continue
        cats = {}
        for host, v in r["sources"].items():
            c = source_category(host)
            cats[c] = cats.get(c, 0) + v
            if c != DIRECT:
                referrers[(host, c)] = referrers.get((host, c), 0) + v
        cat_by_site[r["name"]] = cats
    sources_html = ""
    if cat_by_site:
        def site_val(name, c):
            return None if name not in cat_by_site else cat_by_site[name].get(c, 0)
        grand = sum(sum(c.values()) for c in cat_by_site.values())
        short = [n.removeprefix("www.").rsplit(".", 1)[0] for n in site_names]
        src_rows = []
        for c in CATEGORY_ORDER:
            tot = sum_of(site_val(n, c) for n in site_names)
            if not tot:
                continue
            share = f"{round(100 * tot / grand)} %" if grand else "—"
            src_rows.append("<tr>" + td(c, "left") + "".join(td(fmt_n(site_val(n, c))) for n in site_names)
                            + td(fmt_n(tot), bold=True) + td(share, color=MUTED) + "</tr>")
        src_table = table([th("Source", "left")] + [th(html.escape(s)) for s in short] + [th("Total"), th("Part")],
                          src_rows)
        top = sorted(referrers.items(), key=lambda kv: -kv[1])[:TOP_REFERRERS]
        top_html = ""
        if top:
            top_rows = ["<tr>" + td(html.escape(host), "left") + td(c, "left", color=MUTED) + td(fmt_n(v)) + "</tr>"
                        for (host, c), v in top]
            top_html = h2("Principaux sites référents") + table(
                [th("Site", "left"), th("Catégorie", "left"), th("Visites")], top_rows)
        sources_html = (h2(f"Sources des visites — semaine {iso}") + src_table + top_html
                        + p("« Direct » : visite sans site d'origine connu (adresse tapée, favori, appli ou "
                            "email qui ne transmet pas l'origine). « Mes sites » : liens entre tes propres sites.",
                            12, MUTED))

    errors_html = ""
    if data["errors"]:
        items = "".join(f"<li>{html.escape(e)}</li>" for e in data["errors"])
        errors_html = (h2("Données manquantes")
                       + f'<ul style="margin:0 0 16px; padding-left:20px; font-size:12px; line-height:1.6; color:{MUTED};">{items}</ul>')

    body = "\n".join([
        p("Bonjour,"),
        p(f"Trafic de la semaine {iso} (du lundi {fr_day(wn[0])} au dimanche {fr_day(last_day)} {last_day.year}), "
          f"comparé à la semaine {wn1[0].isocalendar()[1]}. Source : Cloudflare Web Analytics."),
        h2(f"Semaine {iso}"),
        week_table,
        sources_html,
        h2("Visites par mois"),
        month_table(0),
        h2("Pages vues par mois"),
        month_table(1),
        p(f"* {MONTH_FR[today.month - 1]} : mois en cours, arrêté au {fr_day(today)}. "
          "« — » : donnée indisponible (hors rétention Cloudflare ou erreur).", 12, MUTED),
        errors_html,
        p(f'<a href="https://dash.cloudflare.com/{CF_ACCOUNT_ID}/web-analytics" '
          'style="color:#1d5c4a; font-weight:600;">Ouvrir Cloudflare Web Analytics</a>'),
    ])

    page = f"""<!doctype html>
<html lang="fr">
  <head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" /></head>
  <body style="margin:0; padding:0; background:#f6f5f0; font-family:{FONT};">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f6f5f0;">
      <tr><td align="center" style="padding:32px 12px;">
        <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="width:640px; max-width:100%; background:#ffffff; border-radius:12px; border:1px solid {LINE};">
          <tr><td style="padding:28px 28px 8px; font-family:{FONT};">
            <p style="margin:0; font-size:18px; font-weight:700; color:{INK};">Stats hebdo</p>
          </td></tr>
          <tr><td style="padding:16px 28px 24px; font-family:{FONT};">{body}</td></tr>
          <tr><td style="padding:14px 28px; border-top:1px solid {LINE}; font-size:12px; color:{MUTED}; font-family:{FONT};">
            Envoyé automatiquement par GitHub Actions (yoanngrange-com · weekly-stats-report).
          </td></tr>
        </table>
      </td></tr>
    </table>
  </body>
</html>"""

    d, _ = delta(tot_n[0], tot_n1[0])
    subject = f"Stats hebdo S{iso} — {fmt_n(tot_n[0])} visites ({d} vs S-1)"
    return subject, page


# ---------------------------------------------------------------- email

def send_email(subject, html_body):
    body = json.dumps({
        "from": REPORT_EMAIL_FROM,
        "to": [os.environ["REPORT_EMAIL_TO"]],
        "subject": subject,
        "html": html_body,
    }).encode()
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=body,
        headers={
            "Authorization": f"Bearer {os.environ['RESEND_API_KEY']}",
            "Content-Type": "application/json",
            "User-Agent": "weekly-stats-report/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Resend error {e.code}: {e.read().decode(errors='replace')}") from e


def main():
    now_utc = datetime.now(timezone.utc)
    today = now_utc.astimezone(PARIS).date()
    if "--week-key" in sys.argv:
        print(week_key(today))
        return
    data = collect(today, now_utc)
    subject, page = render(data, today)
    if "--dry-run" in sys.argv:
        if "--check" in sys.argv:
            # Status only, no figures and no referrers: the Actions log of this
            # public repo is public.
            for r in data["rows"]:
                print(f"{r['name']}: trafic {'OK' if r['week'] is not None else 'ERREUR'}, "
                      f"sources {'OK' if r['sources'] is not None else 'ERREUR'}")
            for e in data["errors"]:
                print(f"erreur: {e}")
        else:
            print(subject)
            print(page)
        return
    if all(r["week"] is None for r in data["rows"]):
        subject = "Stats hebdo — ÉCHEC de la récupération Cloudflare"
    result = send_email(subject, page)
    print(f"Sent: {subject} ({result.get('id')})")
    for e in data["errors"]:
        print(f"warning: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
