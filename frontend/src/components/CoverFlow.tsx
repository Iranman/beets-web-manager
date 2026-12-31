import { useEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactNode } from 'react';

// Cover Flow: sleeves standing on a glossy shelf, the centred one facing you, the rest turned
// away on either side. Controlled: the parent owns the centred index. Browse-only: activating the
// centred sleeve is the one action, and what it does is the parent's call.

export type CoverFlowItem = {
  key: string;
  /** Accessible name, e.g. "Album X by Y, 3 of 120". */
  label: string;
  title: string;
  subtitle: string;
  art: ReactNode;
};

/** The slice of items to render around the centre: [start, end) clamped to the list. */
export function flowWindow(index: number, count: number, radius: number): [number, number] {
  if (count <= 0) return [0, 0];
  const centre = clampIndex(index, count);
  return [Math.max(0, centre - radius), Math.min(count, centre + radius + 1)];
}

export function clampIndex(index: number, count: number) {
  if (count <= 0) return 0;
  return Math.min(count - 1, Math.max(0, Math.round(index)));
}

/** Where a key press moves the centre, or null when the key is not a flow key. */
export function flowKeyTarget(key: string, index: number, count: number): number | null {
  if (count <= 0) return null;
  switch (key) {
    case 'ArrowLeft':
      return clampIndex(index - 1, count);
    case 'ArrowRight':
      return clampIndex(index + 1, count);
    case 'Home':
      return 0;
    case 'End':
      return count - 1;
    default:
      return null;
  }
}

// Geometry follows the react-coverflow interaction model: the stage is split into
// (2 * displayQuantityOfSide + 1) slots of one base width; the active cover sits in the middle slot,
// flat and enlarged; side covers step one slot apart, turned 40deg about Y, smaller and further back.
export const ACTIVE_SCALE = 1.5;
export const SIDE_SCALE = 0.8;
export const SIDE_ANGLE = 40;

/** Covers shown on each side of the active one (react-coverflow's displayQuantityOfSide). */
export function sideCount(width: number) {
  if (width < 480) return 1;
  if (width < 900) return 2;
  return 3;
}

/** Window radius actually rendered: the visible sides plus two entering from the edge, never past 8. */
export function windowRadius(width: number) {
  return Math.min(8, sideCount(width) + 2);
}

/** One slot's width in px: the stage width over (2 * sides + 1), capped so a wide screen keeps sane sleeves. */
export function baseWidth(width: number) {
  return Math.round(Math.min(170, width / (sideCount(width) * 2 + 1)));
}

/** The transform for a cover `offset` slots from the active one. Reduced motion: a flat strip. */
export function coverTransform(offset: number, base: number, reduced: boolean) {
  const x = Math.round(offset * base);
  if (reduced) return `translateX(${x}px) scale(${offset === 0 ? 1.2 : SIDE_SCALE})`;
  if (offset === 0) return `translateX(0px) translateZ(0px) rotateY(0deg) scale(${ACTIVE_SCALE})`;
  const angle = offset < 0 ? SIDE_ANGLE : -SIDE_ANGLE;
  return `translateX(${x}px) translateZ(${Math.round(-base * 0.25)}px) rotateY(${angle}deg) scale(${SIDE_SCALE})`;
}

/** Height kept below a turned sleeve: its 6px stage margins, the caption, the scrubber and a gap
 * (measured: 83px from the sleeve foot to the scrubber's). */
const FLIP_CAPTION = 100;

/** Below this stage width the turned sleeve takes the whole stage (the arrows step aside). */
export const NARROW_FLIP = 480;

/** The turned-over sleeve: a square about twice the centred cover, so its back reads like a record
 * sleeve held up: 3.1 slots, at least 320px, inside the arrows and the viewport (`maxHeight`: the
 * room under the header, caption included). On a narrow stage it spans the stage. `from` and `dy`
 * place it exactly over the centred cover, where the flip starts and ends; the neighbours stay put. */
