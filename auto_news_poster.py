from datetime import datetime
import glob
import hashlib
import io
import json
import os
import re
import time
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import feedparser
from google import genai
from PIL import Image, ImageDraw, ImageFont
import requests

BRAND_NAME = "ZENA HUB"
BADGE_TEXT = "á‰µáŠ©áˆµ áˆ˜áˆ¨áŒƒ"
OUTPUT_IMAGE = "news_card.png"
SEEN_NEWS_FILE = "seen_news.json"
READY_POSTS_DIR = "ready_posts"

REGIONAL_RSS_FEEDS = {
    "áŠ¢á‰µá‹®áŒµá‹«": [
        "https://addisstandard.com/feed/",
        "https://www.thereporterethiopia.com/feed/",
        "https://borkena.com/feed/",
    ],
    "áˆáˆµáˆ«á‰… áŠ ááˆªáŠ«": [
        "https://www.theeastafrican.co.ke/tea/rss.xml",
        "https://allafrica.com/tools/headlines/rdf/east_africa/headlines.rdf",
        "https://www.nation.africa/kenya/news/rss.xml",
    ],
    "áŠ¥áˆµá‹«": [
        "https://feeds.bbci.co.uk/news/world/asia/rss.xml",
        "https://www.aljazeera.com/xml/rss/all.xml",
        "https://feeds.bbci.co.uk/news/business/rss.xml",
    ],
    "áŠ áˆœáˆªáŠ«": [
        "https://feeds.bbci.co.uk/news/world/us_and_canada/rss.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
        "https://feeds.bbci.co.uk/news/technology/rss.xml",
    ],
    "áŠ á‹áˆ®á“": [
        "https://feeds.bbci.co.uk/news/world/europe/rss.xml",
        "https://feeds.bbci.co.uk/news/world/rss.xml",
    ],
}

REGION_ORDER = ["áŠ¢á‰µá‹®áŒµá‹«", "áˆáˆµáˆ«á‰… áŠ ááˆªáŠ«", "áŠ¥áˆµá‹«", "áŠ áˆœáˆªáŠ«", "áŠ á‹áˆ®á“"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def get_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key

    key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_api_key.txt")
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as f:
            file_key = f.read().strip()
            if file_key:
                return file_key

    raise RuntimeError(
        "GEMINI_API_KEY áŠ áˆá‰°áŒˆáŠ˜áˆá¢ á‰ GitHub Secrets á‹ˆá‹­áˆ Environment Variable á‹áˆµáŒ¥ GEMINI_API_KEY á‹«áˆµáŒˆá‰¡á¢"
    )


def load_seen_news(path: str) -> set:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return set(str(x) for x in data)
    except Exception:
        pass
    return set()


def save_seen_news(path: str, seen_ids: set) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(seen_ids), f, ensure_ascii=False, indent=2)


def clean_html(text: str) -> str:
    if not text:
        return ""
    soup = BeautifulSoup(text, "html.parser")
    cleaned = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_image_from_entry(entry) -> str:
    for field in ("media_content", "media_thumbnail", "enclosures"):
        items = entry.get(field)
        if isinstance(items, list):
            for item in items:
                url = item.get("url") if isinstance(item, dict) else None
                if url and url.startswith(("http://", "https://")):
                    return url

    html_blob = ""
    if entry.get("summary"):
        html_blob += str(entry["summary"])
    if isinstance(entry.get("content"), list):
        for c in entry["content"]:
            if isinstance(c, dict) and c.get("value"):
                html_blob += str(c["value"])

    if html_blob:
        soup = BeautifulSoup(html_blob, "html.parser")
        img = soup.find("img")
        if img and img.get("src"):
            return urljoin(entry.get("link", ""), img["src"])

    return ""


