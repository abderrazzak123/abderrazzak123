#!/usr/bin/env python3
"""Collect open state concours and write concours.json.

Runs on GitHub Actions on a schedule. Read-only: only public listing pages.
Sources: emploi-public.ma (paginate the full unfiltered list per category;
the exact-day datePicker filter stopped returning results on 2026-12-01)
and recrutements.ma (added 2026-12-02 after .gov.ma sites started timing
out from GitHub runners). Previous still-open entries are merged in, so a
source outage never wipes the published list.
"""
import hashlib
import json
import re
import sys
import time
from datetime import date, timedelta

import requests
from bs4 import BeautifulSoup

BASE = "https://www.emploi-public.ma"
# --- results & news sources watched in every run (beyond emploi-public) ---
# Each source: (display name, url, keywords matched against link text)
RESULT_SOURCES = [
    ("وزارة التربية الوطنية", "https://www.men.gov.ma/Fr/Pages/Accueil.aspx",
     ["لوائح", "نتائج", "مباراة التعليم", "المراكز الجهوية", "CRMEF", "liste", "résultat"]),
    ("الجمارك — المالية", "https://e-recrutement.finances.gov.ma/",
     ["résultat", "liste", "نتائج", "لوائح", "ADII", "douane"]),
    ("الجامعات", "https://recrutement.enssup.gov.ma/",
     ["résultat", "liste", "نتائج", "لوائح", "avis"]),
    ("maroc-concour", "https://www.maroc-concour.com/",
     ["نتائج", "لوائح"]),
    ("recrutements.ma", "https://www.recrutements.ma/",
     ["نتائج", "لوائح"]),
]
RESULT_KEYWORDS = ["لوائح", "نتائج", "liste", "résultat", "resultat", "convocation"]
CATEGORIES = ["service_etat", "etab_publics", "collec"]
# NOTE (2026-12-01): the exact-day datePicker filter on emploi-public now
# returns "Aucun résultat" for every day, which wiped the concours list.
# The unfiltered list + pagination still works, so collect page by page
# and drop past deadlines at the end instead.
LIST_TMPL = (BASE + "/fr/concours-liste?key_word=&stat={stat}&corps=0&region=0"
             "&procedure=0&page={page}")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; MyConcoursBot/1.0; +https://abderrazzak123.github.io/abderrazzak123/)",
    "Accept-Language": "fr-FR,fr;q=0.9",
}
MONTHS = {
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4,
    "mai": 5, "juin": 6, "juillet": 7, "août": 8, "aout": 8,
    "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12,
}
DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})")
MAX_PAGES = 140
MAX_REQUESTS = 4000

# --- recrutements.ma fallback source -------------------------------------
# Since 2026-11-30 the .gov.ma sites (emploi-public, men.gov.ma, finances,
# enssup) time out from GitHub Actions runners (foreign datacenter IPs),
# so the robot also collects current concours from recrutements.ma, which
# republishes the official notices with deadlines. Articles are enumerated
# via the sitemap; already-seen article URLs are remembered by hash in
# concours.json ("seen_articles") so each run only fetches new articles
# plus a refresh of the currently-open ones.
# Aggregator sources: (label, sitemap url, max sub-sitemaps, id prefix, cap)
AGG_SOURCES = [
    ("recrutements.ma", "https://www.recrutements.ma/sitemap.xml", 1, "rm-", 160),
    ("alwadifa-mag.com", "https://www.alwadifa-mag.com/sitemap.xml", 8, "wm-", 120),
    ("alwadifa-maroc.com", "https://alwadifa-maroc.com/sitemap.xml", 3, "wa-", 120),
]
AR_MONTHS = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "ماي": 5,
    "يونيو": 6, "يوليوز": 7, "غشت": 8, "شتنبر": 9, "أكتوبر": 10, "اكتوبر": 10,
    "نونبر": 11, "دجنبر": 12, "جانفي": 1, "فيفري": 2, "أفريل": 4, "افريل": 4,
    "جوان": 6, "جويلية": 7, "أوت": 8, "اوت": 8,
}
AR_DATE_RE = re.compile(
    r"(\d{1,2})\s+(" + "|".join(sorted(AR_MONTHS, key=len, reverse=True)) + r")\s+(\d{4})")
