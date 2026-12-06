<script lang="ts">
  import {
    Mascot,
    RadialMenu,
    clampToWorkArea,
    createDragGesture,
    emitMenuAction,
    fitWindow,
    getTotalAnimationDuration,
    mascotMonitor,
    startMascotDrag,
    startPassthrough,
  } from "@orbitkit/ui";
  import { getCurrentWindow, PhysicalPosition, PhysicalSize } from "@tauri-apps/api/window";
  import { onMount, tick } from "svelte";
  import type { OrbitKitConfig } from "@orbitkit/ui";

  let { config, mascotState = $bindable("idle") }: {
    config: OrbitKitConfig;
    mascotState?: "idle" | "recording" | "issue";
  } = $props();

  let menuOpen = $state(false);

  // Passthrough controller, started on mount
  let passthroughController: ReturnType<typeof startPassthrough> | null = null;

  // Hit region: the mascot button root
  let mascotEl: HTMLElement | null = $state(null);

  // Radial menu origin (0×0 anchor); its descendants are measured for the
  // open-state window fit.
  let menuOriginEl: HTMLElement | null = $state(null);

  // ── Dynamic window size (windows.mascotWindow.fitContent, OrbitKit K9) ────
  // The plugin creates the mascot window as a fixed square that fits the
  // fully open arc. With fitContent the window instead follows the visible
  // content: mascot-sized while collapsed, content-union-sized while the
  // menu is open, using the OrbitKit helpers (fitWindow / clampToWorkArea /
  // mascot_monitor) and DOM-measured content rects.
  const fitContentEnabled = config.windows?.mascotWindow?.fitContent === true;
  // The fixed overlay square Rust's show_overlay computes
  // (max(mascot, 2*(radius+itemSize)) + 16): pre-grown BEFORE the menu wave
  // mounts so spawn discs never clip, then refined down to the measured
  // union after the wave settles.
  const overlaySquare =
    Math.max(config.mascot.size, 2 * (config.menu.radius + (config.menu.itemSize ?? 44))) + 16;
  // Transparent padding kept around the measured content union (logical px).
  const FIT_PAD = 4;
  // Post-drag settle delay: must exceed the gesture's dragClearDelay
  // (400 ms) so the native drag is fully finished before the settle refit
  // clamps the window back into the work area.
  const SETTLE_DELAY_MS = 500;

  // Tracked window geometry (physical px): the OS is read exactly once at
  // boot, afterwards Moved/Resized events keep the pair current — fits
  // never read torn async geometry.
  let winPosPhys: { x: number; y: number } | null = null;
  let winSizePhys: { w: number; h: number } | null = null;
  // Fits run strictly sequentially: each measures live DOM + tracked geometry.
  let fitChain: Promise<void> = Promise.resolve();
  let settleTimer: ReturnType<typeof setTimeout> | null = null;

  // Drag vs click disambiguation
  const dragGesture = createDragGesture({
    openButton: "right",
    onDragStart: () => startMascotDrag(),
    onToggle: () => {
      void toggleMenu();
    },
    isMenuOpen: () => menuOpen,
    closeMenuInstant: () => {
      closeMenu();
    },
  });

  function scheduleSettle(): void {
    if (!fitContentEnabled) return;
    if (settleTimer) clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      settleTimer = null;
      if (dragGesture.isDragged) return;
      // While the menu is open the whole fitted window is an interactive
      // hit region and the open fit already covers it — only the collapsed
      // state re-clamps (e.g. after a native drag near a screen edge).
      if (menuOpen) return;
      void queueFit();
    }, SETTLE_DELAY_MS);
  }

  /** Visible content rects (logical px, window-local) for the fit union. */
  function contentRects(): { x: number; y: number; width: number; height: number }[] {
    const rects: { x: number; y: number; width: number; height: number }[] = [];
    const collect = (root: HTMLElement | null): void => {
      if (!root) return;
      for (const el of [root, ...root.querySelectorAll<HTMLElement>("*")]) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          rects.push({ x: r.x, y: r.y, width: r.width, height: r.height });
        }
      }
    };
    collect(mascotEl);
    if (menuOpen) collect(menuOriginEl);
    return rects;
  }

  /**
   * Sizes and positions the window to the CURRENT visible content
   * (collapsed: mascot box; open: mascot + menu union), keeping the
   * content's screen position identical unless the work-area clamp moves
   * the window (the content then rides with it, yielding to the edge like
   * any OS window). Idempotent: a fit that would not change the window
   * makes no native calls. `target` pre-grows the window to a square
   * (logical px) around the union — used before the menu wave mounts so
   * spawn discs never clip.
   */
  async function applyFit(opts: { target?: number } = {}): Promise<void> {
    if (!fitContentEnabled) return;
    if (dragGesture.isDragged) return; // the post-drop settle re-fits
    const win = getCurrentWindow();
    try {
      const scale = await win.scaleFactor();
      if (winPosPhys === null || winSizePhys === null) {
        // Boot only: the window predates this view; later geometry comes
        // from Moved/Resized events.
        const [pos, size] = await Promise.all([win.outerPosition(), win.innerSize()]);
        winPosPhys = { x: pos.x, y: pos.y };
        winSizePhys = { w: size.width, h: size.height };
      }
      const rects = contentRects();
      if (rects.length === 0) return;
      const fit = fitWindow(rects, scale, FIT_PAD);
      const targetPhys = opts.target !== undefined ? Math.round(opts.target * scale) : 0;
      const w = Math.max(fit.w, targetPhys);
      const h = Math.max(fit.h, targetPhys);
      // Anchor: keep the union's screen position (the union stays centred
      // inside any oversized target window).
      let x = winPosPhys.x + fit.offset.x - Math.floor((w - fit.w) / 2);
      let y = winPosPhys.y + fit.offset.y - Math.floor((h - fit.h) / 2);
      try {
        const mon = await mascotMonitor();
        const cl = clampToWorkArea(
          { x, y, width: w, height: h },
          {
            x: mon.workArea.x,
            y: mon.workArea.y,
            width: mon.workArea.width,
            height: mon.workArea.height,
          },
        );
        x = cl.x;
        y = cl.y;
      } catch {
        // Monitor info unavailable (e.g. mobile): place unclamped.
      }
      const unchanged =
        x === winPosPhys.x && y === winPosPhys.y && w === winSizePhys.w && h === winSizePhys.h;
      if (unchanged) return;
      winPosPhys = { x, y };
      winSizePhys = { w, h };
      await win.setSize(new PhysicalSize(w, h));
      await win.setPosition(new PhysicalPosition(x, y));
    } catch (err) {
      console.error("[MascotOverlayView] window fit failed:", err);
    }
  }

  /** Queues a fit; fits run strictly sequentially against live geometry. */
  function queueFit(opts: { target?: number } = {}): Promise<void> {
    fitChain = fitChain.then(() => applyFit(opts));
    return fitChain;
  }

  async function toggleMenu(): Promise<void> {
    if (!menuOpen) {
      // Grow to the overlay square BEFORE the spawn wave mounts, then
      // refine to the measured union once the wave has fully settled.
      if (fitContentEnabled) await queueFit({ target: overlaySquare });
      menuOpen = true;
      await tick();
      if (fitContentEnabled) {
        // Legacy arc layout: index-linear stagger (220 ms + 20 ms/item).
        const waveMs = getTotalAnimationDuration(config.menu.items.length, "open");
        setTimeout(() => {
          if (menuOpen) void queueFit();
        }, waveMs + 60);
      }
    } else {
      closeMenu();
    }
  }

  function closeMenu(): void {
    menuOpen = false;
    // The menu unmounts instantly (no close wave) — collapse the window to
    // the mascot box right away.
    if (fitContentEnabled) void queueFit();
  }

  onMount(() => {
    if (!mascotEl) return;
    passthroughController = startPassthrough({
      getWindow: () => getCurrentWindow(),
      intervalMs: 150,
      isDragging: () => dragGesture.isDragged,
    });
    passthroughController.registerHitRegion(() => {
      if (!mascotEl) return [];
      const rect = mascotEl.getBoundingClientRect();
      return [{ left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom }];
    });
    // Menu-open region: while the radial menu is visible the entire overlay
    // window stays interactive, so clicks on the arc items do not fall
    // through to the apps underneath. Closed menu → no rects, leaving only
    // the mascot region above.
    passthroughController.registerHitRegion(() => {
      if (!menuOpen) return [];
      return [
        {
          left: 0,
          top: 0,
          right: window.innerWidth,
          bottom: window.innerHeight,
        },
      ];
    });

    if (!fitContentEnabled) {
      return () => {
        passthroughController?.stop();
      };
    }
    // Fit the boot overlay square down to the collapsed mascot box.
    void queueFit();
    let disposed = false;
    let unlistenMoved: (() => void) | undefined;
    let unlistenResized: (() => void) | undefined;
    const win = getCurrentWindow();
    void win
      .onMoved((e: { payload: { x: number; y: number } }) => {
        winPosPhys = { x: e.payload.x, y: e.payload.y };
        scheduleSettle();
      })
      .then((fn) => {
        if (disposed) fn();
        else unlistenMoved = fn;
      });
    void win
      .onResized((e: { payload: { width: number; height: number } }) => {
        winSizePhys = { w: e.payload.width, h: e.payload.height };
      })
      .then((fn) => {
        if (disposed) fn();
        else unlistenResized = fn;
      });
    return () => {
      disposed = true;
      unlistenMoved?.();
      unlistenResized?.();
      if (settleTimer) clearTimeout(settleTimer);
      passthroughController?.stop();
    };
  });

  async function handleSelect(id: string) {
    closeMenu();
    try {
      await emitMenuAction(id);
    } catch (err) {
      console.error("[MascotOverlayView] Failed to emit menu action:", err);
    }
  }

  function handleMenuClose() {
    closeMenu();
  }
