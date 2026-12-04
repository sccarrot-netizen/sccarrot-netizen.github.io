#!/usr/bin/env python3
"""네이버 블로그 글 목록을 모아 GitHub Pages 허브(아카이브) 페이지와 sitemap.xml을 만든다.

사용법
  python scripts/update.py              # RSS로 새 글만 추가 (6시간마다 자동 실행)
  python scripts/update.py --backfill   # 블로그 전체 글을 처음부터 모두 수집 + 글 요약 채우기
  python scripts/update.py --build-only # 수집 없이 페이지만 다시 생성

v2 변경점
  - 글 요약(본문 앞부분)을 저장해 카테고리 페이지에 함께 표시
  - 카테고리마다 소개 문구와 설명(meta description)을 따로 생성
  - 내용이 바뀐 파일만 다시 저장 (카테고리 페이지와 sitemap 날짜가 매번 바뀌지 않음)
  - sitemap의 lastmod를 '그 카테고리의 최신 글 날짜'로 기록
"""
import argparse
import datetime as dt
import email.utils
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
BLOG_ID = CONFIG["blog_id"]
DATA_FILE = ROOT / "data" / "posts.json"
KST = dt.timezone(dt.timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
SUMMARY_LEN = 140


# ---------------------------------------------------------------- 공통
def fetch(url, referer=None):
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def clean_text(raw, limit=SUMMARY_LEN):
    """HTML 태그와 공백을 정리해 짧은 요약으로 만든다."""
    if not raw:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text).replace("​", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def load_posts():
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return {"categories": {}, "posts": {}}


def write_if_changed(path, text):
    """내용이 같으면 파일을 건드리지 않는다. 바뀌었으면 True."""
    path = Path(path)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def save_posts(data):
    write_if_changed(DATA_FILE, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


# ---------------------------------------------------------------- 수집
def fetch_categories():
    """카테고리 번호 -> 이름. 실패해도 계속 진행한다."""
    try:
        raw = fetch(f"https://m.blog.naver.com/api/blogs/{BLOG_ID}/category-list",
                    referer=f"https://m.blog.naver.com/{BLOG_ID}")
        items = json.loads(raw)["result"]["mylogCategoryList"]
        return {str(c["categoryNo"]): c["categoryName"] for c in items}
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 카테고리 이름을 가져오지 못했습니다: {e}", file=sys.stderr)
        return {}


def parse_add_date(text):
    """'2026. 11. 7.' 형식 또는 '17분 전' 같은 상대 표기를 YYYY-MM-DD로."""
    m = re.match(r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})", text or "")
    if m:
        return f"{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}"
    return dt.datetime.now(KST).strftime("%Y-%m-%d")


def backfill(data):
    """블로그 전체 글 목록을 페이지 단위로 수집."""
    data["categories"].update(fetch_categories())
    page, per_page, added = 1, 30, 0
    while True:
        url = ("https://blog.naver.com/PostTitleListAsync.naver"
               f"?blogId={BLOG_ID}&viewdate=&currentPage={page}"
               f"&categoryNo=0&parentCategoryNo=0&countPerPage={per_page}")
        raw = fetch(url, referer=f"https://blog.naver.com/{BLOG_ID}")
        raw = raw.replace("\\'", "'")  # 네이버 응답의 잘못된 이스케이프 보정
        js = json.loads(raw)
        items = js.get("postList") or []
        if not items:
            break
        for it in items:
            log_no = str(it["logNo"])
            post = data["posts"].get(log_no, {})
            if not post:
                added += 1
            post.update({
                "title": urllib.parse.unquote_plus(it.get("title", "")).strip(),
                "category_no": str(it.get("categoryNo", "0")),
                "date": parse_add_date(urllib.parse.unquote_plus(it.get("addDate", ""))),
            })
            data["posts"][log_no] = post
        total = int(js.get("totalCount", 0) or 0)
        print(f"  {page}페이지 수집 완료 ({len(data['posts'])}/{total})")
        if page * per_page >= total:
            break
        page += 1
        time.sleep(0.5)
    print(f"전체 수집: 새 글 {added}개 추가, 총 {len(data['posts'])}개")
    fill_summaries(data)


def fill_summaries(data, max_pages=400):
    """모바일 글 목록에서 요약(본문 앞부분)을 가져와 채운다. 실패해도 나머지는 그대로 진행."""
    filled, page, seen = 0, 1, set()
    started = time.monotonic()
    try:
        while page <= max_pages and time.monotonic() - started < 480:  # 최대 8분
            url = (f"https://m.blog.naver.com/api/blogs/{BLOG_ID}/post-list"
                   f"?categoryNo=0&itemCount=30&page={page}")
            js = json.loads(fetch(url, referer=f"https://m.blog.naver.com/{BLOG_ID}?tab=1"))
            items = (js.get("result") or {}).get("items") or []
            new_ids = {str(it.get("logNo", "")) for it in items} - seen
            if not items or not new_ids:  # 빈 페이지이거나 같은 페이지가 반복되면 끝
                break
            seen |= new_ids
            for it in items:
                log_no = str(it.get("logNo", ""))
                brief = clean_text(it.get("briefContents") or "")
                post = data["posts"].get(log_no)
                if post is not None and brief and post.get("summary") != brief:
                    post["summary"] = brief
                    filled += 1
            if page % 10 == 0:
                print(f"  요약 {page}페이지 처리")
            page += 1
            time.sleep(0.4)
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 요약 수집 중단 ({page}페이지): {e}", file=sys.stderr)
    have = sum(1 for p in data["posts"].values() if p.get("summary"))
    print(f"요약: 이번에 {filled}개 갱신, 요약 있는 글 {have}/{len(data['posts'])}개")


def update_from_rss(data):
    """RSS 피드에서 최신 글을 추가하고, 요약이 없는 글은 요약을 채운다."""
    raw = fetch(f"https://rss.blog.naver.com/{BLOG_ID}.xml")
    root = ET.fromstring(raw)
    name_to_no = {v: k for k, v in data["categories"].items()}
    added = 0
    for item in root.iter("item"):
        link = item.findtext("link", "")
        m = re.search(r"/(\d{9,})", link)
        if not m:
            continue
        log_no = m[1]
        summary = clean_text(item.findtext("description") or "")
        if log_no in data["posts"]:
            if summary and not data["posts"][log_no].get("summary"):
                data["posts"][log_no]["summary"] = summary
            continue
        cat_name = (item.findtext("category") or "기타").strip()
        cat_no = name_to_no.get(cat_name)
        if cat_no is None:  # 처음 보는 카테고리는 이름 자체를 키로 저장
            cat_no = "rss:" + cat_name
            data["categories"][cat_no] = cat_name
            name_to_no[cat_name] = cat_no
        try:
            date = email.utils.parsedate_to_datetime(item.findtext("pubDate", "")) \
                .astimezone(KST).strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            date = dt.datetime.now(KST).strftime("%Y-%m-%d")
        added += 1
        data["posts"][log_no] = {
            "title": (item.findtext("title") or "").strip(),
            "category_no": cat_no,
            "date": date,
            "summary": summary,
        }
    print(f"RSS 업데이트: 새 글 {added}개 추가, 총 {len(data['posts'])}개")
    return added


# ---------------------------------------------------------------- 페이지 생성
def mobile_url(log_no):
    return f"https://m.blog.naver.com/{BLOG_ID}/{log_no}"


def slug(cat_no):
    return re.sub(r"[^0-9A-Za-z]+", "-", cat_no).strip("-") or "etc"


CSS = """
:root{--bg:#fafaf7;--fg:#222;--muted:#777;--accent:#03a94d;--line:#e6e4dd}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.65 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR",sans-serif}
main{max-width:860px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:1.7rem;margin:0 0 4px}h2{font-size:1.2rem;margin:36px 0 10px}
.desc{color:var(--muted);margin:0 0 20px}a{color:inherit}
.cats{display:flex;flex-wrap:wrap;gap:8px;padding:0;list-style:none}
.cats a{display:inline-block;padding:6px 12px;border:1px solid var(--line);border-radius:999px;
text-decoration:none;background:#fff}.cats a:hover{border-color:var(--accent);color:var(--accent)}
.cats small{color:var(--muted)}
ol.posts{list-style:none;padding:0;margin:0;border-top:1px solid var(--line)}
ol.posts li{padding:10px 2px;border-bottom:1px solid var(--line)}
ol.posts .row{display:flex;justify-content:space-between;gap:16px}
ol.posts a{text-decoration:none}ol.posts a:hover{color:var(--accent);text-decoration:underline}
ol.posts p{margin:2px 0 0;color:var(--muted);font-size:.88rem;line-height:1.55}
time{color:var(--muted);font-size:.85rem;white-space:nowrap}
input[type=search]{width:100%;padding:10px 14px;border:1px solid var(--line);border-radius:8px;font-size:1rem;margin:8px 0 4px}
footer{margin-top:48px;color:var(--muted);font-size:.85rem}
"""

SEARCH_JS = """<script>
if(!/Mobi|Android|iPhone|iPad/i.test(navigator.userAgent))document.querySelectorAll('a[href^="https://m.blog.naver.com/"]').forEach(a=>a.href=a.href.replace('://m.blog','://blog'));
const q=document.getElementById('q');q&&q.addEventListener('input',()=>{const v=q.value.trim().toLowerCase();
document.querySelectorAll('ol.posts li').forEach(li=>{li.style.display=!v||li.textContent.toLowerCase().includes(v)?'':'none'})});
</script>"""


def page(title, body, canonical, description, footer_extra=""):
    verify = CONFIG.get("google_site_verification", "").strip()
    meta = f'<meta name="google-site-verification" content="{html.escape(verify)}">' if verify else ""
    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(description)}">
