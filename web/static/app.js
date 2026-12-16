(() => {
  // /Hotdeal 같이 트레일링 슬래시 없이 접속 시 상대경로(api/..., static/...)가 깨지지 않도록 보정
  const path = window.location.pathname;
  if (path !== "/" && !path.endsWith("/") && !/\.[a-zA-Z0-9]+$/.test(path)) {
    window.location.replace(`${path}/${window.location.search}${window.location.hash}`);
    return;
  }

  const state = {
    deals: [],
    filteredDeals: [],
    selectedPostId: null,
    checkedIds: new Set(),
    aiSearch: null, // { query, strict, matchedIds: Set<string>, keywords: string[] }
    activeJobId: null,
    jobPollTimer: null,
    lastCompletedCount: 0,
    busySingleIds: new Set(),
  };

  const dom = {
    statsBadge: document.getElementById("statsBadge"),
    crawlLimit: document.getElementById("crawlLimit"),
    btnCrawl: document.getElementById("btnCrawl"),
    btnBatchAnalyze: document.getElementById("btnBatchAnalyze"),
    jobProgressBar: document.getElementById("jobProgressBar"),
    jobProgressLabel: document.getElementById("jobProgressLabel"),
    jobProgressCount: document.getElementById("jobProgressCount"),
    jobProgressFill: document.getElementById("jobProgressFill"),
    btnCancelJob: document.getElementById("btnCancelJob"),
    searchInput: document.getElementById("searchInput"),
    chkStrictAI: document.getElementById("chkStrictAI"),
    btnAISearch: document.getElementById("btnAISearch"),
    btnClearAI: document.getElementById("btnClearAI"),
    mallFilter: document.getElementById("mallFilter"),
    statusFilter: document.getElementById("statusFilter"),
    sortOrder: document.getElementById("sortOrder"),
    chkHideEnded: document.getElementById("chkHideEnded"),
    aiSearchBanner: document.getElementById("aiSearchBanner"),
    chkSelectAll: document.getElementById("chkSelectAll"),
    filteredCount: document.getElementById("filteredCount"),
    dealList: document.getElementById("dealList"),
    detailPane: document.getElementById("detailPane"),
    compareBar: document.getElementById("compareBar"),
    compareCountText: document.getElementById("compareCountText"),
    btnOpenCompare: document.getElementById("btnOpenCompare"),
    btnAnalyzeSelected: document.getElementById("btnAnalyzeSelected"),
    btnClearSelection: document.getElementById("btnClearSelection"),
    compareModal: document.getElementById("compareModal"),
    compareBackdrop: document.getElementById("compareBackdrop"),
    btnCloseCompare: document.getElementById("btnCloseCompare"),
    compareBody: document.getElementById("compareBody"),
    toastContainer: document.getElementById("toastContainer"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeExternalUrl(url) {
    const raw = String(url ?? "").trim();
    if (!raw) return "#";
    try {
      const parsed = new URL(raw);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch {
      return "#";
    }
    return "#";
  }

  function showToast(message, type = "info") {
    const el = document.createElement("div");
    el.className = `toast ${type === "error" ? "error" : type === "success" ? "success" : ""}`;
    el.textContent = message;
    dom.toastContainer.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3500);
  }

  async function apiFetch(url, options = {}) {
    const config = {
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    };
    const res = await fetch(url, config);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      const msg = (data && data.detail) || `요청 실패 (HTTP ${res.status})`;
      throw new Error(msg);
    }
    return data;
  }

  function cleanDisplayTitle(rawTitle) {
    const raw = String(rawTitle || "").trim();
    if (!raw) return "";
    let text = raw.replace(/^\[[^\]]+\]\s*/, "");
    text = text.replace(/\[\d+\]/g, " ");
    text = text.replace(/\([\d,]+원[^)]*\)/g, " ");
    text = text.replace(/\s+/g, " ").trim();
    return text || raw;
  }

  function isDealEffectivelyEnded(deal) {
    if (deal.is_ended) return true;
    const alert = String(deal.deal_alert || "").trim();
    if (!alert) return false;
    return (
      ["품절", "매진", "종료", "마감"].some((k) => alert.includes(k)) &&
      !alert.includes("일부")
    );
  }

  function getEffectivePrice(deal) {
    const price = deal.is_analyzed ? deal.sale_price : deal.preview_price;
    return typeof price === "number" && price > 0 ? price : null;
  }

  function formatPrice(val) {
    if (typeof val === "number" && val >= 0) {
      return `${val.toLocaleString("ko-KR")}원`;
    }
    return "가격 미표기";
  }

  function parseSummarySections(rawSummary) {
    const confirmed = [];
    const inferred = [];
    const general = [];
    const lines = String(rawSummary || "").split(/\r?\n/);
    for (const line of lines) {
      const clean = line.replace(/^[•\-·*\s]+/, "").trim();
      if (!clean) continue;
      const mConf = clean.match(/^\[(?:본문\s*확인|확인)\]\s*(.+)$/);
      if (mConf && mConf[1].trim()) {
        confirmed.push(mConf[1].trim());
        continue;
      }
      const mInf = clean.match(/^\[(?:AI\s*추정|추정)\]\s*(.+)$/);
      if (mInf && mInf[1].trim()) {
        inferred.push(mInf[1].trim());
        continue;
      }
      general.push(clean);
    }
    return { confirmed, inferred, general };
  }

  function parseNutritionInfo(rawText) {
    let text = String(rawText || "").trim();
    if (!text || text === "__LOADING__") return null;

    let isReference = false;
    if (text.startsWith("유사 식품 참고값")) {
      isReference = true;
      text = text.replace(/^유사\s*식품\s*참고값\s*[·|]\s*/, "").trim();
    }

    const match = text.match(/^\[([^\]]+)\]\s*(.+)$/);
    if (!match) return null;

    const header = match[1].trim();
    const body = match[2].trim();
    const tokens = body.split(/\s*[|·]\s*/).map((t) => t.trim()).filter(Boolean);
    const aliasMap = {
      열량: "열량",
      탄: "탄수화물",
      탄수화물: "탄수화물",
      단: "단백질",
      단백질: "단백질",
      지: "지방",
      지방: "지방",
      당류: "당류",
      나트륨: "나트륨",
    };

    const metrics = [];
    for (const tok of tokens) {
      const kcalOnly = tok.match(/^([\d,.]+\s*kcal)$/i);
      if (kcalOnly) {
        metrics.push(["열량", kcalOnly[1].replace(/\s+/g, "")]);
        continue;
      }
      const kv = tok.match(/^(열량|탄수화물|탄|단백질|단|지방|지|당류|나트륨)\s+(.+)$/);
      if (kv) {
        metrics.push([aliasMap[kv[1]] || kv[1], kv[2].trim()]);
      }
    }

    if (metrics.length < 2) return null;
    return {
      isReference,
      header,
      metrics: metrics.slice(0, 6),
    };
  }

  function formatCommentsHtml(commentsText) {
    const raw = String(commentsText || "").trim();
    if (!raw) {
      return '<div class="muted">작성된 댓글이 없습니다.</div>';
    }
    const blocks = raw.split(/\n\n+/).map((b) => b.trim()).filter(Boolean);
    return blocks
      .map((block) => {
        const lines = block.split(/\r?\n/);
        const first = lines[0] || "";
        const isReply = first.trimStart().startsWith("↳");
        const headerMatch = first.match(/^\s*(↳\s*)?\[([^\]]+)\](?:\s*\(([^)]+)\))?\s*$/);
        const cls = isReply ? "comment-block comment-reply" : "comment-block";
        if (headerMatch && lines.length >= 2) {
          const author = escapeHtml(headerMatch[2].trim());
          const ts = headerMatch[3] ? `<span class="comment-ts">${escapeHtml(headerMatch[3].trim())}</span>` : "";
          const bodyLines = lines
            .slice(1)
            .map((ln) => ln.replace(/^\s*↳\s*/, "").replace(/\s*Unfold\s*▼\s*$/, "").trim())
            .filter(Boolean)
            .map((ln) => escapeHtml(ln));
          return `
            <div class="${cls}">
              <div><span class="comment-author">${author}</span>${ts}</div>
              <div class="comment-body">${bodyLines.join("<br>")}</div>
            </div>
          `;
        }
        const fallback = lines.map((ln) => escapeHtml(ln)).join("<br>");
        return `<div class="${cls}"><div class="comment-body">${fallback}</div></div>`;
      })
      .join("");
  }

  function updateStatsBadge() {
    const total = state.deals.length;
    const analyzed = state.deals.filter((d) => d.is_analyzed).length;
    dom.statsBadge.textContent = `총 ${total}건 · 분석완료 ${analyzed}건`;
  }

  function applyFiltersAndRender() {
    const query = dom.searchInput.value.trim().toLowerCase();
    const mall = dom.mallFilter.value;
    const status = dom.statusFilter.value;
    const sort = dom.sortOrder.value;
    const hideEnded = dom.chkHideEnded.checked;

    let result = state.deals.filter((d) => {
      if (state.aiSearch && !state.aiSearch.matchedIds.has(d.post_id)) {
        return false;
      }
      if (mall !== "ALL" && (d.mall_name || "기타") !== mall) {
        return false;
      }
      if (status === "ANALYZED" && !d.is_analyzed) return false;
      if (status === "UNANALYZED" && d.is_analyzed) return false;
      if (hideEnded && isDealEffectivelyEnded(d)) return false;

      if (query && !state.aiSearch) {
        const haystack = [
          d.product_name,
          d.raw_title,
          d.mall_name,
          d.key_summary,
          d.comment_summary,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });

    result = [...result].sort((a, b) => {
      if (sort === "PRICE_ASC") {
        const pa = getEffectivePrice(a) ?? Number.MAX_SAFE_INTEGER;
        const pb = getEffectivePrice(b) ?? Number.MAX_SAFE_INTEGER;
        if (pa !== pb) return pa - pb;
      } else if (sort === "UNIT_ASC") {
        const ua = a.is_analyzed && a.unit_price_100 ? a.unit_price_100 : Number.MAX_SAFE_INTEGER;
        const ub = b.is_analyzed && b.unit_price_100 ? b.unit_price_100 : Number.MAX_SAFE_INTEGER;
        if (ua !== ub) return ua - ub;
      } else if (sort === "DISCOUNT_DESC") {
        const da = a.is_analyzed && typeof a.discount_rate === "number" ? a.discount_rate : -1;
        const db = b.is_analyzed && typeof b.discount_rate === "number" ? b.discount_rate : -1;
        if (da !== db) return db - da;
      }
      return Number(b.post_id || 0) - Number(a.post_id || 0);
    });

    state.filteredDeals = result;
    dom.filteredCount.textContent = `${result.length}건`;
    renderDealList();
    updateCompareBar();
    renderDetailPane();
  }

  function renderDealList() {
    if (state.filteredDeals.length === 0) {
      dom.dealList.innerHTML = '<div class="empty-list">조건에 맞는 핫딜이 없습니다.</div>';
      dom.chkSelectAll.checked = false;
      return;
    }

    const allChecked =
      state.filteredDeals.length > 0 &&
      state.filteredDeals.every((d) => state.checkedIds.has(d.post_id));
    dom.chkSelectAll.checked = allChecked;

    dom.dealList.innerHTML = state.filteredDeals
      .map((d) => {
        const active = d.post_id === state.selectedPostId ? "active" : "";
        const ended = isDealEffectivelyEnded(d) ? "ended" : "";
        const checked = state.checkedIds.has(d.post_id) ? "checked" : "";
        const title = d.is_analyzed && d.product_name ? d.product_name : cleanDisplayTitle(d.raw_title);
        const price = getEffectivePrice(d);
        const priceText = price !== null ? formatPrice(price) : "가격 미표기";
        const unitText =
          d.is_analyzed && d.unit_price_100 && d.unit_type
            ? `100${escapeHtml(d.unit_type)}당 ${d.unit_price_100.toLocaleString("ko-KR")}원`
            : "";
        const discountText =
          d.is_analyzed && typeof d.discount_rate === "number" ? `${d.discount_rate}% 할인` : "";
        const busy = state.busySingleIds.has(d.post_id);

        return `
          <div class="deal-item ${active} ${ended}" data-post-id="${escapeHtml(d.post_id)}">
            <div class="deal-item-check">
              <input type="checkbox" class="deal-check" data-post-id="${escapeHtml(d.post_id)}" ${checked} />
            </div>
            <div class="deal-item-body">
              <div class="deal-item-badges">
                <span class="badge badge-mall">${escapeHtml(d.mall_name || "기타")}</span>
                ${
                  busy
                    ? '<span class="badge badge-alert">분석중...</span>'
                    : d.is_analyzed
                    ? '<span class="badge badge-analyzed">분석완료</span>'
                    : '<span class="badge badge-pending">미분석</span>'
                }
                ${d.is_ended ? '<span class="badge badge-ended">종료</span>' : ""}
                ${d.deal_alert ? `<span class="badge badge-alert">${escapeHtml(d.deal_alert)}</span>` : ""}
              </div>
              <div class="deal-item-title">${escapeHtml(title)}</div>
              <div class="deal-item-meta">
                <span class="price-strong">${escapeHtml(priceText)}</span>
                ${unitText ? `<span>${unitText}</span>` : ""}
                ${discountText ? `<span>${escapeHtml(discountText)}</span>` : ""}
                ${d.comment_count ? `<span>댓글 ${d.comment_count}</span>` : ""}
              </div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderDetailPane() {
    const deal = state.deals.find((d) => d.post_id === state.selectedPostId);
    if (!deal) {
      dom.detailPane.innerHTML = `
        <div class="empty-detail">
          <div class="empty-icon">🛒</div>
          <h2>핫딜을 선택해 주세요</h2>
          <p>왼쪽 목록에서 상품을 클릭하면 AI 요약, 댓글 여론, 단가 및 식약처 영양정보를 확인할 수 있습니다.</p>
        </div>
      `;
      return;
    }

    const title = deal.is_analyzed && deal.product_name ? deal.product_name : cleanDisplayTitle(deal.raw_title);
    const isBusy = state.busySingleIds.has(deal.post_id);
    const price = getEffectivePrice(deal);
    const unitText =
      deal.is_analyzed && deal.unit_price_text
        ? deal.unit_price_text
        : deal.is_analyzed
        ? "단위가격 미표기"
        : "분석 필요";
    const discountText =
      deal.is_analyzed && deal.discount_text ? deal.discount_text : deal.is_analyzed ? "할인율 미표기" : "분석 필요";
    const shippingText = deal.shipping_fee || (deal.is_analyzed ? "미표기" : "분석 필요");

    const purchaseHref = safeExternalUrl(deal.purchase_url || deal.post_url);
    const postHref = safeExternalUrl(deal.post_url);

    let summaryHtml = '<div class="muted">아직 AI 분석이 실행되지 않았습니다. 상단 "AI 분석하기" 버튼을 눌러 상세 분석을 시작하세요.</div>';
    if (deal.is_analyzed) {
      const { confirmed, inferred, general } = parseSummarySections(deal.key_summary);
      const items = [
        ...confirmed.map((t) => `<li><span class="tag-confirmed">[본문 확인]</span> ${escapeHtml(t)}</li>`),
        ...inferred.map((t) => `<li><span class="tag-estimated">[AI 추정]</span> ${escapeHtml(t)}</li>`),
        ...general.map((t) => `<li>${escapeHtml(t)}</li>`),
      ];
      summaryHtml = items.length
        ? `<ul class="summary-list">${items.join("")}</ul>`
        : '<div class="muted">요약 정보가 없습니다.</div>';
    }

    let commentSummaryHtml = '<div class="muted">수집된 댓글 요약이 없습니다.</div>';
    if (deal.comment_summary) {
      const cLines = deal.comment_summary
        .split(/\r?\n/)
        .map((ln) => ln.replace(/^[•\-·*\s]+/, "").trim())
        .filter(Boolean);
      if (cLines.length) {
        commentSummaryHtml = `<ul class="summary-list">${cLines.map((ln) => `<li>${escapeHtml(ln)}</li>`).join("")}</ul>`;
      }
    }

    let nutritionHtml = '<div class="muted">분석 완료 후 식약처 영양정보가 표시됩니다.</div>';
    if (deal.is_analyzed) {
      const parsedNut = parseNutritionInfo(deal.nutrition_info);
      if (parsedNut) {
        const refBadge = parsedNut.isReference
          ? '<span class="badge badge-alert">유사 식품 참고값</span> '
          : "";
        nutritionHtml = `
          <div style="margin-bottom:8px; font-size:12px; color:#475569;">
            ${refBadge}<strong>${escapeHtml(parsedNut.header)}</strong>
          </div>
          <div class="nutrition-grid">
            ${parsedNut.metrics
              .map(
                ([k, v]) => `
                  <div class="nut-item">
                    <span class="muted">${escapeHtml(k)}</span>
                    <strong>${escapeHtml(v)}</strong>
                  </div>
                `
              )
              .join("")}
          </div>
        `;
      } else {
        nutritionHtml = `<div class="muted">${escapeHtml(deal.nutrition_info || "식약처 영양정보가 아직 조회되지 않았습니다.")}</div>`;
      }
    }

    dom.detailPane.innerHTML = `
      <div class="detail-header">
        <div>
          <div class="deal-item-badges">
            <span class="badge badge-mall">${escapeHtml(deal.mall_name || "기타")}</span>
            ${deal.is_analyzed ? '<span class="badge badge-analyzed">분석완료</span>' : '<span class="badge badge-pending">미분석</span>'}
            ${deal.is_ended ? '<span class="badge badge-ended">종료/품절</span>' : ""}
            ${deal.deal_alert ? `<span class="badge badge-alert">${escapeHtml(deal.deal_alert)}</span>` : ""}
            ${deal.comment_sentiment && deal.comment_sentiment !== "없음" ? `<span class="badge badge-mall">여론: ${escapeHtml(deal.comment_sentiment)}</span>` : ""}
          </div>
          <h2 class="detail-title">${escapeHtml(title)}</h2>
          <div class="detail-raw-title">원문: ${escapeHtml(deal.raw_title || "")}</div>
        </div>

        <div class="detail-actions">
          ${
            purchaseHref !== "#"
              ? `<a class="btn btn-primary" href="${escapeHtml(purchaseHref)}" target="_blank" rel="noopener noreferrer">구매 링크 열기</a>`
              : ""
          }
          ${
            postHref !== "#"
              ? `<a class="btn btn-secondary" href="${escapeHtml(postHref)}" target="_blank" rel="noopener noreferrer">게시글 원문</a>`
              : ""
          }
          <button id="btnDetailAnalyze" class="btn btn-accent" ${isBusy ? "disabled" : ""}>
            ${isBusy ? "분석 중..." : deal.is_analyzed ? "AI 재분석" : "AI 분석하기"}
          </button>
          <button id="btnToggleEnded" class="btn btn-secondary">
            ${deal.is_ended ? "종료 해제" : "종료 표시"}
          </button>
        </div>
      </div>

      <div class="metrics-grid">
        <div class="metric-card accent">
          <div class="metric-label">결제가</div>
          <div class="metric-value">${escapeHtml(price !== null ? formatPrice(price) : "미표기")}</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">100g/ml 단가</div>
          <div class="metric-value" style="font-size:14px;">${escapeHtml(unitText)}</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">할인율</div>
          <div class="metric-value" style="font-size:14px;">${escapeHtml(discountText)}</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">배송비</div>
          <div class="metric-value" style="font-size:14px;">${escapeHtml(shippingText)}</div>
        </div>
      </div>

      <div class="info-chips">
        <div class="info-chip"><strong>결제 조건:</strong> ${escapeHtml(deal.purchase_condition || "정보 없음")}</div>
        <div class="info-chip"><strong>적립/혜택:</strong> ${escapeHtml(deal.reward_benefit || "없음")}</div>
        <div class="info-chip"><strong>수집일시:</strong> ${escapeHtml(deal.created_at || "-")}</div>
      </div>

      <div class="detail-section">
        <div class="detail-section-header">
          <h3>AI 핵심 요약</h3>
        </div>
        ${summaryHtml}
      </div>

      <div class="detail-section">
        <div class="detail-section-header">
          <h3>댓글 여론 요약 (${deal.comment_count || 0}건)</h3>
          ${
            deal.is_analyzed && deal.comments_text
              ? '<button id="btnResummarizeComments" class="btn btn-sm btn-secondary">댓글 다시 요약</button>'
              : ""
          }
        </div>
        ${commentSummaryHtml}
        ${
          deal.comments_text
            ? `<details class="raw-toggle">
                <summary>원문 댓글 보기</summary>
                <div class="raw-box">${formatCommentsHtml(deal.comments_text)}</div>
              </details>`
            : ""
        }
      </div>

      <div class="detail-section">
        <div class="detail-section-header">
          <h3>식약처 영양정보</h3>
        </div>
        ${nutritionHtml}
      </div>

      ${
        deal.body_text
          ? `<details class="raw-toggle">
              <summary>크롤링된 본문 원문 보기</summary>
              <div class="raw-box">${escapeHtml(deal.body_text)}</div>
            </details>`
          : ""
      }
    `;

    const btnDetailAnalyze = document.getElementById("btnDetailAnalyze");
    if (btnDetailAnalyze) {
      btnDetailAnalyze.addEventListener("click", () => analyzeSingleDeal(deal.post_id, Boolean(deal.is_analyzed)));
    }

    const btnToggleEnded = document.getElementById("btnToggleEnded");
    if (btnToggleEnded) {
      btnToggleEnded.addEventListener("click", () => toggleEnded(deal.post_id, !deal.is_ended));
    }

    const btnResummarize = document.getElementById("btnResummarizeComments");
    if (btnResummarize) {
      btnResummarize.addEventListener("click", () => resummarizeComments(deal.post_id, btnResummarize));
    }
  }

  function updateCompareBar() {
    const count = state.checkedIds.size;
    if (count === 0) {
      dom.compareBar.classList.add("hidden");
      return;
    }
    dom.compareBar.classList.remove("hidden");
    dom.compareCountText.textContent = `${count}개 선택됨`;
    dom.btnOpenCompare.disabled = count < 2;
  }

  function openCompareModal() {
    const selected = state.deals.filter((d) => state.checkedIds.has(d.post_id));
    if (selected.length < 2) {
      showToast("비교할 상품을 2개 이상 선택해 주세요.", "error");
      return;
    }

    const unitPrices = selected
      .map((d) => (d.is_analyzed && d.unit_price_100 ? d.unit_price_100 : null))
      .filter((v) => v !== null);
    const minUnit = unitPrices.length ? Math.min(...unitPrices) : null;
    const maxUnit = unitPrices.length ? Math.max(...unitPrices) : null;

    const headerCols = selected
      .map((d) => {
        const title = d.is_analyzed && d.product_name ? d.product_name : cleanDisplayTitle(d.raw_title);
        return `<th>${escapeHtml(title)}<div class="muted">${escapeHtml(d.mall_name || "기타")}</div></th>`;
      })
      .join("");

    const makeRow = (label, fn) =>
      `<tr><th>${escapeHtml(label)}</th>${selected.map((d) => `<td>${fn(d)}</td>`).join("")}</tr>`;

    const rows = [
      makeRow("결제가", (d) => `<strong>${escapeHtml(formatPrice(getEffectivePrice(d)))}</strong>`),
      makeRow("100g/ml 단가", (d) => {
        if (!d.is_analyzed || !d.unit_price_100) return '<span class="muted">미표기</span>';
        const isBest = minUnit !== null && d.unit_price_100 === minUnit && unitPrices.length >= 2;
        const pct = maxUnit ? Math.max(12, Math.round((d.unit_price_100 / maxUnit) * 100)) : 100;
        return `
          <div>
            <strong>${d.unit_price_100.toLocaleString("ko-KR")}원 / 100${escapeHtml(d.unit_type || "g")}</strong>
            ${isBest ? '<span class="best-unit-badge">최저단가</span>' : ""}
          </div>
          <div class="unit-bar-track"><div class="unit-bar-fill" style="width:${pct}%"></div></div>
        `;
      }),
      makeRow("할인율", (d) => escapeHtml(d.discount_text || "-")),
      makeRow("배송비", (d) => escapeHtml(d.shipping_fee || "-")),
      makeRow("결제 조건", (d) => escapeHtml(d.purchase_condition || "-")),
      makeRow("적립 혜택", (d) => escapeHtml(d.reward_benefit || "-")),
      makeRow("댓글 여론", (d) => {
        const sentiment = d.comment_sentiment && d.comment_sentiment !== "없음" ? `[${d.comment_sentiment}] ` : "";
        const alert = d.deal_alert ? `⚠️ ${d.deal_alert} ` : "";
        return escapeHtml(`${alert}${sentiment}${d.comment_summary || "요약 없음"}`);
      }),
      makeRow("영양정보", (d) => {
        const parsed = parseNutritionInfo(d.nutrition_info);
        if (!parsed) return `<span class="muted">${escapeHtml(d.nutrition_info || "정보 없음")}</span>`;
        return `
          <div><strong>${escapeHtml(parsed.header)}</strong></div>
          <div>${parsed.metrics.map(([k, v]) => `${escapeHtml(k)}: ${escapeHtml(v)}`).join(" · ")}</div>
        `;
      }),
    ].join("");

    dom.compareBody.innerHTML = `
      <table class="compare-table">
        <thead><tr><th>항목</th>${headerCols}</tr></thead>
        <tbody>${rows}</tbody>
      </table>
    `;
    dom.compareModal.classList.remove("hidden");
  }

  async function loadDeals(preserveSelection = true) {
    const data = await apiFetch("api/deals");
    state.deals = data.deals || [];
    if (!preserveSelection || !state.deals.some((d) => d.post_id === state.selectedPostId)) {
      state.selectedPostId = state.deals.length ? state.deals[0].post_id : null;
    }
    const existingIds = new Set(state.deals.map((d) => d.post_id));
    for (const id of Array.from(state.checkedIds)) {
      if (!existingIds.has(id)) state.checkedIds.delete(id);
    }
    updateStatsBadge();
    applyFiltersAndRender();
  }

  async function crawlLatestDeals() {
    const limit = Number(dom.crawlLimit.value || 50);
    dom.btnCrawl.disabled = true;
    dom.btnCrawl.textContent = "불러오는 중...";
    try {
      const res = await apiFetch("api/deals/crawl", {
        method: "POST",
        body: JSON.stringify({ limit }),
      });
      await loadDeals(true);
      showToast(`수집 완료: 신규 ${res.new_count}건 (총 ${res.fetched_count}건 확인)`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      dom.btnCrawl.disabled = false;
      dom.btnCrawl.textContent = "최신 핫딜 불러오기";
    }
  }

  async function analyzeSingleDeal(postId, force = false) {
    if (state.busySingleIds.has(postId)) return;
    state.busySingleIds.add(postId);
    renderDealList();
    renderDetailPane();
    try {
      const suffix = force ? "?force=true" : "";
      const res = await apiFetch(`api/deals/${encodeURIComponent(postId)}/analyze${suffix}`, {
        method: "POST",
      });
      if (res.deal) {
        const idx = state.deals.findIndex((d) => d.post_id === postId);
        if (idx >= 0) state.deals[idx] = res.deal;
      }
      updateStatsBadge();
      applyFiltersAndRender();
      showToast(
        res.cached
          ? "이미 분석된 결과를 불러왔습니다."
          : "AI 분석 및 영양정보 조회가 완료되었습니다.",
        "success"
      );
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      state.busySingleIds.delete(postId);
      renderDealList();
      renderDetailPane();
    }
  }

  async function resummarizeComments(postId, btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "요약 중...";
    try {
      const res = await apiFetch(`api/deals/${encodeURIComponent(postId)}/comment-summary`, {
        method: "POST",
      });
      const deal = state.deals.find((d) => d.post_id === postId);
      if (deal) {
        deal.comment_summary = res.comment_summary;
        deal.comment_sentiment = res.comment_sentiment;
        deal.deal_alert = res.deal_alert;
      }
      applyFiltersAndRender();
      showToast("댓글 여론 요약을 갱신했습니다.", "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btnEl.disabled = false;
      btnEl.textContent = "댓글 다시 요약";
    }
  }

  async function toggleEnded(postId, isEnded) {
    try {
      const res = await apiFetch(`api/deals/${encodeURIComponent(postId)}/ended`, {
        method: "PATCH",
        body: JSON.stringify({ is_ended: isEnded }),
      });
      const deal = state.deals.find((d) => d.post_id === postId);
      if (deal) deal.is_ended = res.is_ended;
      applyFiltersAndRender();
      showToast(isEnded ? "종료된 딜로 표시했습니다." : "종료 표시를 해제했습니다.", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function showJobProgress(job) {
    dom.jobProgressBar.classList.remove("hidden");
    const pct = job.total > 0 ? Math.round((job.current / job.total) * 100) : 0;
    dom.jobProgressLabel.textContent = job.current_title
      ? `분석 중: ${cleanDisplayTitle(job.current_title)}`
      : "일괄 분석 진행 중...";
    dom.jobProgressCount.textContent = `${job.current} / ${job.total}`;
    dom.jobProgressFill.style.width = `${pct}%`;
    dom.btnBatchAnalyze.disabled = true;
    dom.btnAnalyzeSelected.disabled = true;
  }

  function stopJobPolling() {
    if (state.jobPollTimer) {
      window.clearInterval(state.jobPollTimer);
      state.jobPollTimer = null;
    }
    state.activeJobId = null;
    state.lastCompletedCount = 0;
    dom.jobProgressBar.classList.add("hidden");
    dom.btnBatchAnalyze.disabled = false;
    dom.btnAnalyzeSelected.disabled = false;
  }

  function startJobPolling(jobId) {
    state.activeJobId = jobId;
    state.lastCompletedCount = 0;
    if (state.jobPollTimer) window.clearInterval(state.jobPollTimer);

    const poll = async () => {
      try {
        const job = await apiFetch(`api/jobs/${encodeURIComponent(jobId)}`);
        showJobProgress(job);

        const completedCount = (job.completed_ids || []).length;
        if (completedCount > state.lastCompletedCount) {
          state.lastCompletedCount = completedCount;
          await loadDeals(true);
        }

        if (job.status !== "running") {
          stopJobPolling();
          await loadDeals(true);
          const failCount = (job.failed || []).length;
          if (job.status === "cancelled") {
            showToast(`일괄 분석이 중단되었습니다. (완료 ${completedCount}건)`);
          } else if (job.status === "quota_exceeded") {
            showToast(`오늘의 서버 AI 호출 한도에 도달해 중단되었습니다. (완료 ${completedCount}건)`, "error");
          } else if (failCount > 0) {
            showToast(`일괄 분석 완료: 성공 ${completedCount}건, 실패 ${failCount}건`, "error");
          } else {
            showToast(`일괄 분석 완료: 총 ${completedCount}건`, "success");
          }
        }
      } catch (err) {
        stopJobPolling();
        showToast(`작업 상태 확인 오류: ${err.message}`, "error");
      }
    };

    poll();
    state.jobPollTimer = window.setInterval(poll, 1000);
  }

  async function startBatchAnalyze(postIds) {
    if (!postIds.length) {
      showToast("분석할 게시글이 없습니다.", "error");
      return;
    }
    const targetIds = postIds.slice(0, 50);
    if (postIds.length > 50) {
      showToast("한 번에 최대 50건까지 일괄 분석할 수 있어 상위 50건만 진행합니다.");
    }
    try {
      const res = await apiFetch("api/jobs/analyze", {
        method: "POST",
        body: JSON.stringify({ post_ids: targetIds }),
      });
      startJobPolling(res.job_id);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function cancelActiveJob() {
    if (!state.activeJobId) return;
    try {
      await apiFetch(`api/jobs/${encodeURIComponent(state.activeJobId)}/cancel`, {
        method: "POST",
      });
      showToast("중단 요청을 보냈습니다. 현재 항목 처리 후 멈춥니다.");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function runAISearch() {
    const query = dom.searchInput.value.trim();
    if (!query) {
      showToast("AI 검색어를 입력해 주세요.", "error");
      return;
    }
    const strict = dom.chkStrictAI.checked;
    dom.btnAISearch.disabled = true;
    dom.btnAISearch.textContent = "검색 중...";
    try {
      const res = await apiFetch("api/deals/search-ai", {
        method: "POST",
        body: JSON.stringify({ query, strict_confirmed: strict }),
      });
      const matchedIds = new Set(res.matched_post_ids || []);
      const keywords = res.expanded_keywords || [];
      state.aiSearch = { query, strict, matchedIds, keywords };
      dom.btnClearAI.classList.remove("hidden");
      dom.aiSearchBanner.classList.remove("hidden");
      dom.aiSearchBanner.textContent = `AI 검색 "${query}" (${strict ? "엄격 모드" : "확장 모드"}) · 연관 키워드: ${keywords.join(", ") || "없음"} · 매칭 ${matchedIds.size}건`;
      applyFiltersAndRender();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      dom.btnAISearch.disabled = false;
      dom.btnAISearch.textContent = "AI 검색";
    }
  }

  function clearAISearch() {
    state.aiSearch = null;
    dom.btnClearAI.classList.add("hidden");
    dom.aiSearchBanner.classList.add("hidden");
    dom.aiSearchBanner.textContent = "";
    applyFiltersAndRender();
  }

  function bindEvents() {
    dom.btnCrawl.addEventListener("click", crawlLatestDeals);

    dom.btnBatchAnalyze.addEventListener("click", () => {
      const unanalyzed = state.filteredDeals
        .filter((d) => !d.is_analyzed)
        .map((d) => d.post_id);
      startBatchAnalyze(unanalyzed);
    });

    dom.btnAnalyzeSelected.addEventListener("click", () => {
      const unanalyzedSelected = state.deals
        .filter((d) => state.checkedIds.has(d.post_id) && !d.is_analyzed)
        .map((d) => d.post_id);
      if (!unanalyzedSelected.length) {
        showToast("선택한 항목 중 미분석 게시글이 없습니다.", "error");
        return;
      }
      startBatchAnalyze(unanalyzedSelected);
    });

    dom.btnCancelJob.addEventListener("click", cancelActiveJob);

    dom.searchInput.addEventListener("input", () => {
      if (!state.aiSearch) applyFiltersAndRender();
    });
    dom.searchInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        runAISearch();
      }
    });

    dom.btnAISearch.addEventListener("click", runAISearch);
    dom.btnClearAI.addEventListener("click", clearAISearch);

    [dom.mallFilter, dom.statusFilter, dom.sortOrder, dom.chkHideEnded].forEach((el) => {
      el.addEventListener("change", applyFiltersAndRender);
    });

    dom.chkSelectAll.addEventListener("change", () => {
      const checked = dom.chkSelectAll.checked;
      for (const d of state.filteredDeals) {
        if (checked) state.checkedIds.add(d.post_id);
        else state.checkedIds.delete(d.post_id);
      }
      renderDealList();
      updateCompareBar();
    });

    dom.dealList.addEventListener("click", (e) => {
      const checkEl = e.target.closest(".deal-check");
      if (checkEl) {
        const postId = checkEl.dataset.postId;
        if (checkEl.checked) state.checkedIds.add(postId);
        else state.checkedIds.delete(postId);
        updateCompareBar();
        const allChecked =
          state.filteredDeals.length > 0 &&
          state.filteredDeals.every((d) => state.checkedIds.has(d.post_id));
        dom.chkSelectAll.checked = allChecked;
        return;
      }

      const itemEl = e.target.closest(".deal-item");
      if (itemEl) {
        state.selectedPostId = itemEl.dataset.postId;
        renderDealList();
        renderDetailPane();
      }
    });

    dom.btnClearSelection.addEventListener("click", () => {
      state.checkedIds.clear();
      renderDealList();
      updateCompareBar();
    });

    dom.btnOpenCompare.addEventListener("click", openCompareModal);
    dom.btnCloseCompare.addEventListener("click", () => dom.compareModal.classList.add("hidden"));
    dom.compareBackdrop.addEventListener("click", () => dom.compareModal.classList.add("hidden"));
  }

  async function init() {
    bindEvents();
    try {
      const [, , activeJobRes] = await Promise.all([
        apiFetch("api/health"),
        loadDeals(false),
        apiFetch("api/jobs/active"),
      ]);
      if (activeJobRes && activeJobRes.job) {
        showJobProgress(activeJobRes.job);
        startJobPolling(activeJobRes.job.job_id);
      }
    } catch (err) {
      showToast(`초기 데이터 로딩 실패: ${err.message}`, "error");
    }
  }

  init();
})();
