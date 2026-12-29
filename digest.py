"""
NeuroDigest — weekly neurology literature digest.
Fetches RSS feeds, synthesizes with Claude, sends personalized HTML emails.
Monthly Guidelines Edition runs on the last Monday of each month.

Timezone-aware delivery
─────────────────────────────────────────────────────────────────
The GitHub Actions cron fires every 30 min on Mon+Tue UTC.
Each run:
  1. Generates (or retrieves) today's digest — heavy work runs only once.
  2. Filters subscribers whose local clock shows Monday 14:xx.
  3. Skips anyone already in sends_log for this digest_id (deduplication).
  4. Sends to the eligible batch and logs them.
"""

import json
import os
import re
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anthropic
import feedparser
import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

# ── Config ────────────────────────────────────────────────────────────────────
FEEDS = [
    # ── Q1 ────────────────────────────────────────────────────────────────────
    ("Neurology",                   "https://n.neurology.org/rss/current.xml"),
    ("JAMA Neurology",              "https://jamanetwork.com/rss/site_3/67.xml"),
    ("Lancet Neurology",            "https://www.thelancet.com/rssfeed/laneur_current.xml"),
    ("Brain",                       "https://academic.oup.com/rss/site_5504/3051.xml"),
    ("Annals of Neurology",         "https://onlinelibrary.wiley.com/feed/15318249/most-recent"),
    ("Stroke",                      "https://www.ahajournals.org/action/showFeed?type=etoc&feed=rss&jc=str"),
    ("Nature Rev. Neurology",       "https://www.nature.com/nrneurol.rss"),
    ("Epilepsia",                   "https://onlinelibrary.wiley.com/feed/15281167/most-recent"),
    ("Movement Disorders",          "https://onlinelibrary.wiley.com/feed/15318945/most-recent"),
    ("Alzheimer's & Dementia",      "https://onlinelibrary.wiley.com/feed/15525279/most-recent"),
    ("Multiple Sclerosis Jour.",    "https://journals.sagepub.com/action/showFeed?ui=0&mi=ehikzz&ai=2dd&jc=msja&type=etoc&feed=rss"),
    ("Acta Neuropathologica",       "https://link.springer.com/search.rss?facet-journal-id=401&query="),
    # ── Q2 ────────────────────────────────────────────────────────────────────
    ("European J. Neurology",       "https://onlinelibrary.wiley.com/feed/14681331/most-recent"),
    ("Cephalalgia",                 "https://journals.sagepub.com/action/showFeed?ui=0&mi=ehikzz&ai=2dd&jc=cep&type=etoc&feed=rss"),
    ("Parkinsonism & Related Dis.", "https://rss.sciencedirect.com/publication/science/13538020"),
    ("MS & Related Disorders",      "https://rss.sciencedirect.com/publication/science/22110348"),
    ("Neurocritical Care",          "https://link.springer.com/search.rss?facet-journal-id=12028&query="),
    ("Muscle & Nerve",              "https://onlinelibrary.wiley.com/feed/10974598/most-recent"),
    ("Neuromuscular Disorders",     "https://rss.sciencedirect.com/publication/science/09608966"),
    ("J. Headache and Pain",        "https://link.springer.com/search.rss?facet-journal-id=10194&query="),
    ("J. Alzheimer's Disease",      "https://journals.sagepub.com/action/showFeed?jc=jadA&type=etoc&feed=rss"),
    ("J. Neuro-Oncology",           "https://link.springer.com/search.rss?facet-journal-id=11060&query="),
    ("Epilepsy Research",           "https://rss.sciencedirect.com/publication/science/09201211"),
    ("J. Peripheral Nervous Sys.",  "https://onlinelibrary.wiley.com/feed/15298027/most-recent"),
    ("J. Neurology",                "https://link.springer.com/search.rss?facet-journal-id=415&query="),
    ("Neurological Sciences",       "https://link.springer.com/search.rss?facet-journal-id=10072&query="),
    ("Headache",                    "https://onlinelibrary.wiley.com/feed/15264610/most-recent"),
]

DAYS_BACK    = 14
MAX_ARTICLES = 100  # total cap across all feeds
OUTPUT_DIR   = Path("output") / datetime.now().strftime("%Y-%m-%d")


# ── Edition counter ───────────────────────────────────────────────────────────
def get_edition(sb) -> int:
    """
    Next edition number, based on the highest edition_num already stored in Supabase.
    (A local file doesn't work here — GitHub Actions/Vercel runs are ephemeral and
    never persist filesystem writes back to the repo, so a file-based counter would
    always reset to whatever's committed in git and get stuck on the same number.)
    """
    try:
        rows = (
            sb.table("digests")
              .select("edition_num")
              .order("edition_num", desc=True)
              .limit(1)
              .execute()
        )
        last = rows.data[0]["edition_num"] if rows.data and rows.data[0].get("edition_num") else 0
    except Exception as e:
        print(f"  Could not read last edition number: {e}")
        last = 0
    return last + 1


# ── RSS fetching ──────────────────────────────────────────────────────────────
def normalize_url(url: str) -> str:
    """
    Strip query string and fragment so the same article always compares equal
    regardless of tracking params. Found 2026-09-21: RSS feeds return links like
    ".../fulltext?rss=yes", but the URL Claude cites (and what gets saved to
    Notion) is the bare article URL without that suffix. Because the exclusion
    filter (get_notion_used_mail_urls) did an exact string comparison against
    the raw RSS link, it NEVER matched — so already-covered articles were never
    actually excluded, no matter how correctly they were marked Used in Notion.
    This is why the same articles (HIMALAYA, the p-tau217 series, etc.) kept
    reappearing week after week even after the Notion-marking bug was fixed.
    """
    return url.split("?", 1)[0].split("#", 1)[0].rstrip("/") if url else url


def fetch_feed(journal: str, url: str) -> list[dict]:
    try:
        feed = feedparser.parse(url)
        articles = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)
        for entry in feed.entries:
            pub = None
            if hasattr(entry, "published_parsed") and entry.published_parsed:
                pub = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
            elif hasattr(entry, "updated_parsed") and entry.updated_parsed:
                pub = datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
            if pub and pub < cutoff:
                continue
            title = entry.get("title", "").strip()
            summary = re.sub(r"<[^>]+>", " ", entry.get("summary", "") or "").strip()
            if title:
                articles.append({
                    "title":    title,
                    "summary":  summary[:1200],
                    "journal":  journal,
                    "pub_date": pub.strftime("%Y-%m-%d") if pub else "unknown",
                    "link":     normalize_url(entry.get("link", "")),
                })
        return articles
    except Exception as e:
        print(f"  Feed error [{journal}]: {e}")
        return []


def fetch_all_articles() -> list[dict]:
    all_articles = []
    for journal, url in FEEDS:
        arts = fetch_feed(journal, url)
        print(f"  {journal}: {len(arts)}")
        all_articles.extend(arts)
        time.sleep(0.3)
    return all_articles


def select_articles(articles: list[dict]) -> list[dict]:
    """Deduplicate by title and cap total."""
    seen, selected = set(), []
    for a in articles:
        key = a["title"].lower()[:60]
        if key not in seen:
            seen.add(key)
            selected.append(a)
    return selected[:MAX_ARTICLES]


# ── DOI extraction ────────────────────────────────────────────────────────────
def extract_doi(url: str) -> str:
    """Extract DOI from common journal URL patterns."""
    patterns = [
        r'doi\.org/(10\.\d{4,}/\S+)',
        r'/doi/(?:abs/|full/|pdf/)?(10\.\d{4,}/\S+)',
        r'doi=(10\.\d{4,}/\S+)',
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            doi = m.group(1)
            # Strip trailing query params and anchors
            doi = re.split(r'[?#&]', doi)[0].rstrip('.')
            return doi
    return ""


# ── Claude synthesis ──────────────────────────────────────────────────────────
def synthesize_all(articles: list[dict], client: anthropic.Anthropic) -> dict:
    """Single synthesis pass across all neurology articles. Returns sections list."""
    if not articles:
        return {"sections": [], "bottom_line": "No articles found this week."}

    articles_text = ""
    for i, a in enumerate(articles, 1):
        # Use the FULL abstract already fetched (up to 1200 chars, see fetch_feed).
        # Previously this was re-truncated to 250 chars here, which routinely cut
        # abstracts off before the Results/Conclusion sentences — leaving only the
        # Background/Objective. That caused the synthesis to default to the
        # "expected" direction of a finding instead of the actual reported one
        # (e.g. writing up a null/negative trial as if it showed benefit).
        abstract = a['summary'] if a['summary'] else "(no abstract)"
        articles_text += (
            f"\n[{i}] {a['title']} | {a['journal']} | {a['pub_date']}\n"
            f"    URL: {a['link']}\n"
            f"    {abstract}\n"
        )

    prompt = f"""You are the editor of NeuroDigest, a weekly literature briefing for practicing neurologists.

Read all the articles below and produce a full weekly neurology digest.
Return ONLY valid JSON, no markdown, no text outside the JSON.

Format:
{{
  "sections": [
    {{
      "topic": "Clinical area name (e.g. Multiple Sclerosis, Stroke, Parkinson's Disease, Epilepsy, Dementia, Headache, Neuromuscular, Neuro-oncology, etc.)",
      "headline": "One sentence — the most clinically significant finding in this area this week",
      "themes": [
        {{
          "title": "THEME TITLE IN CAPS (4-6 words)",
          "body": "2-3 short paragraphs. Direct, specialist-level. No filler. Cite as (Journal, year).",
          "implication": "One sentence starting with an action verb."
        }}
      ],
      "sources": [
        {{"n": 1, "title": "Article title", "journal": "Journal name", "url": "https://...", "doi": "10.xxxx/yyyy"}}
      ]
    }}
  ],
  "bottom_line": "Single most practice-changing sentence across ALL areas this week."
}}

Rules:
- Create one section per clinical area that has genuinely noteworthy findings this week
- If it's a busy week with many strong results across areas, include more sections (up to 8–10)
- If it's a quiet week, 2–3 well-developed sections are better than padding with minor findings
- Quality over quantity: only include a section if there is something clinically meaningful to say
- Only include areas that have at least 1 relevant article worth citing
- 1–3 themes per section depending on how much there is to say
- Plain prose, no markdown inside strings, no bullet hyphens
- Implication: action-oriented
- Sources: only articles you actually cite; include doi when you can extract it from the URL or know it

CRITICAL — reporting accuracy:
- State ONLY what the abstract text actually reports. Never assume, infer, or default
  to the "expected" or hypothesized direction of a result.
- If an abstract reports NO significant difference, a NEGATIVE trial, or net harm
  (e.g. more hemorrhage/adverse events), say so plainly. Do not describe it as showing
  benefit, efficacy, or an "extension" of benefit to a new population.
- If an abstract is truncated or too thin to tell what was actually found (e.g. it
  only states the study question, not the result), do NOT invent a result — either
  skip that article or explicitly note the finding is unclear from the available text.
- Every clinical claim about whether something worked, was safe, or changed an
  outcome must be traceable to an explicit statement in that abstract — not to what
  a reader might expect a trial like this to show.

Articles this week:
{articles_text}"""

    response = client.messages.create(
        model="claude-opus-4-7",
        max_tokens=16000,
        messages=[{"role": "user", "content": prompt}],
    )
    if not response.content:
        return {"sections": [], "bottom_line": "Synthesis unavailable this week."}
    raw = response.content[0].text.strip()
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"sections": [], "bottom_line": "Synthesis unavailable this week."}