NUM_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
RM_SKIP = ["نتائج", "لوائح", "الانتقاء", "المقبولين", "المدعوين", "استدعاء",
           "résultats", "resultats", "listes", "présélection", "preselection",
           "admis", "convocation"]
RM_KEEP = ["مباراة", "توظيف", "concours", "recrutement"]
DEADLINE_KW = ["آخر أجل", "اخر اجل", "آخر موعد", "date limite", "au plus tard",
               "إلى غاية", "قبل تاريخ", "dernier délai", "dernier delai",
               "limite de dépôt", "se clôturent", "clôture des candidatures",
               "يغلق باب الترشيح", "آخر أجل للترشيح", "délai de dépôt",
               "delai de depot", "délai de depot", "آخر أجل لإيداع"]
EXAM_KW = ["تجرى المباراة", "تنظم المباراة", "تاريخ المباراة", "إجراء المباراة",
           "الاختبار الكتابي", "aura lieu", "date du concours", "épreuve écrite"]


def fr_date_to_iso(text):
    m = DATE_RE.search(text or "")
    if not m:
        return ""
    day, mon, year = int(m.group(1)), m.group(2).lower(), int(m.group(3))
    month = MONTHS.get(mon)
    if not month:
        return ""
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def clean(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


def any_date_to_iso(text):
    """First parseable date (Arabic / French / numeric) in text, as ISO."""
    if not text:
        return ""
    m = AR_DATE_RE.search(text)
    if m:
        try:
            return date(int(m.group(3)), AR_MONTHS[m.group(2)],
                        int(m.group(1))).isoformat()
        except ValueError:
            pass
    iso = fr_date_to_iso(text)
    if iso:
        return iso
    m = NUM_DATE_RE.search(text)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)),
                        int(m.group(1))).isoformat()
        except ValueError:
            pass
    return ""


def find_date_near(text, keywords, before=140, after=180):
    """Date appearing in a window around any of the keywords."""
    low = text.lower()
    for kw in keywords:
        start = 0
        while True:
            i = low.find(kw.lower(), start)
            if i < 0:
                break
            iso = any_date_to_iso(text[max(0, i - before): i + after])
            if iso:
                return iso
            start = i + len(kw)
    return ""


def parse_rm_article(html, url, today_iso, horizon_iso, prefix="rm-"):
    """Parse one aggregator article into a concours entry, or None."""
    soup = BeautifulSoup(html, "html.parser")
    title = ""
    if soup.title:
        title = clean(soup.title.get_text(" "))
    title = re.split(r"\s*[|\-–]\s*Recrutements\.ma", title)[0].strip()
    if not title:
        return None
    low = title.lower()
    if any(k in low for k in RM_SKIP):
        return None
    if not any(k in low for k in RM_KEEP):
        return None
    text = clean(soup.get_text(" "))
    deadline = find_date_near(text, DEADLINE_KW)
    if not deadline or deadline < today_iso or deadline > horizon_iso:
        return None
    exam = find_date_near(text, EXAM_KW)
    if exam and (exam < today_iso or exam > horizon_iso or exam == deadline):
        exam = ""
    posts = ""
    m = re.search(r"(\d[\d\s]*)\s*(?:منصب|مناصب|postes?)", title)
    if not m:
        m = re.search(r"توظيف\s+(\d{1,5})\b", title)
        if m and 2024 <= int(m.group(1)) <= 2029:
            m = None
    if not m:
        m = re.search(r"عدد المناصب[^0-9]{0,60}?(\d+)", text)
    if m:
        posts = re.sub(r"\s+", "", m.group(1))
    org = ""
    if ":" in title:
        left = clean(title.split(":", 1)[0])
        if 3 <= len(left) <= 60:
            org = left
    slug = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    return {
        "id": prefix + slug,
        "title": title[:140],
        "org": org,
        "deadline": deadline,
        "exam": exam,
        "note": f"{posts} منصب" if posts else "",
        "apply": url,
    }


