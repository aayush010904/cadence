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
})();
