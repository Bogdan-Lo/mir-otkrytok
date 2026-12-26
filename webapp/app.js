const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }

const state = { cards: [], privateCard: null, tab: "all", selected: null };
const $ = (id) => document.getElementById(id);
const favoriteKey = "postcards_favorites_v1";

function getFavorites() {
  try { return JSON.parse(localStorage.getItem(favoriteKey) || "[]"); }
  catch { return []; }
}
function saveFavorites(ids) {
  localStorage.setItem(favoriteKey, JSON.stringify(ids));
  updateFavoriteCount();
}
function updateFavoriteCount() {
  $("favCount").textContent = getFavorites().length;
}
function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, ch => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[ch]));
}

async function loadCards() {
  try {
    const response = await fetch("/api/cards");
    if (!response.ok) throw new Error("Не удалось загрузить каталог");
    const data = await response.json();
    state.cards = data.cards;
    const param = tg?.initDataUnsafe?.start_param || new URLSearchParams(location.search).get("startapp") || "";
    const privateMatch = param.match(/^private_([a-f0-9]{32,})$/i);
    if (privateMatch) {
      const privateResponse = await fetch("/api/private-card/" + encodeURIComponent(privateMatch[1]), {
        headers: { "X-Telegram-Init-Data": tg?.initData || "" }
      });
      if (!privateResponse.ok) {
        const error = await privateResponse.json().catch(() => ({}));
        throw new Error(error.detail || "Не удалось открыть персональную открытку");
      }
      const privateData = await privateResponse.json();
      state.privateCard = privateData.card;
    }
    updateFavoriteCount();
    render();
    openFromStartParam();
  } catch (error) {
    $("cardGrid").innerHTML = `<div class="empty">${escapeHtml(error.message)}.</div>`;
  }
}

function render() {
  const favorites = getFavorites();
  const cards = state.tab === "favorites"
    ? state.cards.filter(card => favorites.includes(card.id))
    : state.cards;
  $("sectionTitle").textContent = state.tab === "favorites" ? "Избранное" : "Все открытки";
  $("collectionCount").textContent = `${cards.length} ${cards.length === 1 ? "открытка" : "открыток"}`;
  if (!cards.length) {
    $("cardGrid").innerHTML = '<div class="empty">Пока здесь пусто. Добавьте открытку в избранное ♡</div>';
    return;
  }
  $("cardGrid").innerHTML = cards.map(card => `
    <article class="postcard-tile">
      <button class="tile-open" data-open="${card.id}" style="all:unset;display:block;width:100%;cursor:pointer">
        <div class="art theme-${escapeHtml(card.theme)}">
          <div class="art-emoji">${escapeHtml(card.emoji)}</div>
          <div class="art-label">${escapeHtml(card.title)}</div>
          <div class="art-category">${escapeHtml(card.category)}</div>
        </div>
      </button>
      <div class="tile-meta">
        <div style="min-width:0">
          <div class="tile-title">${escapeHtml(card.title)}</div>
          <div class="tile-category">${escapeHtml(card.category)}</div>
        </div>
        <button class="tile-fav" data-fav="${card.id}" aria-label="В избранное">${favorites.includes(card.id) ? "♥" : "♡"}</button>
      </div>
    </article>
  `).join("");
  document.querySelectorAll("[data-open]").forEach(button =>
    button.addEventListener("click", () => showCard(Number(button.dataset.open))));
  document.querySelectorAll("[data-fav]").forEach(button =>
    button.addEventListener("click", () => toggleFavorite(Number(button.dataset.fav))));
}

function toggleFavorite(id) {
  let favorites = getFavorites();
  favorites = favorites.includes(id) ? favorites.filter(x => x !== id) : [...favorites, id];
  saveFavorites(favorites);
  render();
  if (state.selected?.id === id) updateFavoriteButton();
}
function updateFavoriteButton() {
  if (!state.selected) return;
  const active = getFavorites().includes(state.selected.id);
  $("favoriteBtn").textContent = active ? "♥ В избранном" : "♡ В избранное";
}

function showCard(id) {
  const card = state.cards.find(item => item.id === id) ||
    (state.privateCard?.id === id ? state.privateCard : null);
  if (!card) return;
  state.selected = card;
  if (card.url) {
    $("viewer").classList.add("hidden");
    $("cardFrame").src = card.url;
    $("cardExperience").classList.remove("hidden");
    if (tg?.BackButton) tg.BackButton.show();
    return;
  }
  $("largeCard").className = `large-card theme-${card.theme}`;
  $("largeEmoji").textContent = card.emoji;
  $("largeCategory").textContent = card.category;
  $("largeTitle").textContent = card.title;
  $("largeMessage").textContent = card.message;
  $("viewer").classList.remove("hidden");
  updateFavoriteButton();
  $("openCardBtn").style.display = card.url ? "block" : "none";
  $("shareBtn").style.display = card.is_hidden ? "none" : "block";
  if (tg?.BackButton) tg.BackButton.show();
}
function closeCard() {
  $("viewer").classList.add("hidden");
  state.selected = null;
  if (tg?.BackButton) tg.BackButton.hide();
}
function openFromStartParam() {
  const param = tg?.initDataUnsafe?.start_param || new URLSearchParams(location.search).get("startapp") || "";
  const privateMatch = param.match(/^private_([a-f0-9]{32,})$/i);
  if (privateMatch) {
    if (state.privateCard) showCard(state.privateCard.id);
    return;
  }
  const match = param.match(/(?:^|_)card_(\d+)$/) || param.match(/^card_(\d+)$/);
  if (match) showCard(Number(match[1]));
}

$("closeViewer").addEventListener("click", closeCard);
$("openCardBtn").addEventListener("click", () => { if (!state.selected?.url) return; $("viewer").classList.add("hidden"); $("cardFrame").src = state.selected.url; $("cardExperience").classList.remove("hidden"); });
$("closeExperience").addEventListener("click", () => { $("cardExperience").classList.add("hidden"); $("cardFrame").src = "about:blank"; });
$("favoriteBtn").addEventListener("click", () => {
  if (state.selected) toggleFavorite(state.selected.id);
});
$("shareBtn").addEventListener("click", () => {
  if (!state.selected) return;
  const card = state.selected;
  const text = `${card.emoji} ${card.title}\n\n${card.message}`;
  const cardUrl = `https://t.me/MirOtkrytok_Gallery_bot/otkrytki?startapp=card_${card.id}`;
  const shareUrl = `https://t.me/share/url?url=${encodeURIComponent(cardUrl)}&text=${encodeURIComponent(text)}`;
  if (tg?.openTelegramLink) tg.openTelegramLink(shareUrl);
  else if (navigator.share) navigator.share({ title: card.title, text, url: cardUrl }).catch(() => {});
  else {
    navigator.clipboard.writeText(`${text}\n\n${cardUrl}`);
    $("shareBtn").textContent = "Ссылка скопирована";
  }
});
$("randomBtn").addEventListener("click", () => {
  if (!state.cards.length) return;
  const card = state.cards[Math.floor(Math.random() * state.cards.length)];
  showCard(card.id);
});
document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => {
  state.tab = tab.dataset.tab;
  document.querySelectorAll(".tab").forEach(item => item.classList.toggle("active", item === tab));
  render();
}));
if (tg?.BackButton) tg.BackButton.onClick(closeCard);

loadCards();
