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

  // Feedback & Review star picker + pre-filled GitHub Issue submission
  const feedbackForm = document.querySelector("[data-feedback-form]");
  const starGroup = document.querySelector("[data-star-group]");
  const starSummary = document.querySelector("[data-star-summary]");
  const feedbackStatus = document.querySelector("[data-feedback-status]");

  if (feedbackForm && starGroup) {
    const starBtns = Array.from(starGroup.querySelectorAll("[data-star-value]"));
    let selectedRating = 5;

    const paintStars = (rating) => {
      starBtns.forEach((btn) => {
        const val = Number(btn.dataset.starValue);
        btn.classList.toggle("is-active", val <= rating);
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

    feedbackForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const formData = new FormData(feedbackForm);
      const kind = String(formData.get("kind") || "Review").trim();
      const setup = String(formData.get("setup") || "").trim();
      const review = String(formData.get("review") || "").trim();
      if (!review) return;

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
        feedbackStatus.textContent = "Opened a pre-filled GitHub Issue tab — click Submit there to publish your review.";
      }
    });
  }
})();
