(() => {
  const text = (element) => element?.textContent?.replace(/\s+/g, " ").trim() || null;
  const body = document.body?.innerText || "";
  const purchase = (element) => {
    const lines = (element?.innerText || "").split("\n").map((line) => line.trim());
    return lines.find((line) => /bought in past|过去.*购买|上个月.*购买/i.test(line)) || null;
  };
  const rating = (element) => text(element.querySelector(".a-icon-alt"));
  const price = (element) => text(element.querySelector(".a-price:not(.a-text-price):not([data-a-strike]) .a-offscreen"));
  const blocked = (__SHARED_AMAZON_ACCESS__)(document, location, body);
  const delivery = text(document.querySelector("#glow-ingress-block"));
  const cards = [...document.querySelectorAll('[data-component-type="s-search-result"][data-asin]')].map((card) => ({
    asin: card.dataset.asin,
    title: text(card.querySelector("h2")),
    image_url: card.querySelector("img.s-image")?.src || null,
    price_raw: price(card),
    rating_raw: rating(card),
    reviews_raw: text(card.querySelector("a[href*='customerReviews'] .s-underline-text")),
    recent_purchase_raw: purchase(card),
  }));
  const validAsin = (value) => {
    const clean = value?.replace(/[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, "").trim();
    return /^[A-Z0-9]{10}$/.test(clean || "") ? clean : null;
  };
  // Some detail pages omit the buy-box input, but identify the main product in its facts table.
  const detailAsins = new Set([validAsin(document.querySelector("#ASIN")?.value)].filter(Boolean));
  for (const row of document.querySelectorAll("#productDetails_detailBullets_sections1 tr, #productDetails_techSpec_section_1 tr")) {
    if (text(row.querySelector("th"))?.toUpperCase() !== "ASIN") continue;
    const asin = validAsin(text(row.querySelector("td")));
    if (asin) detailAsins.add(asin);
  }
  const detail = {
    asin: detailAsins.size === 1 ? detailAsins.values().next().value : null,
    title: text(document.querySelector("#productTitle")),
    image_url: document.querySelector("#landingImage")?.src || null,
    price_raw: price(document.querySelector("#corePriceDisplay_desktop_feature_div, #corePrice_feature_div, #apex_desktop") || document.createElement("div")),
    rating_raw: text(document.querySelector("#acrPopover .a-icon-alt, #averageCustomerReviews .a-icon-alt")),
    reviews_raw: text(document.querySelector("#acrCustomerReviewText")),
    recent_purchase_raw: text(document.querySelector("#social-proofing-faceout-title-tk_bought")),
    rank_raw: [...document.querySelectorAll("#productDetails_detailBullets_sections1 tr, #detailBulletsWrapper_feature_div li")].map(text).find((line) => /Best Sellers Rank|畅销商品排名|亚马逊热销商品排名/i.test(line || "")) || null,
    variant_asins: [...new Set([...document.querySelectorAll("#twister [data-asin], #twister_feature_div [data-asin]")].map((element) => element.dataset.asin).filter(Boolean))],
  };
  return { page_url: location.href, blocked, delivery, cards, detail, has_next: !!document.querySelector("a.s-pagination-next:not(.s-pagination-disabled)") };
})()
