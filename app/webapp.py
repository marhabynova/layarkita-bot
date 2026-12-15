"""Responsive dark-mode Telegram Mini App (WebApp) with SVG icons."""

WEBAPP_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>Layarkita</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0b0d12;
      --surface: #151923;
      --surface-hover: #1d2332;
      --border: #252c3d;
      --text: #f3f5f8;
      --muted: #9aa4b8;
      --accent: #e50914;
      --accent-hover: #f6121d;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      min-height: 100vh;
      padding: 16px;
    }
    .container { max-width: 1120px; margin: 0 auto; }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 16px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-size: 1.25rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .search-box {
      display: flex;
      align-items: center;
      gap: 8px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 12px;
      flex: 1 1 260px;
      max-width: 420px;
    }
    .search-box input {
      background: transparent;
      border: none;
      outline: none;
      color: var(--text);
      width: 100%;
      font-size: 0.95rem;
    }
    .chips {
      display: flex;
      gap: 8px;
      overflow-x: auto;
      padding-bottom: 10px;
      margin-bottom: 14px;
      scrollbar-width: none;
    }
    .chips::-webkit-scrollbar { display: none; }
    .chip {
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 6px 14px;
      border-radius: 999px;
      font-size: 0.85rem;
      cursor: pointer;
      white-space: nowrap;
      transition: 0.15s ease;
    }
    .chip.active, .chip:hover {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(170px, 1fr));
      gap: 12px;
    }
    @media (orientation: landscape) and (max-height: 500px) {
      .grid { grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); }
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 12px;
      transition: transform 0.15s ease, background 0.15s ease;
    }
    .card:hover { background: var(--surface-hover); transform: translateY(-2px); }
    .card-badge {
      display: inline-block;
      font-size: 0.68rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      padding: 3px 8px;
      border-radius: 6px;
      margin-bottom: 8px;
    }
    .badge-movie { background: rgba(229, 9, 20, 0.2); color: #ff6b72; border: 1px solid rgba(229, 9, 20, 0.4); }
    .badge-series { background: rgba(59, 130, 246, 0.2); color: #7cb3ff; border: 1px solid rgba(59, 130, 246, 0.4); }
    .card-title { font-size: 0.96rem; font-weight: 600; line-height: 1.35; }
    .card-meta { font-size: 0.78rem; color: var(--muted); margin-top: 6px; }
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      background: var(--accent);
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 8px 12px;
      font-size: 0.85rem;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      width: 100%;
    }
    .btn:hover { background: var(--accent-hover); }
    .empty { color: var(--muted); text-align: center; padding: 48px 16px; font-size: 0.95rem; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="brand">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#e50914" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
          <rect x="2" y="3" width="20" height="18" rx="3"></rect>
          <polygon points="10 8 16 12 10 16 10 8" fill="#e50914"></polygon>
        </svg>
        <span>Layarkita</span>
      </div>
      <div class="search-box">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#9aa4b8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="11" cy="11" r="8"></circle>
          <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
        </svg>
        <input id="searchInput" type="search" placeholder="Cari judul film..." />
      </div>
    </header>

    <div id="genreChips" class="chips"></div>
    <div id="movieGrid" class="grid"></div>
    <div id="emptyState" class="empty" hidden>Belum ada film yang cocok.</div>
  </div>

  <script>
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg) { tg.ready(); tg.expand(); }

    const GENRES = ["Semua", "Film Lepas", "Series", "Anime", "Drakor", "Donghua", "Dracin", "Action", "Comedy", "Drama", "Fantasy", "Horror", "Romance", "Sci-Fi", "Thriller"];
    let activeGenre = "Semua";
    let searchTimer = null;

    const chipsEl = document.getElementById("genreChips");
    const gridEl = document.getElementById("movieGrid");
    const emptyEl = document.getElementById("emptyState");
    const searchEl = document.getElementById("searchInput");

    function renderChips() {
      chipsEl.innerHTML = "";
      GENRES.forEach((g) => {
        const btn = document.createElement("button");
        btn.className = "chip" + (g === activeGenre ? " active" : "");
        btn.textContent = g;
        btn.onclick = () => {
          activeGenre = g;
          renderChips();
          loadMovies();
        };
        chipsEl.appendChild(btn);
      });
    }

    async function loadMovies() {
      const q = searchEl.value.trim();
      const params = new URLSearchParams();
      if (q) params.set("q", q);
      if (activeGenre === "Film Lepas") {
        params.set("content_type", "movie");
      } else if (activeGenre === "Series") {
        params.set("content_type", "series");
      } else if (activeGenre !== "Semua") {
        params.set("genre", activeGenre);
      }

      const res = await fetch("/api/movies?" + params.toString());
      const data = await res.json();
      gridEl.innerHTML = "";

      if (!data.items || data.items.length === 0) {
        emptyEl.hidden = false;
        return;
      }
      emptyEl.hidden = true;

      data.items.forEach((m) => {
        const card = document.createElement("div");
        card.className = "card";

        const top = document.createElement("div");
        const badge = document.createElement("div");
        const isSeries = m.content_type === "series";
        badge.className = "card-badge " + (isSeries ? "badge-series" : "badge-movie");
        badge.textContent = isSeries
          ? "SERIES • S" + (m.season || 1) + " EPS " + String(m.episode || 1).padStart(2, "0")
          : "FILM LEPAS";

        const title = document.createElement("div");
        title.className = "card-title";
        title.textContent = isSeries ? (m.series_name || m.title) : m.title;

        const meta = document.createElement("div");
        meta.className = "card-meta";
        const parts = [m.year, m.quality, m.genre].filter(Boolean);
        meta.textContent = parts.join(" • ") || "HD";

        top.appendChild(badge);
        top.appendChild(title);
        top.appendChild(meta);

        const link = document.createElement("a");
        link.className = "btn";
        link.href = m.watch_url;
        link.target = "_blank";
        link.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>';
        const label = document.createElement("span");
        label.textContent = "Tonton";
        link.appendChild(label);

        card.appendChild(top);
        card.appendChild(link);
        gridEl.appendChild(card);
      });
    }

    searchEl.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadMovies, 250);
    });

    renderChips();
    loadMovies();
  </script>
</body>
</html>
"""