<link rel="canonical" href="{html.escape(canonical)}">{meta}
<style>{CSS}</style></head>
<body><main>{body}
<footer>원문: <a href="https://m.blog.naver.com/{BLOG_ID}">m.blog.naver.com/{BLOG_ID}</a>{footer_extra}</footer>
</main>{SEARCH_JS}</body></html>
"""


def post_list(items):
    rows = []
    for n, p in items:
        summary = f'<p>{html.escape(p["summary"])}</p>' if p.get("summary") else ""
        rows.append(f'<li><div class="row"><a href="{mobile_url(n)}">{html.escape(p["title"] or "(제목 없음)")}</a>'
                    f'<time datetime="{p["date"]}">{p["date"]}</time></div>{summary}</li>')
    return '<ol class="posts">' + "".join(rows) + "</ol>"


def sort_key(kv):
    return (kv[1]["date"], int(re.sub(r"\D", "", kv[0]) or 0))


def build(data):
    base = CONFIG["site_url"].rstrip("/")
    posts = sorted(data["posts"].items(), key=sort_key, reverse=True)
    by_cat = {}
    for n, p in posts:
        by_cat.setdefault(p["category_no"], []).append((n, p))

    def cat_name(no):
        return data["categories"].get(no) or (f"카테고리 {no}" if no not in ("0", "") else "미분류")

    cat_dir = ROOT / "category"
    cat_dir.mkdir(exist_ok=True)
    keep, changed = set(), 0
    sitemap_entries = [(f"{base}/", posts[0][1]["date"] if posts else "")]
    for no, items in by_cat.items():
        name = cat_name(no)
        path = f"category/{slug(no)}.html"
        keep.add(f"{slug(no)}.html")
        newest, oldest = items[0][1], items[-1][1]
        latest_titles = ", ".join(f"'{p['title']}'" for _, p in items[:3])
        intro = (f"네이버 블로그 {BLOG_ID}의 '{name}' 카테고리에 올라온 글 {len(items)}개를 모은 목록입니다. "
                 f"{oldest['date'][:4]}년부터 {newest['date']}까지 쓴 글이 있으며, "
                 f"최근 글은 {latest_titles}입니다.")
        description = clean_text(intro, 155)
        body = (f'<p><a href="../">← 전체 카테고리</a></p><h1>{html.escape(name)}</h1>'
                f'<p class="desc">{html.escape(intro)}</p>'
                f'<input id="q" type="search" placeholder="이 카테고리에서 제목 검색">' + post_list(items))
        html_text = page(f"{name} - {CONFIG['site_title']}", body, f"{base}/{path}", description)
        changed += write_if_changed(ROOT / path, html_text)
        sitemap_entries.append((f"{base}/{path}", newest["date"]))
    for old in cat_dir.glob("*.html"):
        if old.name not in keep:
            old.unlink()
            changed += 1

    cats_sorted = sorted(by_cat.items(), key=lambda kv: -len(kv[1]))
    cat_links = "".join(f'<li><a href="category/{slug(no)}.html">{html.escape(cat_name(no))} '
                        f'<small>{len(items)}</small></a></li>' for no, items in cats_sorted)
    body = (f"<h1>{html.escape(CONFIG['site_title'])}</h1>"
            f'<p class="desc">{html.escape(CONFIG["site_description"])} 전체 글 {len(posts)}개</p>'
            f'<h2>카테고리</h2><ul class="cats">{cat_links}</ul>'
            f'<h2>최근 글</h2><input id="q" type="search" placeholder="최근 글에서 제목 검색">'
            + post_list(posts[:100]))
    # 메인 페이지에만 실행 시각을 넣는다 (자동 실행이 계속 기록되어 GitHub 60일 규칙에 걸리지 않게)
    stamp = f" · 마지막 확인 {dt.datetime.now(KST).strftime('%Y-%m-%d %H:%M')} (KST)"
    write_if_changed(ROOT / "index.html",
                     page(CONFIG["site_title"], body, f"{base}/", CONFIG["site_description"], stamp))

    sm = ['<?xml version="1.0" encoding="UTF-8"?>',
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    sm += [f"<url><loc>{html.escape(u)}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>"
           for u, d in sitemap_entries]
    sm.append("</urlset>")
    changed += write_if_changed(ROOT / "sitemap.xml", "\n".join(sm) + "\n")
    write_if_changed(ROOT / "robots.txt", f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n")
    print(f"페이지 생성: 카테고리 {len(by_cat)}개, 글 {len(posts)}개, 바뀐 파일 {changed}개 (메인 제외)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true", help="전체 글 수집 + 요약 채우기")
    ap.add_argument("--build-only", action="store_true", help="수집 없이 페이지만 생성")
    args = ap.parse_args()
    data = load_posts()
    if args.backfill:
        backfill(data)
    elif not args.build_only:
        if not data["categories"]:
            data["categories"].update(fetch_categories())
        update_from_rss(data)
    save_posts(data)
    build(data)


if __name__ == "__main__":
    main()
