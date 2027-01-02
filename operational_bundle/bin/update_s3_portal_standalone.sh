#!/usr/bin/env bash
set -euo pipefail

# Build a standalone public graphics portal without modifying operational_lib.sh
# or the existing Copernicus index generator.
#
# Publishes:
#   s3://bennollweather/nmme/imagery/index.html
#   s3://bennollweather/atmospheric_moisture/index.html
#   s3://bennollweather/climate_imagery/index.html
#
# Source content:
#   /nmme/imagery/     <- s3://bennollweather/nmme/imagery/
#   /atmospheric_moisture/ <- s3://bennollweather/atmospheric_moisture/
#   /climate_imagery/  <- s3://bennollweather/climate_imagery/
#
# The existing page at /copernicus_imagery/index.html is patched with
# persistent navigation links after its normal index is regenerated.

# Standalone AWS configuration. These can be overridden with environment variables.
AWS_BIN="${AWS_BIN:-aws}"
if [[ -z "${AWS_PROFILE+x}" ]]; then
  if [[ -n "${GITHUB_ACTIONS:-}" ]]; then
    AWS_PROFILE=""
  else
    AWS_PROFILE="bennollweather"
  fi
fi
AWS_BUCKET="${AWS_BUCKET:-bennollweather}"
PUBLIC_BASE_URL="${PUBLIC_BASE_URL:-https://${AWS_BUCKET}.s3.amazonaws.com}"

if ! command -v "$AWS_BIN" >/dev/null 2>&1; then
  echo "AWS CLI not found: $AWS_BIN" >&2
  exit 1
fi
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

aws_cmd() {
  # An empty CA bundle is how the plot scripts skip local TLS inspection.
  # Current AWS CLI builds reject that empty value, so drop it for AWS calls.
  local -a env_args=()
  local name
  if [[ -n "${AWS_PROFILE}" ]]; then
    env_args+=(AWS_PROFILE="$AWS_PROFILE")
  else
    env_args+=(-u AWS_PROFILE)
  fi
  for name in REQUESTS_CA_BUNDLE CURL_CA_BUNDLE AWS_CA_BUNDLE; do
    if [[ -n "${!name+x}" && -z "${!name}" ]]; then
      env_args+=(-u "$name")
    fi
  done
  env "${env_args[@]}" "$AWS_BIN" "$@"
}

upload_html() {
  local local_file="$1"
  local destination_key="$2"

  aws_cmd s3 cp "$local_file" "s3://${AWS_BUCKET}/${destination_key}" \
    --content-type "text/html; charset=utf-8" \
    --cache-control "no-cache, no-store, must-revalidate"

  echo "Published: ${PUBLIC_BASE_URL}/${destination_key}"
}