export function flipGeometry(width: number, base: number, maxHeight = Infinity) {
  const stage = Math.round(base * 2.15);
  const size = Math.round(width < NARROW_FLIP
    ? width - 24
    : Math.max(320, Math.min(base * 3.1, width - 96, maxHeight)));
  const top = 6;
  return {
    size,
    top,
    stageHeight: Math.max(stage, size + top * 2),
    from: (base * ACTIVE_SCALE) / size,
    // The centred cover spans 0.1 to 1.6 base widths down the stage (scaled from its foot).
    dy: Math.round(base * 0.85 - (top + size / 2)),
  };
}

/** Opacity by distance: the active cover full, its visible sides near full, the entering ones hidden. */
export function coverOpacity(offset: number, sides: number) {
  const distance = Math.abs(offset);
  // Visible neighbours stay at full strength: the artwork as it is, depth from the angle and shadow.
  return distance <= sides ? 1 : 0;
}

function useReducedMotion() {
  const [reduced, setReduced] = useState(
    () => typeof window !== 'undefined' && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches),
  );
  useEffect(() => {
    const query = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (!query) return undefined;
    const update = () => setReduced(query.matches);
    query.addEventListener?.('change', update);
    return () => query.removeEventListener?.('change', update);
  }, []);
  return reduced;
}

// Wheel/trackpad and drag distances that move the flow by one cover.
const WHEEL_STEP = 60;
const DRAG_STEP_RATIO = 0.35;