def sitemap_urls(session, index_url, max_sub=8):
    """Article URLs from a sitemap, following one level of sitemap index."""
    try:
        r = session.get(index_url, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"sitemap failed {index_url}: {e}", file=sys.stderr)
        return []
    locs = re.findall(r"<loc>(.*?)</loc>", r.text)
    subs = [u for u in locs
            if u.rstrip("/").endswith(".xml") or "sitemap" in u.split("/")[-1]]
    if not subs:
        return locs
    urls = []
    for sub in subs[:max_sub]:
        try:
            r = session.get(sub, timeout=30)
            r.raise_for_status()
            urls += re.findall(r"<loc>(.*?)</loc>", r.text)
        except requests.RequestException as e:
            print(f"sitemap failed {sub}: {e}", file=sys.stderr)
    return urls


def collect_articles(session, urls, prefix, prev_concours, seen_hashes,
                     today, cap, label):
    """Collect open concours from one aggregator's article URLs.

    Currently-open entries from the previous run are refreshed first; then
    unseen URLs, keyword-looking slugs first. Everything fetched is marked
    seen. Returns (entries, seen_hashes, requests_made).
    """
    today_iso = today.isoformat()
    horizon_iso = (today + timedelta(days=400)).isoformat()

    def h(u):
        return hashlib.md5(u.encode("utf-8")).hexdigest()[:16]

    refresh = [c["apply"] for c in prev_concours
               if c.get("id", "").startswith(prefix)
               and c.get("deadline", "") >= today_iso and c.get("apply")]
    unseen = [u for u in urls if h(u) not in seen_hashes]

    def prio(u):
        lu = u.lower()
        hot = any(k in lu for k in ("2026", "2027", "concours", "recrutement",
                                    "مباراة", "توظيف"))
        return 0 if hot else 1

    unseen.sort(key=prio)
    fetch_list = list(dict.fromkeys(refresh + unseen))[:cap]
    entries = {}
    made = 0
    for url in fetch_list:
        try:
            r = session.get(url, timeout=30)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"fetch failed {url}: {e}", file=sys.stderr)
            seen_hashes.add(h(url))
            continue
        made += 1
        seen_hashes.add(h(url))
        entry = parse_rm_article(r.text, url, today_iso, horizon_iso, prefix)
        if entry:
            entries[entry["id"]] = entry
        time.sleep(0.3)
    print(f"{label}: {len(entries)} open concours from {made} articles")
    return list(entries.values()), seen_hashes, made


def core_title(t):
    """Normalized title core for cross-source duplicate detection."""
    t = (t or "").lower()
    t = re.sub(r"[^a-z0-9\u0600-\u06FF ]+", " ", t)
    for w in ["concours", "recrutement", "مباراة", "توظيف", "avis",
              "2025", "2026", "2027"]:
        t = t.replace(w, " ")
    return re.sub(r"\s+", " ", t).strip()[:40]


def parse_page(html):
    soup = BeautifulSoup(html, "html.parser")
    items = []
    results = []
    for a in soup.find_all("a", href=True):
        text = clean(a.get_text(" "))
        if "Avis de concours" not in text:
            continue
        href = a["href"]
        url = href if href.startswith("http") else BASE + "/" + href.lstrip("/")
        card = a
        for _ in range(5):
            if card.parent is None:
                break
            card = card.parent
            if "Limite de dépôt" in card.get_text():
                break
        card_text = clean(card.get_text(" "))
        # Results publications become news too (not only announcements).
        if "Résultats" in card_text or "Resultats" in card_text:
            results.append({"title": re.split(r"\s+Annonce\s+", clean(text))[0][:120], "url": url})
            continue
        # Keep announcements only (skip Convocation / Résultats publications).
        if "Annonce" not in card_text:
            continue
        deadline = ""
        m = re.search(r"Limite de dépôt\s*:\s*([^|]+)", card_text)
        if m:
            deadline = fr_date_to_iso(m.group(1))
        exam = ""
        m = re.search(r"Date du concours\s*:\s*([^|]+)", card_text)
        if m:
            exam = fr_date_to_iso(m.group(1))
        posts = ""
        m = re.search(r"(\d+)\s*postes?", card_text)
        if m:
            posts = m.group(1)
        title = text
        org = ""
        parts = text.split("Avis de concours")
        if len(parts) > 2:
            title = "Avis de concours" + parts[1]
            rest = clean("Avis de concours".join(parts[2:]))
            if rest.startswith(clean(title)):
                org = clean(rest[len(clean(title)):])
            org = re.sub(r"\s*Annonce\s*$", "", org)
        # The card link text embeds badge + dates; cut them from the title.
        title = re.split(r"\s+Annonce\s+", clean(title))[0]
        title = re.split(r"\s+Limite de dépôt\s*:", title)[0]
        title = re.split(r"\s+Date du concours\s*:", title)[0]
        org = re.split(r"\s+Annonce\s+", clean(org))[0]
        items.append({
            "title": clean(title),
            "org": clean(org),
            "deadline": deadline,
            "exam": exam,
            "posts": posts,
            "url": url,
        })
    return items, results