build_gallery() {
  local source_prefix="$1"
  local publish_prefix="$2"
  local page_title="$3"
  local page_description="$4"

  source_prefix="${source_prefix#/}"
  source_prefix="${source_prefix%/}/"
  publish_prefix="${publish_prefix#/}"
  publish_prefix="${publish_prefix%/}"

  local safe_name="${publish_prefix//\//_}"
  local inventory_file="$TMP_DIR/${safe_name}_objects.tsv"
  local html_file="$TMP_DIR/${safe_name}_index.html"

  echo "---- Building /${publish_prefix}/ from s3://${AWS_BUCKET}/${source_prefix} ----"

  aws_cmd s3api list-objects-v2 \
    --bucket "$AWS_BUCKET" \
    --prefix "$source_prefix" \
    --query 'Contents[].[Key,LastModified,Size]' \
    --output text > "$inventory_file"

  python3 - "$inventory_file" "$html_file" "$PUBLIC_BASE_URL" \
    "$source_prefix" "$page_title" "$page_description" <<'PY'
import html
import json
import sys
from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import quote

(
    inventory_path,
    output_path,
    public_base_url,
    source_prefix,
    page_title,
    page_description,
) = sys.argv[1:]

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
items = []

with open(inventory_path, "r", encoding="utf-8") as handle:
    for raw_line in handle:
        line = raw_line.rstrip("\n")
        if not line or line == "None":
            continue

        parts = line.split("\t")
        if len(parts) < 3:
            continue

        key, modified, size_text = parts[0], parts[1], parts[2]
        if key.endswith("/") or key.endswith("/index.html"):
            continue
        if PurePosixPath(key).suffix.lower() not in IMAGE_EXTENSIONS:
            continue

        relative_name = key[len(source_prefix):] if key.startswith(source_prefix) else key

        # Climate gallery exclusions:
        # - omit the entire coolwx/ directory tree
        # - omit the WeatherNext 3 storm cards (they have their own page)
        # - omit the strat-troposphere coupling stills (they have their own tab)
        # - omit leftover photos, the old snowfall map, and the snow-page images
        if source_prefix == "climate_imagery/":
            if relative_name.startswith(("coolwx/", "weathernext3/", "strat_coupling/")):
                continue
            if relative_name in {
                "storm_tracks.png",
                "storm_tracks2.png",
                "DJI_0367.jpg",
                "snow_anomaly.png",
                "snow_counties.png",
                "snow_terrain.jpg",
            }:
                continue

        encoded_key = "/".join(quote(part) for part in key.split("/"))
        url = f"{public_base_url.rstrip('/')}/{encoded_key}"

        try:
            size = int(size_text)
        except ValueError:
            size = 0

        items.append(
            {
                "key": key,
                "name": relative_name,
                "modified": modified,
                "size": size,
                "url": url,
            }
        )

items.sort(key=lambda item: (item["modified"], item["key"]), reverse=True)


def human_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def display_time(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return value

cards = []
for item in items:
    safe_name = html.escape(item["name"])
    safe_url = html.escape(item["url"], quote=True)
    cards.append(
        f"""
        <article class="card">
          <a class="image-link" href="{safe_url}" target="_blank" rel="noopener">
            <img src="{safe_url}" alt="{safe_name}" loading="lazy">
          </a>
          <div class="card-meta">
            <a class="filename" href="{safe_url}" target="_blank" rel="noopener">{safe_name}</a>
            <div class="details">{display_time(item['modified'])} &middot; {human_size(item['size'])}</div>
          </div>
        </article>
        """
    )

empty_state = "" if cards else '<p class="empty">No image files were found in this location.</p>'
generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

current_tab = {
    "copernicus_imagery/snow": "/graphics/snow",
    "nmme/imagery": "/graphics/nmme",
    "atmospheric_moisture": "/graphics/moisture",
    "climate_imagery": "/graphics/climate-stuff",
}.get(source_prefix.rstrip("/"), "")
def site_nav(current):
    def link(href, label):
        on = href == current
        attr = ' aria-current="page"' if on else ""
        return f'<a href="{href}"{attr}>{label}</a>'
    script = """
    <script>
    (function () {
      var nav = document.currentScript.closest("nav");
      document.addEventListener("click", function (event) {
        nav.querySelectorAll("details[open]").forEach(function (menu) {
          if (!menu.contains(event.target)) menu.open = false;
        });
      });
      document.addEventListener("keydown", function (event) {
        if (event.key !== "Escape") return;
        nav.querySelectorAll("details[open]").forEach(function (menu) { menu.open = false; });
      });
    })();
    </script>"""
    lines = [
        '<details class="menu">',
        "<summary>Latest posts</summary>",
        '<div class="panel">',
        link("/latest_posts", "Latest posts"),
        link("/articles", "Articles"),
        link("/newsletter", "Newsletters"),
        "</div>",
        "</details>",
        '<details class="menu">',
        "<summary>Climate</summary>",
        '<div class="panel">',
        link("/climate/headlines", "Headlines"),
        '<details class="menu">',
        "<summary>Moisture</summary>",
        '<div class="panel">',
        link("/climate/moisture-trends", "Trends"),
        link("/climate/moisture-tracking", "Tracking"),
        "</div>",
        "</details>",
        '<details class="menu">',
        "<summary>Oceans</summary>",
        '<div class="panel">',
        link("/climate/oceans", "Surface"),
        link("/climate/oceans-subsurface", "Subsurface"),
        "</div>",
        "</details>",
        "</div>",
        "</details>",
        '<details class="menu">',
        "<summary>Weather</summary>",
        '<div class="panel">',
        '<details class="menu">',
        "<summary>Snow</summary>",
        '<div class="panel">',
        link("/weather/snow-anomaly", "Anomaly"),
        '<details class="menu">',
        "<summary>Forecast</summary>",
        '<div class="panel">',
        link("/weather/snow-forecast", "Weekly"),
        link("/weather/snow-forecast-monthly", "Monthly"),
        "</div>",
        "</details>",
        "</div>",
        "</details>",
        link("/weather/rain", "Precipitation"),
        '<details class="menu">',
        "<summary>Temperatures</summary>",
        '<div class="panel">',
        link("/weather/temperature-maximum", "Maximum"),
        link("/weather/temperature-minimum", "Minimum"),
        "</div>",
        "</details>",
        link("/weather/tropical-cyclones", "Tropical cyclones"),
        link("/weather/atmospheric-rivers", "Atmospheric rivers"),
        link("/weather/snow-day", "Snow day predictor"),
        "</div>",
        "</details>",
        '<details class="menu">',
        "<summary>Graphics</summary>",
        '<div class="panel">',
        '<details class="menu">',
        "<summary>Long range</summary>",
        '<div class="panel">',
        link("/graphics/copernicus", "Copernicus"),
        link("/graphics/snow", "Snow"),
        link("/graphics/nmme", "NMME"),
        "</div>",
        "</details>",
        link("/graphics/moisture", "Moisture"),
        '<details class="menu">',
        "<summary>DeepMind</summary>",
        '<div class="panel">',
        link("/graphics/deepmind", "Storm cards"),
        link("/graphics/hurricane-bot", "Hurricane bot"),
        "</div>",
        "</details>",
        link("/graphics/polar-vortex", "Polar vortex"),
        link("/graphics/climate-stuff", "Climate stuff"),
        "</div>",
        "</details>",
        script.strip("\n"),
    ]
    inner = "\n".join(f"      {line}" for line in lines)
    return f'<nav aria-label="Sections">\n{inner}\n    </nav>'

GALLERY_NAV_CSS = """
    nav { margin-top: 14px; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 22px; padding: 8px 0; border-top: 1px solid #141414; border-bottom: 1px solid #141414; }
    nav a, nav summary { color: inherit; text-decoration: none; background: none; border: 0; border-radius: 0; padding: 4px 0; font: 600 15px/1.2 "Libre Franklin", sans-serif; cursor: pointer; }
    nav > a, nav > .menu > summary { display: inline-block; }
    nav summary { list-style: none; }
    nav summary::-webkit-details-marker { display: none; }
    nav a:hover, nav a:focus-visible, nav summary:hover, nav summary:focus-visible { text-decoration: underline; }
    nav .menu { position: relative; }
    nav > details.menu:last-of-type > .panel { left: auto; right: 0; }
    nav .panel { position: absolute; z-index: 30; top: calc(100% + 9px); left: 0; display: grid; min-width: 220px; padding: 8px 0; background: #fff; border: 1px solid #141414; border-radius: 0; box-shadow: none; }
    nav .panel a, nav .panel summary { display: block; padding: 6px 14px; font-weight: 500; text-align: left; box-shadow: none; }
    nav .menu .menu .panel { position: static; min-width: 0; margin-top: 0; padding: 0 0 4px 14px; border: 0; background: transparent; box-shadow: none; }
    nav .menu .menu .panel a, nav .menu .menu .panel summary { font-size: 14px; color: #5c636a; }
    nav a[aria-current="page"], nav details[open] > summary, nav .menu:has(a[aria-current="page"]) > summary { box-shadow: inset 0 -2px 0 #141414; font-weight: 700; }
    nav .menu .menu .panel a[aria-current="page"] { color: inherit; box-shadow: inset 0 -2px 0 #141414; }
    @media (max-width: 650px) {
      nav { position: relative; align-items: flex-start; }
      nav > details.menu { position: static; }
      nav > details.menu > .panel,
      nav > details.menu:last-of-type > .panel {
        left: 0;
        right: 0;
        min-width: 0;
        max-height: calc(100vh - 140px);
        overflow: auto;
      }
    }
    @media (prefers-color-scheme: dark) {
      nav { border-color: #f3f1ea; }
      nav .panel { background: #1b1e24; border-color: #f3f1ea; }
      nav .menu .menu .panel { background: transparent; border-color: transparent; }
      nav .menu .menu .panel a, nav .menu .menu .panel summary { color: #a7aeb6; }
      nav a[aria-current="page"], nav details[open] > summary, nav .menu:has(a[aria-current="page"]) > summary { box-shadow: inset 0 -2px 0 #f3f1ea; }
      nav .menu .menu .panel a[aria-current="page"] { color: inherit; box-shadow: inset 0 -2px 0 #f3f1ea; }
    }
""".strip("\n")
BRAND_CSS = """
    .brand { display: flex; align-items: center; gap: 20px; }
    .brand-copy { min-width: 0; }
    .brand-mark { flex: none; color: inherit; text-decoration: none; }
    .brand-mark img { display: block; height: 56px; width: auto; }
    @media (max-width: 650px) {
      .brand { gap: 12px; }
      .brand-mark img { height: 44px; }
    }
""".strip("\n")
BRAND_MARK = """<a class="brand-mark" href="/latest_posts"><picture>
        <source srcset="/latest_posts/brand/bnw-brick-offwhite.png" media="(prefers-color-scheme: dark)">
        <img src="/latest_posts/brand/bnw-brick-black.png" alt="Ben Noll Weather" width="1156" height="508">
      </picture></a>"""
SITE_DESCRIPTION = "Unique weather and climate graphics and insights from meteorologist Ben Noll."
FOOTER_CSS = """
    .site-foot { display: flex; justify-content: flex-end; align-items: center; gap: 12px; margin: 0; padding: 8px 24px 32px; line-height: 0; }
    .site-foot a { color: #8b919a; text-decoration: none; }
    .site-foot a:hover, .site-foot a:focus-visible { color: #1256a0; }
    .site-foot a:focus-visible { outline: 2px solid currentColor; outline-offset: 3px; }
    .site-foot svg { display: block; width: 18px; height: 18px; }
    @media (prefers-color-scheme: dark) {
      .site-foot a:hover, .site-foot a:focus-visible { color: #7db7ff; }
    }
""".strip("\n")
SITE_FOOT = """<footer class="site-foot"><a href="https://www.bennollsays.com/about" aria-label="About" title="About"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11.2v5"/><path d="M12 8h.01" stroke-width="2.5"/></svg></a><a href="mailto:bennollweather@gmail.com" aria-label="Email Ben Noll" title="Email Ben Noll"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 7 9-7"/></svg></a></footer>"""

def seo_tags(path, title):
    if path != "/":
        path = "/" + path.strip("/")
    canonical = "https://benweather.com/" if path == "/" else "https://benweather.com" + path
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebSite",
                "name": "BenNollWeather",
                "url": "https://benweather.com/",
                "description": SITE_DESCRIPTION,
            },
            {
                "@type": "Person",
                "name": "Ben Noll",
                "jobTitle": "Meteorologist",
                "email": "bennollweather@gmail.com",
                "url": "https://benweather.com/",
                "sameAs": [
                    "https://x.com/BenNollWeather",
                    "https://www.bennollsays.com",
                    "https://www.washingtonpost.com/people/ben-noll/",
                ],
            },
        ],
    }
    payload = json.dumps(graph, separators=(",", ":")).replace("<", "\\u003c")

    def esc(value):
        return html.escape(value, quote=True)

    return "\n  ".join([
        f'<meta name="description" content="{esc(SITE_DESCRIPTION)}">',
        '<meta name="robots" content="index,follow">',
        f'<link rel="canonical" href="{esc(canonical)}">',
        '<meta property="og:site_name" content="BenNollWeather">',
        '<meta property="og:type" content="website">',
        f'<meta property="og:title" content="{esc(title)}">',
        f'<meta property="og:description" content="{esc(SITE_DESCRIPTION)}">',
        f'<meta property="og:url" content="{esc(canonical)}">',
        '<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{esc(title)}">',
        f'<meta name="twitter:description" content="{esc(SITE_DESCRIPTION)}">',
        f'<script type="application/ld+json">{payload}</script>',
    ])