</script>

<div class="mascot-overlay" role="presentation">
  <!-- Mascot with equalizer wave snippet -->
  <div
    bind:this={mascotEl}
    class="mascot-root"
    {...dragGesture}
  >
    <Mascot config={config.mascot} state={mascotState}>
      {#snippet children()}
        <span class="collapsed-wave" class:recording={mascotState === "recording"}>
          {#each [10, 17, 21, 17, 10] as barHeight, index (index)}
            <i style="--bar-height: {barHeight}px; --delay: {index * -74}ms"></i>
          {/each}
        </span>
      {/snippet}
    </Mascot>
  </div>

  <!-- Radial menu: 0×0 origin anchored at the window centre; the arc
       (layout "arc", position "left") is laid out around this point. -->
  {#if menuOpen}
    <div
      bind:this={menuOriginEl}
      class="menu-origin"
    >
      <RadialMenu
        config={config.menu}
        open={menuOpen}
        onselect={handleSelect}
        onclose={handleMenuClose}
      />
    </div>
  {/if}
</div>

<style>
  /* Overlay fills the content-sized mascot window (windowFit:
     max(mascot size, 2 * (radius + item size)) + 16) so the RadialMenu
     origin can sit at the window centre: an arc from the old corner origin
     fell outside the window (x < 0). */
  .mascot-overlay {
    position: fixed;
    inset: 0;
  }

  .mascot-root {
    /* Mascot centred on the window centre — the same point the arc origin
       uses, so the menu rings the mascot instead of hanging off a corner. */
    position: absolute;
    left: 50%;
    top: 50%;
    translate: -50% -50%;
    line-height: 0;
  }

  .menu-origin {
    /* Zero-size anchor at the window centre: the RadialMenu container is
       0×0 and positions its items relative to it, so this point is the
       arc origin (the window centre, whatever the current fitted size —
       fitContent resizes the window around this same centre). */
    position: absolute;
    left: 50%;
    top: 50%;
    width: 0;
    height: 0;
  }

  .collapsed-wave {
    position: absolute;
    inset: 0;
    display: none;
    align-items: center;
    justify-content: center;
    gap: 3px;
    line-height: 0;
    pointer-events: none;
  }

  .collapsed-wave.recording {
    display: flex;
  }

  .collapsed-wave i {
    width: 2px;
    height: calc(var(--bar-height) * 0.5);
    background: linear-gradient(to top, #d52d24, #d7a747);
    border-radius: 1px;
    transform-origin: center;
    animation: signal 780ms ease-in-out infinite alternate;
    animation-delay: var(--delay);
    box-shadow: 0 0 7px rgba(213, 45, 36, 0.25);
  }

  @keyframes signal {
    to {
      height: var(--bar-height);
    }
  }
</style>