def fetch_next_unseen_news_for_region(region: str, feeds: list, seen_ids: set):
    for feed_url in feeds:
        try:
            parsed = feedparser.parse(feed_url)
        except Exception as e:
            print(f"áˆ›áˆµá‰³á‹ˆáˆ» (RSS - {region}): {feed_url} áˆ›áŠ•á‰ á‰¥ áŠ áˆá‰°á‰»áˆˆáˆ -> {e}")
            continue

        for entry in getattr(parsed, "entries", []):
            title = clean_html(entry.get("title", ""))
            summary = clean_html(entry.get("summary", ""))
            link = (entry.get("link") or "").strip()

            if not title:
                continue

            raw_id = link or f"{region}|{title}|{summary[:120]}"
            news_id = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]

            if news_id in seen_ids:
                continue

            img_url = extract_image_from_entry(entry)
            return {
                "id": news_id,
                "region": region,
                "title": title,
                "summary": summary[:1200],
                "link": link,
                "img_url": img_url,
                "source": parsed.feed.get("title", feed_url),
            }

    return None


def fetch_next_unseen_news(regional_feeds: dict, seen_ids: set, start_index: int = 0):
    total_regions = len(REGION_ORDER)
    for offset in range(total_regions):
        region = REGION_ORDER[(start_index + offset) % total_regions]
        feeds = regional_feeds.get(region, [])
        news = fetch_next_unseen_news_for_region(region, feeds, seen_ids)
        if news:
            return news
    return None


def rewrite_news_in_amharic(news: dict, api_key: str) -> str:
    client = genai.Client(api_key=api_key)
    region_label = news.get("region", "á‹“áˆˆáˆ")

    prompt = f"""
áŠ¨á‹šáˆ… á‰ á‰³á‰½ á‹«áˆˆá‹áŠ• á‹¨[{region_label}] á‹œáŠ“ áˆˆ {BRAND_NAME} á‹¨áŒáˆµá‰¡áŠ­ áŒˆáŒ½ á‰ áˆšáˆ†áŠ• áŒ áˆ« á‹«áˆˆ áŠ¥áŠ“ áˆ³á‰¢ áŠ áˆ›áˆ­áŠ› áŠ¥áŠ•á‹°áŒˆáŠ“ áŒ»áˆá‹á¢
áˆ…áŒŽá‰½á¡
- á‹¨á‰°áˆ³áˆ³á‰° á‹ˆá‹­áˆ á‹«áˆá‰°áˆ¨áŒ‹áŒˆáŒ  áˆ˜áˆ¨áŒƒ áŠ á‰µáŒ¨áˆáˆ­á¢
- 1 áŠ áŒ­áˆ­ áŠ¥áŠ“ áŒ áŠ•áŠ«áˆ« áˆ­á‹•áˆµ (Headline) áˆµáŒ¥á¢
- áŠ¨3 áŠ¥áˆµáŠ¨ 5 áŠ áŒ­áˆ­ áŠ¥áŠ“ áŒáˆáŒ½ á‹“áˆ¨áá‰° áŠáŒˆáˆ®á‰½ á‹«áˆ‰á‰µ áˆ˜áŒáˆˆáŒ« áŒ»áá¢
- á‰ áˆ˜áŒ¨áˆ¨áˆ» #ZenaHub áŠ¥áŠ“ 2 á‰°áŒ¨áˆ›áˆª á‰°áˆµáˆ›áˆš áˆƒáˆ½á‰³áŒŽá‰½ (#) áŒ¨áˆáˆ­á¢

áŠ­áˆáˆ: {region_label}
á‹¨á‹œáŠ“á‹ áˆ­á‹•áˆµ: {news['title']}
áˆ›áŒ á‰ƒáˆˆá‹«: {news['summary']}
"""

    models_to_try = [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]

    last_error = None
    for model_name in models_to_try:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                text = (response.text or "").strip()
                if text:
                    return text
            except Exception as e:
                last_error = e
                print(f"áˆ›áˆµá‰³á‹ˆáˆ» ({model_name} - áˆ™áŠ¨áˆ« {attempt + 1}): {e}")
                time.sleep(4)

    raise RuntimeError(f"áˆáˆ‰áˆ á‹¨Gemini áˆžá‹´áˆŽá‰½ áŒŠá‹œá‹«á‹Š á‰½áŒáˆ­ áŠ áŒ‹áŒ¥áˆŸá‰¸á‹‹áˆ: {last_error}")