export default function CoverFlow({
  count,
  item,
  index,
  label,
  onIndexChange,
  onActivate,
  onBack,
  autoFocus = false,
  flip,
}: {
  count: number;
  /** Built only for the covers in the window, so a long list costs nothing off-screen. */
  item: (index: number) => CoverFlowItem;
  index: number;
  label: string;
  onIndexChange: (index: number) => void;
  onActivate: (index: number) => void;
  /** Escape or Backspace on the focused flow: up one level (the parent decides where). */
  onBack?: () => void;
  /** Take focus when mounted, so a keyboard drill-in or back lands on the flow. */
  autoFocus?: boolean;
  /** The centred sleeve turned over in place: its back face (a `.flip-back`), whether it is turning
   *  back, and how to turn it back (Escape, Backspace, or a click on the empty shelf). */
  flip?: { back: ReactNode; closing: boolean; onClose: () => void };
}) {
  const centre = clampIndex(index, count);
  const reduced = useReducedMotion();
  const stageRef = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(960);
  const base = baseWidth(width);
  const sides = sideCount(width);
  const [start, end] = flowWindow(centre, count, windowRadius(width));
  const [room, setRoom] = useState(Infinity);
  const flipBox = flipGeometry(width, base, room);
  const hideArrows = Boolean(flip) && width < NARROW_FLIP;

  // The room for a turned sleeve: from the stage's top to the job tray (or the window foot), less
  // the caption and scrubber below the stage, so all three stay in view without scrolling.
  const flipping = Boolean(flip);
  useEffect(() => {
    if (!flipping) return undefined;
    const measure = () => {
      const stage = stageRef.current;
      if (!stage) return;
      const tray = document.querySelector('[data-testid="now-working-bar"]');
      const foot = tray ? tray.getBoundingClientRect().top : window.innerHeight;
      const top = Math.max(0, stage.getBoundingClientRect().top);
      setRoom(Math.floor(foot - top - FLIP_CAPTION - 12));
    };
    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [flipping, width]);

  // Latest values for the native listeners below, so they are bound once.
  const live = useRef({ centre, count, onIndexChange });
  live.current = { centre, count, onIndexChange };

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return undefined;
    setWidth(stage.clientWidth || 960);
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver((entries) => {
      const next = entries[0]?.contentRect.width;
      if (next) setWidth(next);
    });
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    // Opened already turned over (from the Grid): the back cover took focus; leave it there.
    if (autoFocus && !flip) stageRef.current?.focus();
    // Mount only: a later prop change must not steal focus.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // When the sleeve is laid face up again, focus returns from its back to the flow.
  const flipOpen = Boolean(flip);
  const wasFlipped = useRef(false);
  useEffect(() => {
    if (wasFlipped.current && !flipOpen) stageRef.current?.focus({ preventScroll: true });
    wasFlipped.current = flipOpen;
  }, [flipOpen]);

  // Any wheel over the stage pans the flow: a horizontal wheel (trackpad swipe or Shift+wheel) by
  // deltaX, a plain vertical wheel by deltaY (scroll down/forward -> next cover). Non-passive so a
  // swipe does not also trigger browser back/forward. At either end the event is left alone so the
  // page scrolls normally and the reader is never trapped on content above or below.
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return undefined;
    let accumulated = 0;
    const onWheel = (event: WheelEvent) => {
      const { centre: at, count: n, onIndexChange: move } = live.current;
      const horizontal = Math.abs(event.deltaX) > Math.abs(event.deltaY);
      const delta = horizontal ? event.deltaX : event.deltaY;
      const target = clampIndex(at + Math.sign(delta), n);
      if (!delta || target === at) return; // at an end: let the page scroll on
      event.preventDefault();
      accumulated += delta * (event.deltaMode === 1 ? 20 : 1);
      if (Math.abs(accumulated) >= WHEEL_STEP) {
        accumulated = 0;
        move(target);
      }
    };
    stage.addEventListener('wheel', onWheel, { passive: false });
    return () => stage.removeEventListener('wheel', onWheel);
  }, []);

  // Drag or swipe: every DRAG_STEP_RATIO of a cover moves one place; a drag never counts as a click.
  const drag = useRef<{ x: number; moved: boolean; id: number } | null>(null);
  const suppressClick = useRef(false);

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    // Keys from the flow or a sleeve inside it (a click leaves focus on the sleeve); never from a
    // dialog or input rendered beneath it in the React tree.
    const from = event.target as HTMLElement;
    if (from !== event.currentTarget && !(from.classList?.contains('cf-item') && event.currentTarget.contains(from))) return;
    if (flip && (event.key === 'Escape' || event.key === 'Backspace')) {
      event.preventDefault();
      flip.onClose();
      return;
    }
    if (onBack && (event.key === 'Escape' || event.key === 'Backspace')) {
      event.preventDefault();
      onBack();
      return;
    }
    if (event.key === 'Enter' || event.key === ' ') {
      if (!count) return;
      event.preventDefault();
      onActivate(centre);
      return;
    }
    const target = flowKeyTarget(event.key, centre, count);
    if (target === null) return;
    event.preventDefault();
    if (target !== centre) onIndexChange(target);
  }

  // A nav arrow disables itself at an end; hand focus to the flow so the keyboard keeps working.
  function step(to: number) {
    onIndexChange(to);
    if (to <= 0 || to >= count - 1) stageRef.current?.focus();
  }

  const current = count ? item(centre) : undefined;

  return (
    <div className={reduced ? 'cf is-reduced' : 'cf'}>
      <div className="cf-frame">
      <div
        ref={stageRef}
        aria-label={label}
        aria-roledescription="carousel"
        className="cf-stage"
        role="region"
        style={{ height: flip ? flipBox.stageHeight : Math.round(base * 2.15) }}
        tabIndex={0}
        onKeyDown={onKeyDown}
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          drag.current = { x: event.clientX, moved: false, id: event.pointerId };
          suppressClick.current = false;
        }}
        onPointerMove={(event) => {
          const state = drag.current;
          if (!state || state.id !== event.pointerId) return;
          const dx = event.clientX - state.x;
          const step = base * DRAG_STEP_RATIO;
          if (!state.moved && Math.abs(dx) > 6) {
            state.moved = true;
            event.currentTarget.setPointerCapture?.(event.pointerId);
          }
          if (Math.abs(dx) >= step) {
            const { centre: at, count: n } = live.current;
            const target = clampIndex(at - Math.sign(dx), n);
            state.x = event.clientX;
            if (target !== at) onIndexChange(target);
          }
        }}
        onPointerUp={() => {
          suppressClick.current = Boolean(drag.current?.moved);
          drag.current = null;
        }}
        onPointerCancel={() => {
          drag.current = null;
        }}
        onClickCapture={(event) => {
          if (suppressClick.current) {
            suppressClick.current = false;
            event.stopPropagation();
            event.preventDefault();
          }
        }}
        onClick={(event) => {
          // A click on the empty shelf lays the turned sleeve face up again.
          const target = event.target as HTMLElement;
          if (flip && (target === event.currentTarget || target.classList.contains('cf-floor'))) flip.onClose();
        }}
      >
        <div className="cf-floor" aria-hidden="true" style={{ top: Math.round(base * 1.6) }} />
        {Array.from({ length: end - start }, (_, i) => {
          const at = start + i;
          const offset = at - centre;
          const entry = item(at);
          const hidden = coverOpacity(offset, sides) === 0;
          return (
            <button
              key={entry.key}
              aria-hidden={hidden || undefined}
              aria-current={offset === 0 ? 'true' : undefined}
              aria-label={entry.label}
              className="cf-item"
              style={{
                width: base,
                height: base,
                top: Math.round(base * 0.6),
                marginLeft: -base / 2,
                opacity: coverOpacity(offset, sides),
                transform: coverTransform(offset, base, reduced),
                zIndex: 100 - Math.abs(offset),
                pointerEvents: hidden ? 'none' : undefined,
                // Lifted off the shelf: the turned-over copy above stands in for it.
                visibility: flip && offset === 0 ? 'hidden' : undefined,
              }}
              tabIndex={-1}
              type="button"
              onClick={() => {
                // A click focuses this sleeve, which leaves the window a few steps on and would drop
                // focus to <body>; the stage keeps the arrow keys working.
                stageRef.current?.focus();
                if (offset === 0) onActivate(at);
                else onIndexChange(at);
              }}
            >
              <span className="cf-cover">
                {entry.art}
                {/* react-coverflow's enableHeading: the active title printed along the sleeve's foot. */}
                {offset === 0 ? <span aria-hidden="true" className="cf-heading">{entry.title}</span> : null}
              </span>
              {/* The sleeve mirrored on the shelf's gloss; decorative. */}
              <span aria-hidden="true" className="cf-reflection" inert>{entry.art}</span>
            </button>
          );
        })}
      </div>
      {flip && current ? (
        // The centred sleeve turned over where it stood (the Library's flip CSS: .flip-inner and its
        // faces), lifted to a readable size; the neighbours and the position do not move.
        <div
          aria-label={`${current.title}, back cover`}
          className="cf-flip"
          role="group"
          style={{
            top: flipBox.top,
            width: flipBox.size,
            height: flipBox.size,
            marginLeft: -flipBox.size / 2,
            '--cf-flip-from': flipBox.from.toFixed(3),
            '--cf-flip-dy': `${flipBox.dy}px`,
          } as CSSProperties}
          onKeyDown={(event) => {
            if (event.key !== 'Escape') return;
            event.preventDefault();
            event.stopPropagation();
            flip.onClose();
          }}
        >
          <div className={flip.closing ? 'cf-flip-card is-closing' : 'cf-flip-card'}>
            <div className={flip.closing ? 'flip-inner is-closing' : 'flip-inner'}>
              <div aria-hidden="true" className="flip-face flip-front" inert>{current.art}</div>
              {flip.back}
            </div>
          </div>
        </div>
      ) : null}
      {/* react-coverflow's navigation arrows: step one cover; they do nothing else. */}
      {hideArrows ? null : <>
      <button
        aria-label="Previous"
        className="cf-nav is-prev"
        style={{ top: Math.round(base * 1.075) }}
        disabled={centre <= 0}
        type="button"
        onClick={() => step(clampIndex(centre - 1, count))}
      >
        <span aria-hidden="true">‹</span>
      </button>
      <button
        aria-label="Next"
        className="cf-nav is-next"
        style={{ top: Math.round(base * 1.075) }}
        disabled={centre >= count - 1}
        type="button"
        onClick={() => step(clampIndex(centre + 1, count))}
      >
        <span aria-hidden="true">›</span>
      </button>
      </>}
      </div>

      <div className="cf-caption">
        <p className="cf-title">{current?.title ?? ''}</p>
        <p className="cf-subtitle">{current?.subtitle ?? ''}</p>
      </div>
      <p aria-live="polite" className="sr-only">{current?.label ?? ''}</p>

      {count > 1 ? (
        <input
          aria-label={`${label} position`}
          aria-valuetext={current?.label}
          className="cf-scrubber"
          max={count - 1}
          min={0}
          step={1}
          type="range"
          value={centre}
          onChange={(event) => onIndexChange(clampIndex(Number(event.target.value), count))}
        />
      ) : null}
    </div>
  );
}