seo = seo_tags(current_tab or "/", page_title)
nav = site_nav(current_tab)
page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" href="/latest_posts/brand/favicon-bnw-black.png" type="image/png" media="(prefers-color-scheme: light)">
  <link rel="icon" href="/latest_posts/brand/favicon-bnw-offwhite.png" type="image/png" media="(prefers-color-scheme: dark)">
  <title>{html.escape(page_title)}</title>
  {seo}
  <link rel="stylesheet" href="https://fonts.bunny.net/css?family=libre-franklin:400,600,700">
  <style>
    :root {{ color-scheme: light dark; }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Libre Franklin", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #f4f5f7;
      color: #171717;
    }}
    header {{
      position: sticky;
      top: 0;
      z-index: 5;
      padding: 18px 24px 0;
      background: rgba(255,255,255,.96);
      backdrop-filter: blur(8px);
    }}
    h1 {{ margin: 0 0 5px; font-size: 25px; }}
    {BRAND_CSS}
    header p {{ margin: 0; color: #5d626a; }}
    {GALLERY_NAV_CSS}
    main {{ padding: 22px; }}
    .count {{ margin: 0 0 16px; color: #5d626a; }}
    .gallery-tools {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; margin: 0 0 16px; }}
    .view-controls {{ display: flex; gap: 6px; }}
    .view-button {{ border: 1px solid #c8ccd2; border-radius: 8px; padding: 7px 10px; background: #fff; color: inherit; cursor: pointer; }}
    .view-button[aria-pressed="true"] {{ background: #e7eef8; border-color: #8aa8cc; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 18px;
    }}
    .card {{
      overflow: hidden;
      border: 1px solid #d9dce1;
      border-radius: 10px;
      background: #fff;
      box-shadow: 0 2px 8px rgba(0,0,0,.06);
    }}
    .image-link {{
      display: flex;
      min-height: 190px;
      align-items: center;
      justify-content: center;
      background: #e8eaed;
    }}
    img {{ display: block; width: 100%; height: 230px; object-fit: contain; }}
    .card-meta {{ padding: 12px 14px 14px; }}
    .filename {{
      display: block;
      overflow-wrap: anywhere;
      color: #1256a0;
      font-weight: 700;
      text-decoration: none;
    }}
    .filename:hover {{ text-decoration: underline; }}
    .details {{ margin-top: 6px; color: #6a7078; font-size: 13px; }}
    .grid.list-view {{ display: block; }}
    .grid.list-view .card {{ display: grid; grid-template-columns: 110px minmax(0,1fr); margin-bottom: 10px; }}
    .grid.list-view .image-link {{ min-height: 84px; }}
    .grid.list-view img {{ height: 84px; }}
    .grid.list-view .card-meta {{ display: flex; flex-direction: column; justify-content: center; }}
    .empty {{ padding: 30px; text-align: center; }}
    @media (prefers-color-scheme: dark) {{
      body {{ background: #111317; color: #f3f4f6; }}
      header {{ background: rgba(20,22,26,.96); }}
      header p, .count, .details {{ color: #aeb4bd; }}
      .card, .view-button {{ background: #1b1e24; border-color: #373c46; }}
      .view-button[aria-pressed="true"] {{ background: #29394d; border-color: #6086ad; }}
      .image-link {{ background: #242830; }}
      .filename {{ color: #7db7ff; }}
    }}
    {FOOTER_CSS}
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="brand-copy">
        <h1>{html.escape(page_title)}</h1>
        <p>{html.escape(page_description)}</p>
      </div>
      {BRAND_MARK}
    </div>
    {nav}
  </header>
  <main>
    <div class="gallery-tools"><p class="count">{len(items):,} image{'s' if len(items) != 1 else ''} &middot; Updated {generated}</p><div class="view-controls"><button id="gridView" class="view-button" type="button" aria-pressed="false">▦ Grid</button><button id="listView" class="view-button" type="button" aria-pressed="true">☰ List</button></div></div>
    {empty_state}
    <section id="gallery" class="grid">{''.join(cards)}</section>
  </main>
  <script>const gallery=document.getElementById("gallery");const gridView=document.getElementById("gridView");const listView=document.getElementById("listView");function setView(mode){{const list=mode==="list";gallery.classList.toggle("list-view",list);gridView.setAttribute("aria-pressed",String(!list));listView.setAttribute("aria-pressed",String(list));localStorage.setItem("weather-gallery-view",mode);}}gridView.addEventListener("click",()=>setView("grid"));listView.addEventListener("click",()=>setView("list"));const savedView=localStorage.getItem("weather-gallery-view");setView(savedView==="grid"?"grid":"list");</script>
  {SITE_FOOT}
</body>
</html>
"""

with open(output_path, "w", encoding="utf-8") as handle:
    handle.write(page)
PY

  upload_html "$html_file" "${publish_prefix}/index.html"
  # /snow is the daily anomaly page. /graphics/snow rewrites to this gallery,
  # so the gallery index must not be copied onto the snow key.
  case "$publish_prefix" in
    nmme/imagery) upload_html "$html_file" "nmme" ;;
    atmospheric_moisture) upload_html "$html_file" "moisture" ;;
  esac
}

build_root_portal() {
  local html_file="$TMP_DIR/root_index.html"

  cat > "$html_file" <<HTML
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" href="/latest_posts/brand/favicon-bnw-black.png" type="image/png" media="(prefers-color-scheme: light)">
  <link rel="icon" href="/latest_posts/brand/favicon-bnw-offwhite.png" type="image/png" media="(prefers-color-scheme: dark)">
  <title>BenNollWeather</title>
  <link rel="stylesheet" href="https://fonts.bunny.net/css?family=libre-franklin:400,600,700">
  <style>
    :root { color-scheme: light dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Libre Franklin", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #f4f5f7;
      color: #171717;
    }
    main { max-width: 1100px; margin: 0 auto; padding: 48px 22px; }
    h1 { margin: 0 0 8px; font-size: clamp(30px, 5vw, 52px); }
    .intro { margin: 0 0 30px; color: #5d626a; font-size: 18px; }
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 18px;
    }
    .tile {
      display: block;
      min-height: 180px;
      padding: 24px;
      border: 1px solid #d9dce1;
      border-radius: 14px;
      background: #fff;
      color: inherit;
      text-decoration: none;
      box-shadow: 0 3px 12px rgba(0,0,0,.06);
      transition: transform .12s ease, box-shadow .12s ease;
    }
    .tile:hover { transform: translateY(-2px); box-shadow: 0 7px 18px rgba(0,0,0,.10); }
    .tile h2 { margin: 0 0 10px; font-size: 24px; }
    .tile p { margin: 0; color: #626870; line-height: 1.45; }
    .path { margin-top: 18px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }
    footer { margin-top: 28px; color: #717780; font-size: 14px; }
    @media (prefers-color-scheme: dark) {
      body { background: #111317; color: #f3f4f6; }
      .intro, .tile p, footer { color: #aeb4bd; }
      .tile { background: #1b1e24; border-color: #373c46; }
    }
  </style>
</head>
<body>
  <main>
    <h1>BenNollWeather</h1>
    <p class="intro">A visual storefront of seasonal forecasts, climate signals and atmospheric curiosities by BenNollWeather.</p>
    <section class="grid">
      <a class="tile" href="/copernicus_imagery/index.html">
        <h2>C3S</h2>
        <p>Copernicus seasonal forecast graphics and related products.</p>
        <div class="path">/copernicus_imagery</div>
      </a>
      <a class="tile" href="/copernicus_imagery/snow/index.html">
        <h2>Snow heatmaps</h2>
        <p>Monthly city snowfall probability heatmaps from the C3S archive.</p>
        <div class="path">/copernicus_imagery/snow</div>
      </a>
      <a class="tile" href="/nmme/imagery/index.html">
        <h2>NMME</h2>
        <p>North American Multi-Model Ensemble outlook imagery.</p>
        <div class="path">/nmme</div>
      </a>
      <a class="tile" href="/atmospheric_moisture/index.html">
        <h2>ERA5 moisture</h2>
        <p>Atmospheric moisture and precipitable-water imagery.</p>
        <div class="path">/era5</div>
      </a>
      <a class="tile" href="/climate_imagery">
        <h2>Climate imagery</h2>
        <p>All image outputs stored under the climate imagery archive.</p>
        <div class="path">/climate_imagery</div>
      </a>
    </section>
    <footer>Generated $(date -u '+%Y-%m-%d %H:%M UTC')</footer>
  </main>
</body>
</html>
HTML

  # Root index is intentionally not published because this bucket
  # does not expose top-level index.html publicly.
  :
}


patch_copernicus_index() {
  # The modern Copernicus landing page already contains its own navigation.
  # Do not inject the legacy light navigation block, which clashes with the
  # dark portal theme and can produce unreadable white-on-white buttons.
  echo "---- Copernicus portal already includes navigation; legacy injection skipped ----"
}

# ONLY_GALLERY=<publish prefix> rebuilds just that one page (e.g. a notebook refreshing its own tab); unset = rebuild all.
wanted() { [[ -z "${ONLY_GALLERY:-}" || "${ONLY_GALLERY%/}" == "$1" ]]; }

if wanted "copernicus_imagery/snow"; then
  build_gallery \
    "copernicus_imagery/snow" \
    "copernicus_imagery/snow" \
    "Snowfall heatmaps" \
    "Long-range snowfall projections"
fi

if wanted "nmme/imagery"; then
  build_gallery \
    "nmme/imagery" \
    "nmme/imagery" \
    "NMME graphics" \
    "North American Multi-Model Ensemble imagery"
fi

if wanted "atmospheric_moisture"; then
  build_gallery \
    "atmospheric_moisture" \
    "atmospheric_moisture" \
    "ERA5 atmospheric moisture" \
    "Precipitable water imagery and climate extremes"
fi

if wanted "climate_imagery"; then
  build_gallery \
    "climate_imagery" \
    "climate_imagery" \
    "Climate imagery" \
    "Real-time weather and climate imagery"
fi

# NOTE: the "Polar vortex" tab (/climate_imagery/strat_coupling/) is NOT built here. Its card page (index.html), latest.json,
# diagnostics and images are written by oper/ecmwf/strat_troposphere_coupling_ens.ipynb on every run; building a generic
# gallery here would overwrite that page. The tab is still excluded from the generic "Climate imagery" gallery above.

# Root portal omitted: bucket public-read policy does not expose top-level index.html.
if [[ -z "${ONLY_GALLERY:-}" ]]; then
  patch_copernicus_index
fi

echo
echo "Portal update complete."
echo "Home:              ${PUBLIC_BASE_URL}/copernicus_imagery/index.html"
echo "C3S:               ${PUBLIC_BASE_URL}/copernicus_imagery/index.html"
echo "Snow heatmaps:     ${PUBLIC_BASE_URL}/copernicus_imagery/snow/index.html"
echo "NMME:              ${PUBLIC_BASE_URL}/nmme/imagery/index.html"
echo "ERA5 moisture:     ${PUBLIC_BASE_URL}/atmospheric_moisture/index.html"
echo "Climate imagery:   ${PUBLIC_BASE_URL}/climate_imagery/index.html"
echo "Polar vortex:      ${PUBLIC_BASE_URL}/climate_imagery/strat_coupling/index.html"