def find_amharic_font() -> str:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        *glob.glob(os.path.join(base_dir, "amharic fonts", "*.ttf")),
        *glob.glob(os.path.join(base_dir, "amharic fonts", "*.otf")),
        r"C:\Windows\Fonts\nyala.ttf",
        r"C:\Windows\Fonts\abyssinica.ttf",
        r"C:\Windows\Fonts\ebrima.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansEthiopic-Regular.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


def load_font(font_path: str, size: int):
    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except Exception:
            pass
    return ImageFont.load_default()


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list:
    words = text.split()
    if not words:
        return []

    lines = []
    current = words[0]
    for word in words[1:]:
        test_line = f"{current} {word}"
        bbox = draw.textbbox((0, 0), test_line, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = test_line
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def fetch_photo(img_url: str, article_url: str = ""):
    candidate_urls = []
    if img_url:
        candidate_urls.append(img_url)

    if article_url:
        try:
            page_resp = requests.get(article_url, headers=HEADERS, timeout=15)
            page_resp.raise_for_status()
            soup = BeautifulSoup(page_resp.text, "html.parser")
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                candidate_urls.append(urljoin(article_url, og_img["content"].strip()))
        except Exception:
            pass

    for url in candidate_urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            if min(img.width, img.height) < 300 and len(candidate_urls) > 1:
                continue
            return img
        except Exception as e:
            print(f"áˆ›áˆµá‰³á‹ˆáˆ» (áŽá‰¶): {url} áˆ›á‹áˆ¨á‹µ áŠ áˆá‰°á‰»áˆˆáˆ -> {e}")

    return None


def create_news_image(headline: str, img_url: str, output_path: str, article_url: str = "", badge_label: str = BADGE_TEXT) -> str:
    width, height = 1080, 1080
    canvas = Image.new("RGB", (width, height), (15, 23, 42))

    photo = fetch_photo(img_url, article_url=article_url)
    if photo:
        src_ratio = photo.width / photo.height
        dst_ratio = width / height
        if src_ratio > dst_ratio:
            new_w = int(photo.height * dst_ratio)
            offset_x = (photo.width - new_w) // 2
            photo = photo.crop((offset_x, 0, offset_x + new_w, photo.height))
        else:
            new_h = int(photo.width / dst_ratio)
            offset_y = (photo.height - new_h) // 2
            photo = photo.crop((0, offset_y, photo.width, offset_y + new_h))
        photo = photo.resize((width, height), Image.Resampling.LANCZOS)
        canvas.paste(photo, (0, 0))

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)
    start_y = int(height * 0.42)
    for y in range(start_y, height):
        progress = (y - start_y) / max(1, height - start_y)
        alpha = int(min(235, 30 + (progress ** 1.4) * 205))
        ov_draw.line([(0, y), (width, y)], fill=(10, 15, 28, alpha))

    canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    font_path = find_amharic_font()
    brand_font = load_font(font_path, 34)
    badge_font = load_font(font_path, 28)
    title_font = load_font(font_path, 54)

    draw.rounded_rectangle([48, 44, 310, 102], radius=16, fill=(15, 23, 42))
    draw.text((68, 52), BRAND_NAME, font=brand_font, fill=(255, 255, 255))

    badge_text = f"{BADGE_TEXT} â€¢ {badge_label}" if badge_label else BADGE_TEXT
    badge_bbox = draw.textbbox((0, 0), badge_text, font=badge_font)
    badge_w = (badge_bbox[2] - badge_bbox[0]) + 40
    draw.rounded_rectangle([48, 580, 48 + badge_w, 632], radius=12, fill=(220, 38, 38))
    draw.text((68, 588), badge_text, font=badge_font, fill=(255, 255, 255))

    lines = wrap_text(draw, headline.strip(), title_font, width - 96)[:4]
    y_cursor = 655
    for line in lines:
        draw.text((50, y_cursor + 3), line, font=title_font, fill=(0, 0, 0))
        draw.text((48, y_cursor), line, font=title_font, fill=(255, 255, 255))
        bbox = draw.textbbox((0, 0), line, font=title_font)
        line_h = bbox[3] - bbox[1]
        y_cursor += line_h + 16

    full_out = os.path.join(os.path.dirname(os.path.abspath(__file__)), output_path)
    canvas.save(full_out, format="PNG", optimize=True)
    return full_out