def verify_digest_against_sources(
    digest_data: dict, articles: list[dict], client: anthropic.Anthropic
) -> dict:
    """
    Second pass, run after synthesize_all(): re-checks every theme's body/implication
    against the actual abstract text of the sources it cites, and rewrites anything
    that misrepresents a finding's direction or significance (e.g. describing a null
    or negative trial as showing benefit). Added 2026-09 after a subscriber flagged a
    digest that claimed thrombectomy "extended benefit" to a population where the
    cited trial actually found no significant difference and more hemorrhage.

    Returns the corrected digest_data, or the original unchanged if nothing needed
    fixing or the verification call itself fails (never block a send on this step
    erroring — fall back to the unverified digest rather than crash the run).
    """
    by_url = {a["link"]: a for a in articles if a.get("link")}

    cited_urls = set()
    for sec in digest_data.get("sections", []):
        for src in sec.get("sources", []):
            if src.get("url"):
                cited_urls.add(src["url"])

    sources_block = ""
    for url in cited_urls:
        art = by_url.get(url)
        if art:
            sources_block += f"\nURL: {url}\nTITLE: {art['title']}\nABSTRACT: {art['summary']}\n"

    if not sources_block:
        return digest_data

    prompt = f"""You are fact-checking a neurology newsletter before it goes out to subscribers,
including practicing physicians. Below is the generated digest (JSON) and the original
abstract text of every article it cites.

For every theme in every section, check whether "body" and "implication" accurately
reflect the direction and statistical significance actually reported in the matching
abstract(s) below — in particular whether a treatment/intervention is reported as
beneficial, harmful, or showing no significant difference. Do not accept a claim just
because it sounds plausible for this type of study; check it against the abstract text.

Common failure to catch: a trial that reports "no significant difference" or net harm
(e.g. more hemorrhage, more adverse events) being described in the digest as showing
benefit, efficacy, or an "extension" of benefit to a new population or subgroup. If you
find this, rewrite the theme to state the actual reported result.

If everything already matches the abstracts, return the digest JSON completely unchanged.
If something misrepresents a finding, rewrite ONLY that theme's "body" and "implication"
(and the section "headline" if it depends on the same claim) to match what the abstract
actually reports. Keep the same JSON structure, all other fields, and all other
sections/themes exactly as given.

Return ONLY the corrected digest JSON — no markdown fences, no commentary.

ORIGINAL ABSTRACTS:
{sources_block}

GENERATED DIGEST:
{json.dumps(digest_data)}"""

    try:
        response = client.messages.create(
            model="claude-opus-4-7",
            max_tokens=16000,
            messages=[{"role": "user", "content": prompt}],
        )
        if not response.content:
            return digest_data
        raw = response.content[0].text.strip()
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        corrected = json.loads(raw)
        if corrected.get("sections"):
            return corrected
    except Exception as e:
        print(f"  Verification pass failed, keeping unverified digest: {e}")
    return digest_data


# ── HTML email builder ────────────────────────────────────────────────────────
NAV   = "#1a1a2e"
ACC   = "#c0392b"
BODY  = "#222222"
BG    = "#f4f4f2"
WHITE = "#ffffff"

# Per-section accent palette — professional, muted, readable on white
SECTION_PALETTE = [
    "#c0392b",  # crimson      — Stroke / Neurocritical
    "#1a6b8a",  # cerulean     — MS / Neuroimmunology
    "#2d6a4f",  # forest       — Epilepsy / Genetics
    "#4a4080",  # indigo       — Dementia / Cognitive
    "#7b4500",  # amber-brown  — Movement Disorders
    "#1a5276",  # navy-teal    — Neurotrauma / Concussion
    "#6b3a6b",  # plum         — Neuroinfectious / Oncology
    "#3d6b41",  # sage         — Headache / Neuromuscular
]

# Guidelines Edition accent — dark gold, visually distinct from weekly digest
GUIDELINES_ACC = "#8b6914"

# ── Responsive CSS (injected into <head> of every email) ─────────────────────
# Classes used:
#   ep  → content cell          (padding 36px 48px → 20px sides on mobile)
#   eh  → header cell
#   ed  → date/edition td       (hidden on mobile)
#   hl  → section headline      (21px → 18px)
#   bt  → body paragraph        (15px → 16px, prevents iOS auto-zoom)
#   ta  → take-home dark block
#   ft  → footer cell
#   toc → table-of-contents cell
MOBILE_CSS = """
<style>
/* ── base reset for email clients ── */
img{max-width:100%!important;height:auto!important}
table{border-collapse:collapse}

@media only screen and (max-width:620px){
  /* outer wrapper */
  table[width="100%"]{width:100%!important}

  /* padding resets */
  .ep{padding-left:16px!important;padding-right:16px!important;padding-top:24px!important}
  .eh{padding:16px 16px!important}
  .ed{display:none!important}
  .ta{padding:24px 16px!important}
  .ft{padding:16px 16px!important}
  .toc{padding:14px 16px!important}

  /* typography */
  .hl{font-size:18px!important;line-height:1.35!important}
  .bt{font-size:16px!important;line-height:1.8!important}

  /* prevent text overflow on narrow screens */
  td,p,div,span{
    word-break:break-word!important;
    overflow-wrap:break-word!important;
    max-width:100%!important;
  }

  /* inner content table (color bar + text) */
  .ep table{width:100%!important}
  .ep table td:last-child{padding-left:14px!important}

  /* section headings inside guidelines */
  .sec-h{font-size:11px!important;letter-spacing:1.5px!important}
  .sec-b{font-size:14px!important;line-height:1.65!important}
  .rec-b{font-size:13px!important;line-height:1.65!important}
}
</style>"""


def ensure_unsubscribe(html: str, token: str, site_url: str) -> str:
    """
    Safety net: if the rendered HTML doesn't contain an unsubscribe link,
    inject one just before </body>. Called on every outbound email.
    """
    unsub_url  = f"{site_url}/api/unsubscribe?token={token}"
    manage_url = f"{site_url}/preferences?token={token}"
    if not token or unsub_url in html:
        return html
    inject = (
        f'<p style="text-align:center;font-size:13px;color:#555;'
        f'font-family:Helvetica,Arial,sans-serif;margin:0;padding:18px 48px;'
        f'background:#f5f5f3;border-top:2px solid #e0e0dc">'
        f'<strong style="color:#333;font-family:Georgia,serif">NeuroDigest</strong>'
        f' &nbsp;&middot;&nbsp; '
        f'<a href="{manage_url}" style="color:#555;text-decoration:none">Manage topics</a>'
        f' &nbsp;&middot;&nbsp; '
        f'<a href="{unsub_url}" style="color:#555;text-decoration:none">Unsubscribe</a>'
        f'</p>'
    )
    return html.replace("</body>", inject + "</body>")


def _preheader(text: str) -> str:
    """Hidden inbox-preview line. Soft-hyphen padding stops clients pulling body text."""
    safe   = (text or "")[:120]
    filler = "&#847;" * 60
    return (
        f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;'
        f'font-size:1px;line-height:1px;color:#1a1a2e">'
        f'{safe}{filler}'
        f'</div>'
    )


def topic_section_html(topic: str, data: dict, color: str = ACC) -> str:
    """
    Render one clinical-area section in professional journal style:
      • 4 px left accent bar (topic colour) — email-safe table-cell trick
      • Category label in small-caps above the headline
      • Body prose + implication callout
      • Sources as a clean inline footnote line
    """
    # ── Themes ────────────────────────────────────────────────────────────────
    themes_html = ""
    for th in data.get("themes", []):
        body_paras = "".join(
            f'<p class="bt" style="margin:0 0 13px;font-size:15px;line-height:1.8;'
            f'color:#2c2c2c;font-family:Georgia,\'Times New Roman\',serif">'
            f'{p.strip()}</p>'
            for p in th["body"].split("\n") if p.strip()
        )
        implication = th.get("implication", "")
        impl_html   = ""
        if implication:
            # Callout box: light tinted background + left rule
            impl_html = f"""
            <table width="100%" cellpadding="0" cellspacing="0" border="0"
                   style="margin:14px 0 4px">
              <tr>
                <td style="width:3px;background:{color}"></td>
                <td style="padding:10px 14px;background:#f7f7f5">
                  <p style="margin:0;font-size:13px;line-height:1.7;color:#444;
                            font-style:italic;
                            font-family:Georgia,'Times New Roman',serif">{implication}</p>
                </td>
              </tr>
            </table>"""

        theme_title = th.get("title", "")
        title_html  = ""
        if theme_title:
            title_html = (
                f'<p style="margin:0 0 8px;font-size:10px;font-weight:700;'
                f'letter-spacing:2px;text-transform:uppercase;color:{color};'
                f'font-family:Helvetica,Arial,sans-serif">{theme_title}</p>'
            )
        themes_html += f"""
        <div style="margin-bottom:24px">
          {title_html}
          {body_paras}
          {impl_html}
        </div>"""

    # ── Sources — clean inline footnote line ──────────────────────────────────
    sources_html = ""
    sources      = data.get("sources", [])
    if sources:
        links = []
        for s in sources:
            if not s.get("title") and not s.get("journal"):
                continue
            doi  = s.get("doi") or extract_doi(s.get("url", ""))
            href = f"https://doi.org/{doi}" if doi else s.get("url", "")
            label = s.get("journal") or s.get("title", "")
            if href:
                links.append(
                    f'<a href="{href}" style="color:{color};text-decoration:none;'
                    f'font-weight:600">{label}</a>'
                )
            else:
                links.append(
                    f'<span style="color:#999">{label}</span>'
                )
        if links:
            sources_html = (
                f'<p style="margin:18px 0 0;font-size:11px;color:#999;'
                f'font-family:Helvetica,Arial,sans-serif;line-height:1.6">'
                f'<span style="text-transform:uppercase;letter-spacing:1px;'
                f'font-size:9px;font-weight:700;color:#bbb">Sources&nbsp;&nbsp;</span>'
                + ' &nbsp;&middot;&nbsp; '.join(links)
                + '</p>'
            )

    # ── Section shell: left accent bar + content ──────────────────────────────
    return f"""
    <tr><td class="ep" style="padding:36px 48px 0">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <!-- Left accent bar (4 px, topic colour) -->
          <td style="width:4px;background:{color};border-radius:2px" width="4"></td>
          <!-- Content -->
          <td style="padding:2px 0 0 22px">
            <p style="margin:0 0 5px;font-size:10px;font-weight:700;letter-spacing:2.5px;
                      text-transform:uppercase;color:{color};
                      font-family:Helvetica,Arial,sans-serif">{topic}</p>
            <p class="hl" style="margin:0 0 20px;font-size:21px;font-weight:700;
                      color:{NAV};line-height:1.3;
                      font-family:Georgia,'Times New Roman',serif">
              {data.get('headline', '')}
            </p>
            {themes_html}
            {sources_html}
          </td>
        </tr>
      </table>
    </td></tr>
    <tr><td class="ep" style="padding:32px 48px 0">
      <div style="border-top:1px solid #e8e8e4"></div>
    </td></tr>"""