def check_sources(session, seen_urls):
    """Fetch each watched source page; return news items for new result/list links."""
    found = []
    for name, url, keywords in RESULT_SOURCES:
        try:
            r = session.get(url, timeout=25)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"source failed {name} ({url}): {e}", file=sys.stderr)
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        n = 0
        for a in soup.find_all("a", href=True):
            text = clean(a.get_text(" "))
            if len(text) < 8:
                continue
            low = text.lower()
            if not any(k.lower() in low for k in keywords):
                continue
            href = a["href"]
            if href.startswith("#") or href.startswith("javascript"):
                continue
            link = href if href.startswith("http") else url.rstrip("/") + "/" + href.lstrip("/")
            if link in seen_urls or link in {f["link"] for f in found}:
                continue
            found.append({
                "date": date.today().isoformat(),
                "title": "نتائج ولوائح: " + text[:120],
                "body": name,
                "link": link,
            })
            n += 1
            if n >= 5:
                break
        print(f"source {name}: {n} new links")
    return found


def main():
    today = date.today()
    seen = {}
    ep_results = []
    session = requests.Session()
    session.headers.update(HEADERS)
    requests_made = 0
    for stat in CATEGORIES:
        stale_pages = 0
        for page in range(1, MAX_PAGES + 1):
            if requests_made >= MAX_REQUESTS:
                break
            url = LIST_TMPL.format(stat=stat, page=page)
            try:
                r = session.get(url, timeout=30)
                r.raise_for_status()
            except requests.RequestException as e:
                print(f"fetch failed {url}: {e}", file=sys.stderr)
                break
            requests_made += 1
            items, page_results = parse_page(r.text)
            for res in page_results:
                if res["url"] not in {x["url"] for x in ep_results}:
                    ep_results.append(res)
            if not items and not page_results:
                break
            new = 0
            for it in items:
                if it["url"] not in seen:
                    seen[it["url"]] = it
                    new += 1
            if new == 0:
                stale_pages += 1
                if stale_pages >= 2:
                    break
            else:
                stale_pages = 0
            time.sleep(0.4)

    today_iso = today.isoformat()
    concours = []
    for it in seen.values():
        if it["deadline"] and it["deadline"] < today_iso:
            continue
        note = f"{it['posts']} منصب" if it["posts"] else ""
        slug = re.sub(r"[^a-z0-9]+", "-", it["url"].rsplit("/", 1)[-1].lower())[:60]
        concours.append({
            "id": "ep-" + slug,
            "title": it["title"],
            "org": it["org"],
            "deadline": it["deadline"],
            "exam": it["exam"],
            "note": note,
            "apply": it["url"],
        })
    concours.sort(key=lambda c: (c["deadline"] or "9999-12-31", c["title"]))

    # News: concours that were not in the previous run become news items.
    prev_urls = set()
    prev_news = []
    prev_seen_sources = set()
    prev_concours = []
    prev_seen_articles = set()
    try:
        with open("concours.json", encoding="utf-8") as f:
            prev = json.load(f)
        prev_concours = prev.get("concours", []) or []
        prev_urls = {c.get("apply", "") for c in prev_concours}
        prev_news = prev.get("news", []) or []
        prev_seen_sources = set(prev.get("sources_seen", []) or [])
        prev_seen_articles = set(prev.get("seen_articles", []) or [])
    except Exception:
        pass
    # Aggregator sources (reachable when .gov.ma is not).
    agg_entries = []
    seen_articles = set(prev_seen_articles)
    for label, sm_url, max_sub, prefix, cap in AGG_SOURCES:
        urls = sitemap_urls(session, sm_url, max_sub)
        entries, seen_articles, made = collect_articles(
            session, urls, prefix, prev_concours, seen_articles, today,
            cap, label)
        agg_entries += entries
        requests_made += made
    # Merge: fresh entries first, then previous still-open ones survive a
    # source outage. Cross-source duplicates (same deadline + same title
    # core) are dropped, keeping the first source's entry.
    merged = {}
    for c in concours + agg_entries:
        merged[c.get("id") or c.get("apply", "")] = c
    for c in prev_concours:
        key = c.get("id") or c.get("apply", "")
        if key not in merged and (not c.get("deadline")
                                  or c["deadline"] >= today_iso):
            merged[key] = c
    seen_keys = set()
    deduped = []
    for c in merged.values():
        k = (c.get("deadline", ""), core_title(c.get("title", "")))
        if c.get("deadline") and k in seen_keys:
            continue
        seen_keys.add(k)
        deduped.append(c)
    concours = sorted(deduped,
                      key=lambda c: (c.get("deadline") or "9999-12-31",
                                     c.get("title", "")))
    # Carry title/org translations forward from the previous run (keyed by
    # apply link), then best-effort translate brand-new titles via MyMemory.
    prev_tr = {}
    for c in prev_concours:
        tr = {k: c[k] for k in ("title_ar", "title_fr", "org_ar", "org_fr")
              if c.get(k)}
        if tr and c.get("apply"):
            prev_tr[c["apply"]] = tr
    for c in concours:
        for k, v in prev_tr.get(c.get("apply", ""), {}).items():
            c.setdefault(k, v)
    import urllib.parse as _up
    def _translate(text, pair):
        try:
            r = session.get(
                "https://api.mymemory.translated.net/get",
                params={"q": text[:450], "langpair": pair}, timeout=12)
            t = (r.json().get("responseData") or {}).get("translatedText", "")
            if t and "MYMEMORY WARNING" not in t and "INVALID" not in t:
                return t.strip()
        except Exception:
            pass
        return ""
    _budget = 30
    for c in concours:
        if _budget <= 0:
            break
        title = c.get("title", "")
        is_ar = bool(re.search(r"[\u0600-\u06FF]", title))
        if not is_ar and not c.get("title_ar"):
            t = _translate(title, "fr|ar")
            _budget -= 1
            if t:
                c["title_ar"] = t
        elif is_ar and not c.get("title_fr"):
            t = _translate(title, "ar|fr")
            _budget -= 1
            if t:
                c["title_fr"] = t
    if not concours and prev_concours:
        print("WARNING: no open concours after merge", file=sys.stderr)
    news = []
    if prev_urls:
        for c in concours:
            if c["apply"] not in prev_urls:
                body_parts = [p for p in [c["org"], c["note"]] if p]
                if c["deadline"]:
                    body_parts.append("آخر أجل: " + c["deadline"])
                news.append({
                    "date": today_iso,
                    "title": "مباراة جديدة: " + c["title"],
                    "body": " — ".join(body_parts),
                    "link": c["apply"],
                })
    # Results/lists from the watched sources (CRMEF, ADII, universities, aggregators).
    session = requests.Session()
    session.headers.update(HEADERS)
    source_news = check_sources(session, prev_seen_sources)
    for res in ep_results:
        if res["url"] not in prev_seen_sources and res["url"] not in {n["link"] for n in source_news}:
            source_news.append({
                "date": today_iso,
                "title": "نتائج: " + res["title"],
                "body": "emploi-public",
                "link": res["url"],
            })
    news = source_news + news
    seen_sources = prev_seen_sources | {n["link"] for n in source_news}
    news = (news + prev_news)[:40]

    out = {"concours": concours, "news": news, "updated": today_iso,
           "sources_seen": sorted(seen_sources),
           "seen_articles": sorted(seen_articles)}
    with open("concours.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"wrote {len(concours)} open concours, {len(news)} news items from {requests_made} requests")


if __name__ == "__main__":
    main()