def save_for_manual_publish(message: str, image_path: str, news: dict) -> tuple[str, str]:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.path.join(base_dir, READY_POSTS_DIR)
    os.makedirs(out_dir, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    txt_path = os.path.join(out_dir, f"post_{stamp}.txt")
    img_dest = os.path.join(out_dir, f"post_{stamp}.png")

    full_caption = message.strip()
    if news.get("region"):
        full_caption += f"\n\náŠ­áˆáˆ: {news['region']}"
    if news.get("link"):
        full_caption += f"\náˆáŠ•áŒ­: {news['link']}"

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(full_caption)

    with open(image_path, "rb") as src, open(img_dest, "wb") as dst:
        dst.write(src.read())

    return txt_path, img_dest


def run_once(region_index: int = 0) -> None:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    seen_path = os.path.join(base_dir, SEEN_NEWS_FILE)

    api_key = get_api_key()
    seen_ids = load_seen_news(seen_path)

    news = fetch_next_unseen_news(REGIONAL_RSS_FEEDS, seen_ids, start_index=region_index)
    if not news:
        print("áŠ á‹²áˆµ á‹«áˆá‰³á‹¨ á‹œáŠ“ áŠ áˆá‰°áŒˆáŠ˜áˆá¢")
        return

    print(f"á‹¨á‰°áŒˆáŠ˜ á‹œáŠ“ [{news['region']}]: {news['title']}")
    amharic_post = rewrite_news_in_amharic(news, api_key)

    print("\n--- á‹¨á‰°á‹˜áŒ‹áŒ€ á‹¨áŠ áˆ›áˆ­áŠ› á–áˆµá‰µ ---")
    print(amharic_post)
    print("----------------------------\n")

    first_line = amharic_post.splitlines()[0].replace("#", "").replace("*", "").strip()
    if not first_line:
        first_line = news["title"]

    img_path = create_news_image(
        first_line,
        news["img_url"],
        OUTPUT_IMAGE,
        article_url=news.get("link", ""),
        badge_label=news.get("region", ""),
    )
    print(f"áŽá‰¶ á‰°á‹˜áŒ‹áŒ…á‰·áˆ: {img_path}")

    txt_path, img_dest = save_for_manual_publish(amharic_post, img_path, news)
    print(f"áŒ½áˆ‘á á‰°á‰€áˆáŒ§áˆ: {txt_path}")
    print(f"áŽá‰¶ á‰°á‰€áˆáŒ§áˆ: {img_dest}")

    seen_ids.add(news["id"])
    save_seen_news(seen_path, seen_ids)
    print("á‹œáŠ“á‹ á‰  seen_news.json á‹áˆµáŒ¥ á‰°áˆ˜á‹áŒá‰§áˆá¢")


def main() -> None:
    base_dir = os.path.dirname(os.path.abspath(__file__)); seen_ids = load_seen_news(os.path.join(base_dir, SEEN_NEWS_FILE)); run_once(region_index=len(seen_ids) % len(REGION_ORDER))


if __name__ == "__main__":
    main()

