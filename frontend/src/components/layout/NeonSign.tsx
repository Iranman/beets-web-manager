import { useId } from 'react';

// The header's storefront sign: original inline SVG neon on a walnut plank strip (CSS, .neon-sign).
// Hollow red-orange BEETS tubes, a bright warm-ivory WEB MANAGER and an amber record with one outer
// circle, a centre hole and three short grooves at upper-left and lower-right. Steady glow, never
// animated. The wrapper is the accessible name; the drawing is decorative. A phone shows the
// record alone (the wrapper clips the rest); the header height never changes.

// Single-stroke tube paths, letter cap height 11..49.
const LETTERS: Array<[x: number, d: string]> = [
  [66, 'M0 11 V49 H12 A9.5 9.5 0 0 0 12 30 H0 M0 30 H11 A9.5 9.5 0 0 0 11 11 H0'],
  [96, 'M18 11 H0 V49 H18 M0 30 H15'],
  [122, 'M18 11 H0 V49 H18 M0 30 H15'],
  [148, 'M0 11 H22 M11 11 V49'],
  [178, 'M20 17 C18 13 15 11 10.5 11 C5 11 1.5 14 1.5 19.5 C1.5 25.5 6 27.5 10.5 29 C16 30.8 20.5 33 20.5 39.5 C20.5 45.5 16.5 49 10.5 49 C5.5 49 2 47 0 43'],
];

// Partial grooves only: arcs from 200deg to 250deg (upper-left) and 20deg to 70deg (lower-right).
const GROOVES = [11, 14.5, 18].flatMap((r) => {
  const at = (deg: number) => {
    const rad = (deg * Math.PI) / 180;
    return `${(30 + r * Math.cos(rad)).toFixed(2)} ${(30 + r * Math.sin(rad)).toFixed(2)}`;
  };
  return [`M${at(200)} A${r} ${r} 0 0 1 ${at(250)}`, `M${at(20)} A${r} ${r} 0 0 1 ${at(70)}`];
});

// The glow takes its colour from a CSS class (flood-color), like every colour here: tokens live in
// styles.css (.neon-sign), never as hex in the markup.
function Glow({ id, tone }: { id: string; tone: 'red' | 'amber' }) {
  return (
    <filter id={id} x="-40%" y="-60%" width="180%" height="220%" colorInterpolationFilters="sRGB">
      <feGaussianBlur in="SourceAlpha" stdDeviation="3.2" result="wide" />
      <feFlood className={`neon-flood-${tone}`} floodOpacity="0.85" />
      <feComposite in2="wide" operator="in" result="halo" />
      <feGaussianBlur in="SourceAlpha" stdDeviation="0.9" result="tight" />
      <feFlood className={`neon-flood-${tone}`} />
      <feComposite in2="tight" operator="in" result="bloom" />
      <feMerge>
        <feMergeNode in="halo" />
        <feMergeNode in="bloom" />
        <feMergeNode in="SourceGraphic" />
      </feMerge>
    </filter>
  );
}

export function NeonSign({ playing = false }: { playing?: boolean }) {
  const uid = useId().replace(/:/g, '');
  const red = `neon-red-${uid}`;
  const amber = `neon-amber-${uid}`;
  const spill = `neon-spill-${uid}`;
  return (
    <span aria-label="Beets Web Manager" className="neon-sign" data-testid="neon-sign" role="img">
      <svg aria-hidden="true" className="neon-sign-art" focusable="false" viewBox="0 0 326 60" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <Glow id={red} tone="red" />
          <Glow id={amber} tone="amber" />
          <filter id={spill} x="-50%" y="-120%" width="200%" height="340%">
            <feGaussianBlur stdDeviation="9" />
          </filter>
        </defs>
        {/* The light the tubes throw on the wood behind them, falling off softly. */}
        <g className="neon-spill" filter={`url(#${spill})`} opacity="0.62">
          <ellipse className="neon-spill-amber" cx="30" cy="31" rx="28" ry="22" />
          <ellipse className="neon-spill-red" cx="132" cy="33" rx="72" ry="21" />
          <ellipse className="neon-spill-ivory" cx="264" cy="36" rx="50" ry="13" opacity="0.7" />
        </g>
        <g filter={`url(#${amber})`} fill="none" strokeLinecap="round">
          <g className="neon-record" strokeWidth="2.6">
            <circle cx="30" cy="30" r="23" />
            <circle cx="30" cy="30" r="6" />
            {GROOVES.map((d) => <path key={d} d={d} />)}
          </g>
          {/* The lit core of the tube. */}
          <g className="neon-core" strokeWidth="0.9">
            <circle cx="30" cy="30" r="23" />
            <circle cx="30" cy="30" r="6" />
            {GROOVES.map((d) => <path key={d} d={d} />)}
          </g>
          <circle className="neon-dot" cx="30" cy="30" r="1.6" />
          {/* The Tonearm Rule: while a job runs the arm rests on the grooves; still, never spinning. */}
          {playing ? (
            <g className="neon-core" data-testid="record-tonearm" strokeWidth="1.6">
              <path d="M53 5 L43 21" />
              <circle className="neon-dot" cx="53" cy="5" r="1.8" />
            </g>
          ) : null}
        </g>
        {/* Hollow glass tubes: a wide red stroke with a darker channel drawn down its middle. */}
        <g filter={`url(#${red})`} fill="none" strokeLinecap="round" strokeLinejoin="round">
          {LETTERS.map(([x, d]) => (
            <g key={x} transform={`translate(${x} 0)`}>
              <path className="neon-tube" d={d} strokeWidth="6.4" />
              <path className="neon-channel" d={d} strokeWidth="2.6" />
            </g>
          ))}
        </g>
        <text
          className="neon-words"
          filter={`url(#${amber})`}
          fontSize="19"
          fontWeight="600"
          lengthAdjust="spacingAndGlyphs"
          textLength="112"
          x="208"
          y="45"
        >
          WEB MANAGER
        </text>
      </svg>
    </span>
  );
}
