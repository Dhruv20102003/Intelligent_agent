/* Company-Intelligence Agent dashboard enhancements (vanilla JS, CSP-safe, no innerHTML). */
(function () {
  "use strict";

  const RING_CIRCUMFERENCE = 2 * Math.PI * 24;
  const MAX_TILT_DEG = 3;
  const POLL_BUSY_MS = 5000;
  const POLL_IDLE_MS = 30000;

  const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const canHoverFine = window.matchMedia("(hover: hover) and (pointer: fine)");

  function motionAllowed() {
    return !prefersReducedMotion.matches;
  }

  function tiltAllowed() {
    return motionAllowed() && canHoverFine.matches;
  }

  /* ---------- Score rings & confidence bars ---------- */
  function animateCardMetrics(root) {
    const rings = root.querySelectorAll(".score-ring");
    rings.forEach(function (ring) {
      const score = Math.max(0, Math.min(100, Number(ring.dataset.score || "0")));
      const progress = ring.querySelector(".ring-progress");
      if (!progress) {
        return;
      }
      const targetOffset = RING_CIRCUMFERENCE - (RING_CIRCUMFERENCE * score) / 100;
      progress.setAttribute("stroke-dasharray", RING_CIRCUMFERENCE.toFixed(3));
      if (!motionAllowed()) {
        progress.setAttribute("stroke-dashoffset", targetOffset.toFixed(3));
        return;
      }
      progress.setAttribute("stroke-dashoffset", RING_CIRCUMFERENCE.toFixed(3));
      window.requestAnimationFrame(function () {
        window.requestAnimationFrame(function () {
          progress.setAttribute("stroke-dashoffset", targetOffset.toFixed(3));
        });
      });
    });

    const fills = root.querySelectorAll(".confidence-fill");
    fills.forEach(function (fill) {
      const conf = Math.max(0, Math.min(1, Number(fill.dataset.confidence || "0")));
      if (!motionAllowed()) {
        fill.style.setProperty("--conf", String(conf));
        return;
      }
      fill.style.setProperty("--conf", "0");
      window.requestAnimationFrame(function () {
        window.requestAnimationFrame(function () {
          fill.style.setProperty("--conf", String(conf));
        });
      });
    });
  }

  /* ---------- Subtle 3D card tilt + cursor-following highlight ---------- */
  function bindCardTilt(card) {
    if (card.dataset.tiltBound === "true") {
      return;
    }
    card.dataset.tiltBound = "true";

    card.addEventListener("pointermove", function (event) {
      if (!tiltAllowed() || event.pointerType !== "mouse") {
        return;
      }
      const rect = card.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) {
        return;
      }
      const px = (event.clientX - rect.left) / rect.width;
      const py = (event.clientY - rect.top) / rect.height;
      const rx = (0.5 - py) * 2 * MAX_TILT_DEG;
      const ry = (px - 0.5) * 2 * MAX_TILT_DEG;

      card.classList.add("is-tilting");
      card.style.setProperty("--mx", (px * 100).toFixed(2) + "%");
      card.style.setProperty("--my", (py * 100).toFixed(2) + "%");
      card.style.setProperty("--rx", rx.toFixed(2) + "deg");
      card.style.setProperty("--ry", ry.toFixed(2) + "deg");
    });

    card.addEventListener("pointerleave", function () {
      card.classList.remove("is-tilting");
      card.style.removeProperty("--rx");
      card.style.removeProperty("--ry");
    });
  }

  function bindAllCards(root) {
    root.querySelectorAll(".card").forEach(bindCardTilt);
  }

  /* ---------- Background network canvas + soft cursor glow ---------- */
  function initNetworkCanvas() {
    const canvas = document.getElementById("bg-network");
    const glow = document.getElementById("cursor-glow");
    if (!canvas) {
      return;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return;
    }

    let width = 0;
    let height = 0;
    let dots = [];
    let rafId = null;
    const mouse = { x: -9999, y: -9999, active: false };

    function dotTargetCount() {
      if (width < 640) {
        return 26;
      }
      return Math.min(64, Math.max(36, Math.round((width * height) / 26000)));
    }

    function createDots() {
      const count = dotTargetCount();
      dots = [];
      for (let i = 0; i < count; i += 1) {
        dots.push({
          x: Math.random() * width,
          y: Math.random() * height,
          vx: (Math.random() - 0.5) * 0.32,
          vy: (Math.random() - 0.5) * 0.32,
          r: 1.2 + Math.random() * 1.4,
          violet: i % 4 === 0,
        });
      }
    }

    function resize() {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      createDots();
      drawFrame(false);
    }

    function drawFrame(advance) {
      ctx.clearRect(0, 0, width, height);
      const linkDist = width < 640 ? 115 : 145;
      const mouseDist = 170;

      for (let i = 0; i < dots.length; i += 1) {
        const d = dots[i];
        if (advance) {
          d.x += d.vx;
          d.y += d.vy;

          if (d.x < -10) d.x = width + 10;
          if (d.x > width + 10) d.x = -10;
          if (d.y < -10) d.y = height + 10;
          if (d.y > height + 10) d.y = -10;

          if (mouse.active && canHoverFine.matches) {
            const dx = d.x - mouse.x;
            const dy = d.y - mouse.y;
            const distSq = dx * dx + dy * dy;
            if (distSq > 1 && distSq < mouseDist * mouseDist) {
              const dist = Math.sqrt(distSq);
              const push = ((mouseDist - dist) / mouseDist) * 0.45;
              d.x += (dx / dist) * push;
              d.y += (dy / dist) * push;
            }
          }
        }
      }

      // Connect nearby dots
      ctx.lineWidth = 1;
      for (let i = 0; i < dots.length; i += 1) {
        const a = dots[i];
        for (let j = i + 1; j < dots.length; j += 1) {
          const b = dots[j];
          const dx = a.x - b.x;
          const dy = a.y - b.y;
          const dist = Math.hypot(dx, dy);
          if (dist < linkDist) {
            const alpha = (1 - dist / linkDist) * 0.16;
            ctx.strokeStyle = a.violet || b.violet
              ? "rgba(139, 92, 246, " + alpha.toFixed(3) + ")"
              : "rgba(34, 211, 238, " + alpha.toFixed(3) + ")";
            ctx.beginPath();
            ctx.moveTo(a.x, a.y);
            ctx.lineTo(b.x, b.y);
            ctx.stroke();
          }
        }
      }

      // Connect dots near cursor
      if (advance && mouse.active && canHoverFine.matches) {
        for (let i = 0; i < dots.length; i += 1) {
          const d = dots[i];
          const dist = Math.hypot(d.x - mouse.x, d.y - mouse.y);
          if (dist < mouseDist) {
            const alpha = (1 - dist / mouseDist) * 0.34;
            ctx.strokeStyle = "rgba(34, 211, 238, " + alpha.toFixed(3) + ")";
            ctx.beginPath();
            ctx.moveTo(d.x, d.y);
            ctx.lineTo(mouse.x, mouse.y);
            ctx.stroke();
          }
        }
      }

      // Draw dots
      for (let i = 0; i < dots.length; i += 1) {
        const d = dots[i];
        ctx.fillStyle = d.violet ? "rgba(139, 92, 246, 0.55)" : "rgba(34, 211, 238, 0.55)";
        ctx.beginPath();
        ctx.arc(d.x, d.y, d.r, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    function stopLoop() {
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
    }

    function tick() {
      if (document.hidden || !motionAllowed()) {
        stopLoop();
        return;
      }
      drawFrame(true);
      rafId = window.requestAnimationFrame(tick);
    }

    function startLoop() {
      if (document.hidden || !motionAllowed() || rafId !== null) {
        return;
      }
      rafId = window.requestAnimationFrame(tick);
    }

    window.addEventListener("resize", resize);
    window.addEventListener("pointermove", function (event) {
      if (event.pointerType !== "mouse" || !tiltAllowed()) {
        return;
      }
      mouse.x = event.clientX;
      mouse.y = event.clientY;
      mouse.active = true;
      if (glow) {
        glow.style.transform =
          "translate3d(" + (event.clientX - 220) + "px, " + (event.clientY - 220) + "px, 0)";
        glow.classList.add("visible");
      }
    });
    document.addEventListener("mouseleave", function () {
      mouse.active = false;
      if (glow) {
        glow.classList.remove("visible");
      }
    });
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        stopLoop();
      } else {
        startLoop();
      }
    });
    prefersReducedMotion.addEventListener("change", function () {
      if (motionAllowed()) {
        startLoop();
      } else {
        stopLoop();
        if (glow) {
          glow.classList.remove("visible");
        }
        drawFrame(false);
      }
    });

    resize();
    startLoop();
  }

  /* ---------- Live DOM updates via DOMParser (no innerHTML) ---------- */
  function initLivePolling() {
    const root = document.getElementById("dashboard-live");
    if (!root) {
      return;
    }
    const activityBar = document.getElementById("activity-bar");
    let timerId = null;
    let inFlight = false;

    function isBusy() {
      return root.dataset.busy === "true";
    }

    function updateActivityUi(busy) {
      root.dataset.busy = busy ? "true" : "false";
      if (activityBar) {
        activityBar.classList.toggle("is-busy", busy);
      }
      const indicator = document.getElementById("live-indicator");
      if (indicator) {
        indicator.textContent = busy
          ? "Live · checking every 5s"
          : "Live · checking every 30s";
      }
    }

    function patchRunSection(doc) {
      const currentRun = document.getElementById("live-run");
      const nextRun = doc.getElementById("live-run");
      if (!currentRun || !nextRun) {
        return;
      }
      if (currentRun.dataset.runSig !== nextRun.dataset.runSig) {
        const imported = document.importNode(nextRun, true);
        if (motionAllowed()) {
          imported.classList.add("card-enter");
        }
        currentRun.replaceWith(imported);
        bindCardTilt(imported);
      }
    }

    function patchCompanies(doc) {
      const currentList = document.getElementById("live-companies");
      const nextList = doc.getElementById("live-companies");
      if (!currentList || !nextList) {
        return;
      }

      const existingByKey = new Map();
      currentList.querySelectorAll("[data-card-key]").forEach(function (el) {
        existingByKey.set(el.dataset.cardKey, el);
      });

      const nextChildren = Array.from(nextList.children);
      const nextKeys = new Set();
      let cursor = currentList.firstElementChild;

      nextChildren.forEach(function (nextEl) {
        const key = nextEl.dataset.cardKey;
        const sig = nextEl.dataset.cardSig;
        if (key) {
          nextKeys.add(key);
        }

        const existing = key ? existingByKey.get(key) : null;
        if (existing && existing.dataset.cardSig === sig) {
          // Keep unchanged node untouched so animations and hover state stay stable.
          if (existing !== cursor) {
            currentList.insertBefore(existing, cursor);
          } else {
            cursor = cursor.nextElementSibling;
          }
          return;
        }

        const imported = document.importNode(nextEl, true);
        imported.style.setProperty("--stagger", "0ms");
        if (motionAllowed()) {
          imported.classList.add("card-enter");
        } else {
          imported.classList.remove("card-enter");
        }

        if (existing) {
          if (existing === cursor) {
            existing.replaceWith(imported);
            cursor = imported.nextElementSibling;
          } else {
            currentList.insertBefore(imported, cursor);
            existing.remove();
          }
        } else {
          currentList.insertBefore(imported, cursor);
        }

        bindCardTilt(imported);
        animateCardMetrics(imported);
      });

      existingByKey.forEach(function (el, key) {
        if (!nextKeys.has(key)) {
          el.remove();
        }
      });
    }

    function scheduleNext() {
      if (timerId !== null) {
        window.clearTimeout(timerId);
        timerId = null;
      }
      if (document.hidden) {
        return;
      }
      const delay = isBusy() ? POLL_BUSY_MS : POLL_IDLE_MS;
      timerId = window.setTimeout(pollOnce, delay);
    }

    async function pollOnce() {
      if (document.hidden || inFlight) {
        return;
      }
      inFlight = true;
      const pollUrl = root.dataset.pollUrl || window.location.pathname + window.location.search;
      try {
        const response = await window.fetch(pollUrl, {
          headers: { "X-Requested-With": "dashboard-live" },
          cache: "no-store",
        });
        if (!response.ok) {
          return;
        }
        const html = await response.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const nextRoot = doc.getElementById("dashboard-live");
        if (!nextRoot) {
          return;
        }
        const nextBusy = nextRoot.dataset.busy === "true";
        patchRunSection(doc);
        patchCompanies(doc);
        updateActivityUi(nextBusy);
      } catch (_err) {
        // Silent retry on next scheduled interval.
      } finally {
        inFlight = false;
        scheduleNext();
      }
    }

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
      } else {
        pollOnce();
      }
    });

    scheduleNext();
  }

  /* ---------- Bootstrap ---------- */
  document.addEventListener("DOMContentLoaded", function () {
    bindAllCards(document);
    animateCardMetrics(document);
    initNetworkCanvas();
    initLivePolling();
  });
})();