# Standing announcement appended to every weekly issue, after the Take-Home
# and before the footer. Added 2026-07 at the author's request — keep until
# told to remove it.
CLEAREEG_ANNOUNCEMENT_HTML = """
<tr><td class="ep" style="padding:28px 48px 0">
  <div style="border-top:1px solid #e8e8e4"></div>
</td></tr>
<tr><td style="padding:26px 48px;background:#faf9f7">
  <p style="margin:0 0 4px;font-size:15px;font-weight:700;color:#333;
            font-family:Georgia,'Times New Roman',serif">ClearEEG &mdash; now live</p>
  <p style="margin:0 0 14px;font-size:12px;font-style:italic;color:#888;
            font-family:Georgia,'Times New Roman',serif">A tool I've been building alongside NeuroDigest is ready.</p>
  <p style="margin:0 0 12px;font-size:13px;line-height:1.75;color:#555;
            font-family:Georgia,'Times New Roman',serif">ClearEEG puts a real EEG recording on screen. You page
    through it and mark what you see: circle a finding, measure how long a seizure lasts, count the background
    rhythm. Your read is checked against the expert annotations already attached to that recording in the
    research database it comes from &mdash; not against a model's own reading of the image &mdash; and explained
    afterward, with a built-in glossary to go back to when you need it.</p>
  <p style="margin:0 0 14px;font-size:13px;line-height:1.75;color:#555;
            font-family:Georgia,'Times New Roman',serif">It's aimed at residents, neurologists who don't read EEG
    daily, and EEG technicians.</p>
  <a href="https://cleareeg.com"
     style="font-size:13px;color:#0e7c5a;font-weight:700;text-decoration:none;
            font-family:Helvetica,Arial,sans-serif">Try ClearEEG &rarr;</a>
  <p style="margin:12px 0 0;font-size:10px;color:#aaa;line-height:1.6;
            font-family:Helvetica,Arial,sans-serif">Educational tool. Not a medical device.</p>
</td></tr>"""


