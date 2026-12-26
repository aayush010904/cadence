(() => {
  const root = document.documentElement;
  const themeBtn = document.querySelector("[data-theme-toggle]");

  const getPreferredTheme = () => {
    const saved = localStorage.getItem("cadence-theme");
    if (saved === "light" || saved === "dark") return saved;
    return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  };

  const applyTheme = (theme) => {
    root.setAttribute("data-theme", theme);
    if (themeBtn) {
      const isLight = theme === "light";
      themeBtn.setAttribute("aria-pressed", String(isLight));
      themeBtn.setAttribute("aria-label", isLight ? "Switch to dark theme" : "Switch to light theme");
    }
  };

  applyTheme(getPreferredTheme());

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      localStorage.setItem("cadence-theme", next);
      applyTheme(next);
    });
  }

  // Adaptive preview switcher (Dark vs Light)
  const previewImg = document.querySelector("[data-preview-img]");
  const previewCaption = document.querySelector("[data-preview-caption]");
  const previewButtons = Array.from(document.querySelectorAll("[data-preview-btn]"));

  if (previewImg && previewCaption && previewButtons.length > 0) {
    const selectPreview = (btn) => {
      previewButtons.forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      previewImg.src = btn.dataset.src;
      previewImg.alt = btn.dataset.alt;
      previewCaption.textContent = btn.dataset.caption;
    };

    previewButtons.forEach((btn, idx) => {
      btn.addEventListener("click", () => selectPreview(btn));
      btn.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
        event.preventDefault();
        const dir = event.key === "ArrowRight" ? 1 : -1;
        const nextBtn = previewButtons[(idx + dir + previewButtons.length) % previewButtons.length];
        selectPreview(nextBtn);
        nextBtn.focus();
      });
    });
  }

  // Distro tabs on download.html
  const tabs = Array.from(document.querySelectorAll('[role="tab"][data-distro]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"][data-distro-panel]'));

  if (tabs.length > 0 && panels.length > 0) {
    const activateTab = (tab) => {
      const target = tab.dataset.distro;
      tabs.forEach((t) => {
        const selected = t === tab;
        t.setAttribute("aria-selected", String(selected));
        t.setAttribute("tabindex", selected ? "0" : "-1");
      });
      panels.forEach((panel) => {
        panel.hidden = panel.dataset.distroPanel !== target;
      });
    };

    tabs.forEach((tab, idx) => {
      tab.addEventListener("click", () => activateTab(tab));
      tab.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
        event.preventDefault();
        const dir = event.key === "ArrowRight" ? 1 : -1;
        const nextTab = tabs[(idx + dir + tabs.length) % tabs.length];
        activateTab(nextTab);
        nextTab.focus();
      });
    });
  }

  // Copy buttons with aria-live feedback
  const liveStatus = document.querySelector("[data-copy-status]");
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const codeEl = document.getElementById(btn.dataset.copyTarget);
      if (!codeEl) return;
      const text = codeEl.textContent.trim();
      const original = btn.textContent;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "Copied";
        if (liveStatus) liveStatus.textContent = "Command copied to clipboard.";
      } catch {
        btn.textContent = "Select manually";
        if (liveStatus) liveStatus.textContent = "Clipboard unavailable. Select and copy manually.";
      }
      window.setTimeout(() => {
        btn.textContent = original;
      }, 1800);
    });
  });

  // Play Store–style Ratings & Reviews + Modal Dialog + Live GitHub Issues sync
  const reviewDialog = document.getElementById("review-dialog");
  const feedbackForm = document.querySelector("[data-feedback-form]");
  const starGroup = document.querySelector("[data-star-group]");
  const starSummary = document.querySelector("[data-star-summary]");
  const feedbackStatus = document.querySelector("[data-feedback-status]");
  const reviewsGrid = document.querySelector("[data-reviews-grid]");
  const reviewsToolbar = document.querySelector("[data-reviews-toolbar]");
  const avgScoreEl = document.querySelector("[data-avg-score]");
  const avgStarsEl = document.querySelector("[data-avg-stars]");
  const reviewCountEl = document.querySelector("[data-review-count]");

  const STAR_PATH = "M12 2.5l2.9 6.08 6.7.9-4.9 4.68 1.22 6.64L12 17.58l-5.92 3.22 1.22-6.64-4.9-4.68 6.7-.9L12 2.5z";

  const makeStarSvg = (filled, size = 16) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", String(size));
    svg.setAttribute("height", String(size));
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "currentColor");
    svg.setAttribute("aria-hidden", "true");
    if (!filled) svg.classList.add("star-empty");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", STAR_PATH);
    svg.appendChild(path);
    return svg;
  };

  const renderStarIcons = (container, rating, size = 16) => {
    container.replaceChildren();
    const rounded = Math.round(rating);
    for (let i = 1; i <= 5; i += 1) {
      container.appendChild(makeStarSvg(i <= rounded, size));
    }
  };

  // Dialog open/close + Safari fallback for closedby="any"
  let selectedRating = 5;
  let setRatingFn = () => {};

  const openReviewModal = (presetRating) => {
    if (typeof presetRating === "number") setRatingFn(presetRating);
    if (feedbackStatus) feedbackStatus.textContent = "";
    if (reviewDialog && typeof reviewDialog.showModal === "function") {
      reviewDialog.showModal();
    }
  };

  document.querySelectorAll("[data-open-review-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => openReviewModal());
  });

  document.querySelectorAll("[data-close-review-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => reviewDialog?.close());
  });

  if (reviewDialog && !("closedBy" in HTMLDialogElement.prototype)) {
    reviewDialog.addEventListener("click", (event) => {
      if (event.target !== reviewDialog) return;
      const rect = reviewDialog.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) reviewDialog.close();
    });
  }

  // Quick-rate bar stars
  const quickStars = Array.from(document.querySelectorAll("[data-quick-star]"));
  if (quickStars.length > 0) {
    const paintQuick = (n) => {
      quickStars.forEach((b) => b.classList.toggle("is-active", Number(b.dataset.quickStar) <= n));
    };
    const quickBar = document.querySelector("[data-quick-rate]");
    quickStars.forEach((btn) => {
      const val = Number(btn.dataset.quickStar);
      btn.addEventListener("mouseenter", () => paintQuick(val));
      btn.addEventListener("focus", () => paintQuick(val));
      btn.addEventListener("click", () => openReviewModal(val));
    });
    quickBar?.addEventListener("mouseleave", () => paintQuick(0));
  }

  // Modal star picker + form validation & GitHub Issue submission
  if (feedbackForm && starGroup) {
    const starBtns = Array.from(starGroup.querySelectorAll("[data-star-value]"));
    const reviewField = document.getElementById("feedback-review");

    const paintStars = (rating) => {
      starBtns.forEach((btn) => {
        btn.classList.toggle("is-active", Number(btn.dataset.starValue) <= rating);
      });
    };

    const setRating = (rating) => {
      selectedRating = Math.max(1, Math.min(5, rating));
      starBtns.forEach((btn) => {
        const val = Number(btn.dataset.starValue);
        btn.setAttribute("aria-checked", String(val === selectedRating));
        btn.tabIndex = val === selectedRating ? 0 : -1;
      });
      paintStars(selectedRating);
      if (starSummary) starSummary.textContent = `${selectedRating} / 5`;
    };
    setRatingFn = setRating;
    setRating(selectedRating);

    starBtns.forEach((btn, idx) => {
      const val = Number(btn.dataset.starValue);
      btn.addEventListener("click", () => setRating(val));
      btn.addEventListener("mouseenter", () => paintStars(val));
      btn.addEventListener("keydown", (event) => {
        if (!["ArrowRight", "ArrowUp", "ArrowLeft", "ArrowDown"].includes(event.key)) return;
        event.preventDefault();
        const dir = event.key === "ArrowRight" || event.key === "ArrowUp" ? 1 : -1;
        const nextIdx = Math.max(0, Math.min(starBtns.length - 1, idx + dir));
        setRating(Number(starBtns[nextIdx].dataset.starValue));
        starBtns[nextIdx].focus();
      });
    });

    starGroup.addEventListener("mouseleave", () => paintStars(selectedRating));

    const syncFieldValidity = (el, forceShow = false) => {
      if (!el) return true;
      const valid = el.value.trim().length >= (el.minLength > 0 ? el.minLength : 1);
      const showError = !valid && (forceShow || el.matches(":user-invalid") || el.classList.contains("is-invalid"));
      el.classList.toggle("is-invalid", showError);
      el.setAttribute("aria-invalid", String(showError));
      const errId = el.dataset.error;
      if (errId) {
        if (showError) el.setAttribute("aria-describedby", errId);
        else el.removeAttribute("aria-describedby");
      }
      return valid;
    };

    reviewField?.addEventListener("blur", () => {
      if (reviewField.value.length > 0) syncFieldValidity(reviewField, true);
    });
    reviewField?.addEventListener("input", () => {
      if (reviewField.classList.contains("is-invalid")) syncFieldValidity(reviewField, true);
    });

    feedbackForm.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!syncFieldValidity(reviewField, true)) {
        reviewField?.focus();
        return;
      }

      const formData = new FormData(feedbackForm);
      const kind = String(formData.get("kind") || "Review").trim();
      const setup = String(formData.get("setup") || "").trim();
      const review = String(formData.get("review") || "").trim();

      const stars = "★".repeat(selectedRating) + "☆".repeat(5 - selectedRating);
      const title = `[${kind}] ${selectedRating}/5 — ${review.slice(0, 60)}${review.length > 60 ? "…" : ""}`;
      const bodyLines = [
        `**Type:** ${kind}`,
        `**Rating:** ${stars} (${selectedRating}/5)`,
        "**Version:** v0.1.2",
      ];
      if (setup) bodyLines.push(`**Setup:** ${setup}`);
      bodyLines.push("", review);

      const url = new URL("https://github.com/aayush010904/cadence/issues/new");
      url.searchParams.set("title", title);
      url.searchParams.set("body", bodyLines.join("\n"));

      window.open(url.toString(), "_blank", "noopener,noreferrer");
      if (feedbackStatus) {
        feedbackStatus.textContent = "Opened a pre-filled GitHub Issue tab — submit it there to publish your review.";
      }
    });
  }

  // Live GitHub Issues community reviews & Play Store histogram
  if (reviewsGrid && avgScoreEl && avgStarsEl && reviewCountEl) {
    let allReviews = [];
    let activeFilter = "all";

    const parseReviewIssue = (issue) => {
      if (issue.pull_request) return null;
      const body = String(issue.body || "");
      const title = String(issue.title || "");
      const ratingMatch =
        body.match(/\*\*Rating:\*\*[^(\n]*\(([1-5])\/5\)/i) ||
        title.match(/^\[(?:Review|Feedback|Bug report|Feature request)\]\s*([1-5])\/5/i);
      if (!ratingMatch) return null;

      const rating = Number(ratingMatch[1]);
      const setupMatch = body.match(/\*\*Setup:\*\*\s*(.+)/i);
      const versionMatch = body.match(/\*\*Version:\*\*\s*(.+)/i);
      const cleanedBody = body
        .split("\n")
        .filter((line) => !/^\*\*(?:Type|Rating|Version|Setup):\*\*/i.test(line.trim()))
        .join("\n")
        .trim();

      return {
        id: issue.number,
        author: issue.user?.login || "GitHub user",
        avatar: issue.user?.avatar_url || "",
        rating,
        setup: setupMatch ? setupMatch[1].trim() : "",
        version: versionMatch ? versionMatch[1].trim() : "",
        text: cleanedBody || title,
        date: issue.created_at,
        url: issue.html_url,
      };
    };

    const formatDate = (iso) => {
      try {
        return new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" }).format(new Date(iso));
      } catch {
        return "";
      }
    };

    const renderReviewCards = () => {
      const filtered = activeFilter === "all"
        ? allReviews
        : allReviews.filter((r) => r.rating === Number(activeFilter));

      reviewsGrid.replaceChildren();

      if (allReviews.length === 0) {
        const empty = document.createElement("div");
        empty.className = "review-card review-empty-card";
        const h3 = document.createElement("h3");
        h3.textContent = "Be the first to review Cadence v0.1.2";
        const p = document.createElement("p");
        p.textContent = "Ratings submitted on GitHub appear here automatically with your star score and setup.";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-primary btn-sm";
        btn.textContent = "Write the first review";
        btn.addEventListener("click", () => openReviewModal(5));
        empty.append(h3, p, btn);
        reviewsGrid.appendChild(empty);
        return;
      }

      if (filtered.length === 0) {
        const empty = document.createElement("div");
        empty.className = "review-card review-empty-card";
        const p = document.createElement("p");
        p.textContent = `No ${activeFilter}-star reviews yet.`;
        empty.appendChild(p);
        reviewsGrid.appendChild(empty);
        return;
      }

      filtered.slice(0, 6).forEach((rev) => {
        const card = document.createElement("article");
        card.className = "review-card";

        const head = document.createElement("div");
        head.className = "review-card-head";

        const authorWrap = document.createElement("div");
        authorWrap.className = "review-author";

        if (rev.avatar) {
          const img = document.createElement("img");
          img.className = "review-avatar";
          img.src = rev.avatar;
          img.alt = "";
          img.width = 36;
          img.height = 36;
          img.loading = "lazy";
          authorWrap.appendChild(img);
        }

        const meta = document.createElement("div");
        meta.className = "review-author-meta";
        const name = document.createElement("span");
        name.className = "review-author-name";
        name.textContent = `@${rev.author}`;
        const dateEl = document.createElement("span");
        dateEl.className = "review-date";
        dateEl.textContent = formatDate(rev.date);
        meta.append(name, dateEl);
        authorWrap.appendChild(meta);
        head.appendChild(authorWrap);

        const starsRow = document.createElement("div");
        starsRow.className = "review-stars-row";
        const starsBox = document.createElement("div");
        starsBox.className = "ratings-score-stars";
        starsBox.setAttribute("aria-label", `${rev.rating} out of 5 stars`);
        renderStarIcons(starsBox, rev.rating, 15);
        starsRow.appendChild(starsBox);

        if (rev.version) {
          const verBadge = document.createElement("span");
          verBadge.className = "review-badge";
          verBadge.textContent = rev.version;
          starsRow.appendChild(verBadge);
        }
        if (rev.setup) {
          const setupBadge = document.createElement("span");
          setupBadge.className = "review-badge";
          setupBadge.textContent = rev.setup;
          starsRow.appendChild(setupBadge);
        }

        const bodyEl = document.createElement("p");
        bodyEl.className = "review-body";
        bodyEl.textContent = rev.text.length > 260 ? `${rev.text.slice(0, 260).trimEnd()}…` : rev.text;

        const foot = document.createElement("div");
        foot.className = "review-card-foot";
        const link = document.createElement("a");
        link.className = "link-arrow ratings-gh-link";
        link.href = rev.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "Read on GitHub";
        foot.appendChild(link);

        card.append(head, starsRow, bodyEl, foot);
        reviewsGrid.appendChild(card);
      });
    };

    const setFilter = (val) => {
      activeFilter = val;
      document.querySelectorAll("[data-filter-star]").forEach((btn) => {
        btn.setAttribute("aria-pressed", String(btn.dataset.filterStar === val));
      });
      document.querySelectorAll("[data-bar-star]").forEach((row) => {
        row.classList.toggle("is-selected", row.dataset.barStar === val);
      });
      renderReviewCards();
    };

    document.querySelectorAll("[data-filter-star]").forEach((btn) => {
      btn.addEventListener("click", () => setFilter(btn.dataset.filterStar));
    });
    document.querySelectorAll("[data-bar-star]").forEach((row) => {
      row.addEventListener("click", () => {
        const star = row.dataset.barStar;
        setFilter(activeFilter === star ? "all" : star);
      });
    });

    const renderSummary = () => {
      const counts = { 1: 0, 2: 0, 3: 0, 4: 0, 5: 0 };
      let total = 0;
      allReviews.forEach((r) => {
        counts[r.rating] += 1;
        total += r.rating;
      });
      const n = allReviews.length;
      if (n > 0) {
        const avg = total / n;
        avgScoreEl.textContent = avg.toFixed(1);
        renderStarIcons(avgStarsEl, avg, 18);
        avgStarsEl.setAttribute("aria-label", `${avg.toFixed(1)} out of 5 stars`);
        reviewCountEl.textContent = `Based on ${n} community ${n === 1 ? "review" : "reviews"}`;
        if (reviewsToolbar) reviewsToolbar.hidden = false;
      } else {
        avgScoreEl.textContent = "—";
        renderStarIcons(avgStarsEl, 0, 18);
        avgStarsEl.setAttribute("aria-label", "No ratings yet");
        reviewCountEl.textContent = "No community reviews yet";
        if (reviewsToolbar) reviewsToolbar.hidden = true;
      }

      for (let star = 1; star <= 5; star += 1) {
        const row = document.querySelector(`[data-bar-star="${star}"]`);
        if (!row) continue;
        const pct = n > 0 ? Math.round((counts[star] / n) * 100) : 0;
        const fill = row.querySelector(".rating-bar-fill");
        const countEl = row.querySelector(".rating-bar-count");
        if (fill) fill.style.width = `${pct}%`;
        if (countEl) countEl.textContent = String(counts[star]);
      }
    };

    fetch("https://api.github.com/repos/aayush010904/cadence/issues?state=all&per_page=30")
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((issues) => {
        allReviews = Array.isArray(issues) ? issues.map(parseReviewIssue).filter(Boolean) : [];
        renderSummary();
        renderReviewCards();
      })
      .catch(() => {
        allReviews = [];
        renderSummary();
        reviewsGrid.replaceChildren();
        const fallback = document.createElement("div");
        fallback.className = "review-card review-empty-card";
        const p = document.createElement("p");
        p.textContent = "Could not load live reviews right now. You can read and post reviews directly on GitHub.";
        const link = document.createElement("a");
        link.className = "btn btn-surface btn-sm";
        link.href = "https://github.com/aayush010904/cadence/issues";
        link.textContent = "Open GitHub Issues";
        fallback.append(p, link);
        reviewsGrid.appendChild(fallback);
      });
  }
})();