def build_html_email(digest: dict, edition: int,
                     preferences_token: str = "", site_url: str = "",
                     also_this_week: list[dict] | None = None,
                     announcement_html: str = CLEAREEG_ANNOUNCEMENT_HTML) -> str:
    date_str      = datetime.now().strftime("%B %d, %Y")
    single_action = digest.get("bottom_line", "")
    preheader_txt = single_action or "Your weekly neurology literature briefing."
    section_list  = digest.get("sections", [])

    # Optional one-off note from the author, stored in digest_json["intro_note"].
    # First line is the bold lead-in, the rest the body. Absent in normal issues.
    intro_html = ""
    _note = (digest.get("intro_note") or "").strip()
    if _note:
        import html as _html
        _lead, _, _rest = _note.partition("\n")
        intro_html = (
            '<tr><td style="padding:22px 48px;background:#faf9f7;border-bottom:1px solid #e8e8e4">'
            '<p style="margin:0;font-size:15px;line-height:1.65;color:#333;'
            "font-family:Georgia,'Times New Roman',serif\">"
            f'<strong>{_html.escape(_lead)}</strong>'
            + (f'<br>{_html.escape(_rest.strip())}' if _rest.strip() else '')
            + '</p></td></tr>'
        )

    # ── Build section HTML ────────────────────────────────────────────────────
    sections = ""
    for i, sec in enumerate(section_list):
        color = SECTION_PALETTE[i % len(SECTION_PALETTE)]
        sections += topic_section_html(sec["topic"], sec, color=color)

    # ── Table of contents ─────────────────────────────────────────────────────
    toc_items = ""
    for i, sec in enumerate(section_list):
        color = SECTION_PALETTE[i % len(SECTION_PALETTE)]
        border = "border-bottom:1px solid #e8e8e4;" if i < len(section_list) - 1 else ""
        toc_items += (
            f'<div style="padding:10px 0;{border}">'
            f'<div style="font-size:9px;font-weight:700;letter-spacing:1.5px;'
            f'text-transform:uppercase;color:{color};font-family:Helvetica,Arial,sans-serif;'
            f'margin-bottom:3px">{sec["topic"]}</div>'
            f'<div style="font-size:13px;color:#333;font-family:Georgia,serif;'
            f'line-height:1.5">{sec.get("headline","")}</div>'
            f'</div>'
        )

    toc_html = ""
    if toc_items:
        toc_html = f"""
    <tr><td class="toc" style="padding:20px 32px;background:#f5f5f3;
                               border-bottom:1px solid #e4e4e0">
      <p style="margin:0 0 10px;font-size:9px;font-weight:700;letter-spacing:2.5px;
                text-transform:uppercase;color:#aaa;
                font-family:Helvetica,Arial,sans-serif">In This Issue</p>
      {toc_items}
    </td></tr>"""

    # ── "Also this week" teasers (only for topic-filtered subscribers) ────────
    also_html = ""
    if also_this_week:
        rows = ""
        for i, sec in enumerate(also_this_week):
            color = SECTION_PALETTE[(len(section_list) + i) % len(SECTION_PALETTE)]
            border = "border-bottom:1px solid #e8e8e4;" if i < len(also_this_week) - 1 else ""
            rows += (
                f'<div style="padding:10px 0;{border}">'
                f'<div style="font-size:9px;font-weight:700;letter-spacing:1.5px;'
                f'text-transform:uppercase;color:{color};font-family:Helvetica,Arial,sans-serif;'
                f'margin-bottom:3px">{sec["topic"]}</div>'
                f'<div style="font-size:13px;color:#555;font-family:Georgia,serif;'
                f'line-height:1.5">{sec.get("headline","")}</div>'
                f'</div>'
            )
        also_html = f"""
    <tr><td class="ep" style="padding:28px 32px 0">
      <div style="border-top:1px solid #e8e8e4"></div>
    </td></tr>
    <tr><td class="toc" style="padding:20px 32px 28px">
      <p style="margin:0 0 10px;font-size:9px;font-weight:700;letter-spacing:2.5px;
                text-transform:uppercase;color:#aaa;
                font-family:Helvetica,Arial,sans-serif">Also This Week</p>
      {rows}
    </td></tr>"""

    # ── Take-Home ─────────────────────────────────────────────────────────────
    action_html = ""
    if single_action:
        action_html = f"""
    <tr><td class="ta" style="padding:32px 48px;background:{NAV}">
      <p style="margin:0 0 10px;font-size:9px;font-weight:700;letter-spacing:2.5px;
                text-transform:uppercase;color:{ACC};
                font-family:Helvetica,Arial,sans-serif">This Week's Take-Home</p>
      <p class="bt" style="margin:0;font-size:17px;color:{WHITE};line-height:1.7;
                font-family:Georgia,'Times New Roman',serif;font-style:italic">
        {single_action}
      </p>
    </td></tr>"""

    # ── Footer links ──────────────────────────────────────────────────────────
    manage_link = (
        f'<a href="{site_url}/preferences?token={preferences_token}" '
        f'style="color:#999;text-decoration:none">Manage topics</a>'
        if preferences_token else ""
    )
    unsub_link = (
        f'<a href="{site_url}/api/unsubscribe?token={preferences_token}" '
        f'style="color:#999;text-decoration:none">Unsubscribe</a>'
        if preferences_token else ""
    )
    sep = ' &nbsp;&middot;&nbsp; ' if manage_link and unsub_link else ''

    # Social links with text
    social_links = (
        '<a href="https://www.facebook.com/profile.php?id=61589980587224" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">Facebook</a> '
        '<a href="https://www.instagram.com/neurodigest_official/" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">Instagram</a> '
        '<a href="https://x.com/drvincehealth" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">X</a>'
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NeuroDigest — {date_str}</title>
{MOBILE_CSS}
</head>
<body style="margin:0;padding:0;background:{BG};-webkit-text-size-adjust:100%">
{_preheader(preheader_txt)}
<table width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background:{BG};min-height:100%">
<tr><td align="center" style="padding:24px 8px">

  <table width="100%" cellpadding="0" cellspacing="0" border="0"
         style="max-width:640px;background:{WHITE};border:1px solid #ddddd8">

    <!-- ── Masthead ─────────────────────────────────────────────────────── -->
    <tr><td class="eh" style="padding:22px 48px 20px;background:{NAV}">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="vertical-align:bottom">
            <p style="margin:0;font-size:28px;font-weight:700;color:{WHITE};
                      letter-spacing:-0.5px;
                      font-family:Georgia,'Times New Roman',serif">NeuroDigest</p>
            <p style="margin:5px 0 0;font-size:10px;letter-spacing:2px;
                      text-transform:uppercase;color:{ACC};
                      font-family:Helvetica,Arial,sans-serif">
              Weekly Neurology Literature Briefing
            </p>
          </td>
          <td class="ed" align="right" style="vertical-align:bottom">
            <p style="margin:0;font-size:11px;color:#8888aa;
                      font-family:Helvetica,Arial,sans-serif">Edition #{edition}</p>
            <p style="margin:3px 0 0;font-size:11px;color:#8888aa;
                      font-family:Helvetica,Arial,sans-serif">{date_str}</p>
          </td>
        </tr>
      </table>
    </td></tr>
    <!-- Red rule below masthead -->
    <tr><td style="height:3px;background:{ACC};font-size:0;line-height:0">&nbsp;</td></tr>

    {intro_html}

    <!-- ── Table of contents ────────────────────────────────────────────── -->
    {toc_html}

    <!-- ── Clinical sections ────────────────────────────────────────────── -->
    {sections}

    <!-- ── Also this week ───────────────────────────────────────────────── -->
    {also_html}

    <tr><td style="padding:16px 0 0"></td></tr>

    <!-- ── Announcement (unrelated to this week's literature) ─────────────
         Kept ABOVE the Take-Home on purpose: this block is byte-identical in
         every issue, and Gmail collapses identical *trailing* content behind
         a "..." quote-trim button. Sitting before the Take-Home (which changes
         weekly) keeps it expanded by default. Don't move it back down. -->
    {announcement_html}

    <!-- ── Take-Home ────────────────────────────────────────────────────── -->
    {action_html}

    <!-- ── Footer ───────────────────────────────────────────────────────── -->
    <tr><td class="ft" style="padding:22px 48px;background:#f5f5f3;
                               border-top:2px solid #e0e0dc">
      <p style="margin:0;font-size:13px;color:#555;
                font-family:Helvetica,Arial,sans-serif;line-height:2;text-align:center">
        <strong style="color:#333;font-family:Georgia,'Times New Roman',serif">
          NeuroDigest
        </strong>
        &nbsp;&middot;&nbsp;
        {manage_link}{sep}{unsub_link}
      </p>
      <p style="margin:8px 0 0;font-size:16px;text-align:center;line-height:1">
        {social_links}
      </p>
    </td></tr>

  </table>
</td></tr>
</table>
</body>
</html>"""


def build_plain_text(digest: dict, edition: int) -> str:
    date_str = datetime.now().strftime("%B %d, %Y")
    out = f"NEURODIGEST — Edition #{edition} — {date_str}\n{'=' * 54}\n\n"
    if (digest.get("intro_note") or "").strip():
        out += digest["intro_note"].strip() + "\n\n" + "-" * 54 + "\n\n"
    for sec in digest.get("sections", []):
        topic = sec["topic"]
        out += f"{topic.upper()}\n{'-' * len(topic)}\n"
        out += f"{sec.get('headline', '')}\n\n"
        for th in sec.get("themes", []):
            out += f"{th['title']}\n{th['body']}\n"
            if th.get("implication"):
                out += f"→ {th['implication']}\n"
            out += "\n"
        if sec.get("sources"):
            out += "Sources:\n"
            for i, s in enumerate(sec["sources"], 1):
                doi  = s.get("doi") or extract_doi(s.get("url", ""))
                link = f"https://doi.org/{doi}" if doi else s.get("url", "")
                out += f"  {s.get('n', i)}. {s['title']} — {s['journal']}\n     {link}\n"
        out += "\n" + "—" * 54 + "\n\n"
    if digest.get("bottom_line"):
        out += f"THIS WEEK'S SINGLE ACTION\n{digest['bottom_line']}\n\n"
    out += f"neurodigest.io · Edition #{edition} · {date_str}\n"
    return out


# ── Supabase subscriber management ───────────────────────────────────────────
def fetch_supabase_subscribers() -> list[dict]:
    """Return confirmed subscribers [{email, topics, timezone}] from Supabase."""
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not key:
        return []
    try:
        from supabase import create_client
        sb = create_client(url, key)
        try:
            result = (
                sb.table("subscribers")
                  .select("email,topics,timezone")
                  .eq("status", "confirmed")
                  .execute()
            )
        except Exception:
            # timezone column might not exist yet — fall back without it
            result = (
                sb.table("subscribers")
                  .select("email,topics")
                  .eq("status", "confirmed")
                  .execute()
            )
        return result.data or []
    except Exception as e:
        print(f"  Supabase fetch error: {e}")
        return []


# ── Timezone-aware filtering ──────────────────────────────────────────────────

# Timezones considered "European" for the 14:00 delivery target.
# All others receive the digest any time during their local Monday.
_EUROPEAN_TZ_PREFIXES = ("Europe/", "Atlantic/Azores", "Atlantic/Canary",
                          "Atlantic/Madeira", "Africa/Ceuta")

def _is_european(tz_str: str) -> bool:
    return any(tz_str.startswith(p) for p in _EUROPEAN_TZ_PREFIXES)


def filter_for_monday_send(subscribers: list[dict]) -> list[dict]:
    """Return all subscribers — time window removed, cron handles scheduling."""
    return list(subscribers)


# ── Notion integration ────────────────────────────────────────────────────────

def _notion_query_urls(extra_filter: dict | None = None) -> set[str]:
    """Paginate the Notion articles DB and return the set of URLs present, optionally filtered."""
    notion_token = os.getenv("NOTION_TOKEN", "")
    notion_db_id = os.getenv("NOTION_DATABASE_ID", "")
    if not notion_token or not notion_db_id:
        return set()

    import urllib.request as _req
    urls: set[str] = set()
    has_more, start_cursor = True, None
    while has_more:
        payload: dict = {"page_size": 100}
        if extra_filter:
            payload["filter"] = extra_filter
        if start_cursor:
            payload["start_cursor"] = start_cursor
        req = _req.Request(
            f"https://api.notion.com/v1/databases/{notion_db_id}/query",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {notion_token}",
                     "Notion-Version": "2022-06-28",
                     "Content-Type": "application/json"}
        )
        try:
            with _req.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
        except Exception as e:
            print(f"  Could not query Notion URLs: {e}")
            break
        for p in resp.get("results", []):
            url = p["properties"].get("URL", {}).get("url", "") or ""
            if url:
                urls.add(normalize_url(url))
        has_more = resp.get("has_more", False)
        start_cursor = resp.get("next_cursor")
    return urls


def get_all_notion_urls() -> set[str]:
    """Every URL already present in Notion, regardless of status — used to avoid duplicate pages."""
    return _notion_query_urls()


def get_notion_used_mail_urls() -> set[str]:
    """URLs already covered by a previous newsletter (Status=Used, Use for contains Mail)."""
    return _notion_query_urls({
        "and": [
            {"property": "Status", "select": {"equals": "Used"}},
            {"property": "Use for", "multi_select": {"contains": "Mail"}},
        ]
    })


def save_articles_to_notion(digest_data: dict) -> int:
    """
    Save synthesized articles to the Notion NeuroDigest Articles database.
    Each article from each section is saved with topic, journal, summary, URL.
    Skips articles whose URL already exists in Notion, to avoid duplicate pages.
    Returns number of articles saved.
    """
    notion_token = os.getenv("NOTION_TOKEN", "")
    notion_db_id = os.getenv("NOTION_DATABASE_ID", "")
    if not notion_token or not notion_db_id:
        print("  ❌ Notion credentials not set — skipping.")
        return 0

    import urllib.request as _req
    week_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    saved = 0
    existing_urls = get_all_notion_urls()
    sections = digest_data.get("sections", [])
    print(f"  Processing {len(sections)} sections...")

    for section in sections:
        topic    = section.get("topic", "Other")
        # sources are at section level, themes contain the body text
        themes_body = " ".join(t.get("body", "") for t in section.get("themes", []))[:2000]
        sources = section.get("sources", [])
        print(f"    [{topic}] {len(sources)} sources")
        for source in sources:
            title   = source.get("title", "").strip()
            journal = source.get("journal", "").strip()
            url     = source.get("url", "") or ""
            doi     = source.get("doi", "")
            if doi and not url:
                url = f"https://doi.org/{doi}"
            summary = themes_body

            if not title:
                continue
            if url and url in existing_urls:
                continue  # already in Notion — skip to avoid a duplicate page

            # Map topic to Notion select option
            topic_map = {
                "multiple sclerosis": "Multiple Sclerosis",
                "stroke": "Stroke",
                "parkinson": "Parkinson's Disease",
                "epilepsy": "Epilepsy",
                "dementia": "Dementia",
                "headache": "Headache",
                "neuromuscular": "Neuromuscular",
                "neuro-oncology": "Neuro-Oncology",
                "neuroinflammation": "Neuroinflammation",
            }
            notion_topic = "Other"
            for key, val in topic_map.items():
                if key in topic.lower():
                    notion_topic = val
                    break
            if notion_topic == "Other":
                notion_topic = topic[:100]

            page = {
                "parent": {"database_id": notion_db_id},
                "properties": {
                    "Nome":      {"title": [{"text": {"content": title[:200]}}]},
                    "Journal":   {"select": {"name": journal[:100] if journal else "Unknown"}},
                    "Topic":     {"select": {"name": notion_topic}},
                    "Summary":   {"rich_text": [{"text": {"content": summary}}]},
                    "URL":       {"url": url if url else None},
                    "Week":      {"date": {"start": week_str}},
                    "Use for":   {"multi_select": [{"name": "Mail"}]},
                    "Status":    {"select": {"name": "Used"}},
                }
            }
            # Remove URL if empty (Notion doesn't accept null url)
            if not url:
                del page["properties"]["URL"]

            try:
                data = json.dumps(page).encode()
                request = _req.Request(
                    "https://api.notion.com/v1/pages",
                    data=data, method="POST"
                )
                request.add_header("Authorization", f"Bearer {notion_token}")
                request.add_header("Notion-Version", "2022-06-28")
                request.add_header("Content-Type", "application/json")
                with _req.urlopen(request) as r:
                    if r.status == 200:
                        saved += 1
                        if url:
                            existing_urls.add(url)  # avoid a second page for the same URL later in this same run
            except Exception as e:
                print(f"  Notion error for '{title[:50]}': {e}")

    return saved


# ── Deduplication helpers ─────────────────────────────────────────────────────

def get_already_sent(sb, digest_id: int) -> set[str]:
    """Return set of emails that already have a sends_log entry for this digest."""
    try:
        rows = (
            sb.table("sends_log")
              .select("email")
              .eq("digest_id", digest_id)
              .execute()
        )
        return {r["email"] for r in (rows.data or [])}
    except Exception as e:
        print(f"  Could not read sends_log: {e}")
        return set()


def log_sends(sb, emails: list[str], digest_id: int) -> None:
    """Insert sends_log rows; ignore conflicts (UNIQUE constraint is the guard)."""
    if not emails:
        return
    try:
        sb.table("sends_log").upsert(
            [{"email": e, "digest_id": digest_id} for e in emails],
            on_conflict="email,digest_id",
            ignore_duplicates=True,
        ).execute()
    except Exception as e:
        print(f"  Could not write sends_log: {e}")


# ── Digest persistence (generate once, reuse across hourly runs) ──────────────

def get_todays_digest(sb) -> dict | None:
    """
    Return the digest row already generated today, or None if not yet created.
    Returns: {id, edition_num, subject, html, plain, digest_json}
    """
    today_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
    today_end   = datetime.now(timezone.utc).strftime("%Y-%m-%dT23:59:59+00:00")
    try:
        rows = (
            sb.table("digests")
              .select("id,edition_num,subject,html,plain,digest_json")
              .gte("sent_at", today_start)
              .lte("sent_at", today_end)
              .order("sent_at", desc=True)
              .limit(1)
              .execute()
        )
        if rows.data:
            return rows.data[0]
    except Exception as e:
        print(f"  Could not query today's digest: {e}")
    return None


def save_digest_to_supabase(sb, subject: str, html: str, plain: str,
                             edition_num: int, digest_data: dict) -> int | None:
    """
    Persist the generated digest (including structured JSON for per-subscriber
    topic filtering in subsequent hourly runs) and return its Supabase row id.
    """
    try:
        row = sb.table("digests").insert({
            "subject":     subject,
            "html":        html,
            "plain":       plain,
            "edition_num": edition_num,
            "digest_json": json.dumps(digest_data),   # enables personalisation on all runs
        }).execute()
        if row.data:
            return row.data[0]["id"]
    except Exception as e:
        print(f"  Could not save digest to Supabase: {e}")
    return None


def generate_preferences_token(email: str) -> str:
    """7-day JWT for the subscriber's Manage-topics link."""
    secret = os.getenv("JWT_SECRET", "")
    if not secret:
        return ""
    try:
        import jwt
        payload = {
            "sub":     email,
            "purpose": "preferences",
            "exp":     datetime.now(timezone.utc) + timedelta(days=7),
        }
        return jwt.encode(payload, secret, algorithm="HS256")
    except Exception:
        return ""


def filter_digest_for_subscriber(
    digest: dict, topics: list[str]
) -> tuple[dict, list[dict]]:
    """
    Filter the digest to the subscriber's chosen topics.

    Returns:
        (personalized_digest, excluded_sections)
        excluded_sections — the sections not shown, used for "Also this week" teasers.
        If topics is empty (subscriber chose all), excluded is always [].
    """
    if not topics:
        return digest, []
    lc = [t.lower() for t in topics]
    all_sections = digest.get("sections", [])
    included = [
        sec for sec in all_sections
        if any(t in sec["topic"].lower() or sec["topic"].lower() in t for t in lc)
    ]
    if not included:
        # No match — send full digest, nothing to tease
        return digest, []
    excluded = [sec for sec in all_sections if sec not in included]
    return {**digest, "sections": included}, excluded


def send_personalized_via_resend(
    subscribers: list[dict],
    digest: dict,
    edition: int,
    *,
    sb=None,
    digest_id: int | None = None,
    already_sent: set[str] | None = None,
) -> bool:
    """
    Send per-subscriber personalized emails via Resend.

    When sb + digest_id are provided the function:
      - skips subscribers already in sends_log for this digest_id
      - logs newly sent addresses to sends_log after each successful send

    already_sent: pre-fetched set of emails to skip (avoids a DB round-trip per
                  subscriber; pass get_already_sent(sb, digest_id) before calling).
    """
    api_key   = os.getenv("RESEND_API_KEY")
    site_url  = os.getenv("SITE_URL", "https://neuro-digest-phi.vercel.app")
    from_addr = os.getenv("RESEND_FROM", "NeuroDigest <onboarding@resend.dev>")
    if not api_key:
        return False
    try:
        import resend
        resend.api_key = api_key
    except ImportError:
        print("  resend package not installed — run: pip install resend")
        return False

    date_str   = datetime.now().strftime("%B %d, %Y")
    subject    = f"NeuroDigest — {date_str}"
    sent       = 0
    skipped    = 0
    sent_addrs: list[str] = []

    skip_set = already_sent or set()

    for sub in subscribers:
        email  = sub["email"]
        topics = sub.get("topics") or []

        # ── Deduplication: skip if already sent this digest ───────────────────
        if email in skip_set:
            skipped += 1
            continue

        token                  = generate_preferences_token(email)
        personalized, excluded = filter_digest_for_subscriber(digest, topics)
        # Show "Also This Week" teasers only when subscriber chose 1–2 topics
        # (email would otherwise feel thin); with 3+ topics the content is already rich
        show_also = excluded if len(topics) <= 2 else []
        html      = build_html_email(
                        personalized, edition,
                        preferences_token=token, site_url=site_url,
                        also_this_week=show_also,
                    )
        html      = ensure_unsubscribe(html, token, site_url)
        plain     = build_plain_text(personalized, edition)

        try:
            resend.Emails.send({
                "from":    from_addr,
                "to":      email,
                "subject": subject,
                "html":    html,
                "text":    plain,
            })
            sent += 1
            sent_addrs.append(email)
            skip_set.add(email)        # guard against duplicate entries in input list
            time.sleep(0.25)
        except Exception as e:
            print(f"  Resend error ({email}): {e}")

    # ── Log successful sends to deduplication table ───────────────────────────
    if sb and digest_id and sent_addrs:
        log_sends(sb, sent_addrs, digest_id)

    total = len(subscribers)
    print(f"  Sent {sent}/{total} personalized emails via Resend "
          f"(skipped {skipped} already-sent)")
    return sent > 0


# ── Email sending ─────────────────────────────────────────────────────────────
def send_via_mailchimp(html_body: str, plain_body: str, edition: int) -> bool:
    """Create and send a Mailchimp campaign to all subscribers."""
    api_key = os.getenv("MAILCHIMP_API_KEY")
    list_id = os.getenv("MAILCHIMP_LIST_ID")
    dc      = os.getenv("MAILCHIMP_DC", "us14")
    if not all([api_key, list_id]):
        return False

    base    = f"https://{dc}.api.mailchimp.com/3.0"
    auth    = ("anystring", api_key)
    date_str = datetime.now().strftime("%B %d, %Y")
    subject = f"NeuroDigest — {date_str}"

    # 1. Create campaign
    campaign = requests.post(f"{base}/campaigns", auth=auth, json={
        "type": "regular",
        "recipients": {"list_id": list_id},
        "settings": {
            "subject_line": subject,
            "from_name":    "NeuroDigest",
            "reply_to":     os.getenv("EMAIL_SENDER", "vincenzolate95l@gmail.com"),
            "title":        subject,
        },
    }).json()

    campaign_id = campaign.get("id")
    if not campaign_id:
        print(f"  Mailchimp campaign creation failed: {campaign}")
        return False

    # 2. Set content
    requests.put(f"{base}/campaigns/{campaign_id}/content", auth=auth, json={
        "html":      html_body,
        "plain_text": plain_body,
    })

    # 3. Send
    r = requests.post(f"{base}/campaigns/{campaign_id}/actions/send", auth=auth)
    if r.status_code == 204:
        print(f"  Mailchimp campaign sent to all subscribers (edition #{edition})")
        return True
    else:
        print(f"  Mailchimp send failed: {r.status_code} {r.text[:200]}")
        return False


def send_email(html_body: str, plain_body: str, edition: int) -> None:
    if send_via_mailchimp(html_body, plain_body, edition):
        return
    # Fallback: Gmail SMTP to self
    sender   = os.getenv("EMAIL_SENDER")
    password = os.getenv("EMAIL_PASSWORD")
    if not all([sender, password]):
        print("  No email credentials configured.")
        return
    date_str = datetime.now().strftime("%B %d, %Y")
    msg = MIMEMultipart("alternative")
    msg["From"]    = f"NeuroDigest <{sender}>"
    msg["To"]      = sender
    msg["Subject"] = f"NeuroDigest #{edition} — {date_str}"
    msg.attach(MIMEText(plain_body, "plain"))
    msg.attach(MIMEText(html_body,  "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, password)
        server.sendmail(sender, sender, msg.as_string())
    print(f"  Sent via Gmail to {sender}")


# ── Monthly Guidelines Edition ────────────────────────────────────────────────

# Fixed monthly rotation — January = index 0, February = index 1, …
# 12 topics, one per month, cycling each year.
GUIDELINES_ROTATION = [
    "Stroke",                                    # January
    "Multiple Sclerosis",                         # February
    "Parkinson's Disease",                        # March
    "Epilepsy",                                   # April
    "Headache and Migraine",                      # May
    "Neuroinfectious Disease",                    # June  (dementia rimossa temporaneamente)
    "Neuromuscular Disease",                      # July
    "Neuro-oncology",                             # August
    "Neuroinflammation and Neuroimmunology",      # September
    "Movement Disorders",                         # October
    "Neurocritical Care",                         # November
    "Neurogenetics",                              # December
]


def is_last_monday_of_month() -> bool:
    """True if today (UTC) is the last Monday of the current calendar month."""
    today = datetime.now(timezone.utc)
    if today.weekday() != 0:   # 0 = Monday
        return False
    return (today + timedelta(days=7)).month != today.month


def guideline_sent_this_month(sb) -> bool:
    """Return True if a guidelines edition was already sent during the current month."""
    try:
        now   = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        rows  = (
            sb.table("guidelines_log")
              .select("id")
              .gte("sent_at", start)
              .limit(1)
              .execute()
        )
        return bool(rows.data)
    except Exception:
        return False


def guidelines_topic_this_month() -> str:
    """Return the guidelines topic scheduled for the current calendar month."""
    month_index = datetime.now().month - 1   # 0-based
    return GUIDELINES_ROTATION[month_index % len(GUIDELINES_ROTATION)]


def synthesize_guideline(
    macro_topic: str,
    client: anthropic.Anthropic,
    already_sent: list[str] | None = None,
) -> dict | None:
    """
    Ask Claude to:
      1. Pick a specific condition / syndrome within macro_topic that has NOT been
         covered before (already_sent list passed in from the guidelines_log table).
      2. Produce a focused, practice-ready guidelines synthesis for that specific topic.
    """
    exclusion_block = ""
    if already_sent:
        exclusion_list = "\n".join(f"  - {t}" for t in already_sent)
        exclusion_block = f"""
IMPORTANT — the following sub-topics have already been covered in previous editions.
Do NOT choose any of them. Pick something meaningfully different:
{exclusion_list}
"""

    prompt = f"""You are the editor of NeuroDigest, producing a special Monthly Guidelines Edition for practicing neurologists.

The broad area for this month is: {macro_topic}
{exclusion_block}
Step 1 — choose a SPECIFIC condition, syndrome, or clinical scenario within that area that:
  • has published clinical practice guidelines or consensus statements from an authoritative body
  • is genuinely encountered in neurology practice
  • is specific enough that a focused synthesis is meaningful
  • Examples of the right level of specificity: Parsonage-Turner syndrome, NMOSD-AQP4,
    convulsive status epilepticus, PSP, CADASIL, myasthenic crisis, GBS (AIDP),
    LGI1 encephalitis, Huntington's disease, hereditary spastic paraplegia, etc.

Step 2 — write a comprehensive, practice-ready synthesis of current guidelines for that specific topic.

Return ONLY valid JSON, no markdown, no text outside the JSON.

Format:
{{
  "macro_topic": "{macro_topic}",
  "specific_topic": "Name of the specific condition / syndrome you chose",
  "guideline_headline": "One sentence — the single most practice-relevant recommendation from current guidelines",
  "themes": [
    {{
      "title": "THEME TITLE IN CAPS (e.g. WHEN TO SUSPECT, DIAGNOSTIC WORKUP, FIRST-LINE TREATMENT, MONITORING, SPECIAL POPULATIONS)",
      "body": "2–3 short paragraphs synthesizing current guideline recommendations. Cite issuing body and year in parentheses, e.g. (AAN, 2023). Direct, specialist-level prose. No bullet points.",
      "implication": "One concrete clinical action starting with an action verb."
    }}
  ],
  "key_recommendations": [
    "Specific, actionable recommendation — cite guideline body and year"
  ],
  "sources": [
    {{
      "title": "Full guideline title",
      "issuing_body": "AAN / EAN / AHA-ASA / ECTRIMS / ESO / ENMC / etc.",
      "year": "2023",
      "doi": "10.xxxx/yyyy",
      "url": "https://..."
    }}
  ],
  "bottom_line": "The single most important practice change from current guidelines."
}}

Rules:
- Cite only real, published guidelines or consensus statements
- 3–5 themes covering recognition, workup, treatment, and monitoring
- Key recommendations: 4–6 items, concrete and numbered
- If the most recent guideline is from 2021 or earlier, note that updated guidance may be pending
- Write at the level of a senior neurology resident or consultant
- Include real DOIs and URLs where you know them; if uncertain, set to ""
"""
    response = client.messages.create(
        model="claude-opus-4-7",
        max_tokens=8000,
        messages=[{"role": "user", "content": prompt}],
    )
    if not response.content:
        return None
    raw = response.content[0].text.strip()
    raw = re.sub(r"^```[a-z]*\n?", "", raw)
    raw = re.sub(r"\n?```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def build_guidelines_html_email(
    guideline: dict,
    token: str = "",
    site_url: str = "",
    **kwargs,
) -> str:
    """Build HTML for a Monthly Guidelines Edition email (gold accent, distinct from weekly)."""
    date_str     = datetime.now().strftime("%B %d, %Y")
    macro_topic  = guideline.get("macro_topic", guideline.get("topic", "Neurology"))
    specific     = guideline.get("specific_topic", macro_topic)
    color        = GUIDELINES_ACC

    # Themes
    themes_html = ""
    for th in guideline.get("themes", []):
        body_paras = "".join(
            f'<p class="bt" style="margin:0 0 13px 0;font-size:15px;line-height:1.8;color:#2c2c2c;'
            f'font-family:Georgia,\'Times New Roman\',serif">{p.strip()}</p>'
            for p in th["body"].split("\n") if p.strip()
        )
        impl = th.get("implication", "")
        impl_html = ""
        if impl:
            impl_html = f"""
            <table width="100%" cellpadding="0" cellspacing="0" border="0"
                   style="margin:14px 0 4px">
              <tr>
                <td style="width:3px;background:{color}"></td>
                <td style="padding:10px 14px;background:#f7f7f5">
                  <p style="margin:0;font-size:13px;line-height:1.7;color:#444;
                            font-style:italic;
                            font-family:Georgia,'Times New Roman',serif">{impl}</p>
                </td>
              </tr>
            </table>"""
        themes_html += f"""
        <div style="margin-bottom:28px">
          <p class="sec-h" style="margin:0 0 10px 0;font-size:11px;font-weight:700;letter-spacing:2px;
                    color:{color};text-transform:uppercase;
                    font-family:Helvetica,Arial,sans-serif">{th['title']}</p>
          {body_paras}
          {impl_html}
        </div>"""

    # Key recommendations box
    recs = guideline.get("key_recommendations", [])
    recs_html = ""
    if recs:
        rec_items = "".join(
            f'<li class="rec-b" style="margin:0 0 10px 0;font-size:15px;color:#333;line-height:1.7;'
            f'font-family:Helvetica,Arial,sans-serif;word-break:break-word">{r}</li>'
            for r in recs
        )
        recs_html = f"""
        <div style="margin:24px 0 0 0;padding:20px 24px;background:#fdf8ee;
                    border:1px solid #dfc97a">
          <p style="margin:0 0 12px 0;font-size:10px;font-weight:700;letter-spacing:2px;
                    text-transform:uppercase;color:{color};
                    font-family:Helvetica,Arial,sans-serif">Key Recommendations</p>
          <ol style="margin:0;padding:0 0 0 20px">{rec_items}</ol>
        </div>"""

    # Sources — block layout (no width:1% table, avoids vertical-text on mobile)
    sources = guideline.get("sources", [])
    sources_html = ""
    if sources:
        items = ""
        for s in sources:
            doi    = s.get("doi", "")
            url    = s.get("url", "")
            href   = f"https://doi.org/{doi}" if doi else url
            issuer = f"{s.get('issuing_body', '')} {s.get('year', '')}".strip()
            title_text = s.get("title", "")
            if href:
                issuer_html = (
                    f'<a href="{href}" style="font-size:10px;font-weight:700;'
                    f'letter-spacing:1px;text-transform:uppercase;color:{color};'
                    f'font-family:Helvetica,Arial,sans-serif;text-decoration:none">'
                    f'{issuer}</a>'
                )
            else:
                issuer_html = (
                    f'<span style="font-size:10px;font-weight:700;letter-spacing:1px;'
                    f'text-transform:uppercase;color:#aaa;'
                    f'font-family:Helvetica,Arial,sans-serif">{issuer}</span>'
                )
            items += (
                f'<div style="margin:0 0 9px 0;line-height:1.5">'
                f'{issuer_html}'
                f'<span style="font-size:10px;color:#ccc;'
                f'font-family:Helvetica,Arial,sans-serif"> &mdash; </span>'
                f'<span style="font-size:12px;color:#666;'
                f'font-family:Helvetica,Arial,sans-serif">{title_text}</span>'
                f'</div>'
            )
        sources_html = f"""
        <div style="margin-top:20px;padding-top:14px;border-top:1px solid #e8e4d8">
          <p style="margin:0 0 10px;font-size:9px;font-weight:700;letter-spacing:2px;
                    text-transform:uppercase;color:#bbb;
                    font-family:Helvetica,Arial,sans-serif">Sources</p>
          {items}
        </div>"""

    manage_link   = (
        f'<a href="{site_url}/preferences?token={token}" '
        f'style="color:#999;text-decoration:none">Manage topics</a>'
        if token else ""
    )
    unsub_link    = (
        f'<a href="{site_url}/api/unsubscribe?token={token}" '
        f'style="color:#999;text-decoration:none">Unsubscribe</a>'
        if token else ""
    )
    sep           = ' &nbsp;&middot;&nbsp; ' if manage_link and unsub_link else ''
    social_links  = (
        '<a href="https://www.facebook.com/profile.php?id=61589980587224" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">Facebook</a> '
        '<a href="https://www.instagram.com/neurodigest_official/" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">Instagram</a> '
        '<a href="https://x.com/drvincehealth" '
        'target="_blank" style="color:#888;text-decoration:none;margin:0 8px;font-size:13px;font-weight:600">X</a>'
    )
    visuals_block = kwargs.get("visuals_block", "")
    preheader_txt = guideline.get("bottom_line") or f"Guidelines Edition — {specific}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NeuroDigest Guidelines — {specific}</title>
{MOBILE_CSS}
</head>
<body style="margin:0;padding:0;background:{BG};-webkit-text-size-adjust:100%">
{_preheader(preheader_txt)}
<table width="100%" cellpadding="0" cellspacing="0" border="0"
       style="background:{BG};min-height:100%">
<tr><td align="center" style="padding:24px 8px">

  <table width="100%" cellpadding="0" cellspacing="0" border="0"
         style="max-width:640px;background:{WHITE};border:1px solid #ddddd8">

    <!-- ── Masthead ─────────────────────────────────────────────────────── -->
    <tr><td class="eh" style="padding:22px 48px 20px;background:{NAV}">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="vertical-align:bottom">
            <p style="margin:0;font-size:28px;font-weight:700;color:{WHITE};
                      letter-spacing:-0.5px;
                      font-family:Georgia,'Times New Roman',serif">NeuroDigest</p>
            <p style="margin:5px 0 0;font-size:10px;letter-spacing:2px;
                      text-transform:uppercase;color:{color};
                      font-family:Helvetica,Arial,sans-serif">
              Guidelines Edition &nbsp;&middot;&nbsp; {macro_topic}
            </p>
          </td>
          <td class="ed" align="right" style="vertical-align:bottom">
            <p style="margin:0;font-size:11px;color:#8888aa;
                      font-family:Helvetica,Arial,sans-serif">{date_str}</p>
          </td>
        </tr>
      </table>
    </td></tr>
    <!-- Gold rule below masthead -->
    <tr><td style="height:3px;background:{color};font-size:0;line-height:0">&nbsp;</td></tr>

    <!-- ── Topic intro block ────────────────────────────────────────────── -->
    <tr><td class="toc" style="padding:20px 48px;background:#fdf8ee;
                               border-bottom:1px solid #e8e4d8">
      <p style="margin:0 0 4px;font-size:9px;font-weight:700;letter-spacing:2.5px;
                text-transform:uppercase;color:#c8a840;
                font-family:Helvetica,Arial,sans-serif">This Month's Focus</p>
      <p style="margin:0;font-size:13px;color:#555;font-family:Helvetica,Arial,sans-serif;
                line-height:1.6">{specific}</p>
    </td></tr>

    <!-- ── Headline + content ───────────────────────────────────────────── -->
    <tr><td class="ep" style="padding:36px 48px 0">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="width:4px;background:{color};border-radius:2px" width="4"></td>
          <td style="padding:2px 0 0 22px">
            <p class="hl" style="margin:0 0 22px;font-size:21px;font-weight:700;color:{NAV};
                      line-height:1.3;font-family:Georgia,'Times New Roman',serif">
              {guideline.get('guideline_headline', '')}
            </p>
            {themes_html}
            {recs_html}
            {sources_html}
          </td>
        </tr>
      </table>
    </td></tr>

    <!-- ── Visual summary ───────────────────────────────────────────────── -->
    {visuals_block}

    <tr><td style="padding:16px 0 0"></td></tr>

    <!-- ── Take-Home ────────────────────────────────────────────────────── -->
    <tr><td class="ta" style="padding:32px 48px;background:{NAV}">
      <p style="margin:0 0 10px;font-size:9px;font-weight:700;letter-spacing:2.5px;
                text-transform:uppercase;color:{color};
                font-family:Helvetica,Arial,sans-serif">This Month's Guideline Take-Home</p>
      <p class="bt" style="margin:0;font-size:17px;color:{WHITE};line-height:1.7;
                font-family:Georgia,'Times New Roman',serif;font-style:italic">
        {guideline.get('bottom_line', '')}
      </p>
    </td></tr>

    <!-- ── Footer ───────────────────────────────────────────────────────── -->
    <tr><td class="ft" style="padding:22px 48px;background:#f5f5f3;
                               border-top:2px solid #e0e0dc">
      <p style="margin:0;font-size:13px;color:#555;
                font-family:Helvetica,Arial,sans-serif;line-height:2;text-align:center">
        <strong style="color:#333;font-family:Georgia,'Times New Roman',serif">
          NeuroDigest
        </strong>
        &nbsp;&middot;&nbsp;
        {manage_link}{sep}{unsub_link}
      </p>
      <p style="margin:8px 0 0;font-size:16px;text-align:center;line-height:1">
        {social_links}
      </p>
    </td></tr>

  </table>
</td></tr>
</table>
</body>
</html>"""


def _month_start_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def generate_guidelines_preview(sb, client: anthropic.Anthropic) -> int | None:
    """
    Synthesize this month's Guidelines Edition and save it with approved=False.
    NEVER sends to subscribers — the preview email to the owner is sent separately
    (preview_send.py) and the real send only happens after the APPROVE click.
    If a guidelines digest already exists this month it is reused, not regenerated.
    """
    try:
        existing = (
            sb.table("digests")
              .select("id")
              .gte("sent_at", _month_start_iso())
              .like("subject", "NeuroDigest Guidelines%")
              .order("sent_at", desc=True)
              .limit(1)
              .execute()
        )
        if existing.data:
            print(f"  Guidelines digest already generated this month "
                  f"(id={existing.data[0]['id']}) — reusing, not regenerating.")
            return existing.data[0]["id"]
    except Exception as e:
        print(f"  Could not check for an existing guidelines digest: {e}")
        return None

    macro = guidelines_topic_this_month()
    print(f"  Guidelines macro topic this month: {macro}")

    already_sent_topics: list[str] = []
    try:
        log = sb.table("guidelines_log").select("specific_topic").execute()
        already_sent_topics = [r["specific_topic"] for r in (log.data or [])]
        if already_sent_topics:
            print(f"  Already sent: {', '.join(already_sent_topics)}")
    except Exception as e:
        print(f"  Could not fetch guidelines log: {e}")

    print("  Synthesizing guidelines with Claude...")
    data = synthesize_guideline(macro, client, already_sent=already_sent_topics)
    if not data:
        print("  Synthesis failed — no guidelines preview generated")
        return None

    specific = data.get("specific_topic", macro)
    subject  = f"NeuroDigest Guidelines — {specific}"
    site_url = os.getenv("SITE_URL", "https://neuro-digest-phi.vercel.app")
    html_gl  = build_guidelines_html_email(data, site_url=site_url)
    try:
        res = sb.table("digests").insert({
            "subject":     subject,
            "html":        html_gl,
            "plain":       f"NeuroDigest Guidelines — {specific}\n\n{data.get('bottom_line', '')}",
            "digest_json": json.dumps(data),
            "approved":    False,
        }).execute()
        digest_id = res.data[0]["id"] if res.data else None
        print(f"  Guidelines preview saved (id={digest_id}, approved=False): {specific}")
        return digest_id
    except Exception as e:
        print(f"  Could not save guidelines digest to Supabase: {e}")
        return None


def send_guidelines_edition(subscribers: list[dict], sb) -> None:
    """
    Send the Monthly Guidelines Edition — ONLY the digest the owner has approved.
    Never synthesizes here: the content sent is exactly the one previewed.
    Without an approved guidelines digest from this month, nothing is sent and
    the owner gets a reminder email.
    """
    api_key   = os.getenv("RESEND_API_KEY")
    site_url  = os.getenv("SITE_URL", "https://neuro-digest-phi.vercel.app")
    from_addr = os.getenv("RESEND_FROM", "NeuroDigest <digest@neuro-digest.com>")
    if not api_key:
        print("  No RESEND_API_KEY — skipping Guidelines Edition")
        return

    import resend
    resend.api_key = api_key

    if guideline_sent_this_month(sb):
        print("  Guidelines Edition already sent this month — nothing to do.")
        return

    try:
        rows = (
            sb.table("digests")
              .select("id,subject,approved,digest_json,sent_at")
              .order("sent_at", desc=True)
              .limit(1)
              .execute()
        )
    except Exception as e:
        print(f"  ❌ Could not check guidelines approval: {e} — NOT sending.")
        return

    row = rows.data[0] if rows.data else None
    is_this_months_guideline = bool(
        row
        and (row.get("subject") or "").startswith("NeuroDigest Guidelines")
        and (row.get("sent_at") or "") >= _month_start_iso()[:19]
    )
    if not is_this_months_guideline:
        print("  ❌ No guidelines preview generated this month — NOT sending.")
        send_approval_reminder(None, label="Guidelines Edition")
        return
    if not row.get("approved"):
        print("  Guidelines Edition not approved yet — waiting for APPROVE click.")
        print("  Nothing sent.")
        send_approval_reminder(row["id"], label="Guidelines Edition")
        return

    print("  ✅ Guidelines Edition approved — sending the approved digest.")
    gl_digest_id = row["id"]
    subject      = row["subject"]
    data         = json.loads(row.get("digest_json") or "{}")
    macro        = data.get("macro_topic") or guidelines_topic_this_month()
    specific     = data.get("specific_topic") or subject

    already_sent_gl = get_already_sent(sb, gl_digest_id)
    sent       = 0
    sent_addrs: list[str] = []
    for sub in subscribers:
        email = sub["email"]
        if email in already_sent_gl:
            continue
        token = generate_preferences_token(email)
        html  = build_guidelines_html_email(data, token=token, site_url=site_url)
        html  = ensure_unsubscribe(html, token, site_url)
        try:
            resend.Emails.send({
                "from":    from_addr,
                "to":      email,
                "subject": subject,
                "html":    html,
            })
            sent += 1
            sent_addrs.append(email)
            time.sleep(0.25)
        except Exception as e:
            print(f"  Resend error ({email}): {e}")

    if sent_addrs:
        log_sends(sb, sent_addrs, gl_digest_id)

    print(f"  Guidelines Edition sent: {sent}/{len(subscribers)}")

    if sent > 0:
        try:
            sb.table("guidelines_log").insert({
                "macro_topic":    macro,
                "specific_topic": specific,
            }).execute()
            print(f"  Logged: {macro} → {specific}")
        except Exception as e:
            print(f"  Could not log guidelines entry: {e}")
        try:
            sb.table("digests").update({"approved": False}).eq("id", gl_digest_id).execute()
        except Exception:
            pass


def send_approval_reminder(digest_id: int | None, label: str = "Newsletter") -> None:
    """Alert the user by email when the Monday send is skipped because nobody approved the preview."""
    api_key = os.getenv("RESEND_API_KEY")
    if not api_key:
        return
    approve_secret = os.getenv("APPROVE_SECRET", "")
    site_url       = os.getenv("SITE_URL", "https://www.neuro-digest.com").rstrip("/")
    approve_url    = f"{site_url}/api/approve?token={approve_secret}"
    from_addr      = os.getenv("RESEND_FROM", "NeuroDigest <digest@neuro-digest.com>")
    if digest_id is not None:
        detail = f"Era l'ora dell'invio ma il digest #{digest_id} non risulta approvato."
        button = (f'<a href="{approve_url}" style="display:inline-block;background:#0e7c5a;color:#fff;'
                  'font-size:14px;font-weight:700;text-decoration:none;padding:14px 32px;'
                  'border-radius:2px;margin-top:12px">✅ Approva e invia ora</a>')
    else:
        detail = "Non risulta nessuna preview generata per questo mese, quindi non c'è nulla da approvare."
        button = ""
    try:
        import resend
        resend.api_key = api_key
        resend.Emails.send({
            "from":    from_addr,
            "to":      "vincenzolate95l@gmail.com",
            "subject": f"⚠️ {label} NON approvata — invio di oggi saltato",
            "html": f"""
            <div style="font-family:Helvetica,Arial,sans-serif;max-width:520px;margin:0 auto;padding:24px">
              <h2 style="color:#c0392b">{label}: invio di oggi non effettuato</h2>
              <p style="color:#333;font-size:14px;line-height:1.6">
                {detail}
                Nessuna email è stata mandata ai subscriber.
              </p>
              {button}
            </div>""",
        })
        print(f"  ⚠️  Reminder email sent (digest #{digest_id} not approved)")
    except Exception as e:
        print(f"  Could not send approval reminder: {e}")


# ── Main ──────────────────────────────────────────────────────────────────────
def run(generate_only: bool = False):
    """
    Cron entry point (fires every 30 min on Mon+Tue UTC: '0,30 * * * 1,2').

    Flow per invocation
    ──────────────────────────────────────────────────────────────────────────
    LAST MONDAY OF MONTH
      → Guidelines Edition ONLY (no weekly digest).
      → Sent exclusively to subscribers whose local clock shows Monday 14:xx.
      → sends_log dedup prevents any subscriber getting it twice.

    ALL OTHER MONDAYS
      → Weekly Digest.
      → Digest generated once per day (first run), cached in Supabase.
      → Sent only to subscribers whose local clock shows Monday 14:xx.
      → sends_log dedup prevents duplicates across the two :00/:30 cron runs.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("Set ANTHROPIC_API_KEY in .env")

    from supabase import create_client
    sb = create_client(
        os.getenv("SUPABASE_URL", ""),
        os.getenv("SUPABASE_SERVICE_KEY", ""),
    )

    # ── Subscriber list ───────────────────────────────────────────────────────
    print("Fetching confirmed subscribers from Supabase...")
    all_subscribers = fetch_supabase_subscribers()
    print(f"  {len(all_subscribers)} confirmed subscriber(s) total")

    if not all_subscribers:
        print("  No subscribers — nothing to send.")
        return

    eligible = list(all_subscribers)

    # ── Check approval flag ───────────────────────────────────────────────────
    # approved_digest_id is remembered so Step 1 below sends THIS exact digest —
    # never a freshly (re)generated one — since this is the content the user
    # actually reviewed and approved.
    approved_digest_id: int | None = None
    approved_is_guidelines = False
    if not generate_only and not is_last_monday_of_month():
        try:
            rows = (
                sb.table("digests")
                  .select("id,approved,subject")
                  .order("sent_at", desc=True)
                  .limit(1)
                  .execute()
            )
            if rows.data:
                approved = rows.data[0].get("approved", False)
                if not approved:
                    if get_already_sent(sb, rows.data[0]["id"]):
                        print("  Latest digest was already sent (approval reset) — "
                              "nothing to do, no reminder.")
                        return
                    print("  Newsletter not approved yet — waiting for APPROVE click.")
                    print("  Nothing sent. Will retry next cron run.")
                    send_approval_reminder(rows.data[0]["id"])
                    return
                approved_digest_id = rows.data[0]["id"]
                approved_is_guidelines = (rows.data[0].get("subject") or "").startswith("NeuroDigest Guidelines")
                print("  ✅ Approved — proceeding with send.")
            else:
                print("  ❌ No digest found in Supabase — cannot verify approval. Exiting.")
                return
        except Exception as e:
            print(f"  ❌ CRITICAL: Could not check approval flag: {e}")
            print(f"  BLOCKING SEND TO PREVENT UNAUTHORIZED MAIL.")
            print(f"  Newsletter will NOT be sent. Please investigate.")
            return

    # A Guidelines Edition approved late (any day after its Monday) must still go
    # through its own sender: the weekly path below would use the wrong template.
    if approved_is_guidelines:
        send_guidelines_edition(eligible, sb)
        return

    # ── LAST MONDAY → Guidelines Edition only, no weekly digest ──────────────
    # Same preview/approve flow as the weekly digest: generate-only (06:00 UTC)
    # saves an unapproved digest and NEVER sends; send mode (12:00 UTC) sends
    # only the digest the owner approved and never synthesizes new content.
    if is_last_monday_of_month():
        print("\nLast Monday of month — Guidelines Edition only (no weekly digest).")
        try:
            if generate_only:
                client = anthropic.Anthropic(api_key=api_key)
                generate_guidelines_preview(sb, client)
                print("\n✓ Generate-only mode — guidelines digest saved. Preview will follow.")
            else:
                send_guidelines_edition(eligible, sb)
        except Exception as e:
            print(f"  Guidelines Edition error: {e}")
        return

    # ── ALL OTHER MONDAYS → Weekly Digest ────────────────────────────────────

    # Step 1: fetch the digest to send.
    # Send mode (Monday 12:00 UTC): always reuse the EXACT digest that was just
    # verified as approved above — never regenerate, since the approved digest
    # is what the user actually reviewed. (Fetching by id rather than "today's
    # digest" also protects against edge cases where approval and send fall on
    # different UTC dates.)
    # Generate-only mode (Monday 06:00 UTC preview): reuse today's if already
    # generated this run-cycle, else create fresh.
    if approved_digest_id is not None:
        row = (
            sb.table("digests")
              .select("id,edition_num,html,plain,digest_json")
              .eq("id", approved_digest_id)
              .execute()
        )
        if not row.data:
            # Send mode with a confirmed approved_digest_id that can't be refetched.
            # Do NOT fall through to regeneration — that would send fresh, unreviewed
            # content. Abort instead; the next cron run will retry.
            print(f"  ❌ CRITICAL: approved digest #{approved_digest_id} could not be "
                  f"refetched — aborting to avoid sending unreviewed content.")
            return
        existing = row.data[0]
    else:
        existing = get_todays_digest(sb)

    if existing:
        digest_id   = existing["id"]
        edition     = existing.get("edition_num") or 0
        html        = existing["html"]
        plain       = existing["plain"]
        try:
            digest_data = json.loads(existing.get("digest_json") or "{}")
        except Exception:
            digest_data = {}
        print(f"  Digest already generated today "
              f"(edition #{edition}, id={digest_id}) — skipping synthesis.")
    else:
        client  = anthropic.Anthropic(api_key=api_key)
        edition = get_edition(sb)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        print("Fetching RSS feeds...")
        all_articles = fetch_all_articles()
        articles     = select_articles(all_articles)

        print("Excluding articles already covered in a previous newsletter...")
        used_urls    = get_notion_used_mail_urls()
        before_count = len(articles)
        articles     = [a for a in articles if normalize_url(a["link"]) not in used_urls]
        print(f"  {before_count - len(articles)} already-covered article(s) excluded "
              f"({len(used_urls)} previously used) — {len(articles)} remain")

        print(f"Total: {len(articles)} articles selected for synthesis\n")

        print("Synthesizing full neurology digest with Claude...")
        digest_data = synthesize_all(articles, client)

        print("Verifying claims against source abstracts...")
        digest_data = verify_digest_against_sources(digest_data, articles, client)

        sections    = digest_data.get("sections", [])
        print(f"  {len(sections)} clinical areas identified")
        for s in sections:
            print(f"  · {s['topic']} ({len(s.get('themes', []))} themes)")
        print(f"  Bottom line: {digest_data.get('bottom_line','')[:80]}...")

        print("Checking for article overlap with recent issues...")
        overlap_warnings = check_recent_article_overlap(digest_data, sb)
        if overlap_warnings:
            print(f"  ⚠️  OVERLAP WITH RECENT ISSUES — {len(overlap_warnings)} article(s) repeated:")
            for w in overlap_warnings:
                print(f"    - {w}")
        else:
            print("  No overlap with recent issues.")

        site_url = os.getenv("SITE_URL", "https://www.neuro-digest.com")
        html  = build_html_email(digest_data, edition, site_url=site_url)
        plain = build_plain_text(digest_data, edition)

        (OUTPUT_DIR / "neuro_digest.html").write_text(html)
        (OUTPUT_DIR / "neuro_digest.txt").write_text(plain)
        print(f"\nDigest saved → {OUTPUT_DIR.resolve()}")

        date_str  = datetime.now().strftime("%B %d, %Y")
        subject   = f"NeuroDigest — {date_str}"
        digest_id = save_digest_to_supabase(sb, subject, html, plain, edition, digest_data)

        # Save articles to Notion immediately after generation
        print("\nSaving articles to Notion...")
        try:
            saved = save_articles_to_notion(digest_data)
            print(f"  {saved} articles saved to Notion")
        except Exception as e:
            print(f"  Notion warning: {e}")

        if digest_id:
            print(f"  Digest persisted to Supabase (id={digest_id})")
        else:
            print("  Warning: could not persist digest to Supabase")
            digest_id = None

    # Generate-only mode: STOP HERE — never send, regardless of whether the
    # digest was freshly synthesised above or reused from earlier today.
    #
    # This guard used to live inside the `else` branch, so a run that found an
    # existing digest fell straight through to the send below. Combined with the
    # approval check further up being skipped when generate_only=True, that made
    # `--generate-only` send to the entire subscriber list with no approval —
    # which is exactly what happened on 2026-08-03 (407 subscribers).
    # The Sunday preview cron runs this flag: keep this return outside the else.
    if generate_only:
        print("\n✓ Generate-only mode — digest saved, articles on Notion. Preview will follow.")
        return

    # Step 2: deduplication
    already_sent: set[str] = set()
    if digest_id:
        already_sent = get_already_sent(sb, digest_id)
        if already_sent:
            print(f"  {len(already_sent)} subscriber(s) already sent this digest — "
                  "skipping them.")

    # Step 3: send to eligible batch
    send_personalized_via_resend(
        eligible, digest_data, edition,
        sb=sb, digest_id=digest_id, already_sent=already_sent,
    )

    # Reset approval flag after successful send
    try:
        sb.table("digests").update({"approved": False}).eq("id", digest_id).execute()
    except Exception:
        pass

    # Mark newsletter articles as Used (use_for=Mail) in Notion
    _mark_notion_articles_used_mail(digest_data)

    print(f"\nDone — Edition #{edition}")


def _mark_notion_articles_used_mail(digest_data: dict) -> None:
    """After newsletter send: mark all articles as Used + use_for includes Mail."""
    import urllib.request, json as _json
    notion_token = os.getenv("NOTION_TOKEN", "")
    notion_db_id = os.getenv("NOTION_DATABASE_ID", "")
    if not notion_token or not notion_db_id:
        return

    # Collect all article URLs from the digest.
    # NOTE: sources live at the SECTION level (section["sources"]), not nested
    # inside each theme — themes only have title/body/implication. This used to
    # look for theme["articles"], which never existed in the generated JSON, so
    # `urls` was always empty and this function was a silent no-op: no article
    # was EVER marked Used+Mail in Notion, so get_notion_used_mail_urls() always
    # had nothing to exclude and the same articles could be re-cited week after
    # week. Found 2026-09-21 after a subscriber flagged 11 identical citations
    # (including HIMALAYA and the p-tau217 series) across two consecutive issues.
    urls = set()
    for section in digest_data.get("sections", []):
        for source in section.get("sources", []):
            if source.get("url"):
                urls.add(source["url"])

    if not urls:
        return

    # Query Notion for matching articles. NOTE: this previously logged
    # len(urls) — the number of URLs attempted — as if it were the number
    # actually updated. If Notion's URL query returned zero results for a
    # given URL (no matching page, or a formatting mismatch), that URL was
    # silently skipped but still counted as "marked" in the log, masking the
    # exact kind of mismatch normalize_url() now exists to prevent. Now
    # tracks and reports real matches/updates vs. not-found separately.
    matched = 0
    not_found: list[str] = []
    for url in urls:
        try:
            query = {"filter": {"property": "URL", "url": {"equals": url}}}
            req = urllib.request.Request(
                f"https://api.notion.com/v1/databases/{notion_db_id}/query",
                data=_json.dumps(query).encode(),
                headers={"Authorization": f"Bearer {notion_token}",
                         "Notion-Version": "2022-06-28",
                         "Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req) as r:
                results = _json.loads(r.read()).get("results", [])

            if not results:
                not_found.append(url)
                continue

            for page in results:
                current_use = [o["name"] for o in page["properties"].get("Use for", {}).get("multi_select", [])]
                if "Mail" not in current_use:
                    current_use.append("Mail")
                payload = {"properties": {
                    "Status":  {"select": {"name": "Used"}},
                    "Use for": {"multi_select": [{"name": v} for v in current_use]},
                }}
                patch = urllib.request.Request(
                    f"https://api.notion.com/v1/pages/{page['id']}",
                    data=_json.dumps(payload).encode(), method="PATCH",
                    headers={"Authorization": f"Bearer {notion_token}",
                             "Notion-Version": "2022-06-28",
                             "Content-Type": "application/json"}
                )
                with urllib.request.urlopen(patch) as r:
                    r.read()
                matched += 1
        except Exception as e:
            print(f"  Notion mark-used warning ({url[:50]}): {e}")

    print(f"  Notion: {matched}/{len(urls)} newsletter articles marked Used (Mail)"
          + (f" — {len(not_found)} URL(s) had no matching Notion page" if not_found else ""))


def check_recent_article_overlap(digest_data: dict, sb, lookback: int = 3) -> list[str]:
    """
    Standing check (user rule, 2026-09-21): before a preview goes out, verify this
    digest doesn't recycle articles/content from recent past issues. Compares this
    digest's cited source URLs against the last `lookback` SENT editions in Supabase.
    Returns human-readable warnings — printed loudly so they can't be missed, even
    though the root-cause fix (the Notion mark-used bug above) should now prevent
    this at the source by correctly excluding already-covered articles up front.
    """
    cited = {}
    for sec in digest_data.get("sections", []):
        for src in sec.get("sources", []):
            if src.get("url"):
                cited[normalize_url(src["url"])] = src.get("title", "")

    warnings: list[str] = []
    try:
        rows = (
            sb.table("digests")
              .select("id,subject,digest_json")
              .order("sent_at", desc=True)
              .limit(lookback)
              .execute()
        )
        for row in rows.data or []:
            try:
                past = json.loads(row.get("digest_json") or "{}")
            except Exception:
                continue
            for sec in past.get("sections", []):
                for src in sec.get("sources", []):
                    url = normalize_url(src.get("url", ""))
                    if url and url in cited:
                        warnings.append(
                            f"'{cited[url][:70]}' also cited in digest #{row['id']} "
                            f"({row.get('subject','')})"
                        )
    except Exception as e:
        warnings.append(f"Could not check recent overlap: {e}")
    return warnings


if __name__ == "__main__":
    import sys as _sys
    if "--generate-only" in _sys.argv:
        # Monday 06:00 UTC preview mode: generate newsletter + save to Supabase + save articles to Notion
        # Does NOT send to subscribers (approved flag not set yet)
        run(generate_only=True)
    else:
        run()
